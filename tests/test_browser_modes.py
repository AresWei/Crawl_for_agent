"""Bounded local Chromium checks; no public site or performance claim."""
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace

import pytest
import psutil

from helpers.loopback import loopback_server
from research_crawler.core.browser_modes import browser_modes
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.sessions import open_browser
from research_crawler.core.store import Store


def test_rejects_external_identity_and_mode_conflicts():
    base = dict(engine='chromium', manage_budget=True, account=None,
                storage_state=None, context_options={})
    for params, override in [({'text_mode':True,'cdp_url':'http://127.0.0.1:9999'},{}),
        ({'light_mode':True},{'account':'selected'}),
        ({'light_mode':True,'browser_profile':'saved'},{}),
        ({'light_mode':True},{'storage_state':{}}),
        ({'text_mode':True},{'engine':'firefox'}),
        ({'text_mode':True},{'manage_budget':False}),
        ({'text_mode':True},{'context_options':{'java_script_enabled':True}}),
        ({'text_mode':1},{})]:
        with pytest.raises(ValueError):
            browser_modes(params,**{**base,**override})
    mode=browser_modes({'text_mode':True},**base)
    assert mode.blocks(SimpleNamespace(url='https://fixture.invalid/file.PDF?download=1',resource_type='document'))
    assert mode.blocks(SimpleNamespace(url='https://fixture.invalid/opaque',resource_type='image'))
    assert not mode.blocks(SimpleNamespace(url='https://fixture.invalid/site.css',resource_type='stylesheet'))


@pytest.mark.browser
@pytest.mark.asyncio
async def test_actual_modes_resource_body_javascript_and_cache_isolation(tmp_path):
    requests=[]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_GET(self):
            requests.append(self.path)
            leaf=self.path.split('/')[-1]
            if leaf=='page':
                body=b'<html><head><link rel="stylesheet" href="style.css"></head><body><p id="value">source text</p><img src="picture.png"><script>document.querySelector("#value").textContent="script text";window.executed=true;</script></body></html>'
                mime='text/html'
            elif leaf=='style.css':
                body=b'@font-face{font-family:fixture;src:url("font.woff2")}p{font-family:fixture}';mime='text/css'
            elif leaf=='picture.png':
                import base64
                body=base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jk5sAAAAASUVORK5CYII=');mime='image/png'
            else:body=b'fixture-font-request';mime='font/woff2'
            self.send_response(200);self.send_header('Content-Type',mime)
            self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
    paths=AppPaths.discover(tmp_path);paths.initialize();store=Store(paths.database);runner=JobRunner(store,paths)
    sessions=[];observed=[]
    async def collect(ctx):
        for name,params in [('ordinary',{}),('text',{'text_mode':True}),('light',{'light_mode':True})]:
            ctx.params={**ctx.params,'text_mode':False,'light_mode':False,**params}
            previous_pids={child.pid for child in psutil.Process().children(recursive=True)}
            session=await open_browser(ctx,block_media=False);sessions.append(session)
            assert await open_browser(ctx,block_media=False) is session
            await session.page.goto(f'http://127.0.0.1:{server.server_port}/{name}/page',wait_until='load',timeout=10000)
            await session.page.evaluate('document.fonts.ready')
            value=await session.page.locator('#value').inner_text()
            assert value==('source text' if name=='text' else 'script text')
            assert await session.page.evaluate('Boolean(window.executed)') is (name!='text')
            if name=='light':
                owned_args=[child.cmdline() for child in psutil.Process().children(recursive=True)
                            if child.pid not in previous_pids]
                assert any(all(flag in args for flag in session.browser_modes['applied_source_flags']) for args in owned_args)
            observed.append({'mode':name,'text':value,'receipt':session.browser_modes})
        assert len({id(session) for session in sessions})==3
        ctx.params['text_mode']=False;ctx.params['light_mode']=False
        assert await open_browser(ctx,block_media=False) is sessions[0]
        assert '/ordinary/picture.png' in requests and '/ordinary/font.woff2' in requests
        assert '/text/picture.png' not in requests and '/text/font.woff2' not in requests
        assert '/text/style.css' in requests
        assert sessions[0].budget.requests>=len(requests) and sessions[0].budget.bytes>0
        return {'status':'complete','modes':observed,'server_requests':requests}
    failures=[]
    async def diagnostic(ctx):
        try:return await collect(ctx)
        except Exception:
            import traceback
            failures.append(traceback.format_exc());raise
    runner.register('fixture',diagnostic)
    with loopback_server(Handler) as server:
        result=await runner.run(store.create_job('fixture',{'max_seconds':40,'max_requests':30})['id'])
        assert result['status']=='complete',(result,failures)
        assert all(not session.browser.is_connected() for session in sessions)
