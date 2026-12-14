import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from research_crawler.search.evidence_semantic import rerank_evidence, _prepare, _markdown_projection, _probes, _score, select_evidence_candidates
from research_crawler.web.semantic_runtime import SemanticRuntime


def digest(text):return hashlib.sha256(text.encode()).hexdigest()


def coverage(text,limit=None):
    end=len(text) if limit is None else min(limit,len(text))
    return {'text_sha256':digest(text),'input_characters':len(text),'truncated':end<len(text),
        'encoded_character_range':{'start':0,'end':end,'unit':'unicode_code_points','end_exclusive':True}}


@pytest.fixture
def model(tmp_path,monkeypatch):
    (tmp_path/'runtime').mkdir()
    (tmp_path/'runtime/semantic-model-manifest.json').write_text(json.dumps({'dimensions':2}))
    calls=[]
    async def check():pass
    context=SimpleNamespace(paths=SimpleNamespace(root=tmp_path),check_control=check)
    async def encode(self,request,timeout):
        calls.append(request)
        return {'embeddings':[[1.,0.] for _ in request['texts']],
            'input_coverage':[coverage(t,120) for t in request['texts']],
            'query_embeddings':[[1.,0.] for _ in request['queries']],
            'query_coverages':[coverage(t) for t in request['queries']],
            'embedding':{'fixture':True},'metrics':{}}
    monkeypatch.setattr(SemanticRuntime,'arun',encode)
    return context,calls


@pytest.mark.asyncio
async def test_single_worker_original_ranges_and_encoding_boundary(model):
    context,calls=model
    text='Original evidence sentence. '*60
    pages=[{'url':'https://a.test','record_key':'one','content_hash':'version','source_job_id':'collected', 'payload':{'markdown':text}}]
    result=await rerank_evidence(context,pages,question='中文完整问题，另一部分问题是什么？')
    assert len(calls)==1 and calls[0]['operation']=='evidence_embed'
    assert len(calls[0]['queries'])>=2 and calls[0]['batch_size']==8
    page=result['pages'][0]
    assert page['source_identity']['content_hash']=='version'
    assert page['source_identity']['source_job_id']=='collected' and page['page_index']==0
    assert page['source_identity']['field_sha256']==digest(text)
    assert len(page['hits'])==2
    a,b=page['hits'];assert a['excerpt_range']['end']<=b['excerpt_range']['start']
    for hit in page['hits']:
        span=hit['excerpt_range'];encoded=hit['encoded_source_range']
        assert text[span['start']:span['end']]==hit['excerpt']
        assert len(hit['excerpt'])<=900 and hit['text_sha256']==digest(hit['excerpt'])
        assert span['start']<=encoded['start']<encoded['end']<=span['end']
        assert encoded['end']-encoded['start']==120
        assert hit['semantic_support_proven'] is False
    assert 'document_embedding_token_truncation' in result['coverage_limits']
    assert pages[0]['payload']['markdown']==text


def test_bounded_fair_sampling_includes_late_source_ranges():
    pages=[{'url':str(i),'payload':{'markdown':('Page '+str(i)+' content. ')*3000}} for i in range(3)]
    prepared,chunks,total=_prepare(pages,9,3000)
    assert 3<=len(chunks)<=9 and total>=len(chunks)
    assert {c['page_index'] for c in chunks}=={0,1,2}
    for page in prepared:
        own=[c for c in chunks if c['page_index']==page['page_index']]
        assert own[-1]['end']>len(page['text'])*.9
        assert page['scan_complete'] is False


@pytest.mark.asyncio
async def test_excluded_sources_never_start_worker(model):
    context,calls=model
    result=await rerank_evidence(context,[{'url':'blocked','payload':{'markdown':'x'*500,'source_usable':False}},
        {'url':'derived','source':'local_model','payload':{'markdown':'x'*500}}],question='查询')
    assert not calls and not result['model_used']
    assert all(not page['hits'] for page in result['pages'])
    assert [page['page_index'] for page in result['pages']]==[0,1]


@pytest.mark.asyncio
async def test_worker_hash_mismatch_fails_closed_and_releases_lease(model,monkeypatch):
    context,calls=model;original=SemanticRuntime.arun
    async def incorrect(self,request,timeout):
        value=await original(self,request,timeout)
        value['input_coverage'][0]['text_sha256']='wrong'
        return value
    monkeypatch.setattr(SemanticRuntime,'arun',incorrect)
    with pytest.raises(ValueError,match='identity mismatch'):
        await rerank_evidence(context,[{'url':'one','payload':{'text':'Evidence '*60}}],question='查询')
    monkeypatch.setattr(SemanticRuntime,'arun',original)
    result=await rerank_evidence(context,[{'url':'one','payload':{'text':'Evidence '*60}}],question='查询')
    assert result['model_used']


