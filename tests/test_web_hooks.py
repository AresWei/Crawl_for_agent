from helpers.jobs import running_context
import asyncio
import hashlib
import json
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

from test_web import runtime, site
from research_crawler.core.jobs import JobContext, JobControl
from research_crawler.core.collection_identity import CollectionIdentityDenied
from research_crawler.web.hooks import BrowserHooks, HookError, scripts
from research_crawler.web.runtime import WebSession


@asynccontextmanager
async def session(tmp_path, params=None, hooks=None):
    paths, store, _ = runtime(tmp_path)
    params = {'render': 'browser', 'settle_ms': 0, **(params or {})}
    job = store.create_job('web.collect', params)
    async with AsyncExitStack() as stack:
        ctx = running_context(job['id'], params, store, paths, stack)
        yield WebSession(ctx, hooks=hooks), ctx


@pytest.mark.browser
@pytest.mark.asyncio
async def test_native_signatures_upstream_order_and_reused_session(tmp_path):
    events, registry = [], BrowserHooks()
    async def browser(browser, *, context):
        assert browser is not None and context is not None
        events.append('browser')
        return 'PRIVATE_BROWSER_RESULT'
    registry.set_hook('on_browser_created', browser)
    def page_hook(page, *, context, config):
        assert context is not None and config['session_id'] == 'kept'
        events.append('page')
        return object()  # Source ignores replacement-page returns.
    registry.set_hook('on_page_context_created', page_hook)
    async def before(page, *, context, url, config):
        events.append('before')
        assert url == 'https://fixture.test/'
    registry.set_hook('before_goto', before)
    async def after(page, *, context, url, response, config):
        assert response is None
        events.append('after')
    registry.set_hook('after_goto', after)
    async def retrieve(page, *, context, config):
        assert await page.get_attribute('body', 'data-ready') == 'yes'
        assert not await page.get_attribute('body', 'data-post')
        events.append('retrieve')
    registry.set_hook('before_retrieve_html', retrieve)
    async def started(page, *, context, config):
        assert await page.get_attribute('body', 'data-post') == 'yes'
        events.append('started')
    registry.set_hook('on_execution_started', started)
    async def ended(page, *, context, config, result):
        assert result['success'] and result['results'] == ['PRIVATE_SCRIPT_RESULT']
        events.append('ended')
    registry.set_hook('on_execution_ended', ended)
    def returned(*, page, html, context, config):
        assert 'data-post="yes"' in html
        events.append('return')
        return 'PRIVATE_IGNORED_HTML'
    registry.set_hook('before_return_html', returned)
    registry.set_hook('on_user_agent_updated', lambda *args, **kwargs: events.append('ua'))
    params = {'session_id': 'kept', 'js_execution_order': 'upstream',
        'js_code_before_wait': "document.body.dataset.ready='yes'",
        'wait_for': "js:document.body.dataset.ready==='yes'",
        'js_code': "document.body.dataset.post='yes'; return 'PRIVATE_SCRIPT_RESULT'"}
    async with session(tmp_path, params, registry) as (web, ctx):
        first = await web.browse('https://fixture.test/', '<h1>Evidence</h1>')
        original_page = web.pages['kept']
        second = await web.browse('https://fixture.test/', '<h1>Second evidence</h1>')
        assert web.pages['kept'] is original_page and not original_page.is_closed()
        assert events == ['browser'] + ['page','before','after','retrieve','started','ended','return'] * 2
        assert 'PRIVATE_' not in json.dumps(web.details)
        assert 'PRIVATE_IGNORED_HTML' not in first[0] and 'Second evidence' in second[0]


