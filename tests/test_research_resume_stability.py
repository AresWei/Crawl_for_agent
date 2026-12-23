"""Bounded resume regressions with no network or real model calls."""
from functools import partial

import httpx
import pytest

from research_crawler.adapters import discovery
from research_crawler.core.jobs import BudgetExceeded
from research_crawler.adapters.discovery import fetch_sources, research_answer
from test_remote_search import Model, SourceSession, runtime


@pytest.mark.asyncio
@pytest.mark.parametrize('change_model',[False,True])
async def test_resume_same_full_sources_does_not_repeat_completed_model_calls(tmp_path,change_model):
    calls=[]
    class CountingModel(Model):
        calls=0
        cache_identity={'model_id':'fixture-model','revision':'v1'}
    class Sources(SourceSession):
        async def collect(self,url):
            calls.append(url)
            if url.endswith('/unavailable'):raise httpx.ConnectTimeout('fixture offline source')
            return await super().collect(url)
    async def search(ctx):
        return {'status':'complete','query':'telescope','results':[
            {'url':'https://source.test/unavailable','reference':'failed-hit'},
            {'url':'https://source.test/report','reference':'accepted-hit'}]}
    handler=partial(research_answer,search_handler=search,
        source_handler=partial(fetch_sources,session_factory=Sources),model_factory=CountingModel)
    store,runner=runtime(tmp_path,handler,'research.answer')
    job=store.create_job('research.answer',{'query':'telescope','fetch_top':1,'source_follow_links':0})
    first=await runner.run(job['id'])
    assert first['status']=='partial' and first['summary']['answer_status']=='grounded_output'
    assert CountingModel.calls==2 and len(calls)==2
    if change_model:CountingModel.cache_identity={'model_id':'fixture-model','revision':'v2'}
    store.resume_job(job['id'])
    second=await runner.run(job['id'])
    assert len(calls)==2, 'Full source evidence must not be fetched again'
    assert CountingModel.calls==(4 if change_model else 2), 'Only a changed model may repeat the finished answer'
    assert second['summary']['answer']==first['summary']['answer']
    assert second['summary']['sources']['errors']==first['summary']['sources']['errors']
    assert second['status']=='partial'
    assert second['summary']['answer_reused'] is (not change_model)


@pytest.mark.asyncio
async def test_resume_new_search_candidate_reopens_exhausted_source_queue(tmp_path):
    calls=[];search_calls=0
    class Sources(SourceSession):
        async def collect(self,url):
            calls.append(url)
            if url.endswith('/home'):
                return '<html><body><p>Company services and navigation. General contact details unrelated to the requested astronomical observation.</p></body></html>',url,200,{},'http'
            return await super().collect(url)
    async def search(ctx):
        nonlocal search_calls
        search_calls+=1
        results=[{'url':'https://source.test/home','reference':'old-hit'}]
        if search_calls>1:results.append({'url':'https://source.test/report','reference':'recovered-provider-hit'})
        return {'status':'partial' if search_calls==1 else 'complete','query':'telescope','results':results}
    handler=partial(research_answer,search_handler=search,
        source_handler=partial(fetch_sources,session_factory=Sources),model_factory=Model)
    store,runner=runtime(tmp_path,handler,'research.answer')
    job=store.create_job('research.answer',{'query':'telescope','fetch_top':1,'source_follow_links':0})
    first=await runner.run(job['id'])
    assert first['status']=='partial' and first['summary']['answer_status']=='no_fetched_evidence'
    assert store.checkpoint(job['id'],'discovery_sources')['exhausted'] is True
    store.resume_job(job['id'])
    second=await runner.run(job['id'])
    assert calls==['https://source.test/home','https://source.test/report']
    assert second['summary']['evidence'][0]['discovery_reference']=='recovered-provider-hit'
    assert second['summary']['answer_status']=='grounded_output'


