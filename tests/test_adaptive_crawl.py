import hashlib
import json
from pathlib import Path

import pytest

from research_crawler.web.adaptive import AdaptiveController


def page(text,links=()):
    return {'markdown':text,'html':'<p>'+text+'</p>','title':'fixture','links':list(links),'source_fetched_at':'2026-11-06T00:00:00Z'}


@pytest.mark.asyncio
async def test_query_guidance_and_durable_resume_keep_same_statistical_decision():
    config={'query':'battery capacity','confidence_threshold':.99,'saturation_threshold':1,'min_pages':2}
    controller=AdaptiveController(config)
    await controller.observe('https://test/start',page('Research battery capacity measurements introduce varied terms.',[
        {'url':'https://test/contact','text':'Company contact address'},
        {'url':'https://test/data','text':'Battery capacity measurements'}]))
    pending=[{'url':'https://test/contact','depth':1},{'url':'https://test/data','depth':1}]
    await controller.rank_pending(pending)
    assert pending[0]['url']=='https://test/data'
    assert await controller.decision(pending) is None
    restored=AdaptiveController(config,json.loads(json.dumps(controller.dump())))
    for instance in (controller,restored):
        await instance.observe('https://test/data',page('Battery capacity measurements varied research terms.'))
        await instance.rank_pending(pending)
    assert restored.dump()==controller.dump()
    assert await restored.decision(pending)==await controller.decision(pending)
    evidence=restored.relevant_content()[0]
    assert evidence['markdown_sha256']==hashlib.sha256(evidence['markdown'].encode()).hexdigest()
    assert evidence['source_range']==[0,len(evidence['markdown'])]
    before=restored.dump()
    await restored.observe('https://test/data',page('Different result must not silently double count.'))
    assert restored.dump()==before


@pytest.mark.asyncio
async def test_incomplete_sources_do_not_inflate_confidence_or_trigger_false_stop():
    controller=AdaptiveController({'query':'battery capacity','confidence_threshold':.1})
    pending=[{'url':'https://test/next','depth':1}]
    await controller.observe('https://test/broken',page('battery capacity '*20),source_complete=False)
    assert controller.summary()['documents']==0
    assert await controller.decision(pending) is None
    await controller.observe('https://test/good',page('battery capacity'))
    assert controller.summary()['metrics']['coverage']==1
    assert await controller.decision(pending) is None # incomplete gap remains explicit
    await controller.observe('https://test/broken',page('battery capacity'))
    assert await controller.decision(pending)=='adaptive_confidence'
    assert pending and controller.summary()['full_site_coverage'] is False


@pytest.mark.asyncio
async def test_document_budget_keeps_source_out_of_corpus_without_fake_confidence():
    controller=AdaptiveController({'query':'battery capacity','max_document_chars':100})
    await controller.observe('https://test/large',page('battery capacity '*30))
    pending=[{'url':'https://test/other'}]
    assert await controller.decision(pending)=='adaptive_document_budget'
    assert controller.dump()['documents']==[]
    assert controller.summary()['metrics']=={}
    assert pending==[{'url':'https://test/other','adaptive_score':.5}]


@pytest.mark.asyncio
async def test_saturation_source_algorithm_and_minimum_gain_are_distinct():
    controller=AdaptiveController({'query':'absent topic','confidence_threshold':1,'saturation_threshold':.8})
    await controller.observe('https://test/1',page('alpha bravo charlie delta echo foxtrot golf hotel india juliet'))
    await controller.observe('https://test/2',page('alpha bravo charlie delta echo'))
    assert controller.summary()['metrics']['coverage']==0
    assert controller.summary()['metrics']['saturation']==.9
    assert await controller.decision([{'url':'https://test/3'}])=='adaptive_saturation'
    # The upstream saturation heuristic can stop without query coverage; report it,
    # never call the result a factual answer or complete site coverage.
    assert controller.summary()['confidence_is_probability'] is False
    gain=AdaptiveController({'query':'absent topic','confidence_threshold':1,'saturation_threshold':1,'min_gain_threshold':.9})
    await gain.observe('https://test/1',page('unrelated content'))
    assert await gain.decision([{'url':'https://test/3'}])=='adaptive_gain'


@pytest.mark.asyncio
async def test_checkpoint_content_and_configuration_binding():
    controller=AdaptiveController({'query':'battery capacity'})
    await controller.observe('https://test/1',page('battery capacity'))
    snapshot=controller.dump()
    snapshot['documents'][0]['markdown']='modified without new hash'
    with pytest.raises(ValueError,match='source'):
        AdaptiveController({'query':'battery capacity'},snapshot)
    with pytest.raises(ValueError,match='config'):
        AdaptiveController({'query':'another query'},controller.dump())
    snapshot=controller.dump();snapshot['statistics']['term_frequencies']['battery']=999
    with pytest.raises(ValueError,match='statistics'):
        AdaptiveController({'query':'battery capacity'},snapshot)
    snapshot=controller.dump();snapshot['metrics']['confidence']=1
    with pytest.raises(ValueError,match='metrics'):
        AdaptiveController({'query':'battery capacity'},snapshot)


@pytest.mark.parametrize('config',[{'query':'x','strategy':'remote'},{'query':'x','confidence_threshold':float('nan')},
    {'query':'x','max_pages':True},{'query':'x','relevance_weight':.9},{'query':'x','remote_api_key':'secret'}])
def test_unsupported_provider_and_invalid_limits_are_not_silently_accepted(config):
    with pytest.raises(ValueError):AdaptiveController(config)


@pytest.mark.upstream_source
def test_frozen_source_manifest_matches_actual_algorithms():
    root=Path(__file__).resolve().parents[1]
    manifest=json.loads((root/'src/research_crawler/web/adaptive-source-manifest.json').read_text())
    assert hashlib.sha256((root/manifest['source']).read_bytes()).hexdigest()==manifest['source_sha256']
    assert hashlib.sha256((root/'src/research_crawler/web'/manifest['target']).read_bytes()).hexdigest()==manifest['target_sha256']
