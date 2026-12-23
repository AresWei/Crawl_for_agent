"""Exercise the shared acquisition path with fake HTTP and a local browser."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest

from research_crawler.core import crawl_safety
from research_crawler.core.accounts import AccountStore
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.records import Record
from research_crawler.core.sessions import controlled, open_browser, open_http
from research_crawler.core.store import Store
from research_crawler.platforms.xiaohongshu import snapshot_note_fields


def runtime(root, handler):
    paths = AppPaths(root)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    runner.register("web.collect", handler)
    runner.register("media.download", handler)
    return paths, store, runner


def test_xhs_snapshot_keeps_only_selected_source_fields():
    fields = snapshot_note_fields({
        "note_id": "fixture", "title": "ORIGINAL TITLE ", "desc": "content " * 40_000,
        "user": {"user_id": "private-person"}, "xsec_token": "session-related-value",
    })
    assert fields["fields"] == {"note_id": "fixture", "title": "ORIGINAL TITLE "}
    assert fields["omitted_requested_fields"] == ["desc"]
    assert len(fields["sha256"]) == 64
    assert "session-related-value" not in json.dumps(fields)


@pytest.mark.asyncio
async def test_wait_survives_restart_and_preserves_committed_source(tmp_path, monkeypatch):
    requests = []
    now = [2_000_000_000]
    monkeypatch.setattr(crawl_safety, "time", SimpleNamespace(time=lambda: now[0]))

    def transport(request):
        requests.append(request.url.path)
        if request.url.path == "/two" and now[0] == 2_000_000_000:
            return httpx.Response(429, headers={"Retry-After": "120", "CF-Mitigated": "challenge"})
        return httpx.Response(200, text="original source")

    async def collect(context):
        http = await open_http(context, transport=httpx.MockTransport(transport))
        saved = await context.checkpoint("fixture")
        if not saved:
            response = await http.get("https://owned.test/one")
            await context.commit_page("fixture", [Record("web", "page", "one",
                "https://owned.test/one", {"text": response.text})], next_cursor="two", exhausted=False)
        await http.get("https://owned.test/two")
        return {"status": "complete"}

    _, store, runner = runtime(tmp_path, collect)
    job = store.create_job("web.collect", {})
    result = await runner.run(job["id"])
    assert result["status"] == "partial"
    hold = result["summary"]["access_pause"]
    assert hold["reason"] == "rate_limited" and hold["resume_after"] == now[0] + 120
    assert store.counts(job["id"])["records"] == 1
    assert store.checkpoint(job["id"], "fixture")["cursor"] == "two"

    _, reopened, second_runner = runtime(tmp_path, collect)
    other = reopened.create_job("media.download", {"network_scope": "any"})
    other_result = await second_runner.run(other["id"])
    assert other_result["summary"]["access_pause"]["signal"] == hold["signal"]
    assert requests == ["/one", "/two"]
    with pytest.raises(ValueError, match="waiting period"):
        reopened.resume_job(job["id"], confirm_access=True)
    now[0] += 121
    reopened.resume_job(job["id"])
    assert (await second_runner.run(job["id"]))["status"] == "complete"
    assert requests == ["/one", "/two", "/two"]


@pytest.mark.asyncio
async def test_access_refusal_stops_all_automatic_retries(tmp_path):
    requests = []
    permitted = False

    def transport(request):
        requests.append(request.url.host)
        return httpx.Response(200 if permitted else 403)

    async def collect(context):
        http = await open_http(context, platform="xhs", transport=httpx.MockTransport(transport))
        await http.get("https://owned.test/page")
        return {}

    _, store, runner = runtime(tmp_path, collect)
    first = store.create_job("web.collect", {})
    assert (await runner.run(first["id"]))["summary"]["reason"] == "access_denied"
    second = store.create_job("media.download", {"network_scope": "any"})
    assert (await runner.run(second["id"]))["summary"]["reason"] == "access_denied"
    assert requests == ["owned.test"]
    with pytest.raises(ValueError, match="Confirm"):
        store.resume_job(first["id"])
    permitted = True
    store.resume_job(first["id"], confirm_access=True)
    assert (await runner.run(first["id"]))["status"] == "complete"
    assert requests == ["owned.test", "owned.test"]


@pytest.mark.asyncio
async def test_operator_request_budget_is_shared(tmp_path):
    requests = []

    def transport(request):
        requests.append(request.url.path)
        return httpx.Response(200)

    async def collect(context):
        client = await open_http(context, transport=httpx.MockTransport(transport))
        await client.get("https://owned.test/document")
        return {}

    _, store, runner = runtime(tmp_path, collect)
    (tmp_path / "state/crawl-request-limits.json").write_text(
        json.dumps({"host:owned.test": 1}), encoding="utf-8")
    first = store.create_job("web.collect", {})
    assert (await runner.run(first["id"]))["status"] == "complete"
    second = store.create_job("media.download", {"network_scope": "any"})
    assert (await runner.run(second["id"]))["summary"]["reason"] == "shared_request_budget"
    assert requests == ["/document"]


@pytest.mark.asyncio
async def test_network_stops_after_revocation_and_protects_main(tmp_path):
    requests = []
    accounts = AccountStore(AppPaths(tmp_path))

    def transport(request):
        requests.append(request.url.path)
        return httpx.Response(200)

    async def collect(context):
        account = context.params["account"]
        client = await open_http(context, platform="xhs", account=account, transport=httpx.MockTransport(transport))
        await client.get("https://www.xiaohongshu.com/fixture")
        accounts.revoke("xhs", account)
        await client.get("https://www.xiaohongshu.com/after")
        return {}

    _, store, runner = runtime(tmp_path, collect)
    primary = store.create_job("web.collect", {"account": "MAIN"})
    assert (await runner.run(primary["id"]))["summary"]["reason"] == "protected_account"
    assert not requests
    accounts.save("xhs", "dedicated", {"origins": [], "cookies": [{
        "domain": ".xiaohongshu.com", "path": "/", "name": "fixture",
        "value": "synthetic", "expires": -1, "secure": True, "httpOnly": True,
    }]}, collection_only=True)
    task = store.create_job("web.collect", {"account": "dedicated"})
    result = await runner.run(task["id"])
    assert result["status"] == "partial" and result["summary"]["coverage_complete"] is False
    assert requests == ["/fixture"]


@pytest.mark.browser
@pytest.mark.asyncio
async def test_browser_limit_stops_later_http_without_loading_it(tmp_path):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append(self.path)
            self.send_response(429)
            self.send_header("Retry-After", "120")
            self.end_headers()
            self.wfile.write(b"waiting")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = "http://127.0.0.1:" + str(server.server_port) + "/document"

    async def collect(context):
        if context.params.get("render") == "browser":
            session = await open_browser(context)
            await controlled(context, session.page.goto(url, wait_until="domcontentloaded"))
        else:
            client = await open_http(context)
            await client.get(url)
        return {}

    try:
        _, store, runner = runtime(tmp_path, collect)
        browser = store.create_job("web.collect", {"render": "browser", "max_seconds": 60})
        outcome = await runner.run(browser["id"])
        assert outcome["summary"]["reason"] == "rate_limited", outcome["error"]
        assert requests.count("/document") == 1
        before = len(requests)
        http = store.create_job("media.download", {"network_scope": "any"})
        assert (await runner.run(http["id"]))["summary"]["reason"] == "rate_limited"
        assert len(requests) == before
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
