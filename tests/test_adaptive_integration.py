import pytest
from research_crawler.web.runtime import WebSession
from test_web import runtime
from test_web_extended import graph_site


@pytest.mark.asyncio
async def test_adaptive_stop_retains_frontier_and_original_knowledge_on_resume(tmp_path,graph_site):
    base,calls,_=graph_site
    _,store,runner=runtime(tmp_path)
    job=store.create_job('web.collect',{'urls':[base+'/'],'render':'http','max_pages':8,'max_depth':2,
        'stream':True,'adaptive':{'query':'source fixture evidence','confidence_threshold':0,'min_pages':1}})
    first=await runner.run(job['id'])
    assert first['status']=='partial' and first['summary']['reason']=='adaptive_confidence'
    assert calls==['/']
    checkpoint=store.checkpoint(job['id'],'web')
    assert not checkpoint['exhausted'] and checkpoint['cursor']['pending']
    knowledge=checkpoint['cursor']['adaptive']['documents']
    original=store.observations(job['id'])[0]['payload']
    assert len(knowledge)==1 and knowledge[0]['markdown']==original['markdown']
    assert original['adaptive']['confidence_is_probability'] is False
    store.transition(job['id'],'pending')
    second=await runner.run(job['id'])
    assert second['status']=='partial' and second['summary']['pages']==2
    assert calls.count('/')==1 and len(calls)==2
    saved=store.checkpoint(job['id'],'web')['cursor']['adaptive']
    assert len(saved['documents'])==2 and saved['documents'][0]==knowledge[0]
    assert saved['last_reason']=='adaptive_confidence'


@pytest.mark.asyncio
async def test_adaptive_corpus_limit_does_not_discard_source_or_claim_exhaustion(tmp_path,graph_site):
    base,_,_=graph_site
    _,store,runner=runtime(tmp_path)
    job=store.create_job('web.collect',{'urls':[base+'/'],'render':'http','max_depth':1,
        'adaptive':{'query':'source','max_document_chars':100}})
    result=await runner.run(job['id'])
    assert result['status']=='partial' and result['summary']['reason']=='adaptive_document_budget'
    assert store.counts(job['id'])['records']==1
    assert len(store.observations(job['id'])[0]['payload']['markdown'])>100
    checkpoint=store.checkpoint(job['id'],'web')
    assert checkpoint['cursor']['pending'] and not checkpoint['exhausted']
    assert not checkpoint['cursor']['adaptive']['documents']


@pytest.mark.asyncio
async def test_adaptive_total_page_cap_applies_before_parallel_admission_and_resume(tmp_path,monkeypatch):
    _,store,runner=runtime(tmp_path);calls=[]
    async def collect(self,url):
        calls.append(url)
        return '<html><body><p>Evidence original source.</p></body></html>',url,200,[],'http'
    monkeypatch.setattr(WebSession,'collect',collect)
    job=store.create_job('web.collect',{'urls':['https://a.example/','https://b.example/','https://c.example/'],
        'concurrency':2,'max_pages':8,'adaptive':{'query':'evidence','max_pages':1,'top_k_links':2}})
    for _ in range(2):
        result=await runner.run(job['id'])
        assert result['status']=='partial' and result['summary']['reason']=='adaptive_page_budget'
        assert len(calls)==1 and result['summary']['pending']==2
        checkpoint=store.checkpoint(job['id'],'web')
        assert len(checkpoint['cursor']['adaptive']['documents'])==1 and not checkpoint['exhausted']
        store.transition(job['id'],'pending')
