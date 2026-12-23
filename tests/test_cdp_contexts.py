"""Reject unverified non-loopback CDP before opening a connection."""
import asyncio
import ipaddress
import socket

import pytest
from playwright.async_api import async_playwright

from research_crawler.core.cdp import _target_info
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.sessions import open_browser
from research_crawler.core.store import Store
from research_crawler.adapters.web import register


@pytest.mark.asyncio
async def test_nonloopback_cdp_contexts_are_rejected_without_connecting(tmp_path):
    addresses={entry[4][0] for entry in socket.getaddrinfo(socket.gethostname(),None,socket.AF_INET)}
    host=next((value for value in sorted(addresses) if not ipaddress.ip_address(value).is_loopback),None)
    if host is None:
        pytest.skip('A non-loopback address is unavailable for the same-host test listener')
    paths=AppPaths.discover(tmp_path);paths.initialize();store=Store(paths.database)
    runner=JobRunner(store,paths);register(runner)
    connections=[]
    async with async_playwright() as pw:
        profile=tmp_path/'owned-chrome'
        external=await pw.chromium.launch_persistent_context(str(profile),headless=True)
        root=None;listener=None
        try:
            initial=external.pages[0];await initial.set_content('<h1>Unrelated original page</h1>')
            default_id=(await _target_info(initial))['browserContextId']
            root=await external.browser.new_browser_cdp_session()
            native=(await root.send('Target.createBrowserContext',{'disposeOnDetach':False}))['browserContextId']
            other=(await root.send('Target.createBrowserContext',{'disposeOnDetach':False}))['browserContextId']
            # The guard must never reach the endpoint. A listener detects any
            # connection, without a Chromium debugging socket or port file.
            def record_connection(_reader,writer):
                connections.append(writer.get_extra_info('peername'))
                writer.close()

            listener=await asyncio.start_server(record_connection,host,0)
            port=listener.sockets[0].getsockname()[1]
            endpoint=f'ws://{host}:{port}/devtools/browser/unverified-fixture'
            created=[]
            async def inspect_scope(ctx):
                session=await open_browser(ctx)
                for page in [session.page,await session.context.new_page()]:
                    info=await _target_info(page);created.append(info['targetId'])
                    expected=ctx.params['browser_context_id'] or default_id
                    assert info['browserContextId']==expected
                    await page.set_content('<h1>Owned scoped content</h1>')
                    assert await page.locator('h1').inner_text()=='Owned scoped content'
                return {'status':'complete'}
            runner.register('inspect.scope',inspect_scope)
            # Empty, default and selected native contexts all remain unverified;
            # admission must reject before creating pages or touching the endpoint.
            for selected in [native,default_id,'']:
                job=store.create_job('inspect.scope',{'cdp_url':endpoint,'browser_context_id':selected})
                result=await runner.run(job['id']);assert result['status']=='partial',result
                assert result['summary']=={'reason':'existing_browser_identity_unverified','coverage_complete':False}
                assert created == []
                current=await root.send('Target.getTargets')
                assert not {item['targetId'] for item in current['targetInfos']}&set(created)
                assert {native,other}<=set((await root.send('Target.getBrowserContexts'))['browserContextIds'])
                assert await initial.locator('h1').inner_text()=='Unrelated original page'
            target=(await root.send('Target.createTarget',{'url':'about:blank','browserContextId':native}))['targetId']
            chosen=None
            async with asyncio.timeout(5):
                while chosen is None:
                    for page in external.pages:
                        if (await _target_info(page))['targetId']==target:chosen=page;break
                    if chosen is None:await asyncio.sleep(.02)
            await chosen.set_content('<article>Borrowed incognito original source</article>')
            job=store.create_job('web.collect',{'cdp_url':endpoint,'browser_context_id':native,'target_id':target,
                'urls':['https://selected.invalid/'],'settle_ms':0})
            result=await runner.run(job['id']);assert result['status']=='partial',result
            assert result['summary']=={'reason':'existing_browser_identity_unverified','coverage_complete':False}
            assert store.observations(job['id']) == []
            assert not chosen.is_closed() and not initial.is_closed()
            bad=store.create_job('inspect.scope',{'cdp_url':endpoint,'browser_context_id':'missing-native-context'})
            rejected=await runner.run(bad['id'])
            assert rejected['status']=='partial'
            assert rejected['summary']=={'reason':'existing_browser_identity_unverified','coverage_complete':False}
            assert await chosen.locator('article').inner_text()=='Borrowed incognito original source'
            assert connections == []
        finally:
            if root is not None:await root.detach()
            await external.close()
            if listener is not None:
                listener.close()
                await listener.wait_closed()
