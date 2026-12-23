"""Independent task-ownership review of dynamically refilled stream slots."""
import asyncio
import pytest
from test_web import runtime
from research_crawler.web.runtime import WebSession


@pytest.mark.asyncio
async def test_pause_cancels_newly_refilled_slot_and_preserves_its_frontier(tmp_path,monkeypatch):
    _,store,runner=runtime(tmp_path)
    release=asyncio.Event();refilled=asyncio.Event();calls=[];cancelled=set();active=set()
    urls=['https://a.example/','https://b.example/','https://c.example/']
    async def collect(self,url):
        calls.append(url);active.add(url)
        try:
            if url==urls[2]:refilled.set()
            if url!=urls[1]:
                try:await release.wait()
                except asyncio.CancelledError:
                    cancelled.add(url);raise
            return '<html><body><p>Original '+url+'</p></body></html>',url,200,[],'http'
        finally:active.remove(url)
    monkeypatch.setattr(WebSession,'collect',collect)
    job=store.create_job('web.collect',{'urls':urls,'stream':True,'concurrency':2,'max_pages':3})
    task=asyncio.create_task(runner.run(job['id']))
    try:
        await asyncio.wait_for(refilled.wait(),5)
        assert set(calls[:2])==set(urls[:2]) and calls[2:]==urls[2:]
        assert store.counts(job['id'])['records']==1
        store.request_action(job['id'],'pause')
        result=await asyncio.wait_for(task,5)
        assert result['status']=='paused' and not active
        assert cancelled=={urls[0],urls[2]}
        checkpoint=store.checkpoint(job['id'],'web')
        assert checkpoint['cursor']['visited']==[urls[1]]
        assert [item['url'] for item in checkpoint['cursor']['pending']]==[urls[0],urls[2]]
        release.set();store.transition(job['id'],'pending')
        result=await runner.run(job['id'])
        assert result['status']=='complete' and not active
        assert calls.count(urls[1])==1 and calls.count(urls[0])==calls.count(urls[2])==2
        assert store.counts(job['id'])['records']==3
    finally:
        release.set()
        if not task.done():task.cancel()
        await asyncio.gather(task,return_exceptions=True)
