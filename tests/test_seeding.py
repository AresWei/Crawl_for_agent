import asyncio
import gzip
import hashlib
import json
from pathlib import Path

import httpx
import pytest

from research_crawler.adapters.seeding import register
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.store import Store
from research_crawler.discovery import runtime as discovery
from research_crawler.discovery.parsers import parse_sitemap
from research_crawler.core.sessions import open_http as shared_http


INDEX = b'''<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<sitemap><loc>/nested.xml.gz</loc></sitemap><sitemap><loc>https://outside.test/sitemap.xml</loc></sitemap>
<sitemap><loc>/sitemap.xml</loc></sitemap></sitemapindex>'''
URLS = b'''<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>/News#top</loc><lastmod>2026-01-02</lastmod></url>
<url><loc>/news</loc></url><url><loc>/News</loc></url><url><loc>https://outside.test/private</loc></url></urlset>'''


def setup(tmp_path, monkeypatch, respond):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    register(runner)
    transport = httpx.MockTransport(respond)
    async def open_mock(context, **kwargs):
        return await shared_http(context, transport=transport, **kwargs)
    monkeypatch.setattr(discovery, "open_http", open_mock)
    return store, runner


def response_fixture(request):
    path = request.url.path
    if path == "/robots.txt":
        return httpx.Response(200, text="User-agent: *\nDisallow: /private\nAllow: /public\nSitemap: https://site.test/sitemap.xml\n")
    if path == "/sitemap.xml": return httpx.Response(200, content=INDEX)
    if path == "/nested.xml.gz": return httpx.Response(200, content=gzip.compress(URLS))
    return httpx.Response(404)


@pytest.mark.asyncio
async def test_recursive_gzip_scope_provenance_case_and_resumable_frontier(tmp_path, monkeypatch):
    requests = []
    def respond(request):
        requests.append(str(request.url))
        return response_fixture(request)
    store, runner = setup(tmp_path, monkeypatch, respond)
    job = store.create_job("web.seed", {"url": "https://site.test/sitemap.xml", "max_documents": 1})
    result = await runner.run(job["id"])
    assert result["status"] == "partial" and result["summary"]["reason"] == "document_budget"
    for _ in range(4):
        if result["status"] == "complete": break
        store.transition(job["id"], "pending")
        result = await runner.run(job["id"])
    assert result["status"] == "complete", result
    assert {item["url"] for item in result["summary"]["results"]} == {"https://site.test/News", "https://site.test/news"}
    assert requests == ["https://site.test/robots.txt", "https://site.test/sitemap.xml", "https://site.test/nested.xml.gz"]
    first = next(item for item in result["summary"]["results"] if item["url"].endswith("News"))
    assert first["lastmod"] == "2026-01-02"
    assert first["discovery_evidence"][0]["reference"].startswith("record:")
    with store.connection() as db:
        row = db.execute("SELECT v.source_date,v.source_date_field FROM records r JOIN record_versions v ON r.key=v.record_key WHERE r.kind='url' AND r.url=?", (first["url"],)).fetchone()
    assert tuple(row) == ("2026-01-02", "sitemap.lastmod")
    assert not first["page_fetched"]
    assert result["summary"]["excluded_outside_scope_or_filter"] == 2


@pytest.mark.asyncio
async def test_domain_map_merges_feed_homepage_robots_and_filters_soft404(tmp_path, monkeypatch):
    requested = []
    def respond(request):
        requested.append(request.url.path)
        path = request.url.path
        if path == "/robots.txt": return response_fixture(request)
        if path == "/":
            return httpx.Response(200, text='<html><head><link rel="alternate" type="application/atom+xml" href="/atom.xml"></head><body><a href="/article">Read</a><a href="https://outside.test/no">Outside</a></body></html>')
        if path == "/atom.xml": return httpx.Response(200, text='<feed xmlns="http://www.w3.org/2005/Atom"><entry><link href="/article"/></entry></feed>')
        if path == "/good": return httpx.Response(200, text='<title>Actual page</title><p>Useful content here.</p>')
        if path == "/ghost" or path.startswith("/research-crawler-missing-"):
            return httpx.Response(200, text='<title>Not found</title><p>This page does not exist.</p>')
        return httpx.Response(404)
    store, runner = setup(tmp_path, monkeypatch, respond)
    job = store.create_job("web.map", {"url": "https://site.test/", "sources": ["robots", "homepage", "feed", "probe"],
                                    "probe_paths": ["/good", "/ghost", "/private"], "max_documents": 20})
    result = await runner.run(job["id"])
    assert result["status"] == "partial" and result["summary"]["reason"] == "robots_disallowed", result
    urls = {item["url"]: item for item in result["summary"]["results"]}
    assert urls["https://site.test/article"]["sources"] == ["feed", "homepage"]
    assert urls["https://site.test/good"]["page_fetched"] and urls["https://site.test/good"]["live_checked"]
    assert "https://site.test/ghost" not in urls
    assert urls["https://site.test/private"]["directive"] == "disallow"
    assert "/private" not in requested
    assert any(item["outcome"] == "robots_disallowed" for item in result["summary"]["documents"])


