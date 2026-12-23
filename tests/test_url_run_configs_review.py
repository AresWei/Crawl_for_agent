"""Independent per-URL scope cancellation/cache evidence."""
import asyncio
import pytest
from test_web import runtime
from research_crawler.web.runtime import WebSession


@pytest.mark.browser
@pytest.mark.asyncio
async def test_per_url_pause_preserves_selected_source_and_resumes_from_its_cache(tmp_path,monkeypatch):
    from research_crawler.web import preview
    _,store,runner=runtime(tmp_path);calls=[];waiting=asyncio.Event();release=asyncio.Event()
    slow='https://slow.example/';fast='https://fast.example/'
    async def collect(self,url):
        calls.append((url,self.params['css_selector']))
        return '<html><body><article>Research source article.</article><aside>Different supporting aside.</aside></body></html>',url,200,[],'http'
    async def filtering(ctx,document,config):
        url=document["final_url"]
        if url==slow and not release.is_set():waiting.set();await release.wait()
        return {'status':'complete','results':[],'coverage':{'complete':True},'links':[]}
    monkeypatch.setattr(WebSession,'collect',collect);monkeypatch.setattr(preview,'preview_links',filtering)
    job=store.create_job('web.collect',{'urls':[slow,fast],'render':'http','stream':True,'cache_mode':'enabled',
        'link_preview_config':{},'run_configs':[{'url_matcher':'*slow.example/*','css_selector':'article'},
                                             {'url_matcher':'*fast.example/*','css_selector':'aside'}]})
    task=asyncio.create_task(runner.run(job['id']))
    try:
        await asyncio.wait_for(waiting.wait(),5)
        async with asyncio.timeout(5):
            while store.counts(job['id'])['records']!=1:await asyncio.sleep(.01)
        store.request_action(job['id'],'pause')
        assert (await asyncio.wait_for(task,5))['status']=='paused'
        rows=store.observations(job['id']);assert len(rows)==2
        original=next(row for row in rows if row['url']==slow)
        assert 'Research source article' in original['payload']['markdown']
        assert 'supporting aside' not in original['payload']['markdown']
        assert original['payload']['run_configuration']['index']==0 and not original['coverage']['complete']
        release.set();store.transition(job['id'],'pending')
        result=await runner.run(job['id'])
        assert result['status']=='complete' and result['summary']['cache_hits']==1
        assert sorted(calls)==sorted([(slow,'article'),(fast,'aside')])
        restored=store.observations(job['id'])[-1]['payload']
        assert restored['run_configuration']['index']==0 and 'Research source article' in restored['markdown']
    finally:
        release.set()
        if not task.done():task.cancel()
        await asyncio.gather(task,return_exceptions=True)
