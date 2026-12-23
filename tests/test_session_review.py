"""Independent regressions for selected-account and shared-session boundaries.

Only generated credentials and injected/local transports are used.
"""

from account_fixtures import save_collection_account, managed_login_params
import asyncio
import threading
import time
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from helpers.loopback import loopback_server

from research_crawler.adapters import analysis
from research_crawler.core.accounts import AccountStore
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.sessions import controlled, open_browser, open_http
from research_crawler.core.store import Store
from research_crawler.service import create_app


def runtime(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    return paths, store, JobRunner(store, paths)


def save_fixture_account(paths):
    return save_collection_account(paths, "web", "selected", {
        "cookies": [{"name": "session", "value": "generated-fixture-secret", "domain": ".example.test",
                     "path": "/", "expires": -1, "httpOnly": True, "secure": True, "sameSite": "Lax"}],
        "origins": []}, domains=["example.test"])


@pytest.mark.asyncio
async def test_saved_secure_cookie_is_never_sent_over_plain_http(tmp_path):
    paths, store, runner = runtime(tmp_path)
    save_fixture_account(paths)
    received = []

    async def respond(request):
        received.append(request.headers.get("cookie", ""))
        return httpx.Response(200, text="web.collect")

    async def collect(context):
        client = await open_http(context, account="selected", transport=httpx.MockTransport(respond))
        await client.get("https://example.test/")
        await client.get("http://example.test/")
        return {"status": "complete"}

    runner.register("web.collect", collect)
    assert (await runner.run(store.create_job("web.collect", {})["id"]))["status"] == "complete"
    assert received == ["session=generated-fixture-secret", ""]


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["headers", "body"])
async def test_single_http_request_obeys_shared_time_budget(tmp_path, phase):
    _, store, runner = runtime(tmp_path)
    closed = []

    class QuietBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            await asyncio.sleep(1.4)
            yield b"late fixture response"

        async def aclose(self):
            closed.append("closed")

    async def respond(request):
        if phase == "body":
            return httpx.Response(200, stream=QuietBody())
        await asyncio.sleep(1.4)
        return httpx.Response(200, text="late fixture response")

    async def collect(context):
        client = await open_http(context, transport=httpx.MockTransport(respond))
        async with client.stream("GET", "https://example.test/") as response:
            await response.aread()
        return {"status": "complete"}

    runner.register("fixture", collect)
    result = await runner.run(store.create_job("fixture", {"max_seconds": 1})["id"])
    assert result["status"] == "partial"
    assert result["summary"]["reason"] == "time_budget"
    if phase == "body":
        assert closed == ["closed"]


@pytest.mark.asyncio
async def test_host_only_cookie_expiry_and_path_survive_httpx_copies(tmp_path, monkeypatch):
    paths, store, runner = runtime(tmp_path)
    now = time.time()
    save_collection_account(paths, "web", "selected", {"cookies": [{
        "name": "host_session", "value": "generated-fixture-secret", "domain": "api.example.test",
        "path": "/private", "expires": now + 120, "httpOnly": True, "secure": True, "sameSite": "Lax"}],
        "origins": []}, domains=["example.test"])
    received = []

    async def respond(request):
        received.append(request.headers.get("cookie", ""))
        if request.url.path.endswith("redirect"):
            return httpx.Response(302, headers={"location": "https://sub.api.example.test/private"})
        return httpx.Response(200)

    async def collect(context):
        client = await open_http(context, account="selected", transport=httpx.MockTransport(respond))
        await client.get("https://api.example.test/private")
        await client.get("https://sub.api.example.test/private")
        await client.get("https://api.example.test/public")
        await client.get("https://api.example.test/private/redirect", follow_redirects=True)
        # Expiry must be checked when sending, not merely when opening the account.
        with monkeypatch.context() as patch:
            patch.setattr("http.cookiejar.time.time", lambda: now + 180)
            await client.get("https://api.example.test/private")
        return {"status": "complete"}

    runner.register("web.collect", collect)
    assert (await runner.run(store.create_job("web.collect", {})["id"]))["status"] == "complete"
    assert received == ["host_session=generated-fixture-secret", "", "",
                        "host_session=generated-fixture-secret", "", ""]


@pytest.mark.asyncio
async def test_inner_timeout_is_not_mislabeled_as_total_time_budget(tmp_path):
    _, store, runner = runtime(tmp_path)

    async def collect(context):
        raise TimeoutError("fixture-specific timeout")

    runner.register("fixture", collect)
    result = await runner.run(store.create_job("fixture", {"max_seconds": 30})["id"])
    assert result["status"] == "failed" and result["error"]["type"] == "TimeoutError"