@pytest.mark.asyncio
async def test_robots_denial_is_partial_coverage_without_fetching_homepage(tmp_path, monkeypatch):
    requested = []
    def respond(request):
        requested.append(request.url.path)
        assert request.url.path == "/robots.txt", "Disallowed homepage must not be requested"
        return httpx.Response(200, text="User-agent: *\nDisallow: /\n")
    store, runner = setup(tmp_path, monkeypatch, respond)
    job = store.create_job("web.map", {"url": "https://site.test/", "sources": ["homepage"]})
    result = await runner.run(job["id"])
    summary = result["summary"]
    assert requested == ["/robots.txt"]
    assert result["status"] == "partial" and summary["reason"] == "robots_disallowed"
    assert summary["returned"] == 0 and summary["pending"] == 0 and summary["failed"] == 0
    assert not summary["coverage"]["complete_within_selected_limits"]
    assert summary["coverage"]["limits"] == ["robots_disallowed"]
    assert not store.checkpoint(job["id"], "domain_mapping")["exhausted"]


@pytest.mark.asyncio
async def test_common_crawl_is_bounded_and_external_failure_is_not_empty_success(tmp_path, monkeypatch):
    def respond(request):
        assert request.url.host == "index.commoncrawl.org"
        if request.url.path == "/collinfo.json":
            return httpx.Response(200, json=[{"id": "CC-MAIN-2026-40"}])
        assert request.url.params["matchType"] == "host"
        if request.url.params.get("showNumPages"):
            return httpx.Response(200, json={"pages": 1})
        assert request.url.params["page"] == "0"
        return httpx.Response(200, text='{"url":"https://site.test/a","timestamp":"20260102030405","status":"200"}\n{"url":"https://site.test/b","status":"200"}\n')
    store, runner = setup(tmp_path, monkeypatch, respond)
    job = store.create_job("web.seed", {"url": "https://site.test", "sources": ["cc"], "max_urls": 1})
    result = await runner.run(job["id"])
    assert result["status"] == "partial" and result["summary"]["returned"] == 1
    assert "cc_result_limit" in result["summary"]["coverage"]["limits"]
    assert result["summary"]["results"][0]["archive_timestamp"] == "20260102030405"
    assert result["summary"]["coverage"]["common_crawl_scope"] == "one_index_selected_host_pages"
    async def unavailable(context, item, config):
        return {"status": 503, "content": b"unavailable", "url": item["url"]}
    runner.handlers["web.seed"] = lambda ctx: discovery.discover(ctx, fetcher=unavailable)
    missing = store.create_job("web.seed", {"url": "https://site.test", "sources": ["cc"]})
    unavailable_result = await runner.run(missing["id"])
    assert unavailable_result["status"] == "partial"
    assert unavailable_result["summary"]["errors"][0]["reason"] == "http_503"
    assert unavailable_result["summary"]["returned"] == 0


