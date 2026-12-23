"""Independent real-CDP cancellation boundary; no external site requests."""
import asyncio
from contextlib import AsyncExitStack
from types import SimpleNamespace

import pytest
from playwright.async_api import async_playwright

from research_crawler.core.cdp import SelectedCDPContext


@pytest.mark.browser
@pytest.mark.asyncio
async def test_cancel_after_native_target_creation_before_response_keeps_no_orphan(tmp_path):
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(headless=True)
        root=await browser.new_browser_cdp_session()
        native=(await root.send('Target.createBrowserContext',{'disposeOnDetach':False}))['browserContextId']
        created=asyncio.Event();response_release=asyncio.Event();targets=[];calls=[]
        class DelayedResponse:
            async def send(self,method,params):
                result=await root.send(method,params)
                calls.append((method,result))
                if method=='Target.createTarget':
                    targets.append(result['targetId']);created.set()
                    await response_release.wait()
                return result
        async def control(): pass
        try:
            async with AsyncExitStack() as resources:
                scope=SelectedCDPContext(browser,DelayedResponse(),native,
                    SimpleNamespace(resources=resources,check_control=control))
                task=asyncio.create_task(scope.new_page())
                await asyncio.wait_for(created.wait(),5)
                task.cancel()
                # Release the outstanding protocol response on the next loop.
                # A fixed implementation can settle it and obtain the target ID.
                asyncio.get_running_loop().call_soon(response_release.set)
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task,5)
            live={item['targetId'] for item in (await root.send('Target.getTargets'))['targetInfos']}
            assert not live.intersection(targets), ('Cancelled createTarget left an owned native page behind',calls)
            assert native in (await root.send('Target.getBrowserContexts'))['browserContextIds']
        finally:
            remaining={item['targetId'] for item in (await root.send('Target.getTargets'))['targetInfos']}
            for target in targets:
                if target in remaining:
                    await root.send('Target.closeTarget',{'targetId':target})
            await root.detach();await browser.close()
