import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

from test_web import runtime


@pytest.mark.browser
@pytest.mark.asyncio
async def test_three_records_one_missing_required_field(tmp_path):
    _, store, runner = runtime(tmp_path)
    job = store.create_job("web.collect", {
        "raw_html": """<html><body>
            <article><h2>Alpha</h2><span class="price">0</span></article>
            <article><h2>Beta</h2></article>
            <article><h2>Gamma</h2><span class="price">30</span></article>
            </body></html>""",
        "schema": {"baseSelector": "article", "fields": [
            {"name": "title", "selector": "h2", "type": "text"},
            {"name": "price", "selector": ".price", "type": "text"},
            {"name": "description", "selector": ".description", "type": "text"},
        ]},
        "required_fields": ["title", "price"],
        "max_pages": 1,
    })
    result = await runner.run(job["id"])
    assert result["status"] == "partial", result
    assert result["summary"]["reason"] == "required_fields_missing"
    record, = store.observations(job["id"])
    assert len(record["payload"]["extracted"]) == 3
    assert record["payload"]["extracted"][0]["price"] == "0"
    assert record["payload"]["extraction_validation"] == {
        "required_fields": ["title", "price"], "total_rows": 3, "complete_rows": 2, "complete": False,
        "rows": [{"index": 1, "missing_fields": []},
                 {"index": 2, "missing_fields": ["price"]},
                 {"index": 3, "missing_fields": []}],
    }
    source = (Path(__file__).resolve().parents[1] / "src/research_crawler/ui/app.js").read_text(encoding="utf-8-sig")
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content('<meta name="research-token" content="fixture"><div id="records"></div>')
            await page.add_script_tag(content=source[:source.index("async function loadExportTargets")])
            await page.evaluate("(record) => document.getElementById('records').append(renderRecord(record,'fixture'))", record)
            assert await page.get_by_text("2/3 条必填字段齐全", exact=True).is_visible()
            await page.get_by_text("缺失字段", exact=True).click()
            assert await page.get_by_text("第 2 条缺少 price", exact=True).is_visible()
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_two_article_pages_are_saved_with_separate_source_links(tmp_path):
    requests = []
    pages = {
        "/article": """<html><head><title>Sample article</title>
            <link rel="next" href="/article?page=2"></head><body>
            <article><p>First page contains the introduction to the article.</p>
            <a rel="next" href="/article?page=2#body">Next page</a>
            <a rel="next" href="/unrelated">Next article</a></article></body></html>""",
        "/article?page=2": """<html><head><title>Sample article page 2</title></head>
            <body><article><p>Second page holds the full conclusion of this article.</p>
            <a rel="prev" href="/article">Previous page</a></article></body></html>""",
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            if self.path not in pages:
                self.send_error(404)
                return
            body = pages[self.path].encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        seed = f"http://127.0.0.1:{server.server_port}/article"
        _, store, runner = runtime(tmp_path)
        job = store.create_job("web.collect", {"urls": [seed], "max_pages": 2})
        result = await runner.run(job["id"])
        assert result["status"] == "complete", result
        assert result["summary"]["pages"] == result["summary"]["attempts"] == 2
        assert requests == ["/article", "/article?page=2"]
        records = {record["url"]: record["payload"] for record in store.observations(job["id"])}
        assert set(records) == {seed, seed + "?page=2"}
        first, second = records[seed], records[seed + "?page=2"]
        assert "First page contains the introduction" in first["markdown"]
        assert "Second page holds the full conclusion" in second["markdown"]
        assert first["article_pagination"]["queued"] == [seed + "?page=2"]
        assert second["article_root_url"] == second["parent_url"] == seed
        assert second["article_page"] == 2
        assert store.checkpoint(job["id"], "web")["exhausted"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
