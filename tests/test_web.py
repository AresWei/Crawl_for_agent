import asyncio
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from helpers.loopback import loopback_server
from research_crawler.adapters.web import register
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.store import Store
from research_crawler.web.runtime import extract_document


@pytest.fixture
def site():
    counts = {}
    requested = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            counts[self.path] = counts.get(self.path, 0) + 1
            requested.set()
            if self.path == "/missing":
                self.send_error(404)
                return
            body = '''<!doctype html><html><head><title>Fixture research</title></head><body>
            <article class="entry"><h1>Source evidence</h1><p>A useful research paragraph with sufficient text.
            The original evidence is preserved and the filter is derived separately.</p>
            <a href="/next">Next page</a><p>Contact hello@example.test</p></article>'''
            if self.path == "/dynamic":
                body += '''<script>setTimeout(() => {let e=document.createElement('p');e.id='ready';
                e.textContent='JavaScript rendered evidence';document.body.append(e)},100)</script>'''
            body += "</body></html>"
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    with loopback_server(Handler) as server:
        yield f"http://127.0.0.1:{server.server_port}", counts, requested


def runtime(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    register(runner)
    return paths, store, runner


def test_source_migration_hashes_and_structured_extraction():
    from research_crawler.web import runtime as web_runtime
    directory = Path(web_runtime.__file__).parent
    manifest = json.loads((directory / "source-manifest.json").read_text(encoding="utf-8"))
    for entry in manifest["files"]:
        assert hashlib.sha256((directory / entry["target"]).read_bytes()).hexdigest() == entry["target_sha256"]
    document = '<title>Evidence</title><article><h1>A title</h1><a href="/source">Source</a><p>hello@example.test</p></article>'
    css = {"baseSelector": "article", "fields": [{"name": "title", "selector": "h1", "type": "text"}]}
    result = extract_document(document, "https://example.test/nested/page", {"schema": css, "regex_patterns": {"email": r"[\w.]+@[\w.]+"}})
    assert result["title"] == "Evidence"
    assert result["extracted"] == [{"title": "A title"}]
    assert "https://example.test/source" in result["references_markdown"]
    assert result["entities"][0]["value"] == "hello@example.test"
    xpath = {"baseSelector": "//article", "fields": [{"name": "title", "selector": ".//h1", "type": "text"}]}
    assert extract_document(document, "https://example.test", {"schema": xpath, "schema_type": "xpath"})["extracted"] == [{"title": "A title"}]


@pytest.mark.asyncio
async def test_http_discovery_budget_resume_does_not_repeat_committed_page(tmp_path, site):
    base, counts, _ = site
    _, store, runner = runtime(tmp_path)
    job = store.create_job("web.collect", {"urls": [base + "/"], "max_pages": 1, "max_depth": 1})
    result = await runner.run(job["id"])
    assert result["status"] == "partial"
    assert result["summary"]["reason"] == "page_budget"
    assert store.counts(job["id"])["records"] == 1
    assert store.checkpoint(job["id"], "web")["cursor"]["pending"][0]["url"] == base + "/next"
    store.transition(job["id"], "pending")
    assert (await runner.run(job["id"]))["status"] == "complete"
    assert store.counts(job["id"])["records"] == 2
    assert counts["/"] == 1
    assert counts["/next"] == 1


@pytest.mark.browser
@pytest.mark.asyncio
async def test_actual_headless_dynamic_capture_and_browser_reuse(tmp_path, site):
    base, _, _ = site
    _, store, runner = runtime(tmp_path)
    job = store.create_job("web.collect", {"urls": [base + "/dynamic", base + "/next"],
        "render": "browser", "screenshot": True, "pdf": True, "settle_ms": 200})
    result = await runner.run(job["id"])
    assert result["status"] == "complete", result
    assert result["summary"]["browser_launches"] == 1
    observations = store.observations(job["id"])
    dynamic = next(r for r in observations if r["url"].endswith("/dynamic"))
    assert "JavaScript rendered evidence" in dynamic["payload"]["markdown"]
    assert Path(dynamic["payload"]["artifacts"]["screenshot"]).read_bytes().startswith(b"\x89PNG")
    assert Path(dynamic["payload"]["artifacts"]["pdf"]).read_bytes().startswith(b"%PDF")
    assert dynamic["coverage"]["scope"] == "captured_dom"


@pytest.mark.browser
@pytest.mark.asyncio
async def test_cancel_while_browser_waits_returns_promptly_and_no_false_commit(tmp_path, site):
    base, _, requested = site
    _, store, runner = runtime(tmp_path)
    job = store.create_job("web.collect", {"urls": [base + "/dynamic"], "wait_for": "#never-present", "timeout_seconds": 20})
    task = asyncio.create_task(runner.run(job["id"]))
    assert await asyncio.to_thread(requested.wait, 8)
    store.request_action(job["id"], "cancel")
    result = await asyncio.wait_for(task, timeout=5)
    assert result["status"] == "cancelled"
    assert store.counts(job["id"])["records"] == 0


@pytest.mark.asyncio
async def test_missing_page_is_partial_and_keeps_successful_evidence(tmp_path, site):
    base, _, _ = site
    _, store, runner = runtime(tmp_path)
    job = store.create_job("web.collect", {"urls": [base + "/", base + "/missing"]})
    result = await runner.run(job["id"])
    assert result["status"] == "partial"
    assert result["summary"]["failed"] == 1
    assert store.counts(job["id"])["records"] == 1
    assert not store.checkpoint(job["id"], "web")["exhausted"]
