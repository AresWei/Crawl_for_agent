"""Independent review regressions: no actual model or network calls."""
import json
from functools import partial

import pytest
import httpx

from research_crawler.adapters.discovery import fetch_sources, research_answer
from research_crawler.core.sessions import budget_for
from research_crawler.intelligence.model_types import ModelCompletion
from research_crawler.intelligence.model_types import LocalModelUnavailable
from test_remote_search import runtime, SourceSession, Model
from test_model_answers import runtime as local_runtime


async def found(context):
    return {'status':'complete','query':'telescope','results':[
        {'url':'https://source.test/report','reference':'search-fixture'}]}


@pytest.mark.asyncio
async def test_candidate_after_fetch_top_can_supply_missing_evidence(tmp_path):
    calls=[]
    async def two_hits(ctx):
        return {'status':'complete','query':'telescope','results':[
            {'url':'https://source.test/home','reference':'first'},
            {'url':'https://source.test/report','reference':'second'}]}
    class CandidateSession(SourceSession):
        async def collect(self,url):
            calls.append(url)
            if url.endswith('/home'):
                return '<p>General company navigation and services. Nothing here addresses the requested observation.</p>',url,200,{},'http'
            return await super().collect(url)
    handler=partial(research_answer,search_handler=two_hits,
        source_handler=partial(fetch_sources,session_factory=CandidateSession),model_factory=Model)
    store,runner=runtime(tmp_path,handler,'research.answer')
    result=await runner.run(store.create_job('research.answer',{'query':'telescope','fetch_top':1})['id'])
    assert calls==['https://source.test/home','https://source.test/report']
    assert result['summary']['evidence'][0]['discovery_reference']=='second'
    assert result['summary']['sources']['fetched']==2
    assert result['summary']['sources']['accepted_for_answer']==1


@pytest.mark.asyncio
async def test_full_evidence_cap_does_not_fetch_unneeded_child_and_exhaust_budget(tmp_path):
    calls = []
    class Linked(SourceSession):
        async def collect(self, url):
            calls.append(url)
            await budget_for(self.context).before_request()
            html, final, status, artifacts, mode = await super().collect(url)
            return html.replace('</body>','<a href="/telescope-more">telescope details</a></body>'), final,status,artifacts,mode
    handler=partial(research_answer, search_handler=found,
        source_handler=partial(fetch_sources,session_factory=Linked),model_factory=Model)
    store,runner=runtime(tmp_path,handler,'research.answer')
    result=await runner.run(store.create_job('research.answer',{'query':'telescope','fetch_top':1,'max_requests':1})['id'])
    assert len(calls) == 1, {'calls':calls,'summary':result['summary']}
    assert result['summary']['answer_status'] == 'grounded_output'


@pytest.mark.asyncio
async def test_invalid_support_review_preserves_draft_and_review_raw_response(tmp_path):
    class InvalidReview(Model):
        async def complete(self,messages,**kwargs):
            if kwargs.get('response_format',{}).get('json_schema',{}).get('name') == 'claim_support_review':
                return ModelCompletion('{"checks":[]}', 'fixture-review', {'completion_tokens':5},1,'stop')
            return await super().complete(messages,**kwargs)
    handler=partial(research_answer,search_handler=found,
        source_handler=partial(fetch_sources,session_factory=SourceSession),model_factory=InvalidReview)
    store,runner=runtime(tmp_path,handler,'research.answer')
    result=await runner.run(store.create_job('research.answer',{'query':'telescope'})['id'])
    summary=result['summary']
    assert result['status']=='partial' and summary['answer'] is None
    assert summary.get('rejected_model_output') or summary.get('draft_output'), summary
    assert summary.get('rejected_review_output') or summary.get('support_review',{}).get('raw_output'), summary


