from contextlib import AsyncExitStack

import pytest

from research_crawler.core.browser_behavior import behavior_options, magic_user_agent
from research_crawler.core.sessions import open_browser
from research_crawler.web.configs import normalize_params
from research_crawler.web.runtime import WebSession, collect_web
from test_content_viewport import context


def test_source_flags_are_explicit_and_magic_preserves_explicit_identity():
    normalized = normalize_params({'run_config': {'magic': True}})
    assert magic_user_agent(normalized)['user_agent_mode'] == 'random'
    from research_crawler.web.url_configs import URLRunConfigs
    disabled, _ = URLRunConfigs({**normalized, 'run_configs':[{'magic':False}]}).resolve('https://fixture.invalid/')
    assert magic_user_agent(disabled).get('user_agent_mode') is None
    assert normalize_params({'magic': True, 'user_agent': 'Explicit/1'}).get('user_agent_mode') is None
    for value in (1, 'yes', None):
        with pytest.raises(ValueError):
            behavior_options({'simulate_user': value})
    with pytest.raises(ValueError, match='owned'):
        behavior_options({'override_navigator': True, 'cdp_url': 'http://localhost:9222'})


@pytest.mark.browser
@pytest.mark.asyncio
async def test_actual_navigator_and_source_interaction_on_ordinary_page(tmp_path):
    async with AsyncExitStack() as stack:
        ctx = context(tmp_path, stack, override_navigator=True, simulate_user=True,
                      browser_options={'locale':'fr-FR'}, settle_ms=100, session_id='ordinary')
        web = WebSession(ctx)
        await web.browse('https://fixture.invalid/', '''<style>body{height:4000px}</style><p>fixture</p>
<script>window.events=[];for(const k of ['mousemove','wheel','click','keydown'])
document.addEventListener(k,e=>events.push([k,e.clientX,e.clientY,e.deltaY]));</script>''')
        page = web.pages['ordinary']
        observed = await page.evaluate('''async()=>({webdriver:navigator.webdriver===undefined,
languages:navigator.languages,plugins:navigator.plugins,hidden:document.hidden,
visibility:document.visibilityState,chrome:typeof navigator.chrome.runtime,
permission:(await navigator.permissions.query({name:'geolocation'})).state,
notifications:(await navigator.permissions.query({name:'notifications'})).state,
events:window.events})''')
        assert observed['webdriver'] and observed['languages'] == ['en-US','en']
        assert observed['plugins'] == [1,2,3,4,5] and not observed['hidden']
        assert observed['visibility'] == 'visible' and observed['chrome'] == 'object'
        assert observed['permission'] in {'prompt','denied','granted'}
        events = observed['events']
        assert [e[0] for e in events] == ['mousemove','mousemove','wheel']
        receipt = web.details['https://fixture.invalid/']['interaction']
        assert [e[1:3] for e in events[:2]] == receipt['moves']
        assert events[-1][3] == receipt['wheel'][1]
        # Changing the explicit mode cannot reuse the overriding context.
        ctx.params.update(override_navigator=False, simulate_user=False)
        plain = await open_browser(ctx, context_options={'locale':'fr-FR'})
        await plain.page.goto('about:blank')
        assert (await plain.page.evaluate('navigator.languages'))[0] == 'fr-FR'
        assert plain.context is not web.context


@pytest.mark.browser
@pytest.mark.asyncio
async def test_magic_collect_checkpoints_actual_user_agent(tmp_path):
    async with AsyncExitStack() as stack:
        ctx = context(tmp_path, stack, raw_html='<p>Ordinary magic identity fixture text.</p>',
                      magic=True, max_pages=1, settle_ms=0)
        result = await collect_web(ctx)
        assert result['status'] == 'complete'
        checkpoint = await ctx.checkpoint('web')
        choices = list(checkpoint['cursor']['user_agents'].values())
        assert len(choices) == 1 and choices[0]['user_agent']
        # An exhausted resume reuses the checkpoint and does not select again.
        resumed = await collect_web(ctx)
        assert resumed['resumed'] is True
        assert (await ctx.checkpoint('web'))['cursor']['user_agents'] == checkpoint['cursor']['user_agents']