@pytest.mark.asyncio
async def test_post_model_budget_check_keeps_verified_claims_but_forces_partial(tmp_path,monkeypatch):
    original=discovery.controlled
    async def controlled(ctx,awaitable):
        generating=getattr(awaitable,'cr_code',None) and awaitable.cr_code.co_name=='generate_once'
        result=await original(ctx,awaitable)
        if generating:raise BudgetExceeded('time_budget')
        return result
    monkeypatch.setattr(discovery,'controlled',controlled)
    async def found(ctx):
        return {'status':'complete','query':'telescope','results':[{'url':'https://source.test/report','reference':'hit'}]}
    handler=partial(research_answer,search_handler=found,
        source_handler=partial(fetch_sources,session_factory=SourceSession),model_factory=Model)
    store,runner=runtime(tmp_path,handler,'research.answer')
    result=await runner.run(store.create_job('research.answer',{'query':'telescope','fetch_top':1})['id'])
    assert result['status']=='partial'
    assert result['summary']['answer_status']=='budget_exceeded'
    assert result['summary']['claims'] and result['summary']['exact_support_quotes_validated']
    assert 'part already checked' in result['summary']['limits']  # In the language of the question.
    assert 'no model conclusion' not in result['summary']['limits']


@pytest.mark.asyncio
async def test_resume_acquired_new_source_invalidates_finished_answer(tmp_path):
    class CountingModel(Model):
        calls=0
        cache_identity={'model_id':'fixture-model','revision':'v1'}
    attempts={}
    class Sources(SourceSession):
        async def collect(self,url):
            attempts[url]=attempts.get(url,0)+1
            if url.endswith('/later') and attempts[url]==1:raise httpx.ConnectTimeout('temporary fixture failure')
            return await super().collect(url)
    async def found(ctx):
        return {'status':'complete','query':'telescope','results':[
            {'url':'https://source.test/report','reference':'first'},
            {'url':'https://source.test/later','reference':'second'}]}
    handler=partial(research_answer,search_handler=found,
        source_handler=partial(fetch_sources,session_factory=Sources),model_factory=CountingModel)
    store,runner=runtime(tmp_path,handler,'research.answer')
    job=store.create_job('research.answer',{'query':'telescope','fetch_top':2,'source_follow_links':0})
    first=await runner.run(job['id'])
    assert first['status']=='partial' and CountingModel.calls==2
    store.resume_job(job['id'])
    second=await runner.run(job['id'])
    assert CountingModel.calls==4 and second['status']=='complete'
    assert len(second['summary']['evidence'])==2 and not second['summary']['answer_reused']
    assert attempts=={'https://source.test/report':1,'https://source.test/later':2}


@pytest.mark.asyncio
async def test_new_candidate_precedes_exhaustive_failed_source_retry_budget(tmp_path):
    calls=[];search_calls=0
    class Sources(SourceSession):
        async def collect(self,url):
            calls.append(url)
            if url.endswith('/unavailable'):raise httpx.ConnectTimeout('fixture old failure')
            return await super().collect(url)
    async def found(ctx):
        nonlocal search_calls
        search_calls+=1
        hits=[{'url':'https://source.test/unavailable','reference':'old'}]
        if search_calls>1:hits.append({'url':'https://source.test/report','reference':'new'})
        # The search output cap is independent of the per-run source attempts.
        return {'status':'partial','query':'telescope','results':hits}
    handler=partial(research_answer,search_handler=found,
        source_handler=partial(fetch_sources,session_factory=Sources),model_factory=Model)
    store,runner=runtime(tmp_path,handler,'research.answer')
    job=store.create_job('research.answer',{'query':'telescope','fetch_top':1,
        'source_attempt_limit':1,'source_follow_links':0})
    first=await runner.run(job['id'])
    assert first['summary']['answer_status']=='no_fetched_evidence'
    store.resume_job(job['id'])
    second=await runner.run(job['id'])
    assert calls==['https://source.test/unavailable','https://source.test/report']
    assert second['summary']['sources']['attempted_this_run']==1
    assert second['summary']['sources']['errors']==first['summary']['sources']['errors']
    assert second['summary']['answer_status']=='grounded_output' and second['status']=='partial'


