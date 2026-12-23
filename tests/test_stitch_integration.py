import json
import asyncio
from pathlib import Path
import pytest
from test_web import runtime


@pytest.mark.browser
@pytest.mark.asyncio
async def test_stitch_limit_keeps_full_source_and_partial_pixel_receipt(tmp_path):
    _,store,runner=runtime(tmp_path)
    html='<html><body style="margin:0"><div style="height:3000px;background:red">Complete original text</div><p>Final source paragraph</p></body></html>'
    job=store.create_job('web.collect',{'raw_html':html,'screenshot':True,'screenshot_mode':'stitched',
        'viewport':{'width':320,'height':400},'screenshot_stitch':{'max_segments':1,'scroll_delay_ms':0}})
    result=await runner.run(job['id'])
    assert result['status']=='partial' and result['summary']['reason']=='screenshot_coverage_limit',result
    record=store.observations(job['id'])[0];payload=record['payload']
    assert 'Final source paragraph' in payload['html'] and 'Final source paragraph' in payload['markdown']
    receipt=json.loads(Path(payload['artifacts']['screenshot_receipt']).read_text())
    assert receipt['status']=='partial' and receipt['pixels']==[320,400]
    assert record['coverage']['complete'] is False


@pytest.mark.browser
@pytest.mark.asyncio
async def test_cancelled_stitch_receipt_exposes_only_current_saved_image(tmp_path,monkeypatch):
    import research_crawler.web.screenshots as module
    _,store,runner=runtime(tmp_path)
    async def cancel_after_save(page,output,options,*,context,adapter,on_receipt):
        from PIL import Image
        output=Path(output)
        with Image.new('RGB',(5,5),'red') as image:image.save(output)
        receipt_path=output.with_suffix(output.suffix+'.receipt.json')
        receipt={'status':'cancelled','path':str(output),'receipt_path':str(receipt_path),'coverage':{'complete':False}}
        receipt_path.write_text(json.dumps(receipt))
        on_receipt(receipt)
        raise asyncio.CancelledError()
    monkeypatch.setattr(module,'capture_stitched',cancel_after_save)
    job=store.create_job('web.collect',{'raw_html':'<html><body>Captured before cancellation.</body></html>',
        'screenshot':True,'screenshot_mode':'stitched'})
    with pytest.raises(asyncio.CancelledError):await runner.run(job['id'])
    assert store.job(job['id'])['status']=='interrupted'
    record=store.observations(job['id'])[0]
    assert 'Captured before cancellation' in record['payload']['html']
    assert Path(record['payload']['artifacts']['screenshot']).exists()
    assert Path(record['payload']['artifacts']['screenshot_receipt']).exists()
    assert record['coverage']['complete'] is False
