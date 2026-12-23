import asyncio
import pytest
from test_web import runtime
from research_crawler.web.runtime import WebSession


@pytest.mark.asyncio
async def test_slot_refills_and_fair_host_wins_before_slow_peer(tmp_path,monkeypatch):
    _,store,runner=runtime(tmp_path);release=asyncio.Event();third=asyncio.Event();calls=[];active={};peak={}
    async def collect(self,url):
        from urllib.parse import urlsplit
        host=urlsplit(url).hostname;active[host]=active.get(host,0)+1;peak[host]=max(peak.get(host,0),active[host]);calls.append(url)
        try:
            if host=='a.example':await release.wait()
            if host=='c.example':third.set()
            return '<html><body><p>Evidence '+url+'</p></body></html>',url,200,[],'http'
        finally:active[host]-=1
    monkeypatch.setattr(WebSession,'collect',collect)
    urls=['https://a.example/1','https://b.example/1','https://b.example/2','https://c.example/1']
    job=store.create_job('web.collect',{'urls':urls,'stream':True,'concurrency':2,'max_pages':4})
    task=asyncio.create_task(runner.run(job['id']))
    try:
        await asyncio.wait_for(third.wait(),5)
        assert not release.is_set() and set(calls[:2])==set(urls[:2]) and calls[2]==urls[3]
        async with asyncio.timeout(5):
            while store.counts(job['id'])['records']<3:await asyncio.sleep(.01)
        assert not task.done() and max(peak.values())==1
        release.set();result=await asyncio.wait_for(task,5)
        assert result['status']=='complete' and len(calls)==4
        assert result['summary']['stream_refill'] is True
    finally:
        release.set()
        if not task.done():task.cancel()
        await asyncio.gather(task,return_exceptions=True)


@pytest.mark.asyncio
async def test_bfs_refill_cannot_overtake_active_shallower_page(tmp_path,monkeypatch):
    _,store,runner=runtime(tmp_path);release=asyncio.Event();rootfast=asyncio.Event();child=asyncio.Event()
    async def collect(self,url):
        if 'slow.example' in url:await release.wait()
        elif url.endswith('/root'):rootfast.set()
        else:child.set()
        links='<a href="/child">Child</a>' if url.endswith('/root') else ''
        return '<html><body>Source '+links+'</body></html>',url,200,[],'http'
    monkeypatch.setattr(WebSession,'collect',collect)
    job=store.create_job('web.collect',{'urls':['https://slow.example/root','https://fast.example/root'],
        'stream':True,'max_depth':1,'max_pages':4})
    task=asyncio.create_task(runner.run(job['id']))
    try:
        await asyncio.wait_for(rootfast.wait(),5)
        async with asyncio.timeout(5):
            while store.counts(job['id'])['records']<1:await asyncio.sleep(.01)
        await asyncio.sleep(.05);assert not child.is_set()
        release.set();result=await asyncio.wait_for(task,5)
        assert result['status']=='complete' and child.is_set()
    finally:
        release.set()
        if not task.done():task.cancel()
        await asyncio.gather(task,return_exceptions=True)
