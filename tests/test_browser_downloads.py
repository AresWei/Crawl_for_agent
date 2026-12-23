"""Actual Chromium + local HTTP attachments; no platform readiness claim."""
import asyncio
import hashlib
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
import time

import pytest

from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.sessions import controlled, open_browser
from research_crawler.core.store import Store


@pytest.fixture
def attachment_server():
    body = b"actual-local-browser-download\n" * 4000
    served = {"slow": 0}
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *args):
            pass
        def do_GET(self):
            if self.path.startswith("/page"):
                payload = b'<html><h1>Download fixture</h1><a id="get" href="/file">Get</a></html>'
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            slow = self.path.startswith("/slow")
            broken = self.path.startswith("/broken")
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", 'attachment; filename="../../evidence.bin"')
            if slow:
                self.send_header("Connection", "close")
                self.send_header("Transfer-Encoding", "chunked")
            else:
                self.send_header("Content-Length", str(len(body)))
            if broken:
                self.send_header("Connection", "close")
            self.end_headers()
            try:
                if broken:
                    self.wfile.write(body[:100])
                    self.close_connection = True
                elif slow:
                    for _ in range(500):
                        self.wfile.write(b"2000\r\n" + b"x" * 8192 + b"\r\n")
                        self.wfile.flush()
                        served["slow"] += 8192
                        time.sleep(.01)
                    self.wfile.write(b"0\r\n\r\n")
                else:
                    self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", body, served
    server.shutdown()
    server.server_close()
    thread.join()


def environment(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    return paths, store, JobRunner(store, paths)


async def trigger(ctx, session, url, page=None):
    page = page or session.page
    await controlled(ctx, page.goto(url + "/page"))
    async with page.expect_download(timeout=10000):
        await page.evaluate("url => {const a=document.querySelector('#get');a.href=url;a.click()}", url + "/file")
    return await session.downloads.settle(page)


@pytest.mark.browser
@pytest.mark.asyncio
async def test_real_parallel_attachment_bytes_hash_names_and_cleanup(tmp_path, attachment_server):
    base, body, _ = attachment_server
    paths, store, runner = environment(tmp_path)
    retained = []
    async def handler(ctx):
        session = await open_browser(ctx, accept_downloads=True)
        retained.append(session)
        second = await session.context.new_page()
        first, other = await asyncio.gather(trigger(ctx, session, base), trigger(ctx, session, base, second))
        receipts = first + other
        assert len(receipts) == 2 and all(r["status"] == "complete" for r in receipts), receipts
        assert len({r["guid"] for r in receipts}) == 2
        for receipt in receipts:
            path = Path(receipt["path"])
            assert path.parent == paths.run(ctx.job_id) / "downloads"
            assert ".." not in path.name and path.read_bytes() == body
            assert receipt["sha256"] == hashlib.sha256(body).hexdigest()
        # Main-document bytes remain counted, attachment payload is counted once.
        assert 2 * len(body) <= session.budget.bytes < 2 * len(body) + 5000, session.budget.bytes
        return {"status": "complete", "downloads": receipts, "network_bytes": session.budget.bytes}
    runner.register("fixture.download", handler)
    job = store.create_job("fixture.download", {"max_network_bytes": 1000000})["id"]
    result = await runner.run(job)
    assert result["status"] == "complete", (result, retained[0].downloads.snapshot(), retained[0].budget.bytes)
    assert retained[0].downloads.closed and retained[0].downloads.monitor.done()
    assert not retained[0].downloads.temporary.exists()


@pytest.mark.browser
@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["limit", "cancel"])
async def test_slow_unknown_size_cancel_before_completion(tmp_path, attachment_server, action, monkeypatch):
    if action == "cancel":
        from research_crawler.core.browser_downloads import BrowserDownloads
        close = BrowserDownloads.close

        async def close_with_late_partial(downloads):
            await close(downloads)
            # Chromium can recreate an owned .crdownload while closing on Windows.
            receipt, = downloads.snapshot()
            downloads.temporary.mkdir(exist_ok=True)
            try:
                (downloads.temporary / (receipt["guid"] + ".crdownload")).write_bytes(b"late partial")
            except PermissionError:
                pass  # Chromium has done so by itself and still holds the file.

        monkeypatch.setattr(BrowserDownloads, "close", close_with_late_partial)
    base, _, served = attachment_server
    paths, store, runner = environment(tmp_path)
    retained, entered = [], asyncio.Event()
    async def handler(ctx):
        session = await open_browser(ctx, accept_downloads=True)
        retained.append(session)
        await controlled(ctx, session.page.goto(base + "/page"))
        async with session.page.expect_download(timeout=10000) as download_event:
            await session.page.evaluate("url => {const a=document.querySelector('#get');a.href=url;a.click()}", base + "/slow")
        entered.set()
        await session.downloads.settle(session.page)
        return {"status": "complete", "browser_failure": await (await download_event.value).failure()}
    runner.register("fixture.download", handler)
    job = store.create_job("fixture.download", {"max_network_bytes": 131072 if action == "limit" else 10000000})["id"]
    task = asyncio.create_task(runner.run(job))
    await asyncio.wait_for(entered.wait(), 20)
    if action == "cancel":
        store.request_action(job, "cancel")
    result = await asyncio.wait_for(task, 10)
    assert result["status"] == ("partial" if action == "limit" else "cancelled"), str((result, retained[0].downloads.snapshot(), retained[0].budget.bytes, served))
    assert served["slow"] < 4096000, served
    receipts = retained[0].downloads.snapshot()
    assert receipts and receipts[0]["status"] == "cancelled", receipts
    assert [p.name for p in (paths.run(job) / "downloads").iterdir()] == ["download-receipts.json"]
    audit = json.loads(retained[0].downloads.receipt_path.read_text(encoding="utf-8"))
    assert audit["downloads"][0]["status"] == "cancelled"
    assert retained[0].downloads.monitor.done()
    assert not retained[0].downloads.temporary.exists()


