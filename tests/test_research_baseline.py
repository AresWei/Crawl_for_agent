"""Versioned, offline end-to-end research baseline; scripted answers, not a model benchmark."""
import asyncio
from collections import Counter
from functools import partial
import json
from pathlib import Path

import httpx
import pytest

from research_crawler.adapters.discovery import fetch_sources, research_answer
from research_crawler.core.jobs import JobContext, JobRunner
from research_crawler.core.store import Store
from research_crawler.intelligence.model_types import ModelCompletion
from test_remote_search import runtime


CASES = json.loads((Path(__file__).parent / 'fixtures' / 'research_baseline_v1.json').read_text(encoding='utf-8'))
ORIGIN = 'https://benchmark.invalid'


@pytest.mark.asyncio
@pytest.mark.parametrize('case', CASES, ids=[c['id'] for c in CASES])
async def test_research_baseline(tmp_path, case, record_property):
    await exercise_research_case(tmp_path, case, record_property)


async def exercise_research_case(tmp_path, case, record_property, *,
                                 interrupt_at_delivery=None, change_identity=False, review_fault=None):
    query = case.get('query', 'telescope')
    pages = {p['id']: p for p in case['sources']}
    requests = Counter()
    calls = []

    class Sources:
        def __init__(self, _context):
            pass

        async def collect(self, url):
            name = url.rsplit('/', 1)[1]
            requests[name] += 1
            page = pages[name]
            if page.get('unavailable'):
                raise httpx.ConnectTimeout('fixture unavailable')
            unrelated = ''.join(f'<p>Warehouse inventory section {i} lists shipping cartons and labels for storage.</p>'
                                for i in range(page.get('prefix_paragraphs', 0)))
            html = (f'<html><title>Telescope observation {name}</title><body><main>{unrelated}'
                    f'<p>{page["text"]}</p><p>This record is part of the evaluation archive.</p></main></body></html>')
            return html, url, 200, {}, 'http'

    async def search(_context):
        return {'status': 'complete', 'query': query, 'results': [
            {'url': f'{ORIGIN}/{name}', 'reference': f'fixture:{name}'} for name in pages]}

    class Model:
        cache_identity = {'model_id': 'scripted-baseline-v1', 'revision': 'fixture-v1'}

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
            if phase == 'claim_support_review':
                if calls.count(phase) == 1:
                    if review_fault == 'interrupt':
                        raise asyncio.CancelledError
                    if review_fault == 'disconnect':
                        raise httpx.ReadError('fixture review disconnected')
                    if review_fault == 'invalid':
                        return ModelCompletion('{"checks":[]}', 'fixture-review', {}, 0, 'stop')
                output = {'checks': [
                    {'claim': p['claim'], 'context_conflict': False, 'reason': 'Fixture verdict.',
                     'verdict': 'supported', 'assertion_checks': [
                        {'assertion': a['assertion'], 'support_ids': [0], 'reason': 'Fixture verdict.',
                         'verdict': 'supported'} for a in p['assertion_units']]}
                    for p in payload['claim_packets']]}
            else:
                assert phase == 'evidence_answer'
                assert payload['question'] == case['question']
                claims = []
                for rule in case['claims']:
                    source = next(s for s in payload['sources'] if s['url'] == f'{ORIGIN}/{rule["source"]}')
                    quote = pages[rule['source']]['text']
                    assert quote in source['excerpt']
                    claims.append({'text': rule['text'], 'citations': [source['id']],
                                   'supports': [{'citation': source['id'], 'quote': quote}]})
                output = {'claims': claims, 'insufficient': case['insufficient'],
                          'limits': 'The fixture does not prove the requested fact.' if case['insufficient'] else ''}
            return ModelCompletion(json.dumps(output), 'scripted-baseline-v1', {}, 0, 'stop')

    handler = partial(research_answer, search_handler=search,
                      source_handler=partial(fetch_sources, session_factory=Sources), model_factory=Model)
    store, runner = runtime(tmp_path, handler, 'research.answer')
    job = store.create_job('research.answer', {
        'query': query, 'question': case['question'], 'fetch_top': len(pages) if not case.get('resume') else 1,
        'evidence_selection': 'context' if any(p.get('prefix_paragraphs') for p in pages.values()) else 'lexical', 'source_follow_links': 0,
        'answer_backend': 'codex',
    })
    if review_fault is not None:
        if review_fault == 'interrupt':
            with pytest.raises(asyncio.CancelledError):
                await runner.run(job['id'])
            assert store.checkpoint(job['id'], 'discovery_answer') is None
            expected = 'interrupted'
        else:
            failed_review = await runner.run(job['id'])
            expected = 'partial'
            assert failed_review['summary']['claims'] == []
            assert failed_review['summary']['answer'] is None
            assert not failed_review['summary']['citation_ids_validated']
            assert not store.checkpoint(job['id'], 'discovery_answer')['metadata']['answer_completed']
        assert store.job(job['id'])['status'] == expected
        assert store.checkpoint(job['id'], 'discovery_validated_answer_v1') is None
        draft = store.checkpoint(job['id'], 'discovery_generation_draft_v1')
        assert draft['exhausted'] and draft['revision'] == 1
        assert len(json.loads(draft['metadata']['draft']['text'])['claims']) == len(case['claims'])
        assert calls == ['evidence_answer', 'claim_support_review']
        attempt_source_reads = requests.copy()
        paths = runner.paths
        store = Store(paths.database)
        runner = JobRunner(store, paths)
        runner.register('research.answer', handler)
        if change_identity:
            Model.cache_identity = {**Model.cache_identity, 'revision': 'fixture-v2'}
        store.resume_job(job['id'], expected_status=expected)
        final = await runner.run(job['id'])
        assert final['status'] == 'complete'
        assert final['summary']['citation_ids_validated']
        assert final['summary']['exact_support_quotes_validated']
        assert [item['text'] for item in final['summary']['claims']] == [rule['text'] for rule in case['claims']]
        metrics = final['summary']['research_metrics']
        phases = ['generation', 'review'] if change_identity else ['review']
        assert metrics['reused_generation'] is not change_identity
        assert [item['phase'] for item in metrics['model']['calls']] == phases
        assert len(calls) == (4 if change_identity else 3)
        assert requests == attempt_source_reads
        draft = store.checkpoint(job['id'], 'discovery_generation_draft_v1')
        assert draft['revision'] == (2 if change_identity else 1)
        return
    if interrupt_at_delivery is not None:
        commit = JobContext.commit_page

        async def interrupt(context, stream, *args, **kwargs):
            if stream == 'discovery_answer':
                raise asyncio.CancelledError
            return await commit(context, stream, *args, **kwargs)

        with interrupt_at_delivery.context() as patch:
            patch.setattr(JobContext, 'commit_page', interrupt)
            with pytest.raises(asyncio.CancelledError):
                await runner.run(job['id'])
        assert store.job(job['id'])['status'] == 'interrupted'
        assert store.checkpoint(job['id'], 'discovery_answer') is None
        stage = store.checkpoint(job['id'], 'discovery_validated_answer_v1')
        assert stage['exhausted'] and stage['revision'] == 1
        assert [claim['text'] for claim in stage['metadata']['answer_result']['claims']] == [
            rule['text'] for rule in case['claims']]
        assert calls == ['evidence_answer', 'claim_support_review']
        initial_requests = requests.copy()

        # A different runner and store inspect the same SQLite file.
        paths = runner.paths
        store = Store(paths.database)
        runner = JobRunner(store, paths)
        runner.register('research.answer', handler)
        if change_identity:
            Model.cache_identity = {**Model.cache_identity, 'revision': 'fixture-v2'}
        store.resume_job(job['id'], expected_status='interrupted')
        row = await runner.run(job['id'])
        assert row['status'] == 'complete'
        assert requests == initial_requests
        assert calls == ['evidence_answer', 'claim_support_review'] * (2 if change_identity else 1)
        output = row['summary']
        assert output['research_metrics']['reused_answer'] is not change_identity
        if not change_identity:
            assert output['research_metrics']['model']['calls'] == []
        assert output['answer'] == stage['metadata']['answer_result']['answer']
        final = store.checkpoint(job['id'], 'discovery_answer')
        assert final['revision'] == 1 and final['exhausted']
        stage = store.checkpoint(job['id'], 'discovery_validated_answer_v1')
        assert stage['revision'] == (2 if change_identity else 1)
        return
    row = await runner.run(job['id'])
    assert row['status'] == case['status'], (row.get('error'), row['summary'].get('answer_status'), row['summary'].get('validation_error'))
    output = row['summary']
    assert output['insufficient'] is case['insufficient']
    assert [c['text'] for c in output['claims']] == [c['text'] for c in case['claims']]
    sources = {s['citation']: s for s in output['evidence']}
    support = [s for c in output['claims'] for s in c['supports']]
    assert [sources[s['citation']]['url'].rsplit('/', 1)[1] for s in support] == case['expected_sources']
    exact = sum(s['quote'] in sources[s['citation']]['excerpt'] for s in support)
    assert exact == len(support)
    assert all(sources[s['citation']]['reference'].startswith('record:') for s in support)
    metrics = output['research_metrics']
    assert metrics['model']['execution'] == 'fixture'
    assert metrics['model']['configured_model'] == 'scripted-baseline-v1'
    assert metrics['model']['reasoning_effort'] is None
    assert metrics['model']['cost_usd'] is None
    assert set(metrics['stages']) == {'search', 'collection', 'model_setup', 'evidence_selection', 'grounding'}
    assert all(s['elapsed_ms'] >= 0 and s['status'] == 'complete' for s in metrics['stages'].values())
    phases = ['generation', 'review'] if support else ['generation']
    assert [c['phase'] for c in metrics['model']['calls']] == phases
    assert all(c['status'] == 'returned' and c['served_model'] is None for c in metrics['model']['calls'])
    if any(p.get('prefix_paragraphs') for p in pages.values()):
        assert len(output['evidence'][0]['excerpt']) > 10000
    report = {'fixture_id': case['id'], 'category': case.get('category'),
              'partition': case.get('partition'), 'exact_quotes': exact, 'quotes': len(support),
              'expected_claims': len(case['claims']), 'claims': len(output['claims']), 'initial': metrics}
    if case.get('resume'):
        count = len(calls)
        prior_requests = requests.copy()
        store.resume_job(job['id'])
        second = await runner.run(job['id'])
        assert second['status'] == 'partial'
        resumed = second['summary']['research_metrics']
        assert resumed['reused_answer'] and resumed['model']['calls'] == []
        assert len(calls) == count and requests == prior_requests
        assert second['summary']['answer'] == output['answer']
        report['resumed'] = resumed
    record_property('research_baseline', json.dumps(report, ensure_ascii=False))
