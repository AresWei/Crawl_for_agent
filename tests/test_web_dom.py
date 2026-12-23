from helpers.jobs import running_context
from helpers.loopback import loopback_server
import asyncio
import hashlib
import json
from contextlib import AsyncExitStack
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from research_crawler.core.jobs import JobContext, JobControl
from research_crawler.core.paths import AppPaths
from research_crawler.core.sessions import open_browser
from research_crawler.core.store import Store
from research_crawler.web.dom_processing import ASSETS, process_dom


@pytest.fixture
def dom_site():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/frame":
                html = '<html><head><base href="/frame-assets/"></head><body><h2>Actual iframe evidence</h2><a href="reference">Frame reference</a></body></html>'
            else:
                html = '''<!doctype html><html><body><h1>Actual DOM fixture</h1>
                <iframe id="original-frame" src="/frame"></iframe>
                <open-box><span slot="caption">Slotted source text</span></open-box><closed-box></closed-box>
                <div id="fixture-modal" role="dialog" style="position:fixed;inset:0;z-index:9999;background:rgba(0,0,0,.5)">
                  <button class="close" onclick="window.fixtureClicked=true">Close</button>Fixture overlay</div>
                <div id="virtual" style="height:100px;overflow-y:scroll;width:400px"></div>
                <script>
                window.fixtureClicked=false;
                const root=document.querySelector('open-box').attachShadow({mode:'open'});
                root.innerHTML='<p>Open shadow evidence</p><slot name="caption"></slot><nested-box></nested-box>';
                root.querySelector('nested-box').attachShadow({mode:'open'}).innerHTML='<span>Nested shadow evidence &lt;literal&gt;</span>';
                document.querySelector('closed-box').attachShadow({mode:'closed'}).innerHTML='<p>Closed root rendered secret</p>';
                const container=document.querySelector('#virtual');
                function renderRows(){
                  const first=Math.floor(container.scrollTop/100)*3;
                  container.innerHTML='<section style="height:1200px">'+[0,1,2].map(n=>
                    '<div class="row"'+(location.pathname==='/unicode'?'':' data-id="'+(first+n+1)+'"')+'>'+
                    (location.pathname==='/unicode'?['甲','乙','丙','丁','戊','己','庚','辛','壬'][first+n]:'第'+(first+n+1)+'项真实记录')+'</div>').join('')+'</section>';
                }
                renderRows(); container.addEventListener('scroll',renderRows);
                </script></body></html>'''
            data = html.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    with loopback_server(Handler) as server:
        yield f"http://127.0.0.1:{server.server_port}"


async def owned_page(tmp_path, stack):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    job = store.create_job("web.collect", {"max_requests": 100})
    ctx = running_context(job["id"], job["params"], store, paths, stack)
    session = await open_browser(ctx)
    return session, ctx


@pytest.mark.upstream_source
def test_dom_assets_match_retained_source_and_migration_manifest():
    manifest = json.loads((ASSETS / "source-manifest.json").read_text(encoding="utf-8"))
    root = ASSETS.parents[3]
    upstream = root / "upstream/crawl4ai" / ("crawl4ai-" + manifest["upstream_commit"])
    assert len(manifest["files"]) == 6
    for entry in manifest["files"]:
        assert hashlib.sha256((ASSETS / entry["target"]).read_bytes()).hexdigest() == entry["target_sha256"]
        assert hashlib.sha256((upstream / entry["source"]).read_bytes()).hexdigest() == entry["source_sha256"]