@pytest.mark.browser
@pytest.mark.asyncio
async def test_json_html_transform_and_script_variants_without_result_leak(tmp_path):
    params = {'session_id': 'variants', 'js_code_before_wait': [
        "const p=document.createElement('p'); p.id='ready'; document.body.append(p);",
        {'mode': 'body', 'code': "await Promise.resolve(); document.querySelector('#ready').textContent='ready'; return 'PRIVATE_A'"}],
        'wait_for': 'css:#ready', 'js_code': [
        {'mode': 'expression', 'code': "document.body.dataset.expression='yes'"},
        {'mode': 'function', 'code': "async () => {await Promise.resolve(); document.body.dataset.fn='yes'; return 'PRIVATE_B'}"},
        "() => {document.body.dataset.auto='yes'}"],
        'hooks': {'before_return_html': {'code': "({html}) => html.replace('Original', 'Transformed')", 'mode': 'function', 'return_html': True}}}
    async with session(tmp_path, params) as (web, ctx):
        html, *_ = await web.browse('https://fixture.test/', '<h1>Original</h1>')
        assert 'Transformed' in html and 'Original' not in html
        assert all(f'data-{name}="yes"' in html for name in ('expression', 'fn', 'auto'))
        assert await web.pages['variants'].locator('h1').inner_text() == 'Original'
        assert web.details['https://fixture.test/']['html_hook_transformed']
        assert 'PRIVATE_' not in json.dumps(web.details)
        original = web.pages['variants']
        web.params.update(js_only=True, js_code="document.body.dataset.continued='yes'", js_code_before_wait=[])
        html, *_ = await web.browse('https://fixture.test/')
        assert 'data-continued="yes"' in html and web.pages['variants'] is original
        assert web.browser_launches == 1


@pytest.mark.browser
@pytest.mark.asyncio
async def test_failures_preserve_html_and_timeout_closes_owned_retained_page(tmp_path):
    params = {'session_id':'timeout', 'script_timeout_seconds':2,
              'js_code': ["throw new Error('PRIVATE_THROW')", "document.body.dataset.after='yes'"],
              'hooks': {'before_return_html': "throw new Error('PRIVATE_HOOK_THROW')"}}
    async with session(tmp_path, params) as (web, ctx):
        html, *_ = await web.browse('https://fixture.test/', '<h1>Original evidence</h1>')
        assert 'Original evidence' in html and 'data-after="yes"' in html
        details = web.details['https://fixture.test/']
        assert not details['javascript_execution']['success'] and details['hook_failure']
        assert 'PRIVATE_' not in json.dumps(details)
        web.params['script_timeout_seconds'] = .15
        web.params['js_code'] = 'await new Promise(() => {})'
        html, *_ = await web.browse('https://fixture.test/', '<h1>Next</h1>')
        assert html == '' and web.pages['timeout'].is_closed()
        assert web.details['https://fixture.test/']['capture_interrupted']


@pytest.mark.browser
@pytest.mark.asyncio
async def test_hook_timeout_and_control_cancellation(tmp_path):
    registry, entered = BrowserHooks(), asyncio.Event()
    async def hanging(page, *, context, config):
        entered.set()
        await asyncio.Future()
    registry.set_hook('before_retrieve_html', hanging)
    async with session(tmp_path, {'script_timeout_seconds':.1}, registry) as (web, ctx):
        with pytest.raises(HookError, match='browser_hook_timeout:before_retrieve_html'):
            await web.browse('https://fixture.test/', '<h1>Evidence</h1>')
        entered.clear()
        web.params['script_timeout_seconds'] = 30
        task = asyncio.create_task(web.browse('https://fixture.test/', '<h1>Evidence</h1>'))
        await asyncio.wait_for(entered.wait(), 5)
        async def cancelled():
            raise JobControl('cancel')
        ctx.check_control = cancelled
        with pytest.raises(JobControl):
            await asyncio.wait_for(task, 2)


@pytest.mark.browser
@pytest.mark.asyncio
async def test_script_navigation_continues_in_new_document(tmp_path, site):
    base, _, _ = site
    params = {'js_code': [f"window.location.href='{base}/next'; await new Promise(() => {{}})",
                          "document.body.dataset.afterNavigation='yes'"], 'script_timeout_seconds': 5}
    async with session(tmp_path, params) as (web, ctx):
        html, *_ = await web.browse('https://fixture.test/', '<h1>Old document</h1>')
        assert 'Source evidence' in html and 'data-after-navigation="yes"' in html
        assert web.details['https://fixture.test/']['javascript_execution']['success']