@pytest.mark.asyncio
@pytest.mark.parametrize('route',['research','stored'])
async def test_registered_outer_budget_preserves_audited_progress(tmp_path,monkeypatch,route):
    import asyncio
    from research_crawler.core.sessions import budget_for
    from research_crawler.core.jobs import JobContext
    captured={}
    async def found(ctx):
        captured['context']=ctx
        return {'status':'complete','query':'telescope','results':[{'url':'https://source.test/report','reference':'hit'}]}
    async def generating(model,question,evidence,*,progress,**kwargs):
        progress.update(status='partial',model_used=True,answer='已核对的观测结果 [1]',
            claims=[{'text':'已核对的观测结果','citations':[1],
                     'supports':[{'citation':1,'quote':'The telescope observed a distant star in 2025.'}]}],
            exact_support_quotes_validated=True,citation_ids_validated=True,
            support_review={'status':'reviewed'},draft_output='retained fixture draft')
        budget_for(captured['context']).reason='request_budget'
        try:await asyncio.Event().wait()
        finally:captured['generation_cancel_settled']=True
    original_control=JobContext.check_control
    owner=asyncio.current_task()
    async def outer_first(ctx):
        # Force the independently scheduled outer owner to observe the shared
        # budget first. Production controlled() itself is never replaced.
        if budget_for(ctx).reason and asyncio.current_task() is not owner:return
        await original_control(ctx)
    monkeypatch.setattr(JobContext,'check_control',outer_first)
    store,runner=runtime(tmp_path,lambda ctx:None,'unused')
    if route=='research':
        monkeypatch.setattr(discovery,'generate_grounded_answer',generating)
        monkeypatch.setattr(discovery,'text_client',lambda *args:Model(None))
        async def research(ctx):
            return await research_answer(ctx,search_handler=found,
                source_handler=partial(fetch_sources,session_factory=SourceSession))
        monkeypatch.setattr(discovery,'research_answer',research)
        discovery.register(runner)
    else:
        from research_crawler.adapters import analysis
        monkeypatch.setattr(analysis,'generate_grounded_answer',generating)
        monkeypatch.setattr(analysis,'text_client',lambda *args:Model(None))
        monkeypatch.setattr(analysis.LocalSearch,'search',lambda *args:{'results':[{
            'reference':'record:fixture@hash','url':'https://source.test/report',
            'excerpt':'The telescope observed a distant star in 2025.'}]})
        original_stored=analysis.answer_model
        async def stored(ctx):
            captured['context']=ctx
            return await original_stored(ctx)
        monkeypatch.setattr(analysis,'answer_model',stored)
        analysis.register(runner)
    job=store.create_job('research.answer' if route=='research' else 'answer.model',
        {'query':'telescope','fetch_top':1,'evidence_selection':'lexical'})
    result=await runner.run(job['id'])
    assert captured['generation_cancel_settled']
    assert result['status']=='partial' and result['summary']['reason']=='request_budget'
    assert result['summary']['answer']=='已核对的观测结果 [1]'
    assert result['summary']['claims'] and result['summary']['evidence']
    assert result['summary']['exact_support_quotes_validated']
    assert '已核对的部分回答' in result['summary']['limits']
    assert store.checkpoint(job['id'],'discovery_answer' if route=='research' else 'model_answer') is None


@pytest.mark.asyncio
async def test_real_jobrunner_deadline_retains_settled_registered_answer_progress(tmp_path,monkeypatch):
    import asyncio
    from research_crawler.core.sessions import budget_for
    finished={}
    async def found(ctx):
        # Keep the separate network clock out of this test: the real outer
        # JobRunner asyncio.timeout(1) is the only expiration mechanism.
        budget_for(ctx).maximum_seconds=100
        return {'status':'complete','query':'telescope','results':[{'url':'https://source.test/report','reference':'hit'}]}
    async def generating(model,question,evidence,*,progress,**kwargs):
        progress.update(status='partial',model_used=True,answer='已核对结果 [1]',
            claims=[{'text':'已核对结果','citations':[1]}],
            citation_ids_validated=True,exact_support_quotes_validated=True)
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(.01)
            progress['generation_finally_settled']=True
            finished['cancelled_generation']=True
    monkeypatch.setattr(discovery,'generate_grounded_answer',generating)
    monkeypatch.setattr(discovery,'text_client',lambda *args:Model(None))
    async def research(ctx):
        return await research_answer(ctx,search_handler=found,
            source_handler=partial(fetch_sources,session_factory=SourceSession))
    monkeypatch.setattr(discovery,'research_answer',research)
    store,runner=runtime(tmp_path,lambda ctx:None,'unused')
    discovery.register(runner)
    job=store.create_job('research.answer',{'query':'telescope','fetch_top':1,
        'max_seconds':1,'evidence_selection':'lexical'})
    result=await runner.run(job['id'])
    assert finished['cancelled_generation']
    assert result['status']=='partial' and result['summary']['reason']=='time_budget'
    assert result['summary']['generation_finally_settled']
    assert result['summary']['answer']=='已核对结果 [1]' and result['summary']['claims']
    assert result['summary']['evidence'] and result['summary']['coverage_complete'] is False
    assert '已核对的部分回答' in result['summary']['limits']
    assert store.checkpoint(job['id'],'discovery_answer') is None
