"""Bounded passage enrichment must preserve exact versions and useful originals."""
from types import SimpleNamespace
import pytest
from research_crawler.search.research_evidence import enrich_evidence


@pytest.mark.asyncio
async def test_original_preserved_novel_exact_span_added_and_resume_reuses_result(tmp_path):
    for name in ['runtime/semantic-model-manifest.json',
                 'src/research_crawler/search/evidence_semantic.py','scripts/semantic-worker.py']:
        path=tmp_path/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text('fixed')
    text='Default behavior from original source.\n\nA separate paragraph explains transaction restrictions.'
    old={'record_key':'r','content_hash':'version1','url':'https://source.test',
         'citation':1,'excerpt':text[:37],'excerpt_field':'text',
         'excerpt_range':{'start':0,'end':37},'coverage':{}}
    calls=[];saved={}
    class Store:
        def observations(self,job_id,**kwargs):
            return [{'record_key':'r','content_hash':'version1','source':'web','kind':'page','payload':{'text':text}},
                    {'record_key':'r','content_hash':'version2','source':'web','kind':'page','payload':{'text':'Changed unrelated later version'}}]
    async def checkpoint(stream):return saved.get(stream)
    async def commit(stream,records,**kwargs):
        saved[stream]={'revision':1,**kwargs}
    context=SimpleNamespace(params={'evidence_selection':'hybrid'},paths=SimpleNamespace(root=tmp_path),
        store=Store(),job_id='source-job',checkpoint=checkpoint,commit_page=commit)
    async def ranker(ctx,pages,**kwargs):
        calls.append(pages)
        assert pages[0]['content_hash']=='version1'
        return {'model_used':True,'pages':[{'page_index':0,'hits':[
            {'excerpt':text[:37],'excerpt_field':'text','excerpt_range':{'start':0,'end':37},'score':.9},
            {'excerpt':text[39:],'excerpt_field':'text','excerpt_range':{'start':39,'end':len(text)},'score':.8}]}]}
    first=await enrich_evidence(context,{'evidence':[old]},question='What changes in a transaction?',query='transaction',ranker=ranker)
    assert first['evidence'][0]==old
    assert first['evidence'][1]['excerpt']==text[39:]
    assert first['evidence'][1]['content_hash']=='version1'
    second=await enrich_evidence(context,{'evidence':[old]},question='What changes in a transaction?',query='transaction',ranker=ranker)
    assert second==first and len(calls)==1
    async def broken(*args,**kwargs):raise TimeoutError('startup')
    context.params['evidence_selection']='hybrid'
    fallback=await enrich_evidence(context,{'evidence':[old]},question='A different question',query='transaction',ranker=broken)
    assert fallback['evidence']==[old] and fallback['selection']['used']=='lexical'
