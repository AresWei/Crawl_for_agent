"""Independent screenshot receipt-export failure regression; no new browser load."""
from io import BytesIO
from pathlib import Path
import pytest
from PIL import Image
from research_crawler.web.screenshots import capture_stitched


class Page:
    viewport_size={'width':10,'height':10}
    restored=False
    async def evaluate(self,code,arg=None):
        if 'const nodes=' in code:
            return {'width':10,'height':10,'page_width':10,'page_height':10,'dpr':1,'fixed_count':0,'dom_scan_limited':False}
        if 's.style.remove()' in code:self.restored=True;return None
        if 'arg =>' in code:return {'x':0,'y':0}
        return {'x':0,'y':0,'width':10,'height':10,'page_height':10}
    async def screenshot(self,**kwargs):
        with Image.new('RGB',(10,10),'blue') as value:
            output=BytesIO();value.save(output,format='PNG');return output.getvalue()


@pytest.mark.asyncio
async def test_receipt_write_failure_never_reports_complete_actual_pixels_retained(tmp_path,monkeypatch):
    write=Path.write_text
    def unavailable(self,*args,**kwargs):
        if self.name.endswith('.receipt.json'):raise PermissionError('fixture receipt write denied')
        return write(self,*args,**kwargs)
    monkeypatch.setattr(Path,'write_text',unavailable)
    page=Page();result=await capture_stitched(page,tmp_path/'capture.png',{'scroll_delay_ms':0})
    assert result['status']=='partial' and result['coverage']['complete'] is False
    assert 'screenshot_receipt_export_failed' in result['coverage']['reasons']
    assert result['receipt_path'] is None and Path(result['path']).exists() and page.restored
    with Image.open(result['path']) as image:assert image.getpixel((5,5))==(0,0,255)