@pytest.mark.asyncio
@pytest.mark.parametrize('error',[LocalModelUnavailable('reviewer disconnected'),httpx.ReadError('review response interrupted')])
async def test_review_connection_failure_keeps_unpublished_draft(tmp_path,error):
    class DisconnectedReview(Model):
        async def complete(self,messages,**kwargs):
            if kwargs.get('response_format',{}).get('json_schema',{}).get('name') == 'claim_support_review':
                raise error
            return await super().complete(messages,**kwargs)
    handler=partial(research_answer,search_handler=found,
        source_handler=partial(fetch_sources,session_factory=SourceSession),model_factory=DisconnectedReview)
    store,runner=runtime(tmp_path,handler,'research.answer')
    result=await runner.run(store.create_job('research.answer',{'query':'telescope'})['id'])
    summary=result['summary']
    assert result['status']=='partial' and summary['answer'] is None
    assert summary['model_used'] and summary['draft_output']
    assert not summary['citation_ids_validated'] and not summary['claims']


@pytest.mark.asyncio
async def test_local_answer_abstention_stays_partial_and_resumable(tmp_path):
    store,runner,_=local_runtime(tmp_path,[{'claims':[],'insufficient':True,'limits':'The retrieved text does not answer this question.'}])
    job=store.create_job('answer.model',{'query':'telescope'})
    result=await runner.run(job['id'])
    assert result['status']=='partial', result['summary']
    assert not store.checkpoint(job['id'],'model_answer')['exhausted']


@pytest.mark.asyncio
async def test_full_source_resume_keeps_prior_errors_metadata_without_fetch(tmp_path):
    calls = []
    prior = {'evidence':[{'citation':1,'requested_url':'https://source.test/report'}],
        'errors':[{'url':'https://source.test/telescope-more','reason':'ConnectTimeout'}],
        'pages':[{'url':'https://source.test/report'}],
        'queue':[{'url':'https://source.test/report','reference':'fixture'},
                 {'url':'https://source.test/telescope-more','reference':'fixture','parent_reference':'fixture'}],
        'fetched':1,'requested':2,'accepted_for_answer':1,'source_scope':'response_html_excerpts'}
    class NeverFetch(SourceSession):
        async def collect(self,url):
            calls.append(url)
            raise AssertionError('A full evidence cap must not fetch another source')
    async def handler(ctx):
        await ctx.commit_page('discovery_sources',[],next_cursor=None,exhausted=False,
            metadata={'summary':prior})
        return await fetch_sources(ctx,await found(ctx),session_factory=NeverFetch)
    store,runner=runtime(tmp_path,handler,'research.answer')
    job=store.create_job('research.answer',{'query':'telescope','fetch_top':1})
    result=await runner.run(job['id'])
    summary=result['summary']
    assert calls == []
    assert summary['errors'] == prior['errors']
    assert summary['fetched'] == 1 and summary['source_scope'] == 'response_html_excerpts'
    assert summary['requested'] == 2 and summary['accepted_for_answer'] == 1
    assert not store.checkpoint(job['id'],'discovery_sources')['exhausted']


@pytest.mark.asyncio
async def test_valid_json_length_rejection_preserves_model_draft(tmp_path):
    outputs = []
    class LengthModel(Model):
        async def complete(self,messages,**kwargs):
            completed = await super().complete(messages,**kwargs)
            outputs.append(completed.text)
            return ModelCompletion(completed.text, completed.model, completed.usage,
                                   completed.latency_ms, 'length')
    handler=partial(research_answer,search_handler=found,
        source_handler=partial(fetch_sources,session_factory=SourceSession),model_factory=LengthModel)
    store,runner=runtime(tmp_path,handler,'research.answer')
    result=await runner.run(store.create_job('research.answer',{'query':'telescope'})['id'])
    assert result['status']=='partial' and result['summary']['answer'] is None
    assert result['summary']['finish_reason']=='length'
    assert len(outputs)==1  # Do not run support review or regenerate a truncated draft.
    assert (result['summary'].get('draft_output') or result['summary'].get('rejected_model_output')) == outputs[0]
