"""Independent completion-order interruption/source recovery evidence."""
import asyncio

import pytest

from test_web import runtime
from research_crawler.web.runtime import WebSession


@pytest.mark.asyncio
async def test_worker_interruption_preserves_other_completed_source_during_enrichment(tmp_path,monkeypatch):
    from research_crawler.web import preview
    _,store,runner=runtime(tmp_path)
    slow='https://slow.example/';fast='https://fast.example/'
    waiting=asyncio.Event();release=asyncio.Event();calls=[];cancelled=asyncio.Event()

    async def collect(self,url):
        calls.append(url)
        return '<html><p>Exact original '+url+'</p></html>',url,200,[],'http'

    async def filter_local(ctx,document,config):
        url=document["final_url"]
        if url==slow and not release.is_set():
            waiting.set()
            try:await release.wait()
            finally:cancelled.set()
        return {'status':'complete','results':[],'coverage':{'complete':True},'links':[]}

    monkeypatch.setattr(WebSession,'collect',collect)
    monkeypatch.setattr(preview,'preview_links',filter_local)
    job=store.create_job('web.collect',{'urls':[slow,fast],'stream':True,'link_preview_config':{},'max_pages':2})
    task=asyncio.create_task(runner.run(job['id']))
    try:
        await asyncio.wait_for(waiting.wait(),5)
        async with asyncio.timeout(5):
            while store.counts(job['id'])['records']!=1:await asyncio.sleep(.01)
        assert store.observations(job['id'])[0]['url']==fast
        task.cancel()
        with pytest.raises(asyncio.CancelledError):await asyncio.wait_for(task,5)
        assert cancelled.is_set() and store.job(job['id'])['status']=='interrupted'
        rows=store.observations(job['id'])
        assert len(rows)==2 and {row['url'] for row in rows}=={slow,fast}
        original=next(row for row in rows if row['url']==slow)
        assert 'Exact original '+slow in original['payload']['markdown']
        assert original['coverage']['complete'] is False
        cursor=store.checkpoint(job['id'],'web')['cursor']
        assert cursor['visited']==[fast] and cursor['pending']==[]
        assert [item['url'] for item in cursor['failed']]==[slow]
        release.set();store.transition(job['id'],'pending')
        result=await runner.run(job['id'])
        assert result['status']=='complete'
        assert calls.count(fast)==1 and calls.count(slow)==2
    finally:
        release.set()
        if not task.done():task.cancel()
        await asyncio.gather(task,return_exceptions=True)
