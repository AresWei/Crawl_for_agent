"""Actual installed engines against a local HTTP fixture; no site readiness claim."""
import asyncio
import gzip
import json
from pathlib import Path
from http.server import BaseHTTPRequestHandler
import threading
import time

import pytest

from helpers.loopback import loopback_server
from research_crawler.core.browser_providers import validate_provider_options
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.sessions import open_browser, controlled
from research_crawler.core.store import Store

ENGINES = [('playwright','chromium'),('playwright','firefox'),('playwright','webkit'),('patchright','chromium')]

@pytest.fixture
def site():
    observed=[]
    entered=threading.Event()
    class Handler(BaseHTTPRequestHandler):
        protocol_version='HTTP/1.1'
        def log_message(self,*args): pass
        def do_GET(self):
            observed.append((self.path,self.headers.get('Cookie','')))
            if self.path=='/known':
                body=b'x'*8192
                self.send_response(200);self.send_header('Content-Type','text/html');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body);return
            if self.path=='/file':
                body=b'fixture-download'*2000
                self.send_response(200);self.send_header('Content-Type','application/octet-stream');self.send_header('Content-Disposition','attachment; filename=fixture.bin');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body);return
            if self.path=='/redirect':
                self.send_response(302);self.send_header('Location','/page');self.send_header('Set-Cookie','session=fixture; Path=/; HttpOnly');self.send_header('Content-Length','0');self.end_headers();return
            if self.path in {'/slow','/large'}:
                self.send_response(200);self.send_header('Content-Type','text/html');self.send_header('Transfer-Encoding','chunked');self.end_headers()
                entered.set()
                try:
                    for _ in range(200):
                        if self.path=='/slow':time.sleep(.1)
                        chunk=b'x'*8192
                        self.wfile.write(b'2000\r\n'+chunk+b'\r\n');self.wfile.flush()
                    self.wfile.write(b'0\r\n\r\n')
                except (BrokenPipeError,ConnectionResetError,ConnectionAbortedError):pass
                return
            body=(b'<html><h1 id="title">waiting</h1><script>window.customValue=3;fetch("/data").then(r=>r.text()).then(t=>{document.querySelector("#title").textContent=t;console.log("fixture-ready")});</script></html>' if self.path=='/page' else b'dynamic-ready')
            zipped=self.path=='/data'
            if zipped:body=gzip.compress(body)
            self.send_response(200);self.send_header('Content-Type','text/html' if self.path=='/page' else 'text/plain');self.send_header('Content-Length',str(len(body)))
            if zipped:self.send_header('Content-Encoding','gzip')
            self.end_headers();self.wfile.write(body)
    with loopback_server(Handler) as server:
        yield f'http://127.0.0.1:{server.server_port}',observed,entered


def runtime(tmp_path):
    paths=AppPaths.discover(tmp_path);paths.initialize()
    store=Store(paths.database)
    return store,JobRunner(store,paths)

@pytest.mark.browser
@pytest.mark.parametrize('provider,engine',ENGINES)
@pytest.mark.asyncio
async def test_actual_dynamic_cookie_redirect_adapter_cleanup(tmp_path,site,provider,engine):
    base,observed,_=site
    store,runner=runtime(tmp_path);sessions=[]
    async def handler(ctx):
        created=[]
        async def on_created(browser,context):created.append(browser)
        session=await open_browser(ctx,on_browser_created=on_created)
        assert await open_browser(ctx,on_browser_created=on_created) is session
        assert len(created)==1
        sessions.append(session)
        captured=[]
        handle=await session.adapter.setup_console_capture(session.page,captured)
        error_handle=await session.adapter.setup_error_capture(session.page,captured)
        await controlled(ctx,session.page.goto(base+'/redirect'))
        await controlled(ctx,session.page.wait_for_function('document.querySelector("#title").textContent==="dynamic-ready"',timeout=10000))
        assert session.page.url==base+'/page'
        assert await session.adapter.evaluate(session.page,'window.customValue')==3
        assert (await session.page.screenshot()).startswith(b'\x89PNG')
        captured.extend(await session.adapter.retrieve_console_messages(session.page))
        assert any('fixture-ready' in x.get('text','') for x in captured)
        await session.adapter.cleanup_console_capture(session.page,handle,error_handle)
        assert any(path=='/data' and 'session=fixture' in cookie for path,cookie in observed)
        assert session.budget.requests>=3 and session.budget.bytes>200
        if session.network_bridge:
            await session.network_bridge.settle()
            assert session.network_bridge.evidence()['responses_measured']>0
        return {'status':'complete'}
    runner.register('browser',handler)
    result=await runner.run(store.create_job('browser',{'browser_provider':provider,'browser_type':engine})['id'])
    assert result['status']=='complete',(result['status'],result.get('summary'),result.get('error'))
    assert not sessions[0].browser.is_connected()
    if sessions[0].network_bridge:assert sessions[0].network_bridge.closed

