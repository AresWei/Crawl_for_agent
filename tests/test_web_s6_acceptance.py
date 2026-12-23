"""Bounded S6 samples: actual PDF/loopback HTTP, source-structured schema fixture."""
import asyncio
import hashlib
import io
import json
from pathlib import Path
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from research_crawler.service import create_app
from research_crawler.web.crawlers import enrich_crawler
from test_web import runtime
from test_web_extended import make_pdf


def test_pdf_embedded_pixels_metadata_and_authenticated_artifact_download(tmp_path):
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject
    path = tmp_path / "illustrated-source.pdf"
    make_pdf(path)
    reader = PdfReader(path)
    writer = PdfWriter()
    writer.append(reader)
    pixels = bytes([240, 30, 10, 20, 210, 40, 30, 50, 220, 250, 240, 20])
    image = DecodedStreamObject()
    image.set_data(pixels)
    image.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Image"),
        NameObject("/Width"): NumberObject(2), NameObject("/Height"): NumberObject(2),
        NameObject("/ColorSpace"): NameObject("/DeviceRGB"), NameObject("/BitsPerComponent"): NumberObject(8)})
    for page in writer.pages:
        page["/Resources"][NameObject("/XObject")] = DictionaryObject({NameObject("/FixtureImage"): writer._add_object(image.flate_encode())})
    writer.write(path)
    _, store, runner = runtime(tmp_path)
    job = store.create_job("web.collect", {"local_files": [str(path)], "pdf_extract_images": True, "pdf_max_pages": 1})
    result = asyncio.run(runner.run(job["id"]))
    assert result["status"] == "partial" and result["summary"]["reason"] == "pdf_page_budget"
    row = store.observations(job["id"])[0]
    metadata = row["payload"]["pdf_document"]
    extracted = metadata["pages"][0]["images"][0]
    output = Path(extracted["path"])
    assert Image.open(output).convert("RGB").tobytes() == pixels
    assert extracted["sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert extracted["page_number"] == 1 and len(metadata["image_artifacts"]) == 1
    assert row["payload"]["artifacts"] == metadata["image_artifacts"]
    assert "first page evidence" in row["payload"]["markdown"]
    with TestClient(create_app(tmp_path, runner_override=runner), base_url="http://127.0.0.1") as client:
        url = f"/api/jobs/{job['id']}/files/{row['record_key']}/0"
        assert client.get(url).status_code == 401
        token = (tmp_path / "state/api-token").read_text()
        downloaded = client.get(url, headers={"x-research-token": token})
        assert downloaded.status_code == 200 and downloaded.content == output.read_bytes()
    # Preserve this small sample outside rotating pytest temp directories.
    evidence_dir = Path(__file__).resolve().parents[1] / "artifacts/web-s6-pdf"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(path, evidence_dir / "illustrated-source.pdf")
    shutil.copyfile(output, evidence_dir / "extracted-page-1.png")
    evidence = {"scope": "actual generated PDF fixture; no external source", "page_count": metadata["metadata"]["pages"],
        "processed_pages": len(metadata["pages"]), "image": extracted, "artifact_mapping": row["payload"]["artifacts"],
        "download_status": downloaded.status_code, "anonymous_download_status": 401,
        "pixels_match": True, "job_status": result["status"], "job_reason": result["summary"]["reason"],
        "sample_sha256": hashlib.sha256((evidence_dir / "illustrated-source.pdf").read_bytes()).hexdigest()}
    (evidence_dir / "evidence.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")


@pytest.mark.asyncio
async def test_seo_relevance_fetch_candidate_heads_using_shared_budget(tmp_path):
    calls = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append((self.path, self.headers.get("X-Fixture-Identity")))
            if self.path == "/":
                head = "<title>Root listing</title>"
                body = '<a href="/accepted">Accepted</a><a href="/rejected">Rejected</a>'
            else:
                head = '<title>Telescope science report</title><meta name="description" content="telescope telescope observations">'
                head += '<meta name="robots" content="' + ("index" if self.path == "/accepted" else "noindex") + '">'
                body = "Source article evidence. " * 20
            document = f"<html><head>{head}</head><body>{body}</body></html>".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(document)))
            self.end_headers()
            self.wfile.write(document)
        def log_message(self, *_): pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        _, store, runner = runtime(tmp_path)
        params = {"urls": [base + "/"], "render": "http", "max_depth": 1, "max_pages": 3,
            "max_requests": 6, "headers": {"X-Fixture-Identity": "shared-owner"},
            "url_filters": [{"type": "relevance", "query": "telescope", "threshold": .5},
                            {"type": "seo", "weights": {"robot_ok": 1.0}, "threshold": 1.0}]}
        job = store.create_job("web.collect", params)
        result = await runner.run(job["id"])
        assert result["status"] == "complete", result
        urls = {row["url"] for row in store.observations(job["id"])}
        assert urls == {base + "/", base + "/accepted"}
        assert calls.count(("/accepted", "shared-owner")) == 3  # two filters plus accepted body
        assert calls.count(("/rejected", "shared-owner")) == 2  # metadata only, no body collection
        assert len(calls) == 6
        # Same ordinary path with no spare network budget cannot run unmetered filters.
        calls.clear()
        limited = store.create_job("web.collect", dict(params, max_requests=1))
        outcome = await runner.run(limited["id"])
        assert outcome["status"] == "partial" and outcome["summary"]["reason"] == "request_budget"
        assert calls == [("/", "shared-owner")]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.asyncio
async def test_three_google_schema_sections_extract_original_fields_and_missing_is_partial():
    html = '''<main><article class="organic"><h2>Organic result</h2><a href="https://example.test/article">Open</a><p>Original snippet</p><time>Yesterday</time></article>
    <section class="story"><h2>Observed story</h2><a href="https://example.test/story">Open</a><b>Publisher</b><time>Today</time><img src="https://example.test/story.jpg"></section>
    <aside class="suggestion"><span>telescope mirror design</span></aside></main>'''
    def text(name, selector): return {"name": name, "selector": selector, "type": "text"}
    link = {"name": "link", "selector": "a", "type": "attribute", "attribute": "href"}
    schemas = [
        {"baseSelector": ".organic", "fields": [text("title", "h2"), link, text("snippet", "p"), text("date", "time")]},
        {"baseSelector": ".story", "fields": [text("title", "h2"), link, text("source", "b"), text("date", "time"),
            {"name": "imageUrl", "selector": "img", "type": "attribute", "attribute": "src"}]},
        {"baseSelector": ".suggestion", "fields": [text("query", "span")]},
    ]
    names = ["organic_schema", "top_stories_schema", "suggested_query_schema"]
    result = await enrich_crawler({"html": html, "final_url": "https://fixture.test/saved-layout"},
        {"name": "google_search", "schemas": dict(zip(names, schemas))})
    assert result["status"] == "complete" and len(result["sections"]) == 3
    assert result["sections"]["top_stories_schema"]["records"][0]["imageUrl"] == "https://example.test/story.jpg"
    assert result["sections"]["suggested_query_schema"]["records"] == [{"query": "telescope mirror design"}]
    assert result["source"]["sha256"] == hashlib.sha256(html.encode()).hexdigest()
    missing = await enrich_crawler({"html": html.replace('class="story"', 'class="absent"')},
        {"name": "google_search", "schemas": dict(zip(result["sections"], schemas))})
    assert missing["status"] == "partial" and "top_stories_schema_partial" in missing["limits"]
    assert len(missing["sections"]["organic_schema"]["records"]) == 1
