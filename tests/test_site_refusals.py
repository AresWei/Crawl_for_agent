"""One site that refuses access must not stop the others, and must stay refused until confirmed."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from research_crawler.adapters.discovery import fetch_sources
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.store import Store
from research_crawler.web.runtime import collect_web


class Site(BaseHTTPRequestHandler):
    refused = {"/refused": 403}
    seen = []

    def do_GET(self):
        type(self).seen.append(self.path)
        status = self.refused.get(self.path, 200)
        body = f"<h1>Telescope report</h1><p>The telescope observed page {self.path} with care.</p>".encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def sites():
    Site.seen, Site.refused = [], {"/refused": 403}
    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    Thread(target=server.serve_forever, daemon=True).start()
    # Two host names for one listener behave as two sites.
    yield f"http://localhost:{server.server_port}", f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def runtime(tmp_path, kind, handler):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    runner.register(kind, handler)
    return store, runner


async def test_other_sites_are_still_collected_and_the_refused_page_waits(tmp_path, sites):
    refusing, open_site = sites
    store, runner = runtime(tmp_path, "web.collect", collect_web)
    job = store.create_job("web.collect", {"render": "http", "concurrency": 1, "urls": [
        refusing + "/refused", refusing + "/never", *[f"{open_site}/{i}" for i in range(3)]]})
    result = await runner.run(job["id"])
    assert result["status"] == "partial" and result["summary"]["reason"] == "access_denied", result
    assert {row["url"].rsplit("/", 1)[1] for row in store.observations(job["id"])} == {"0", "1", "2"}
    assert result["summary"]["pages"] == 3 and result["summary"]["pending"] == 2
    assert result["summary"]["access_pause"]["scope"] == "host:localhost"
    assert Site.seen.count("/refused") == 1 and "/never" not in Site.seen
    with pytest.raises(ValueError, match="--confirm-access"):
        store.resume_job(job["id"])
    Site.refused = {}
    store.resume_job(job["id"], confirm_access=True)
    assert (await runner.run(job["id"]))["status"] == "complete"
    assert store.counts(job["id"])["records"] == 5


async def test_an_answer_uses_the_sources_that_open(tmp_path, sites):
    refusing, open_site = sites
    found = {"query": "telescope observed", "results": [
        {"url": url, "title": "Telescope", "snippet": "telescope observed", "reference": "record:x"}
        for url in (refusing + "/refused", open_site + "/one", open_site + "/two")]}

    async def handler(context):
        from research_crawler.core.crawl_safety import isolate_sites
        isolate_sites(context)
        return await fetch_sources(context, found)
    store, runner = runtime(tmp_path, "web.collect", handler)
    job = store.create_job("web.collect", {"network_scope": "any", "fetch_top": 2})
    result = await runner.run(job["id"])
    assert result["status"] == "complete", json.dumps(result["summary"])
    summary = result["summary"]
    assert [item["url"].rsplit("/", 1)[1] for item in summary["evidence"]] == ["one", "two"], json.dumps(summary)
    assert summary["errors"] == [{"url": refusing + "/refused", "reason": "access_denied"}]


async def test_an_account_task_still_stops_at_the_first_refusal(tmp_path, sites):
    from research_crawler.core.crawl_safety import isolate_sites
    from types import SimpleNamespace
    context = SimpleNamespace(params={"account": "main"})
    isolate_sites(context)
    assert not hasattr(context, "_site_holds")
