from contextlib import AsyncExitStack
import time

from PIL import Image
import pytest

from research_crawler.web.runtime import WebSession
from research_crawler.web.configs import normalize_params
from test_content_viewport import context


@pytest.mark.browser
@pytest.mark.asyncio
async def test_actual_readiness_timeout_visible_body_and_screenshot_delay(tmp_path):
    async with AsyncExitStack() as stack:
        options = normalize_params({'run_config': {'wait_for_timeout':50,
            'ignore_body_visibility':False,'body_visibility_timeout':500}})
        ctx = context(tmp_path, stack, **options, settle_ms=0, viewport={'width':200,'height':100})
        web = WebSession(ctx)
        await web.browse('https://fixture.invalid/show', '<body style="visibility:hidden"><p>ready</p><script>setTimeout(()=>document.body.style.visibility="visible",120)</script>')
        assert web.details['https://fixture.invalid/show']['body_visibility']['status'] == 'visible'
        ctx.params.update(body_visibility_timeout=50,ignore_body_visibility=True)
        html, _, _, _ = await web.browse('https://fixture.invalid/hidden', '<body style="visibility:hidden">retained hidden source</body>')
        assert 'retained hidden source' in html
        assert web.details['https://fixture.invalid/hidden']['body_visibility']['status'] == 'timeout'
        ctx.params['ignore_body_visibility'] = False
        with pytest.raises(ValueError, match='Body element'):
            await web.browse('https://fixture.invalid/strict', '<body style="display:none">hidden</body>')
        ctx.params.pop('ignore_body_visibility')
        ctx.params.pop('body_visibility_timeout')
        ctx.params['wait_for'] = 'js:false'
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            await web.browse('https://fixture.invalid/wait', '<p>never ready</p>')
        assert time.monotonic() - started < 3  # Must not fall back to the 30-second navigation timeout.
        ctx.params.pop('wait_for')
        ctx.params.update(screenshot=True,screenshot_wait_for=.2)
        _, _, _, artifacts = await web.browse('https://fixture.invalid/picture', '<style>html,body{margin:0;height:100%;background:black}</style><script>setTimeout(()=>{document.body.style.background="red"},100)</script>')
        with Image.open(artifacts['screenshot']) as image:
            assert image.convert('RGB').getpixel((20,20)) == (255,0,0)
        assert web.details['https://fixture.invalid/picture']['screenshot_wait_seconds'] == .2


@pytest.mark.parametrize('params', [{'wait_for_timeout':0}, {'wait_for_timeout':True},
    {'body_visibility_timeout':float('inf')}, {'screenshot_wait_for':-1}, {'ignore_body_visibility':'false'}])
def test_invalid_wait_limits_are_rejected(tmp_path, params):
    with pytest.raises(ValueError):
        WebSession(context(tmp_path,AsyncExitStack(),**params))
