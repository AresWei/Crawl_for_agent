import asyncio
import json
from pathlib import Path
from PIL import Image
import pytest
from playwright.async_api import async_playwright
from research_crawler.web.screenshots import capture_stitched


pytestmark = pytest.mark.r1_isolated


HTML='''<html><style>*{box-sizing:border-box}html,body{margin:0;padding:0}section{height:600px}#last{height:350px}#fixed{position:fixed;left:0;top:0;width:20px;height:20px;background:black;visibility:visible!important}</style><body><div id="fixed"></div><section style="background:red"></section><section style="background:lime"></section><section style="background:blue"></section><section id="last" style="background:yellow"></section></body></html>'''


@pytest.mark.browser
@pytest.mark.asyncio
@pytest.mark.parametrize('dpr',[1,2])
async def test_actual_pixels_last_overlap_dpr_and_exact_restoration(tmp_path,dpr):
    async with async_playwright() as pw:
      browser=await pw.chromium.launch(headless=True)
      try:
        context=await browser.new_context(viewport={'width':160,'height':600},device_scale_factor=dpr)
        page=await context.new_page();await page.set_content(HTML);await page.evaluate('scrollTo(0,123)')
        before=await page.locator('#fixed').get_attribute('style')
        result=await capture_stitched(page,tmp_path/'long.png',{'scroll_delay_ms':0,'fixed_policy':'hide_after_first'})
        assert result['status']=='complete',result
        assert result['pixels']==[160*dpr,2150*dpr] and len(result['segments'])==4
        assert result['segments'][-1]['scroll_y']==1550 and result['segments'][-1]['source_css_range']==[1800,2150]
        with Image.open(result['path']) as image:
          assert [image.getpixel((80*dpr,y*dpr)) for y in (100,700,1300,2000)]==[(255,0,0),(0,255,0),(0,0,255),(255,255,0)]
          assert image.getpixel((5*dpr,5*dpr))==(0,0,0)
          assert image.getpixel((5*dpr,605*dpr))==(0,255,0)
        assert await page.evaluate('scrollY')==123
        assert page.viewport_size=={'width':160,'height':600}
        assert await page.locator('#fixed').get_attribute('style')==before
        assert await page.evaluate("Object.keys(window).filter(k=>k.startsWith('__research_stitch_')).length")==0
        assert json.loads(Path(result['receipt_path']).read_text())['coverage']['complete']
      finally:await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_segment_and_pixel_caps_keep_actual_prefix(tmp_path):
    async with async_playwright() as pw:
      browser=await pw.chromium.launch(headless=True)
      try:
        page=await browser.new_page(viewport={'width':160,'height':600});await page.set_content(HTML)
        result=await capture_stitched(page,tmp_path/'limited.png',{'max_segments':2,'scroll_delay_ms':0})
        assert result['status']=='partial' and result['pixels']==[160,1200]
        with Image.open(result['path']) as image:assert image.getpixel((80,1199))==(0,255,0)
        result=await capture_stitched(page,tmp_path/'pixels.png',{'max_pixels':100000,'scroll_delay_ms':0})
        assert result['status']=='partial' and result['pixels'][0]*result['pixels'][1]<=100000
        result=await capture_stitched(page,tmp_path/'none.png',{'max_pixels':100,'scroll_delay_ms':0})
        assert result['path'] is None and 'viewport_pixel_budget' in result['coverage']['reasons']
      finally:await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_cancellation_restores_scroll_and_retains_receipt(tmp_path):
    async with async_playwright() as pw:
      browser=await pw.chromium.launch(headless=True)
      try:
        page=await browser.new_page(viewport={'width':160,'height':600});await page.set_content(HTML);await page.evaluate('scrollTo(0,333)')
        captured=asyncio.Event();original=page.screenshot;counter=0
        async def screenshot(**kwargs):
            nonlocal counter
            data=await original(**kwargs);counter+=1
            if counter==1:captured.set()
            return data
        page.screenshot=screenshot
        delivered=[]
        task=asyncio.create_task(capture_stitched(page,tmp_path/'cancel.png',{'scroll_delay_ms':1000,'fixed_policy':'hide_after_first'},on_receipt=delivered.append))
        await asyncio.wait_for(captured.wait(),10)
        await asyncio.sleep(.05);task.cancel()
        with pytest.raises(asyncio.CancelledError):await task
        assert await page.evaluate('scrollY')==333
        receipt=json.loads((tmp_path/'cancel.png.receipt.json').read_text())
        assert receipt['status']=='cancelled' and receipt['coverage']['complete'] is False
        assert receipt['segments'] and receipt['path']
        assert delivered and delivered[0]['path']==receipt['path'] and delivered[0]['status']=='cancelled'
        assert await page.locator('#fixed').evaluate("el=>getComputedStyle(el).visibility")=='visible'
      finally:await browser.close()