@pytest.mark.browser
@pytest.mark.parametrize('provider,engine',ENGINES)
@pytest.mark.asyncio
async def test_actual_bytes_and_request_budgets(tmp_path,site,provider,engine):
    base,_,_=site
    store,runner=runtime(tmp_path);sessions=[]
    async def handler(ctx):
        session=await open_browser(ctx);sessions.append(session)
        response=await controlled(ctx,session.page.goto(base+'/large'))
        if session.network_bridge:
            await session.network_bridge.settle()
        else:
            # Consume the real response before checking asynchronous CDP
            # accounting, as the other engines do through their bridge.
            assert response is not None
            body=await controlled(ctx,response.body())
            assert len(body)>4096
        await ctx.check_control()
        return {'status':'complete'}
    runner.register('browser',handler)
    result=await runner.run(store.create_job('browser',{'browser_provider':provider,'browser_type':engine,'max_network_bytes':4096})['id'])
    assert result['status']=='partial' and result['summary']['reason']=='network_byte_budget',result
    assert sessions[0].budget.bytes>4096
    assert not sessions[0].browser.is_connected()

@pytest.mark.browser
@pytest.mark.parametrize("provider", ["playwright", "patchright"])
@pytest.mark.asyncio
async def test_chromium_queued_budget_on_close(tmp_path, site, provider, monkeypatch):
    """The handler can finish before the separate CDP byte events are dispatched."""
    base, _, _ = site
    store, runner = runtime(tmp_path)
    sessions, queued = [], []

    async def delay_delivery(browser, context):
        raw = browser.contexts[0]
        attach = raw.new_cdp_session

        async def defer_bytes(page):
            cdp = await attach(page)
            listen = cdp.on

            def on(name, callback):
                if name in {"Network.dataReceived", "Network.loadingFinished"}:
                    return listen(name, lambda event: queued.append((callback, event)))
                return listen(name, callback)

            monkeypatch.setattr(cdp, "on", on)
            return cdp

        monkeypatch.setattr(raw, "new_cdp_session", defer_bytes)

    async def handler(ctx):
        session = await open_browser(ctx, on_browser_created=delay_delivery)
        sessions.append(session)
        await controlled(ctx, session.page.goto(base + "/large"))
        assert session.budget.bytes == 0
        # Deliver real encoded counts on the first loop turn of cleanup.
        def dispatch():
            loop = asyncio.get_running_loop()
            for callback, event in queued:
                loop.call_soon(callback, event)

        ctx.resources.callback(dispatch)
        return {"status": "complete"}

    runner.register("browser", handler)
    job = store.create_job("browser", {"browser_provider": provider, "max_network_bytes": 4096})
    result = await runner.run(job["id"])
    assert queued
    assert result["status"] == "partial" and result["summary"]["reason"] == "network_byte_budget", result
    assert sessions[0].budget.bytes > 4096
    assert not sessions[0].browser.is_connected()

@pytest.mark.browser
@pytest.mark.parametrize('provider,engine',ENGINES)
@pytest.mark.asyncio
async def test_actual_cancel_cleanup(tmp_path,site,provider,engine):
    base,_,entered=site
    store,runner=runtime(tmp_path);sessions=[]
    async def handler(ctx):
        session=await open_browser(ctx);sessions.append(session)
        await controlled(ctx,session.page.goto(base+'/slow'))
        return {'status':'complete'}
    runner.register('browser',handler)
    job=store.create_job('browser',{'browser_provider':provider,'browser_type':engine})
    task=asyncio.create_task(runner.run(job['id']))
    assert await asyncio.to_thread(entered.wait,30)
    store.request_action(job['id'],'cancel')
    result=await asyncio.wait_for(task,10)
    assert result['status']=='cancelled',result
    assert not sessions[0].browser.is_connected()
    if sessions[0].network_bridge:assert not sessions[0].network_bridge.tasks

@pytest.mark.parametrize('key',['pdf','mhtml','fetch_ssl_certificate','accept_downloads','browser_profile','cdp_url'])
def test_unsupported_before_launch(key):
    for engine in ('firefox','webkit'):
        with pytest.raises(ValueError):validate_provider_options({'browser_type':engine,key:True})


@pytest.mark.browser
@pytest.mark.parametrize('provider,engine',ENGINES)
@pytest.mark.asyncio
async def test_redirect_request_budget(tmp_path,site,provider,engine):
    base,_,_=site
    store,runner=runtime(tmp_path)
    async def handler(ctx):
        session=await open_browser(ctx)
        await controlled(ctx,session.page.goto(base+'/redirect'))
        await ctx.check_control()
        return {'status':'complete'}
    runner.register('browser',handler)
    result=await runner.run(store.create_job('browser',{'browser_provider':provider,'browser_type':engine,'max_requests':1})['id'])
    assert result['status']=='partial' and result['summary']['reason']=='request_budget',result