@pytest.mark.browser
@pytest.mark.asyncio
async def test_borrowed_cdp_rejection_does_not_close_target(tmp_path):
    async with async_playwright() as playwright:
        profile = tmp_path / 'external-profile'
        external = await playwright.chromium.launch_persistent_context(str(profile), headless=True, args=['--remote-debugging-port=0'])
        try:
            chosen = external.pages[0]
            await chosen.set_content('<h1>Owned by caller</h1>')
            cdp = await external.new_cdp_session(chosen)
            target = (await cdp.send('Target.getTargetInfo'))['targetInfo']['targetId']
            await cdp.detach()
            marker = profile / 'DevToolsActivePort'
            for _ in range(100):  # Chromium writes it a moment after the launch returns.
                if marker.is_file() and marker.read_text().strip():
                    break
                await asyncio.sleep(.1)
            port = marker.read_text().splitlines()[0]
            params = {'cdp_url':'http://127.0.0.1:'+port, 'target_id':target,
                      'js_code':'await new Promise(() => {})', 'script_timeout_seconds':.15}
            async with session(tmp_path / 'job', params) as (web, ctx):
                with pytest.raises(CollectionIdentityDenied) as rejected:
                    await web.browse('https://fixture.test/')
                assert rejected.value.reason == 'existing_browser_identity_unverified'
                assert not web.details and not web.pages
            assert not chosen.is_closed()
            assert await chosen.locator('h1').inner_text() == 'Owned by caller'
        finally:
            await external.close()


def test_serialized_python_rejected_and_script_budgets():
    with pytest.raises(ValueError):
        BrowserHooks({'before_goto': lambda: None})
    with pytest.raises(ValueError):
        BrowserHooks({'on_browser_created':'() => {}'})
    with pytest.raises(ValueError):
        scripts(['return 1'] * 101)
    with pytest.raises(ValueError):
        scripts('x' * 1_000_001)


@pytest.mark.browser
@pytest.mark.parametrize('provider', ['playwright', 'patchright'])
@pytest.mark.asyncio
async def test_provider_main_world_hooks_scripts_and_wait(tmp_path, site, provider):
    base, _, _ = site
    params = {'browser_provider':provider, 'init_scripts':['window.fixture=17'],
              'hooks':{'after_goto':"document.body.dataset.hook=String(window.fixture)"},
              'js_code_before_wait':'window.fixtureFromCode=window.fixture+1',
              'wait_for':'js:() => window.fixtureFromCode === 18',
              'js_code':"document.body.dataset.result=String(window.fixtureFromCode)"}
    async with session(tmp_path, params) as (web, ctx):
        html, *_ = await web.browse(base + '/')
        assert 'data-hook="17"' in html and 'data-result="18"' in html


@pytest.mark.browser
@pytest.mark.asyncio
async def test_runner_failure_is_partial_preserves_source_and_bypasses_cache(tmp_path):
    paths, store, runner = runtime(tmp_path)
    job = store.create_job('web.collect', {'urls':['https://fixture.test/'], 'raw_html':'<h1>Retained source</h1>',
        'cache_mode':'enabled', 'settle_ms':0, 'js_code':"throw new Error('PRIVATE_SCRIPT_ERROR')",
        'hooks':{'before_return_html':"throw new Error('PRIVATE_HOOK_ERROR')"}})
    result = await runner.run(job['id'])
    assert result['status'] == 'partial', result
    observations = store.observations(job['id'])
    assert len(observations) == 1 and 'Retained source' in observations[0]['payload']['html']
    assert not observations[0]['coverage']['complete']
    assert 'PRIVATE_' not in json.dumps(observations)
    assert not list((paths.root / 'cache/web-pages').glob('*.json'))


@pytest.mark.upstream_source
def test_hooks_source_manifest_hashes():
    root = Path(__file__).resolve().parents[1]
    directory = root / 'src/research_crawler/web'
    manifest = json.loads((directory / 'hooks-source-manifest.json').read_text())
    assert hashlib.sha256((directory / manifest['target']).read_bytes()).hexdigest() == manifest['target_sha256']
    for entry in manifest['sources']:
        assert hashlib.sha256((root / entry['source']).read_bytes()).hexdigest() == entry['source_sha256']

