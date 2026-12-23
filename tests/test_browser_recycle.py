import asyncio
from contextlib import AsyncExitStack
from types import SimpleNamespace

import pytest

from research_crawler.core.browser_recycle import recycle_limit
from research_crawler.core.sessions import open_browser
from research_crawler.web.configs import normalize_params
from research_crawler.web.runtime import WebSession
from test_content_viewport import context


def test_recycle_config_and_identity_guards():
    assert normalize_params({'browser_config': {'max_pages_before_recycle': 2}})['max_pages_before_recycle'] == 2
    for value in (True, -1, 1.5, '2'):
        with pytest.raises(ValueError):
            recycle_limit({'max_pages_before_recycle': value})
    for key in ('cdp_url', 'browser_profile'):
        with pytest.raises(ValueError, match='owned ephemeral'):
            recycle_limit({'max_pages_before_recycle': 2, key: 'selected'})


@pytest.mark.browser
@pytest.mark.asyncio
async def test_actual_generations_drain_without_interrupting_live_pages(tmp_path):
    browsers = []
    async with AsyncExitStack() as stack:
        ctx = context(tmp_path, stack, max_pages_before_recycle=2)
        from research_crawler.web.url_configs import ParamsContext
        parent = ctx
        parent._browser_sessions = {'sentinel': object()}
        ctx = ParamsContext(parent, dict(parent.params))
        pool = await open_browser(ctx)
        assert 'sentinel' in parent._browser_sessions
        await pool.page.close()
        first, second = await asyncio.gather(pool.context.new_page(), pool.context.new_page())
        await first.set_content('<p>first still running</p>')
        old = pool.session_for(first)
        browsers.append(old.browser)
        third = await pool.context.new_page()
        new = pool.session_for(third)
        browsers.append(new.browser)
        assert old.browser is not new.browser
        assert old.budget is new.budget is ctx._network_budget
        assert first.context is second.context and third.context is not first.context
        assert await first.locator('p').inner_text() == 'first still running'
        await first.context.add_cookies([{'name':'local_only','value':'one','url':'http://fixture.invalid/'}])
        assert not await third.context.cookies('http://fixture.invalid/')
        assert await open_browser(ctx) is pool
        await first.close()
        await pool.drain()
        assert old.browser.is_connected()
        await second.close()
        await pool.drain()
        assert not old.browser.is_connected() and new.browser.is_connected()
        assert pool.receipt['launches'] == 2 and pool.receipt['closed'] == 1
        await third.close()
    assert all(not browser.is_connected() for browser in browsers)


@pytest.mark.browser
@pytest.mark.asyncio
async def test_actual_runtime_recycle_retains_session_page(tmp_path):
    async with AsyncExitStack() as stack:
        ctx = context(tmp_path, stack, max_pages_before_recycle=1, session_id='one', settle_ms=0)
        web = WebSession(ctx)
        await web.browse('https://fixture.invalid/one', '<p>one</p>')
        retained = web.pages['one']
        ctx.params['session_id'] = 'two'
        await web.browse('https://fixture.invalid/two', '<p>two</p>')
        assert web.pages['two'].context != retained.context
        assert await retained.locator('p').inner_text() == 'one'
        ctx.params.update(session_id='one', js_only=True)
        html, _, _, _ = await web.browse('https://fixture.invalid/one')
        assert '<p>one</p>' in html
        assert web.details['https://fixture.invalid/two']['browser_recycle']['launches'] == 2


@pytest.mark.asyncio
async def test_pending_generation_cap_cancellation_does_not_close_live_pages():
    from research_crawler.core.browser_recycle import BrowserGenerations
    sessions = []
    class Page:
        def __init__(self, context):
            self.context = context
            self.callback = None
            context.pages.append(self)
        def once(self, event, callback): self.callback = callback
        async def close(self):
            if self in self.context.pages:
                self.context.pages.remove(self)
                if self.callback: self.callback(self)
    class Context:
        def __init__(self): self.pages = []
        async def new_page(self): return Page(self)
    async def check(): pass
    async def factory():
        context = Context()
        session = SimpleNamespace(context=context, page=await context.new_page(), closed=False)
        stack = AsyncExitStack()
        async def close():
            for page in list(context.pages): await page.close()
            session.closed = True
        stack.push_async_callback(close)
        sessions.append(session)
        return session, stack
    pool = await BrowserGenerations(SimpleNamespace(check_control=check), 1, factory).start()
    try:
        await pool.page.close()
        pages = [await pool.new_page() for _ in range(4)]
        waiting = asyncio.create_task(pool.new_page())
        await asyncio.sleep(.12)
        assert not waiting.done() and len(sessions) == 4
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError): await waiting
        assert all(page in page.context.pages for page in pages)
        assert all(not session.closed for session in sessions)
    finally:
        await pool.close()
    assert all(session.closed for session in sessions)


@pytest.mark.browser
@pytest.mark.asyncio
async def test_web_collect_scoped_pool_reports_actual_launches(tmp_path):
    from research_crawler.web.runtime import collect_web
    async with AsyncExitStack() as stack:
        ctx = context(tmp_path, stack, urls=['raw://<p>First source</p>', 'raw://<p>Second source</p>'],
                      max_pages=2, concurrency=2, max_pages_before_recycle=1, settle_ms=0)
        result = await collect_web(ctx)
        assert result['status'] == 'complete' and result['pages'] == 2
        assert result['browser_launches'] == 2
        assert len((await ctx.checkpoint('web'))['cursor']['visited']) == 2

