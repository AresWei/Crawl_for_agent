import pytest
import json
from test_adaptive_embedding import Encoder,page
from test_web import runtime
import research_crawler.web.adaptive as adaptive_module


@pytest.mark.asyncio
async def test_paused_last_source_does_not_mark_failed_embedding_analysis_exhausted(tmp_path,monkeypatch):
    _,store,runner=runtime(tmp_path)
    original=adaptive_module.AdaptiveController
    async def unavailable(texts):raise ValueError('fixture embedding failure')
    def controller(config,snapshot=None,**kwargs):
        return original(config,snapshot,embedding_runner=unavailable)
    monkeypatch.setattr(adaptive_module,'AdaptiveController',controller)
    job=store.create_job('web.collect',{'raw_html':'<html><body><p>Original battery measurement.</p></body></html>',
        'adaptive':{'query':'battery','strategy':'embedding'}})
    commit=store.commit_page;paused=False
    def pause_after_commit(*args,**kwargs):
        nonlocal paused
        result=commit(*args,**kwargs)
        if args[2] and not paused:
            paused=True;store.request_action(job['id'],'pause')
        return result
    monkeypatch.setattr(store,'commit_page',pause_after_commit)
    result=await runner.run(job['id'])
    assert result['status']=='paused'
    checkpoint=store.checkpoint(job['id'],'web')
    assert checkpoint['cursor']['adaptive']['embedding']['limits']
    assert not checkpoint['exhausted'],'Failed adaptive analysis must not become complete after pause/resume'
    store.transition(job['id'],'pending')
    resumed=await runner.run(job['id'])
    assert resumed['status']=='partial'


@pytest.mark.asyncio
async def test_restored_embedding_coverage_must_match_cached_source():
    config={'query':'battery','strategy':'embedding'}
    controller=adaptive_module.AdaptiveController(config,embedding_runner=Encoder())
    await controller.observe('https://fixture/source',page('battery measurements'))
    saved=json.loads(json.dumps(controller.dump()))
    next(iter(saved['embedding']['cache'].values()))['coverage']['text_sha256']='0'*64
    with pytest.raises(ValueError,match='coverage|source'):
        adaptive_module.AdaptiveController(config,saved,embedding_runner=Encoder())
