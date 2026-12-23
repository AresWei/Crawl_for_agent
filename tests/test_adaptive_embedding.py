import asyncio,copy,hashlib,json
from types import SimpleNamespace
import pytest
from research_crawler.web.adaptive import AdaptiveController
from research_crawler.intelligence.model_types import ModelCompletion


def page(text,links=None):return {'markdown':text,'html':'<p>'+text+'</p>','links':links or []}

class Encoder:
    def __init__(self,truncated=False):self.calls=[];self.truncated=truncated
    async def __call__(self,texts):
        self.calls.append(texts)
        return {'embeddings':[[1.,0.,0.] if 'battery' in t.lower() else [0.,1.,0.] if 'cooking' in t.lower() else [0.,0.,1.] for t in texts],
            'input_coverage':[{'text_sha256':hashlib.sha256(t.encode()).hexdigest(),'truncated':self.truncated,
                               'encoded_character_range':{'start':0,'end':len(t)}} for t in texts],
            'embedding':{'model':'fixture','weights_sha256':'test','tokenizer_sha256':'test'}}

class Model:
    def __init__(self,bad=False):self.calls=0;self.bad=bad
    async def complete(self,*args,**kwargs):
        self.calls+=1
        return ModelCompletion(text='{}' if self.bad else json.dumps({'queries':['battery aspect '+str(i) for i in range(6)]}),
            model='local-fixture',usage={'total_tokens':40},latency_ms=1,finish_reason='stop')

@pytest.mark.asyncio
async def test_semantic_gap_ranking_and_cached_json_resume():
    encoder=Encoder();config={'query':'battery capacity','strategy':'embedding'}
    ctl=AdaptiveController(config,embedding_runner=encoder)
    await ctl.observe('https://test/start',page('cooking recipe',[
        {'url':'https://test/food','text':'cooking food'},{'url':'https://test/cells','text':'battery cell'}]))
    pending=[{'url':'https://test/food'},{'url':'https://test/cells'}]
    await ctl.rank_pending(pending)
    assert pending[0]['url'].endswith('/cells') and pending[0]['adaptive_score']>pending[1]['adaptive_score']
    snapshot=json.loads(json.dumps(ctl.dump()))
    restored=AdaptiveController(config,snapshot,embedding_runner=encoder)
    before=len(encoder.calls);await restored.rank_pending(pending)
    assert len(encoder.calls)==before and restored.dump()==ctl.dump()
    assert restored.summary()['metrics']['confidence']==0
    assert await restored.decision(pending)=='adaptive_embedding_below_minimum_relevance_threshold'

@pytest.mark.asyncio
async def test_truncated_embeddings_preserve_original_and_report_partial():
    ctl=AdaptiveController({'query':'battery','strategy':'embedding'},embedding_runner=Encoder(truncated=True))
    await ctl.observe('https://test/a',page('battery original'))
    assert ctl.documents[0]['markdown']=='battery original'
    assert await ctl.decision([])=='adaptive_embedding_token_truncation'
    assert ctl.summary()['full_site_coverage'] is False

@pytest.mark.asyncio
async def test_embedding_cancellation_propagates():
    started=asyncio.Event()
    async def blocking(texts):started.set();await asyncio.Event().wait()
    ctl=AdaptiveController({'query':'battery','strategy':'embedding'},embedding_runner=blocking)
    task=asyncio.create_task(ctl.rank_pending([{'url':'https://test'}]))
    await started.wait();task.cancel()
    with pytest.raises(asyncio.CancelledError):await task
    assert not ctl.embedding.limits

@pytest.mark.asyncio
async def test_checkpoint_vectors_cannot_change_unnoticed():
    config={'query':'battery','strategy':'embedding'}
    ctl=AdaptiveController(config,embedding_runner=Encoder());await ctl.observe('https://test/a',page('battery evidence'))
    data=json.loads(json.dumps(ctl.dump()))
    next(iter(data['embedding']['cache'].values()))['vector'][0]=99
    with pytest.raises(ValueError,match='checkpoint'):AdaptiveController(config,data,embedding_runner=Encoder())
    data=json.loads(json.dumps(ctl.dump()));data['embedding']['query_vectors']=[[0,1,0]]
    with pytest.raises(ValueError,match='query vectors'):AdaptiveController(config,data,embedding_runner=Encoder())
    data=json.loads(json.dumps(ctl.dump()));data['embedding']['kb_vectors']=[[0,1,0]]
    with pytest.raises(ValueError,match='source vectors'):AdaptiveController(config,data,embedding_runner=Encoder())
    data=json.loads(json.dumps(ctl.dump()));data['embedding']['metrics']['confidence']=.3
    with pytest.raises(ValueError,match='confidence'):AdaptiveController(config,data,embedding_runner=Encoder())
    data=json.loads(json.dumps(ctl.dump()));next(iter(data['embedding']['cache'].values()))['coverage']['encoded_character_range']['end']=100000
    with pytest.raises(ValueError,match='coverage source range'):AdaptiveController(config,data,embedding_runner=Encoder())
