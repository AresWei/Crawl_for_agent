import asyncio
import pytest
from test_web import runtime
from research_crawler.web.runtime import WebSession


@pytest.mark.asyncio
@pytest.mark.parametrize('stream',[False,True])
async def test_completed_source_visible_before_slow_peer_and_pause_resume(tmp_path,monkeypatch,stream):
    """Store observers see the fast page while slow acquisition is still live."""
    _,store,runner=runtime(tmp_path)
    entered=asyncio.Event();release=asyncio.Event();fast=asyncio.Event();calls=[]
    async def collect(self,url):
        calls.append(url)
        if 'slow.example' in url:
            entered.set();await release.wait()
        else:
            await entered.wait();fast.set()
        return '<html><body><p>Original '+url+'</p></body></html>',url,200,[],'http'
    monkeypatch.setattr(WebSession,'collect',collect)
    slow='https://slow.example/';quick='https://fast.example/'
    job=store.create_job('web.collect',{'urls':[slow,quick],'render':'http','stream':stream,'max_pages':2})
    task=asyncio.create_task(runner.run(job['id']))
    try:
        await asyncio.wait_for(fast.wait(),5)
        if stream:
            async with asyncio.timeout(5):
                while store.counts(job['id'])['records']!=1:await asyncio.sleep(.01)
            rows=store.observations(job['id']);assert rows[0]['url']==quick
            cursor=store.checkpoint(job['id'],'web')['cursor']
            assert cursor['visited']==[quick] and [x['url'] for x in cursor['pending']]==[slow]
            assert not task.done()
            store.request_action(job['id'],'pause')
            result=await asyncio.wait_for(task,5)
            assert result['status']=='paused'
            release.set();store.transition(job['id'],'pending')
            result=await runner.run(job['id'])
            assert result['status']=='complete'
            assert calls.count(quick)==1 and store.counts(job['id'])['records']==2
        else:
            # Let the capture task finish; default admission order remains stable.
            await asyncio.sleep(.1)
            assert store.counts(job['id'])['records']==0 and not task.done()
            release.set();result=await asyncio.wait_for(task,5)
            assert result['status']=='complete'
            assert [r['url'] for r in store.observations(job['id'])]==[slow,quick]
        assert result['summary']['publication_order']==('completion' if stream else 'admission')
    finally:
        release.set()
        if not task.done():task.cancel()
        await asyncio.gather(task,return_exceptions=True)


@pytest.mark.asyncio
async def test_failed_fast_peer_does_not_discard_slow_source(tmp_path,monkeypatch):
    _,store,runner=runtime(tmp_path)
    async def collect(self,url):
        if 'bad.example' in url:raise OSError('fixture failure')
        await asyncio.sleep(.05)
        return '<html><body><p>Retained source.</p></body></html>',url,200,[],'http'
    monkeypatch.setattr(WebSession,'collect',collect)
    job=store.create_job('web.collect',{'urls':['https://slow.example/','https://bad.example/'],'stream':True})
    result=await runner.run(job['id'])
    assert result['status']=='partial' and store.counts(job['id'])['records']==1
    cursor=store.checkpoint(job['id'],'web')['cursor']
    assert cursor['visited']==['https://slow.example/']
    assert cursor['failed'][0]['url']=='https://bad.example/'