@pytest.mark.browser
@pytest.mark.asyncio
async def test_actual_chromium_iframe_open_shadow_slots_overlay_and_virtual_aggregation(tmp_path, dom_site):
    async with AsyncExitStack() as stack:
        session, ctx = await owned_page(tmp_path, stack)
        page = session.page
        await page.goto(dom_site, wait_until="load")
        output = await process_dom(page, {"process_iframes": True, "flatten_shadow_dom": True, "remove_overlay_elements": True,
            "virtual_scroll_config": {"container_selector": "#virtual", "item_selector": ".row", "scroll_count": 2,
                "scroll_by": 100, "wait_after_scroll": .05}}, check_control=ctx.check_control)
        soup = BeautifulSoup(output["html"], "lxml")
        assert "Actual iframe evidence" in soup.get_text()
        assert soup.select_one('[data-research-original-iframe-id="original-frame"] a')["href"] == dom_site + "/frame-assets/reference"
        assert "Open shadow evidence" in soup.select_one("open-box").get_text()
        assert "Nested shadow evidence <literal>" in soup.select_one("nested-box").get_text()
        assert "Slotted source text" in soup.select_one("open-box").get_text()
        assert soup.select_one("closed-box").get_text() == ""
        assert soup.select_one("#fixture-modal") is None
        assert await page.evaluate("window.fixtureClicked") is False
        assert [row["data-id"] for row in soup.select("#virtual .row")] == [str(i) for i in range(1, 10)]
        assert output["transformations"]["virtual_scroll"]["unique_count"] == 9
        assert output["transformations"]["iframes"]["captured"] == 1
        assert "Actual iframe evidence" in output["transformations"]["iframes"]["frames"][0]["raw_html"]
        assert output["transformations"]["shadow_dom"]["open_roots_serialized"] == 2
        assert {item["reason"] for item in output["coverage"]["missing"]} == {"scroll_limit"}
        assert "closed_shadow_roots_not_accessible" in output["coverage"]["unknown"]
        assert output["coverage"]["website_complete"] is False
        assert 'id="fixture-modal"' in output["raw_html"]
        assert not page.is_closed() and session.browser.is_connected()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_dom_limits_do_not_fabricate_complete_html(tmp_path, dom_site):
    async with AsyncExitStack() as stack:
        session, _ = await owned_page(tmp_path, stack)
        await session.page.goto(dom_site, wait_until="load")
        oversized = await process_dom(session.page, {"max_html_bytes": 1024})
        assert oversized["html"] == "" and oversized["coverage"]["complete"] is False
        assert oversized["coverage"]["missing"][0]["reason"] == "dom_byte_budget"
        missing = await process_dom(session.page, {"virtual_scroll_config": {"container_selector": "#absent"}})
        assert missing["coverage"]["missing"][0]["reason"] == "container_not_found"
        timed = await process_dom(session.page, {"dom_max_seconds": .15,
            "virtual_scroll_config": {"container_selector": "#virtual", "wait_after_scroll": 2}})
        assert timed["coverage"]["missing"][-1]["reason"] == "dom_time_budget"
        assert timed["coverage"]["complete"] is False


@pytest.mark.browser
@pytest.mark.asyncio
async def test_unicode_only_virtual_items_remain_distinct_and_item_cap_is_partial(tmp_path, dom_site):
    async with AsyncExitStack() as stack:
        session, _ = await owned_page(tmp_path, stack)
        await session.page.goto(dom_site + "/unicode", wait_until="load")
        options = {"virtual_scroll_config": {"container_selector": "#virtual", "item_selector": ".row", "scroll_count": 2,
                   "scroll_by": 100, "wait_after_scroll": .05}}
        result = await process_dom(session.page, options)
        rows = BeautifulSoup(result["html"], "lxml").select("#virtual .row")
        assert [row.get_text() for row in rows] == list("甲乙丙丁戊己庚辛壬")
        await session.page.goto(dom_site + "/unicode", wait_until="load")
        options["virtual_scroll_config"]["max_items"] = 4
        limited = await process_dom(session.page, options)
        assert "virtual_item_budget" in {item["reason"] for item in limited["coverage"]["missing"]}
        assert limited["coverage"]["complete"] is False
        assert 'data-research-virtual-aggregate="true"' not in limited["html"]


@pytest.mark.browser
@pytest.mark.asyncio
async def test_virtual_scroll_wait_is_cancellable_without_taking_page_ownership(tmp_path, dom_site):
    async with AsyncExitStack() as stack:
        session, _ = await owned_page(tmp_path, stack)
        await session.page.goto(dom_site, wait_until="load")
        cancel = asyncio.Event()

        async def check_control():
            if cancel.is_set():
                raise JobControl("cancel")

        task = asyncio.create_task(process_dom(session.page, {"virtual_scroll_config": {
            "container_selector": "#virtual", "scroll_count": 100, "wait_after_scroll": 2}}, check_control=check_control))
        await asyncio.sleep(.2)
        cancel.set()
        with pytest.raises(JobControl):
            await asyncio.wait_for(task, timeout=1)
        assert not session.page.is_closed() and session.browser.is_connected()

@pytest.mark.browser
@pytest.mark.asyncio
async def test_dom_transform_coverage_survives_shared_job(tmp_path,dom_site):
    from research_crawler.core.jobs import JobRunner
    from research_crawler.adapters.web import register
    paths=AppPaths.discover(tmp_path)
    paths.initialize()
    store=Store(paths.database)
    runner=JobRunner(store,paths)
    register(runner)
    job=store.create_job('web.collect',{'urls':[dom_site],'process_iframes':True,'flatten_shadow_dom':True,
        'remove_overlay_elements':True,'virtual_scroll_config':{'container_selector':'#virtual','scroll_count':1,'wait_after_scroll':.05},
        'cache_mode':'enabled'})
    result=await runner.run(job['id'])
    assert result['status']=='partial',result
    record=store.observations(job['id'])[0]
    assert not record['coverage']['complete']
    assert 'Actual iframe evidence' in record['payload']['markdown']
    assert 'Open shadow evidence' in record['payload']['markdown']
    assert record['payload']['raw_html']
    assert record['payload']['dom_coverage']['missing']
    assert not list((tmp_path/'cache/web-pages').glob('*.json'))