@pytest.mark.asyncio
async def test_borrowed_downloads_rejected_before_connect(tmp_path):
    _, store, runner = environment(tmp_path)
    async def handler(ctx):
        await open_browser(ctx, accept_downloads=True)
    runner.register("fixture.download", handler)
    job = store.create_job("fixture.download", {"cdp_url": "http://127.0.0.1:1"})["id"]
    result = await runner.run(job)
    assert result["status"] == "partial"
    assert result["summary"] == {"reason": "existing_browser_identity_unverified", "coverage_complete": False}
    assert store.observations(job) == []


def wait_for_scripted_download(monkeypatch):
    """Keep the real job open until Chromium reports the scripted download."""
    from research_crawler.web import runtime as web_runtime
    from research_crawler.web.hooks import BrowserHooks

    hooks = BrowserHooks()
    started = {}

    def observe_download(page, **kwargs):
        future = asyncio.get_running_loop().create_future()
        started[page] = future
        page.once("download", lambda download: future.set_result(download))

    async def wait_for_download(page, **kwargs):
        await asyncio.wait_for(asyncio.shield(started[page]), 5)

    hooks.set_hook("on_page_context_created", observe_download)
    hooks.set_hook("before_retrieve_html", wait_for_download)
    monkeypatch.setattr(web_runtime, "BrowserHooks", lambda spec=None: hooks)


@pytest.mark.browser
@pytest.mark.asyncio
@pytest.mark.parametrize("direct", [True, False])
async def test_web_collect_download_integration(tmp_path, attachment_server, direct, monkeypatch):
    from research_crawler.adapters.web import register
    base, body, _ = attachment_server
    paths, store, runner = environment(tmp_path)
    register(runner)
    params = {"urls": [base + ("/file" if direct else "/page")], "accept_downloads": True,
              "max_pages": 1, "max_depth": 0, "cache_mode": "bypass", "settle_ms": 50}
    if not direct:
        wait_for_scripted_download(monkeypatch)
        params["js_code"] = ["document.querySelector('#get').click()"]
    job = store.create_job("web.collect", params)["id"]
    result = await runner.run(job)
    assert result["status"] == "complete", result
    observations = store.observations(job)
    assert len(observations) == 1
    payload = observations[0]["payload"]
    assert len(payload["downloads"]) == 1, payload
    receipt = payload["downloads"][0]
    assert receipt["status"] == "complete" and Path(receipt["path"]).read_bytes() == body
    assert payload["artifacts"]["download_" + receipt["guid"]] == receipt["path"]
    assert json.loads((paths.run(job) / "downloads/download-receipts.json").read_text(encoding="utf-8"))["downloads"][0]["sha256"] == receipt["sha256"]


@pytest.mark.browser
@pytest.mark.asyncio
async def test_web_collect_failed_download_is_partial_with_receipt(tmp_path, attachment_server, monkeypatch):
    from research_crawler.adapters.web import register
    wait_for_scripted_download(monkeypatch)
    base, _, _ = attachment_server
    paths, store, runner = environment(tmp_path)
    register(runner)
    job = store.create_job("web.collect", {"urls": [base + "/page"], "accept_downloads": True,
        "js_code": ["document.querySelector('#get').href='/broken';document.querySelector('#get').click()"],
        "max_pages": 1, "max_depth": 0, "settle_ms": 50, "max_seconds": 15})["id"]
    result = await runner.run(job)
    assert result["status"] == "partial", result
    receipt = json.loads((paths.run(job) / "downloads/download-receipts.json").read_text(encoding="utf-8"))["downloads"][0]
    assert receipt["status"] == "failed" and "path" not in receipt
    assert store.observations(job)[0]["payload"]["downloads"][0]["status"] == "failed"
