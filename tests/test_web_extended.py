import asyncio
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from helpers.loopback import loopback_server
from test_web import runtime
from research_crawler.web.runtime import extract_document


@pytest.fixture
def graph_site():
    calls, active, peak = [], 0, 0
    active_hosts, host_peaks = {}, {}
    lock = threading.Lock()
    pair_started = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            calls.append("HEAD " + self.path)
            self.send_response(304 if self.headers.get("If-None-Match") == '"fixture-v1"' else 200)
            self.send_header("ETag", '"fixture-v1"')
            self.end_headers()

        def do_GET(self):
            nonlocal active, peak
            with lock:
                calls.append(self.path)
                active += 1
                peak = max(peak, active)
                host = self.headers["Host"]
                active_hosts[host] = active_hosts.get(host, 0) + 1
                host_peaks[host] = max(host_peaks.get(host, 0), active_hosts[host])
                if active >= 2:
                    pair_started.set()
            try:
                if self.path.startswith("/slow"):
                    pair_started.wait(4)
                    time.sleep(.05)
                links = {"/": '<a href="/a">A</a><a href="/b-priority">B</a><a href="/blocked">Blocked</a>',
                         "/a": '<a href="/a-child">Child</a>'}.get(self.path, "")
                body = ("<html><head><title>Graph " + self.path + "</title></head><body><h1>Source fixture</h1><p>" +
                        "Evidence text with enough detail for a deterministic page capture. " * 4 + "</p>" + links + "</body></html>").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("ETag", '"fixture-v1"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            finally:
                with lock:
                    active -= 1
                    active_hosts[host] -= 1

        def log_message(self, *args):
            pass

    with loopback_server(Handler) as server:
        yield f"http://127.0.0.1:{server.server_port}", calls, lambda host=False: max(host_peaks.values()) if host else peak


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy,third", [("bfs", "/b-priority"), ("dfs", "/a-child")])
async def test_traversal_order_and_durable_resume(tmp_path, graph_site, strategy, third):
    base, calls, _ = graph_site
    _, store, runner = runtime(tmp_path)
    job = store.create_job("web.collect", {"urls": [base + "/"], "render": "http", "strategy": strategy,
        "max_depth": 2, "max_pages": 2, "url_filters": [{"type": "url_pattern", "patterns": "*blocked*", "reverse": True}]})
    first = await runner.run(job["id"])
    assert first["status"] == "partial"
    cursor = store.checkpoint(job["id"], "web")["cursor"]
    assert cursor["pending"][0]["url"] == base + third
    assert calls == ["/", "/a"]
    store.transition(job["id"], "pending")
    assert (await runner.run(job["id"]))["status"] == "complete"
    assert calls[2] == third
    assert calls.count("/") == 1 and "/blocked" not in calls
    assert store.counts(job["id"])["records"] == 4


@pytest.mark.asyncio
async def test_best_first_uses_upstream_scorer_and_filter_chain(tmp_path, graph_site):
    base, calls, _ = graph_site
    _, store, runner = runtime(tmp_path)
    job = store.create_job("web.collect", {"urls": [base + "/"], "render": "http", "strategy": "best_first",
        "max_depth": 2, "max_pages": 2, "url_scorer": {"type": "keyword", "keywords": ["priority"]},
        "url_filters": [{"type": "url_pattern", "patterns": "*blocked*", "reverse": True}]})
    assert (await runner.run(job["id"]))["status"] == "partial"
    assert calls == ["/", "/b-priority"]
    evidence = next(row for row in store.observations(job["id"]) if row["url"].endswith("priority"))
    assert evidence["payload"]["score"] > 0
    assert evidence["payload"]["parent_url"] == base + "/"


@pytest.mark.asyncio
async def test_cache_miss_hit_expiration_and_source_provenance(tmp_path, graph_site):
    base, calls, _ = graph_site
    _, store, runner = runtime(tmp_path)
    options = {"urls": [base + "/a"], "render": "http", "cache_mode": "enabled"}
    first = store.create_job("web.collect", options)
    assert (await runner.run(first["id"]))["status"] == "complete"
    original = store.observations(first["id"])[0]
    second = store.create_job("web.collect", {**options, "cache_mode": "read_only"})
    result = await runner.run(second["id"])
    reused = store.observations(second["id"])[0]
    assert result["summary"]["requests"] == 0 and result["summary"]["cache_hits"] == 1
    assert reused["payload"]["source_fetched_at"] == original["payload"]["source_fetched_at"]
    assert reused["payload"]["cache"]["source_job_id"] == first["id"]
    assert reused["payload"]["cache"]["reused_at"] != original["payload"]["source_fetched_at"]
    third = store.create_job("web.collect", {**options, "cache_ttl_seconds": 0})
    assert (await runner.run(third["id"]))["summary"]["requests"] == 1
    assert store.observations(third["id"])[0]["payload"]["cache"]["status"] == "expired"
    assert calls == ["/a", "/a"]


@pytest.mark.asyncio
async def test_cache_conditional_validation_uses_shared_request_budget(tmp_path, graph_site):
    base, calls, _ = graph_site
    _, store, runner = runtime(tmp_path)
    options = {"urls": [base + "/a"], "render": "http", "cache_mode": "enabled"}
    first = store.create_job("web.collect", options)
    await runner.run(first["id"])
    second = store.create_job("web.collect", {**options, "cache_validate": True, "cache_ttl_seconds": 0})
    result = await runner.run(second["id"])
    assert result["status"] == "complete" and result["summary"]["requests"] == 1
    assert calls == ["/a", "HEAD /a"]
    cache = store.observations(second["id"])[0]["payload"]["cache"]
    assert cache["validation"] == "fresh" and cache["validation_scope"] == "conditional_http_response"


@pytest.mark.asyncio
async def test_explicit_local_html_and_raw_input_byte_budget(tmp_path):
    _, store, runner = runtime(tmp_path)
    path = tmp_path / "selected.html"
    path.write_text("<html><body><h1>Selected local evidence</h1></body></html>", encoding="utf-8")
    job = store.create_job("web.collect", {"local_files": [str(path)], "cache_mode": "enabled"})
    result = await runner.run(job["id"])
    assert result["status"] == "complete" and result["summary"]["requests"] == 0
    evidence = store.observations(job["id"])[0]
    assert "Selected local evidence" in evidence["payload"]["markdown"]
    assert evidence["payload"]["source_sha256"]
    oversized = store.create_job("web.collect", {"raw_html": "<p>" + "a" * 2048 + "</p>", "max_html_bytes": 1024})
    assert (await runner.run(oversized["id"]))["status"] == "partial"
    assert store.counts(oversized["id"])["records"] == 0


def make_pdf(path):
    from pypdf import PdfWriter
    from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
    writer = PdfWriter()
    for label in ("Native PDF first page evidence", "Native PDF second page evidence"):
        page = writer.add_blank_page(width=300, height=200)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"), NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 15 150 Td ({label}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    writer.add_metadata({"/Title": "Native source fixture"})
    writer.write(path)


@pytest.mark.asyncio
async def test_native_pdf_text_pages_metadata_and_page_cap(tmp_path):
    _, store, runner = runtime(tmp_path)
    path = tmp_path / "source.pdf"
    make_pdf(path)
    job = store.create_job("web.collect", {"local_files": [str(path)], "pdf_max_pages": 1})
    result = await runner.run(job["id"])
    assert result["status"] == "partial" and result["summary"]["reason"] == "pdf_page_budget"
    row = store.observations(job["id"])[0]
    assert "first page evidence" in row["payload"]["markdown"]
    assert "second page evidence" not in row["payload"]["markdown"]
    assert row["payload"]["pdf_document"]["metadata"]["pages"] == 2
    assert row["payload"]["pdf_document"]["pages"][0]["page_number"] == 1
    assert row["coverage"]["complete"] is False
    full = store.create_job("web.collect", {"local_files": [str(path)]})
    assert (await runner.run(full["id"]))["status"] == "complete"
    assert "second page evidence" in store.observations(full["id"])[0]["payload"]["markdown"]


@pytest.mark.asyncio
async def test_cross_origin_parallel_and_same_origin_serial(tmp_path, graph_site):
    base, _, peak = graph_site
    _, store, runner = runtime(tmp_path)
    alternate = base.replace("127.0.0.1", "localhost")
    job = store.create_job("web.collect", {"urls": [base + "/slow-a", alternate + "/slow-b", base + "/slow-c"], "render": "http", "concurrency": 2})
    result = await runner.run(job["id"])
    assert result["status"] == "complete"
    assert peak() == 2
    assert peak(host=True) == 1
    assert store.checkpoint(job["id"], "web")["exhausted"]
    assert store.counts(job["id"])["records"] == 3


def test_rich_document_base_tables_schema_media_and_options():
    document = '''<html lang="zh"><head><base href="https://assets.example.test/docs/"><title>Document</title>
    <meta property="og:title" content="Source title"><script type="application/ld+json">{"@type":"Article"}</script></head>
    <body><article><h1>Native evidence</h1><p>Relevant evidence about source migration.</p>
    <a href="reference">Reference</a><img src="photo.jpg" srcset="small.jpg 1x, large.jpg 2x" alt="Evidence image">
    <table><caption>Measured values</caption><tr><th>Group</th><th>Count</th></tr><tr><td rowspan="2">A</td><td>2</td></tr><tr><td>3</td></tr></table>
    <form>REMOVE FORM</form></article></body></html>'''
    schema = {"baseSelector": "article", "fields": [{"name": "title", "selector": "h1", "type": "text"}]}
    result = extract_document(document, "https://example.test/root", {"schema": schema, "schema_type": "lxml", "remove_forms": True,
        "table_options": {"table_score_threshold": 0}, "chunking": {"type": "identity"}, "markdown_options": {"body_width": 0}})
    assert result["extracted"] == [{"title": "Native evidence"}]
    assert result["links"][0]["url"] == "https://assets.example.test/docs/reference"
    assert result["media_candidates"]["images"][0]["srcset"][1]["src"] == "https://assets.example.test/docs/large.jpg"
    assert result["json_ld"] == [{"@type": "Article"}]
    assert result["tables"][0]["rows"] == [["A", "2"], ["A", "3"]]
    assert "REMOVE FORM" not in result["cleaned_html"]
    assert result["chunks"] == [result["markdown"]]


@pytest.mark.browser
@pytest.mark.asyncio
async def test_actual_browser_context_js_wait_hooks_and_session_steps(tmp_path, graph_site):
    base, _, _ = graph_site
    _, store, runner = runtime(tmp_path)
    job = store.create_job("web.collect", {"urls": [base + "/a"], "render": "browser", "session_id": "research",
        "browser_options": {"locale": "zh-CN"}, "wait_for": "js:document.body.dataset.ready === 'yes'",
        "js_code": "document.body.dataset.ready='yes'", "hooks": {"after_goto": "document.body.dataset.locale=navigator.language"},
        "session_steps": [{"js_code": "document.querySelector('h1').textContent='Session step evidence'"}], "settle_ms": 0})
    result = await runner.run(job["id"])
    assert result["status"] == "complete", result
    payload = store.observations(job["id"])[0]["payload"]
    assert 'data-locale="zh-CN"' in payload["html"]
    assert "Session step evidence" in payload["markdown"]
    assert payload["hooks_executed"] == ["after_goto"]