@pytest.mark.asyncio
async def test_live_head_metadata_and_bm25_reuse_source_algorithms(tmp_path, monkeypatch):
    def respond(request):
        if request.url.path == "/robots.txt": return httpx.Response(404)
        if request.url.path == "/sitemap.xml": return httpx.Response(200, content=URLS)
        if request.url.path == "/News": return httpx.Response(200, text='<html><head><title>Research telescope</title><meta name="description" content="Telescope observations and research."/></head><body>Longer page</body></html>')
        return httpx.Response(200, text='<html><head><title>Cooking recipe</title></head><body>Food</body></html>')
    store, runner = setup(tmp_path, monkeypatch, respond)
    job = store.create_job("web.seed", {"url": "https://site.test/sitemap.xml", "sources": ["sitemap"], "extract_head": True,
                                    "query": "telescope", "bm25": True})
    result = await runner.run(job["id"])
    assert result["status"] == "complete", result
    assert all(item["live_checked"] and "head_data" in item and "bm25_score" in item for item in result["summary"]["results"])
    assert any(item["head_data"]["title"] == "Research telescope" for item in result["summary"]["results"])


@pytest.mark.asyncio
async def test_scope_redirect_and_shared_request_budget_remain_partial(tmp_path, monkeypatch):
    requested = []
    def respond(request):
        requested.append(request.url.host)
        if request.url.path == "/robots.txt": return httpx.Response(404)
        return httpx.Response(302, headers={"location": "https://outside.test/private.xml"})
    store, runner = setup(tmp_path, monkeypatch, respond)
    job = store.create_job("web.seed", {"url": "https://site.test/sitemap.xml", "sources": ["sitemap"]})
    result = await runner.run(job["id"])
    assert result["status"] == "partial"
    assert result["summary"]["errors"][0]["reason"] == "redirect_outside_selected_hosts"
    assert "outside.test" not in requested
    limited = store.create_job("web.seed", {"url": "https://site.test/sitemap.xml", "sources": ["sitemap"], "max_requests": 1})
    result = await runner.run(limited["id"])
    assert result["status"] == "partial" and result["summary"]["reason"] == "request_budget"


@pytest.mark.asyncio
async def test_cancellation_preserves_initial_frontier(tmp_path):
    paths = AppPaths.discover(tmp_path); paths.initialize()
    store = Store(paths.database); runner = JobRunner(store, paths)
    started, closed = asyncio.Event(), asyncio.Event()
    async def slow(*args):
        started.set()
        try: await asyncio.sleep(30)
        finally: closed.set()
    runner.register("web.seed", lambda context: discovery.discover(context, fetcher=slow))
    job = store.create_job("web.seed", {"url": "https://site.test/sitemap.xml"})
    task = asyncio.create_task(runner.run(job["id"]))
    await asyncio.wait_for(started.wait(), 20)
    store.request_action(job["id"], "cancel")
    result = await asyncio.wait_for(task, 2)
    assert result["status"] == "cancelled" and closed.is_set()
    checkpoint = store.checkpoint(job["id"], "url_seeding")
    assert checkpoint["cursor"]["pending"][0]["kind"] == "robots"
    assert not checkpoint["exhausted"]


def test_parser_rejects_entities_html_and_compression_expansion():
    with pytest.raises(ValueError, match="xml_external_entities"):
        parse_sitemap(b'<!DOCTYPE x [<!ENTITY e SYSTEM "file:///secret">]><urlset/>', "https://site.test/s.xml")
    with pytest.raises(ValueError, match="unexpected_sitemap"):
        parse_sitemap(b'<html><body>Login</body></html>', "https://site.test/s.xml")
    with pytest.raises(ValueError, match="decompressed_byte_budget"):
        parse_sitemap(gzip.compress(b"x" * 1000), "https://site.test/s.xml.gz", 50)


@pytest.mark.upstream_source
def test_frozen_source_manifest_and_license_are_retained():
    directory = Path(discovery.__file__).parent
    manifest = json.loads((directory / "source-manifest.json").read_text(encoding="utf8"))
    assert hashlib.sha256((directory / manifest["target"]).read_bytes()).hexdigest() == manifest["target_sha256"]
    for adapted in manifest["adapted_targets"]:
        assert hashlib.sha256((directory / adapted["target"]).read_bytes()).hexdigest() == adapted["target_sha256"]
    assert "Apache License" in (directory / "LICENSE.crawl4ai").read_text(encoding="utf8")
    root = directory.parents[2]
    for item in manifest["sources"]:
        original = root / "upstream/crawl4ai" / ("crawl4ai-" + manifest["upstream_commit"]) / item["source"]
        assert hashlib.sha256(original.read_bytes()).hexdigest() == item["source_sha256"]