def test_active_web_account_cannot_be_revoked_while_its_client_is_alive(tmp_path):
    paths, store, runner = runtime(tmp_path)
    save_fixture_account(paths)
    entered, release = threading.Event(), threading.Event()

    async def collect(context):
        await open_http(context, account=context.params["account"],
                        transport=httpx.MockTransport(lambda request: httpx.Response(200)))
        entered.set()
        while not release.is_set():
            await asyncio.sleep(.01)
        return {"status": "complete"}

    runner.register("web.collect", collect)
    app = create_app(tmp_path, runner_override=runner)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        headers = {"x-research-token": (tmp_path / "state/api-token").read_text()}
        response = client.post("/api/jobs", headers=headers, json={"kind": "web.collect",
            "params": {"urls": ["https://example.test/"], "account": "selected"}})
        assert response.status_code == 202
        try:
            assert entered.wait(10)
            revoked = client.delete("/api/accounts/web/selected", headers=headers)
            assert revoked.status_code == 409
        finally:
            release.set()


@pytest.mark.asyncio
async def test_cancel_model_job_waiting_for_gpu_slot_is_prompt(tmp_path, monkeypatch):
    _, store, runner = runtime(tmp_path)
    entered, release, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class ObservedSemaphore(asyncio.Semaphore):
        async def acquire(self):
            if self.locked():
                waiting.set()
            return await super().acquire()

    async def answer(context):
        entered.set()
        await release.wait()
        return {"status": "complete"}

    monkeypatch.setattr(analysis, "answer_model", answer)
    monkeypatch.setattr(analysis, "asyncio", SimpleNamespace(Semaphore=ObservedSemaphore))
    analysis.register(runner)
    first = asyncio.create_task(runner.run(store.create_job("answer.model", {})["id"]))
    await asyncio.wait_for(entered.wait(), 10)
    queued = store.create_job("answer.model", {})
    second = asyncio.create_task(runner.run(queued["id"]))
    try:
        await asyncio.wait_for(waiting.wait(), 10)
        store.request_action(queued["id"], "cancel")
        done, _ = await asyncio.wait({second}, timeout=1)
        assert second in done, "A queued model job ignored cancel until the occupied slot was released"
        assert second.result()["status"] == "cancelled"
    finally:
        release.set()
        await asyncio.gather(first, second)


@pytest.mark.asyncio
async def test_cancel_quiet_stream_body_closes_response_promptly(tmp_path):
    _, store, runner = runtime(tmp_path)
    reading, closed, clients = asyncio.Event(), [], []

    class QuietBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            reading.set()
            await asyncio.Event().wait()
            yield b"unreachable"

        async def aclose(self):
            closed.append(True)

    async def collect(context):
        client = await open_http(context,
            transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=QuietBody())))
        clients.append(client)
        async with client.stream("GET", "https://example.test/") as response:
            async for _ in response.aiter_bytes():
                pass
        return {"status": "complete"}

    runner.register("fixture", collect)
    job = store.create_job("fixture", {})
    task = asyncio.create_task(runner.run(job["id"]))
    await asyncio.wait_for(reading.wait(), 10)
    store.request_action(job["id"], "cancel")
    result = await asyncio.wait_for(task, 2)
    assert result["status"] == "cancelled"
    assert closed == [True] and clients[0].is_closed


@pytest.mark.browser
@pytest.mark.asyncio
async def test_actual_browser_byte_budget_tracks_replacement_page_and_closes_resources(tmp_path):
    """Actual Chromium/local HTTP evidence; no external platform or credentials."""
    paths, store, runner = runtime(tmp_path)
    received, sessions, pages, option_checks = [], [], [], []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append(self.path)
            data = b"<!doctype html><title>Budget fixture</title><p>" + b"x" * 65536 + b"</p>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    with loopback_server(Handler) as server:
        async def collect(context):
            session = await open_browser(context,
                context_options={"locale": "zh-CN", "timezone_id": "Asia/Shanghai", "user_agent": "ReviewFixture/1.0"},
                viewport={"width": 777, "height": 555},
                launch_args=["--disable-blink-features=AutomationControlled"])
            sessions.append(session)
            await session.page.close()
            page = await session.context.new_page()
            pages.append(page)
            settings = await page.evaluate("({language:navigator.language,agent:navigator.userAgent,timezone:Intl.DateTimeFormat().resolvedOptions().timeZone,webdriver:navigator.webdriver})")
            assert settings == {"language": "zh-CN", "agent": "ReviewFixture/1.0", "timezone": "Asia/Shanghai", "webdriver": False}
            assert page.viewport_size == {"width": 777, "height": 555}
            option_checks.append(True)
            await controlled(context, page.goto(f"http://127.0.0.1:{server.server_port}/large", wait_until="load"))
            await controlled(context, page.wait_for_timeout(200))
            return {"status": "complete"}

        runner.register("fixture", collect)
        job = store.create_job("fixture", {"max_network_bytes": 1024, "max_seconds": 20})
        result = await runner.run(job["id"])
        assert result["status"] == "partial", result
        assert result["summary"]["reason"] == "network_byte_budget"
        assert received == ["/large"] and option_checks == [True]
        assert sessions[0].budget.bytes > 1024
        assert pages[0].is_closed() and not sessions[0].browser.is_connected()
        assert store.counts(job["id"])["records"] == 0
