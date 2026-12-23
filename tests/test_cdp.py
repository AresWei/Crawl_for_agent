import asyncio
import json
from pathlib import Path
import pytest
from playwright.async_api import async_playwright
from research_crawler.core.paths import AppPaths
from research_crawler.core.store import Store
from research_crawler.core.jobs import JobRunner
from research_crawler.core.sessions import open_browser
from research_crawler.adapters.web import register

@pytest.mark.browser
@pytest.mark.asyncio
async def test_external_cdp_is_rejected_and_caller_browser_survives(tmp_path):
    paths=AppPaths.discover(tmp_path)
    paths.initialize()
    store=Store(paths.database)
    runner=JobRunner(store,paths)
    register(runner)
    async with async_playwright() as pw:
        profile=tmp_path/'chrome-profile'
        external=await pw.chromium.launch_persistent_context(str(profile),headless=True,args=['--remote-debugging-port=0'])
        try:
            first=external.pages[0]
            await first.set_content('<h1>Unselected page</h1>')
            chosen=await external.new_page()
            await chosen.set_content('<h1>Selected source</h1><p>Exact original evidence</p>')
            target_session=await external.new_cdp_session(chosen)
            target=(await target_session.send('Target.getTargetInfo'))['targetInfo']
            await target_session.detach()
            port=(profile/'DevToolsActivePort').read_text().splitlines()[0]
            params={'urls':['https://selected.test/'],'cdp_url':'http://127.0.0.1:'+port,'target_id':target['targetId'],
                    'browser_context_id':target.get('browserContextId',''),'cache_mode':'enabled','settle_ms':0}
            job=store.create_job('web.collect',params)
            result=await runner.run(job['id'])
            assert result['status']=='partial',result
            assert result['summary']=={'reason':'existing_browser_identity_unverified','coverage_complete':False}
            rows=store.observations(job['id'])
            assert rows == []
            assert not chosen.is_closed() and not first.is_closed()
            assert await chosen.locator('h1').inner_text()=='Selected source'
            assert not list((tmp_path/'cache/web-pages').glob('*.json'))
            failed=store.create_job('web.collect',{**params,'target_id':'missing-target'})
            rejected=await runner.run(failed['id'])
            assert rejected['status']=='partial'
            assert rejected['summary']=={'reason':'existing_browser_identity_unverified','coverage_complete':False}
            assert store.counts(failed['id'])['records']==0
            assert await first.locator('h1').inner_text()=='Unselected page'
            original_pages=len(external.pages)
            async def isolated(ctx):
                lease=await open_browser(ctx)
                await lease.page.set_content('<p>Isolated owned page</p>')
                return {'status':'complete'}
            runner.register('isolated',isolated)
            isolated_job=store.create_job('isolated',{'cdp_url':params['cdp_url']})
            isolated_result=await runner.run(isolated_job['id'])
            assert isolated_result['status']=='partial'
            assert isolated_result['summary']=={'reason':'existing_browser_identity_unverified','coverage_complete':False}
            assert len(external.pages)==original_pages
            await chosen.set_content('<p>Browser is still usable</p>')
            assert await chosen.locator('p').inner_text()=='Browser is still usable'
        finally:
            await external.close()

@pytest.mark.asyncio
async def test_cdp_target_lease_wait_cancel_and_process_death(tmp_path):
    import hashlib
    import os
    import sys
    from contextlib import AsyncExitStack
    from types import SimpleNamespace
    from research_crawler.core.cdp import lease_target
    if os.name!='nt':
        pytest.skip('Real Windows file lock evidence')
    paths=AppPaths.discover(tmp_path)
    paths.initialize()
    folder=tmp_path/'state/cdp-targets'
    folder.mkdir()
    target='generated-target-id'
    lock=folder/(hashlib.sha256(target.encode()).hexdigest()+'.lock')
    code="import sys,msvcrt,time; f=open(sys.argv[1],'a+b'); f.write(b'0'); f.flush(); f.seek(0); msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1); print('locked',flush=True); time.sleep(60)"
    child=await asyncio.create_subprocess_exec(sys.executable,'-c',code,str(lock),stdout=asyncio.subprocess.PIPE,creationflags=0x08000000)
    async def check():
        return None
    try:
        assert await asyncio.wait_for(child.stdout.readline(),5)==b'locked\r\n'
        async with AsyncExitStack() as stack:
            ctx=SimpleNamespace(paths=paths,resources=stack,check_control=check)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(lease_target(ctx,target),.25)
            assert child.returncode is None
            child.kill()
            await child.wait()
            await asyncio.wait_for(lease_target(ctx,target),2)
        async with AsyncExitStack() as stack:
            await asyncio.wait_for(lease_target(SimpleNamespace(paths=paths,resources=stack,check_control=check),target),2)
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