def test_only_evidence_operation_allows_1024(monkeypatch):
    import research_crawler.web.semantic_embeddings as embeddings
    class Rows(list):
        def tolist(self):return list(self)
    class Fake:
        def __init__(self,*args):pass
        def encode(self,texts,batch_size):
            self.last_input_coverage=[coverage(t) for t in texts]
            return Rows([[1.,0.] for _ in texts])
        def metadata(self):return {'fixture':True}
    monkeypatch.setattr(embeddings,'OnnxEmbeddings',Fake)
    path=Path(__file__).resolve().parents[1]/'scripts/semantic-worker.py'
    spec=importlib.util.spec_from_file_location('evidence_worker_fixture',path)
    worker=importlib.util.module_from_spec(spec);spec.loader.exec_module(worker)
    with pytest.raises(ValueError,match='at most 256'):
        worker.main({'operation':'embed','texts':['x']*257})
    result=worker.main({'operation':'evidence_embed','texts':['x']*1024,'queries':['中文问题'],'batch_size':8})
    assert len(result['embeddings'])==1024 and len(result['query_embeddings'])==1
    with pytest.raises(ValueError,match='at most 1024'):
        worker.main({'operation':'evidence_embed','texts':['x']*1025,'queries':['问题']})


def test_markdown_projection_maps_unicode_labels_balanced_urls_and_code():
    text='原文 [事务😀](https://example.test/a_(b) "title (x)") and ![图](img.png). [ref][id]\n[id]: https://hidden.test\n`[code](stay)`\n```\n[fenced](stay)\n```\n'
    result=_markdown_projection(text)
    assert '事务😀' in result['text'] and 'https://example' not in result['text']
    assert '图' in result['text'] and 'img.png' not in result['text']
    assert 'ref' in result['text'] and 'hidden.test' not in result['text']
    assert '[code](stay)' in result['text'] and '[fenced](stay)' in result['text']
    assert ''.join(text[i] for i in result['positions'])==result['text']
    omitted={i for r in result['omitted_source_ranges'] for i in range(r['start'],r['end'])}
    assert omitted.isdisjoint(result['positions'])
    assert omitted|set(result['positions'])==set(range(len(text)))


def test_projection_precedes_source_windows_so_url_tails_never_leak():
    text='Opening prose. '*20+'[visible label](https://example.test/'+('longpath/'*90)+')'+' More real evidence.'*30
    prepared,chunks,_=_prepare([{'url':'one','payload':{'markdown':text}}],1024,600000)
    assert chunks
    for chunk in chunks:
        assert 'longpath/' not in chunk['embedding_text']
        assert ''.join(text[i] for i in chunk['positions'])==chunk['embedding_text']
    assert prepared[0]['projection']['omitted_source_ranges']


def test_instruction_clause_cannot_override_complete_question_and_query():
    question='What behavior is enabled by default? How does the connection behave, can transactions change it? Please format with sources.'
    probes=_probes(question,'connection defaults')
    assert all('Please format' not in p['text'] for p in probes if p['origin']=='question_clause')
    assert probes[0]['text']==question
    primary_count=sum(p['origin']!='question_clause' for p in probes)
    weak=[.2 if i<primary_count else .99 for i in range(len(probes))]
    focused=[.7 if i<primary_count else .6 for i in range(len(probes))]
    assert _score(focused,probes)>_score(weak,probes)


@pytest.mark.asyncio
async def test_projected_encoding_has_discontinuous_exact_original_mapping(model):
    context,calls=model
    text=('Relevant [visible label](https://example.test/very/long/destination) original prose. '*15)
    result=await rerank_evidence(context,[{'url':'one','payload':{'markdown':text}}],question='相关证据是什么？')
    assert all('https://' not in t for t in calls[0]['texts'])
    for hit in result['pages'][0]['hits']:
        projected=hit['embedding_input_projection']
        assert ''.join(text[r['start']:r['end']] for r in projected['source_ranges'])==projected['text']
        span=hit['embedding_coverage']['encoded_character_range']
        assert ''.join(text[r['start']:r['end']] for r in hit['encoded_source_ranges'])==projected['text'][span['start']:span['end']]
        assert hit['encoded_source_range_is_bounding_only'] is True
        assert len(hit['encoded_source_ranges'])>1


def test_question_coverage_retains_anchor_and_recovers_low_aggregate_facet():
    probes=[{'origin':'question'},{'origin':'question_clause'},{'origin':'question_clause'}]
    candidates=[{'start':0,'end':420,'score':.9,'probe_scores':[.9,.9,.1]},
        {'start':600,'end':1020,'score':.8,'probe_scores':[.8,.8,.2]},
        {'start':1200,'end':1620,'score':.2,'probe_scores':[.2,.3,.95]}]
    chosen=select_evidence_candidates([{'page_index':0,'text':'a'*1800,'candidates':candidates}],probes)
    assert [entry[0]['start'] for entry in chosen[0]]==[0,1200]
    assert chosen[0][1][3]==2
