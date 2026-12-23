"""CDP admission policy and owned-session scheduling regression coverage."""

import asyncio

import pytest
from playwright.async_api import Page

from research_crawler.core import sessions
from test_web import runtime, site


@pytest.mark.asyncio
async def test_selected_external_target_is_rejected_before_browser_or_navigation(tmp_path, monkeypatch):
    paths, store, runner = runtime(tmp_path)

    def forbidden_provider(*args, **kwargs):
        pytest.fail("An unverified external target must be rejected before browser attachment")

    monkeypatch.setattr(sessions, "provider_runtime", forbidden_provider)
    job = store.create_job("web.collect", {
        "urls": ["http://127.0.0.1:1/one", "http://127.0.0.1:1/two"],
        "target_id": "selected-target", "cdp_url": "http://127.0.0.1:9222",
        "cdp_navigate": True, "concurrency": 2, "cache_mode": "enabled", "settle_ms": 0,
    })
    result = await runner.run(job["id"])
    # core/sessions.py rejects existing contexts before credentials or provider startup.
    assert result["status"] == "partial", result
    assert result["summary"] == {"reason": "existing_browser_identity_unverified", "coverage_complete": False}
    assert store.observations(job["id"]) == []
    assert not list((paths.root / "cache/web-pages").glob("*.json"))


@pytest.mark.browser
@pytest.mark.asyncio
async def test_owned_session_navigation_is_serial_and_keeps_url_evidence(tmp_path, monkeypatch, site):
    paths, store, runner = runtime(tmp_path)
    base, counts, _ = site
    urls = [base + "/one", base + "/two"]
    original = Page.goto
    active = maximum_active = 0
    pages = []

    async def observed_goto(page, url, **kwargs):
        nonlocal active, maximum_active
        active += 1
        maximum_active = max(maximum_active, active)
        pages.append(page)
        try:
            await asyncio.sleep(.05)
            return await original(page, url, **kwargs)
        finally:
            active -= 1

    # Observe real navigation; identity binding and browser admission remain intact.
    monkeypatch.setattr(Page, "goto", observed_goto)
    job = store.create_job("web.collect", {
        "urls": urls, "render": "browser", "session_id": "serial-review",
        "concurrency": 2, "cache_mode": "enabled", "settle_ms": 0,
        "js_code": "document.body.append(document.createTextNode(location.href))",
    })
    result = await runner.run(job["id"])
    assert result["status"] == "complete", result
    assert result["summary"]["concurrency"] == 1
    assert maximum_active == 1
    assert len(pages) == 2 and pages[0] is pages[1]
    assert pages[0].is_closed()
    rows = store.observations(job["id"])
    assert len(rows) == 2
    for record in rows:
        assert record["native_id"] == record["url"] == record["payload"]["requested_url"]
        assert record["url"] in record["payload"]["html"]
    assert counts["/one"] == counts["/two"] == 1
    assert not list((paths.root / "cache/web-pages").glob("*.json"))
