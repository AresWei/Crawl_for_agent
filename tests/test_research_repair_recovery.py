"""Offline mixed-verdict recovery at the first optional repair await."""
import asyncio
from functools import partial
import json

import httpx
import pytest

from research_crawler.adapters.discovery import fetch_sources, research_answer
from research_crawler.core.jobs import JobRunner
from research_crawler.core.store import Store
from research_crawler.intelligence.model_types import ModelCompletion
from research_crawler.search.remote import search_web
from test_grounded_answer_repair import checks
from test_remote_search import SourceSession, provider, runtime


OBSERVATION = 'The telescope observed a distant star in 2025.'
LIMITS = 'This report describes the observation and its limits.'
UNSUPPORTED = 'The telescope confirmed a new planet.'
DRAFT = {
    'claims': [
        {'text': OBSERVATION, 'citations': [1], 'supports': [{'citation': 1, 'quote': OBSERVATION}]},
        {'text': UNSUPPORTED, 'citations': [1], 'supports': [{'citation': 1, 'quote': LIMITS}]},
    ],
    'insufficient': False, 'limits': '',
}
INITIAL = 'discovery_initial_review_v1'
GENERATE, REVIEW, REPAIR = 'evidence_answer', 'claim_support_review', 'same_quote_claim_repair'


def assert_published(summary, *, corrected):
    expected = [OBSERVATION, LIMITS] if corrected else [OBSERVATION]
    assert [claim['text'] for claim in summary['claims']] == expected
    assert summary['answer'] == '\n\n'.join(text + ' [1]' for text in expected)
    assert summary['citation_ids_validated'] and summary['exact_support_quotes_validated']
    coverage = summary['evidence_coverage']
    published = coverage['published_assertions']
    assert published['count'] == published['located'] == len(expected)
    assert coverage['answer_completeness']['key_point_coverage'] is None
    for row in published['items']:
        locator, = row['locators']
        assert locator['reference'] == summary['evidence'][0]['reference']
        expected_quote, = summary['claims'][row['claim_index']]['supports']
        assert locator['range'] == expected_quote['quote_range_in_source']
    assert summary['support_review']['rejected'][0]['claim']['text'] == UNSUPPORTED
    if corrected:
        support, = summary['claims'][1]['supports']
        assert (support['citation'], support['quote']) == (1, LIMITS)


@pytest.mark.asyncio
@pytest.mark.parametrize('fault, change_identity, reject_revision', [
    pytest.param('cancel', False, False, id='interrupted-repair'),
    pytest.param('disconnect', False, False, id='disconnected-repair'),
    pytest.param('cancel', True, False, id='new-model-restarts-generation'),
    pytest.param('disconnect', False, True, id='second-rejection-is-terminal'),
])
async def test_repair_recovery_after_initial_review(tmp_path, fault, change_identity, reject_revision):
    requests, calls, repair_checkpoints = [], [], []

    async def search_fixture(context, name, query):
        requests.append(name)
        return await provider(context, name, query)

    class Sources(SourceSession):
        async def collect(self, url):
            requests.append(url)
            return await super().collect(url)

    class Model:
        cache_identity = {'model_id': 'scripted-repair', 'revision': 'v1'}

        def __init__(self, _root):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def complete(self, messages, *, response_format, **_kwargs):
            phase = response_format['json_schema']['name']
            calls.append(phase)
            payload = json.loads(messages[-1]['content'])
            if phase == GENERATE:
                output = DRAFT
            elif phase == REVIEW:
                packets = payload['claim_packets']
                texts = [p['text'] for p in packets]
                if texts == [OBSERVATION, UNSUPPORTED]:
                    output = checks(packets, reject=[1])
                else:
                    assert texts == [LIMITS]
                    output = checks(packets, reject=[0] if reject_revision else [])
            else:
                assert phase == REPAIR
                rejected, = payload['rejected_claims']
                assert rejected['claim'] == UNSUPPORTED
                assert [s['quote'] for s in rejected['selected_supports']] == [LIMITS]
                # A fresh connection must see the verdict *before* this await fails.
                repair_checkpoints.append(Store(paths.database).checkpoint(job_id, INITIAL))
                if len(repair_checkpoints) == 1:
                    if fault == 'cancel':
                        raise asyncio.CancelledError
                    raise httpx.ReadError('fixture disconnected during repair')
                output = {'repairs': [{'rejected_index': 0, 'text': LIMITS}]}
            return ModelCompletion(json.dumps(output), 'scripted-repair', {}, 1, 'stop')

    handler = partial(research_answer, search_handler=partial(search_web, provider_fetch=search_fixture),
                      source_handler=partial(fetch_sources, session_factory=Sources), model_factory=Model)
    store, runner = runtime(tmp_path, handler, 'research.answer')
    paths = runner.paths
    job_id = store.create_job('research.answer', {
        'query': 'telescope', 'providers': ['bing_rss'], 'limit': 1, 'fetch_top': 1,
        'evidence_selection': 'lexical', 'answer_backend': 'codex',
    })['id']

    async def reopen_and_resume(status):
        reopened = Store(paths.database)
        fresh = JobRunner(reopened, paths)
        fresh.register('research.answer', handler)
        reopened.resume_job(job_id, expected_status=status)
        return await fresh.run(job_id)

    if fault == 'cancel':
        with pytest.raises(asyncio.CancelledError):
            await runner.run(job_id)
        expected_status = 'interrupted'
        assert store.checkpoint(job_id, 'discovery_answer') is None
    else:
        first = await runner.run(job_id)
        expected_status = 'partial'
        assert_published(first['summary'], corrected=False)
        assert first['summary']['claim_repair']['error_type'] == 'ReadError'
        assert not store.checkpoint(job_id, 'discovery_answer')['metadata']['answer_completed']

    assert store.job(job_id)['status'] == expected_status
    assert store.checkpoint(job_id, 'discovery_validated_answer_v1') is None
    assert calls == [GENERATE, REVIEW, REPAIR]
    assert repair_checkpoints[0]['exhausted'] and repair_checkpoints[0]['revision'] == 1
    assert requests == ['bing_rss', 'https://source.test/report']

    if change_identity:
        Model.cache_identity = {**Model.cache_identity, 'revision': 'v2'}
    resumed = await reopen_and_resume(expected_status)
    assert resumed['status'] == 'partial', resumed
    summary = resumed['summary']
    assert_published(summary, corrected=not reject_revision)
    assert summary['claim_repair']['status'] == ('not_repaired' if reject_revision else 'repaired')
    metrics = summary['research_metrics']
    assert metrics['reused_generation'] is not change_identity
    assert metrics['reused_initial_review'] is not change_identity
    assert calls[3:] == ([GENERATE, REVIEW] if change_identity else []) + [REPAIR, REVIEW]
    assert [c['phase'] for c in metrics['model']['calls']] == (
        (['generation', 'review'] if change_identity else []) + ['repair', 'review'])
    assert repair_checkpoints[1]['revision'] == (2 if change_identity else 1)

    # A completed decision, including a second rejection, is not a transient failure.
    completed_calls = calls.copy()
    replay = await reopen_and_resume('partial')
    assert replay['status'] == 'partial'
    assert_published(replay['summary'], corrected=not reject_revision)
    assert replay['summary']['research_metrics']['reused_answer']
    assert calls == completed_calls
    assert requests == ['bing_rss', 'https://source.test/report']
