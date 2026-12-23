from helpers.jobs import running_context
import asyncio
from contextlib import AsyncExitStack

import pytest

from research_crawler.core.paths import AppPaths
from research_crawler.core.store import Store
from research_crawler.web.configs import normalize_params
from research_crawler.web.content_viewport import ContentViewport
from research_crawler.web.runtime import WebSession

HTML = '<!doctype html><style>html,body{margin:0}article{width:1000px;height:2000px}</style><article>Content fit source</article>'


def context(tmp_path, stack, **params):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    job = store.create_job('web.collect', params)
    return running_context(job['id'], job['params'], store, paths, stack)


def test_config_routes_modes_and_fit():
    params = normalize_params({'browser_config': {'text_mode': True, 'light_mode': True},
                               'run_config': {'adjust_viewport_to_content': True}})
    assert params['text_mode'] and params['light_mode'] and params['adjust_viewport_to_content']


@pytest.mark.browser
@pytest.mark.asyncio
async def test_actual_runtime_content_fit_and_reused_page_restoration(tmp_path):
    async with AsyncExitStack() as stack:
        ctx = context(tmp_path, stack, adjust_viewport_to_content=True, session_id='fit',
                      viewport={'width':800,'height':600},browser_options={'device_scale_factor':2},settle_ms=0)
        web = WebSession(ctx)
        document, _, _, _ = await web.browse('https://fixture.invalid/', HTML)
        assert 'Content fit source' in document
        receipt = web.details['https://fixture.invalid/']['content_viewport']
        assert receipt['content'] == {'width':1000,'height':2000}
        assert receipt['target'] == {'width':800,'height':380}
        assert receipt['observed'] == {'width':1000,'height':2000,'deviceScaleFactor':1}
        assert receipt['restored'] is True
        page = web.pages['fit']
        assert await page.evaluate('[innerWidth,innerHeight,devicePixelRatio]') == [800,600,2]
        ctx.params.update(adjust_viewport_to_content=False,js_only=True)
        await web.browse('https://fixture.invalid/next')
        assert web.pages['fit'] is page
        assert await page.evaluate('[innerWidth,innerHeight,devicePixelRatio]') == [800,600,2]


@pytest.mark.browser
@pytest.mark.asyncio
async def test_actual_restore_after_cancellation_and_failed_apply(tmp_path):
    async with AsyncExitStack() as stack:
        ctx = context(tmp_path,stack,viewport={'width':800,'height':600})
        web = WebSession(ctx)
        await web.ensure_browser()
        page = await web.context.new_page()
        await page.set_content(HTML)
        adjustment = ContentViewport(page,web.adapter)
        entered = asyncio.Event()
        async def operation():
            try:
                await adjustment.apply()
                entered.set()
                await asyncio.Future()
            finally:
                await adjustment.restore()
        task = asyncio.create_task(operation())
        await asyncio.wait_for(entered.wait(),15)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert adjustment.receipt['restored'] is True
        assert await page.evaluate('[innerWidth,innerHeight]') == [800,600]
        failing = ContentViewport(page,web.adapter)
        original_resize = page.set_viewport_size
        async def fail_after_resize(size):
            await original_resize(size)
            if size != failing.original:
                raise RuntimeError('injected error after real resize')
        page.set_viewport_size = fail_after_resize
        try:
            with pytest.raises(RuntimeError,match='injected'):
                await failing.apply()
        finally:
            await failing.restore()
        assert failing.cdp is None
        assert await page.evaluate('[innerWidth,innerHeight]') == [800,600]


@pytest.mark.browser
@pytest.mark.asyncio
async def test_adjust_only_waits_for_image_geometry(tmp_path, monkeypatch):
    from research_crawler.web import content_viewport

    requested, release = asyncio.Event(), asyncio.Event()
    calls = []
    original_wait = content_viewport.wait_content_images

    async def verify_pending_then_wait(page, ctx, adapter, *, timeout, strict):
        # Synchronize the test stimulus with the actual wait entry rather than
        # spending part of its production one-second budget on an arbitrary sleep.
        await asyncio.wait_for(requested.wait(), timeout=8)
        assert await page.evaluate('document.images.length === 1 && !document.images[0].complete')
        calls.append((timeout, strict))
        release.set()
        return await original_wait(page, ctx, adapter, timeout=timeout, strict=strict)

    monkeypatch.setattr(content_viewport, 'wait_content_images', verify_pending_then_wait)
    async with AsyncExitStack() as stack:
        ctx = context(tmp_path, stack, adjust_viewport_to_content=True, settle_ms=0)
        web = WebSession(ctx)
        await web.ensure_browser()

        async def delayed(route):
            requested.set()
            await release.wait()
            await route.fulfill(content_type='image/svg+xml', body='<svg xmlns="http://www.w3.org/2000/svg" width="1800" height="2400"/>')

        await web.context.route('https://image.fixture/*', delayed)
        try:
            await web.browse('https://fixture.invalid/', '<body style="margin:0"><img src="https://image.fixture/delayed.svg"></body>')
        finally:
            release.set()
        assert calls == [(1, False)]
        details = web.details['https://fixture.invalid/']
        assert details['image_wait']['status'] == 'complete'
        assert details['content_viewport']['content']['width'] == 1800
        assert details['content_viewport']['content']['height'] >= 2400
        assert details['content_viewport']['restored'] is True



@pytest.mark.parametrize('params', [dict(browser_type='firefox'),dict(cdp_url='http://127.0.0.1:9222')])
def test_unsupported_browser_rejected_before_launch(tmp_path,params):
    with pytest.raises(ValueError,match='owned Chromium'):
        WebSession(context(tmp_path,AsyncExitStack(),adjust_viewport_to_content=True,**params))