@pytest.mark.browser
@pytest.mark.asyncio
async def test_patchright_owned_exports_download_and_job_storage_isolation(tmp_path,site):
    base,_,_=site
    store,runner=runtime(tmp_path)
    async def handler(ctx):
        session=await asyncio.wait_for(open_browser(ctx,accept_downloads=True),20)
        await controlled(ctx,session.page.goto(base+'/page'))
        if ctx.params.get('write'):
            await session.adapter.evaluate(session.page,"localStorage.setItem('provider-fixture','saved')")
            assert (await asyncio.wait_for(session.page.pdf(),10)).startswith(b'%PDF')
            cdp=await session.context.new_cdp_session(session.page)
            snapshot=await asyncio.wait_for(cdp.send('Page.captureSnapshot',{'format':'mhtml'}),10)
            assert 'multipart/related' in snapshot['data']
            await cdp.detach()
            async with session.page.expect_download():
                await session.adapter.evaluate(session.page,"url=>{let a=document.createElement('a');a.href=url;a.download='fixture.bin';document.body.append(a);a.click()}",base+'/file')
            receipts=await asyncio.wait_for(session.downloads.settle(session.page),10)
            assert receipts and receipts[0]['status']=='complete',receipts
        else:
            assert await session.adapter.evaluate(session.page,"localStorage.getItem('provider-fixture')") is None
        return {'status':'complete'}
    runner.register('browser',handler)
    for write in (True,False):
        result=await runner.run(store.create_job('browser',{'browser_provider':'patchright','write':write})['id'])
        assert result['status']=='complete',(result['status'],result.get('summary'),result.get('error'))


@pytest.mark.browser
@pytest.mark.parametrize('engine',['firefox','webkit'])
@pytest.mark.asyncio
async def test_non_cdp_known_length_headers_stop(tmp_path,site,engine):
    base,_,_=site
    store,runner=runtime(tmp_path);sessions=[]
    async def handler(ctx):
        session=await open_browser(ctx);sessions.append(session)
        await controlled(ctx,session.page.goto(base+'/known'))
        await controlled(ctx,session.network_bridge.settle())
        await ctx.check_control()
        return {'status':'complete'}
    runner.register('browser',handler)
    result=await runner.run(store.create_job('browser',{'browser_type':engine,'max_network_bytes':1024})['id'])
    assert result['status']=='partial' and result['summary']['reason']=='network_byte_budget',result
    assert not sessions[0].browser.is_connected()


@pytest.mark.browser
@pytest.mark.parametrize('engine',['firefox','webkit'])
@pytest.mark.asyncio
async def test_real_web_collect_lifecycle_with_budget_evidence(tmp_path,site,engine,monkeypatch):
    from research_crawler.adapters.web import register
    base,_,_=site
    store,runner=runtime(tmp_path);register(runner)
    # All measured responses must belong to this fixture. On managed
    # desktops endpoint software can add page requests on another origin.
    from research_crawler.web import runtime as web_runtime

    async def open_fixture_browser(*args, on_browser_created=None, **kwargs):
        async def setup(browser, context):
            if on_browser_created is not None:
                await on_browser_created(browser, context=context)

            async def reject_outside_fixture(route):
                await route.abort('blockedbyclient')

            await context.route(lambda url: not url.startswith(base + '/'), reject_outside_fixture)

        return await open_browser(*args, on_browser_created=setup, **kwargs)

    monkeypatch.setattr(web_runtime, 'open_browser', open_fixture_browser)
    job=store.create_job('web.collect',{'urls':[base+'/redirect'],'browser_type':engine,
        'render':'browser','wait_for':'js:document.querySelector("#title").textContent==="dynamic-ready"',
        'capture_network_requests':True,'capture_console_messages':True,'max_depth':0,'timeout_seconds':10})
    result=await asyncio.wait_for(runner.run(job['id']),60)
    assert result['status']=='complete',(result['status'],result.get('summary'),result.get('error'))
    rows=store.observations(job['id'])
    assert rows and 'dynamic-ready' in rows[0]['payload']['html']
    evidence=rows[0]['payload']['browser_runtime']['network_accounting']
    assert evidence['mode']=='native_request_response_sizes' and evidence['responses_measured']>=3
    assert evidence['budget_enforcement']=='response_completion_soft_limit'

    artifact = rows[0]['payload']['artifacts']['browser_evidence']
    events = json.loads(Path(artifact).read_text(encoding='utf-8'))['events']
    responses = {event['url'] for event in events if event['event_type'] == 'response'}
    assert responses == {f'{base}{path}' for path in ('/redirect', '/page', '/data')}
