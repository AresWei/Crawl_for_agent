import asyncio
import pytest

from test_web import runtime
from research_crawler.web import semantic_enrichment


def test_deterministic_chunk_outputs_include_source_offsets():
    from research_crawler.web.document import extract_document
    payload=extract_document('<p>Alpha 中文 beta gamma delta.</p>','https://fixture.test/',
        {'chunking':{'type':'sliding','window_size':3,'step':2}})
    assert len(payload['chunks'])==len(payload['chunk_source_ranges'])
    for chunk,mapping in zip(payload['chunks'],payload['chunk_source_ranges']):
        assert mapping['mapped']
        original=payload['markdown'][mapping['start']:mapping['end']]
        assert original.split()==chunk.split()


@pytest.mark.asyncio
async def test_source_offsets_semantic_caps_and_original_cache(tmp_path,monkeypatch):
    calls=[]
    async def worker(context,request):
        calls.append(request)
        if request['operation']=='nlp_sentence':
            return {'chunks':['First source sentence.','Second source sentence.'],'source_ranges':[], 'model_used':False}
        return {'clusters':[{'section_indices':[0],'content':request['texts'][0],'model_claim':True}],
            'embedding':{'truncated_inputs':0}}
    monkeypatch.setattr(semantic_enrichment,'worker',worker)
    paths,store,runner=runtime(tmp_path)
    source=tmp_path/'source.html';source.write_text('<p>First source sentence. Second source sentence.</p>',encoding='utf-8')
    params={'urls':[source.as_uri()],
        'max_pages':1,'chunking':{'type':'nlp_sentence'},'semantic_extraction':{'max_sections':1},'cache_mode':'enabled'}
    job=store.create_job('web.collect',params)
    result=await runner.run(job['id'])
    assert result['status']=='partial'
    record=store.observations(job['id'])[0];payload=record['payload']
    semantic=payload['semantic_extraction'];assert semantic['coverage']['omitted_sections']==1
    source=semantic['clusters'][0]['source_evidence'][0];span=source['source_range']
    assert payload['markdown'][span['start']:span['end']]==source['source_excerpt']=='First source sentence.'
    second=store.create_job('web.collect',params);result2=await runner.run(second['id'])
    assert result2['summary']['cache_hits']==1
    assert len(calls)==4  # Cached original still runs requested local processing.


@pytest.mark.asyncio
async def test_semantic_worker_failure_keeps_original_and_marks_partial(tmp_path,monkeypatch):
    async def failed(context,request):raise RuntimeError('fixture model unavailable')
    monkeypatch.setattr(semantic_enrichment,'worker',failed)
    paths,store,runner=runtime(tmp_path)
    job=store.create_job('web.collect',{'raw_html':'<p>Source remains evidence when local model is unavailable.</p>',
        'semantic_extraction':{},'max_pages':1})
    result=await runner.run(job['id'])
    assert result['status']=='partial'
    payload=store.observations(job['id'])[0]['payload']
    assert 'Source remains evidence' in payload['markdown']
    assert payload['semantic_extraction']['status']=='partial'
