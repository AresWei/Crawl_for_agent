"""A cancelled capture must settle its own page without closing another owner."""
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from research_crawler.adapters.web import register
from research_crawler.core import sessions
from research_crawler.core.jobs import BudgetExceeded, JobControl, JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.store import Store
from research_crawler.web import runtime


@pytest.mark.asyncio
@pytest.mark.parametrize("primary", [JobControl("pause"), BudgetExceeded("time_budget"), ValueError("capture")])
async def test_page_close_error_preserves_primary_and_drains(primary, caplog):
    async with AsyncExitStack() as resources:
        session = runtime.WebSession(SimpleNamespace(params={}, resources=resources))
        page = SimpleNamespace(set_default_timeout=Mock(), set_content=AsyncMock(side_effect=primary),
                               close=AsyncMock(side_effect=RuntimeError("private-response-data")))
        session.context = SimpleNamespace(new_page=AsyncMock(return_value=page))
        session.browser_session = SimpleNamespace(downloads=None, drain=AsyncMock())
        with pytest.raises(type(primary)) as raised:
            await session.browse("raw://test", "<p>fixture</p>")
        assert raised.value is primary
        page.close.assert_awaited_once()
        session.browser_session.drain.assert_awaited_once()
        assert "private-response-data" not in caplog.text


@pytest.mark.asyncio
async def test_cancel_does_not_close_borrowed_page():
    async with AsyncExitStack() as resources:
        session = runtime.WebSession(SimpleNamespace(params={"cdp_navigate": True}, resources=resources))
        external = SimpleNamespace(set_default_timeout=Mock(), set_content=AsyncMock(side_effect=asyncio.CancelledError),
                                   close=AsyncMock())
        session.external_page = external
        session.context = SimpleNamespace(new_page=AsyncMock())
        session.browser_session = SimpleNamespace(downloads=None)
        with pytest.raises(asyncio.CancelledError):
            await session.browse("raw://test", "<p>fixture</p>")
        session.context.new_page.assert_not_awaited()
    external.close.assert_not_awaited()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_cancel_stalled_page_and_abort_releases_real_browser_stack(tmp_path, monkeypatch):
    """Only the close protocol is stalled; real Chromium stays open until stack cleanup."""
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    register(runner)
    waiting = asyncio.Event()
    release = asyncio.Event()
    events, pages, browsers = [], [], []
    provider_runtime = sessions.provider_runtime
    open_browser = runtime.open_browser

    @asynccontextmanager
    async def tracked_runtime(provider):
        try:
            async with provider_runtime(provider) as driver:
                yield driver
        finally:
            events.append("driver exit")

    async def stalled_close():
        events.append("close")
        try:
            await release.wait()
        except asyncio.CancelledError:
            # Playwright sends __abort__ and waits for the same protocol callback.
            events.append("abort")
            await release.wait()
            raise
        finally:
            events.append("settled")

    async def tracked_browser(*args, **kwargs):
        session = await open_browser(*args, **kwargs)
        browsers.append(session.browser)
        session.context.on("close", lambda _: events.append("context closed"))
        session.browser.on("disconnected", lambda _: events.append("browser disconnected"))
        new_page = session.context.new_page

        async def instrument_page():
            page = await new_page()
            pages.append(page)
            wait = page.wait_for_selector

            async def wait_for_selector(*a, **kw):
                waiting.set()
                return await wait(*a, **kw)

            monkeypatch.setattr(page, "wait_for_selector", wait_for_selector)
            monkeypatch.setattr(page, "close", stalled_close)
            return page

        monkeypatch.setattr(session.context, "new_page", instrument_page)
        return session

    monkeypatch.setattr(sessions, "provider_runtime", tracked_runtime)
    monkeypatch.setattr(runtime, "open_browser", tracked_browser)
    job = store.create_job("web.collect", {"raw_html": "<p>local fixture</p>", "wait_for": "#never-present",
                                            "timeout_seconds": 20})
    task = asyncio.create_task(runner.run(job["id"]))
    try:
        await asyncio.wait_for(waiting.wait(), 10)
        store.request_action(job["id"], "cancel")
        done, _ = await asyncio.wait({task}, timeout=5)
        assert task in done, events
        assert task.result()["status"] == "cancelled"
        assert store.counts(job["id"])["records"] == 0
        assert events == ["close", "abort", "settled", "context closed", "browser disconnected", "driver exit"]
        assert len(pages) == len(browsers) == 1
        assert pages[0].is_closed() and not browsers[0].is_connected()
    finally:
        release.set()
        if not task.done():
            store.request_action(job["id"], "cancel")
        await asyncio.gather(task, return_exceptions=True)
