"""Evidence recovery coverage with job-local SQLite, a fake provider and fake models."""
import asyncio
from functools import partial
import json

import pytest

from research_crawler.adapters.discovery import fetch_sources, research_answer
from research_crawler.core.jobs import JobRunner
from research_crawler.core.store import Store
from research_crawler.intelligence.model_types import ModelCompletion
from research_crawler.search.remote import search_web
from test_remote_search import Model as FixtureModel, SourceSession, provider, runtime


@pytest.mark.asyncio
@pytest.mark.parametrize('mode, fault', [
    ('lexical', None), ('context', None), ('planned', None),
    ('lexical', 'missing_observation'), ('planned', 'damaged_body'),
    ('context', 'damaged_selection'), ('planned', 'damaged_selection'),
    ('lexical', 'completed_without_evidence'), ('lexical', 'completed_unbound_quote'),
    ('lexical', 'completed_healthy'), ('lexical', 'wrong_citation_position'),
])
async def test_resume_validates_citation_sources_before_reuse(tmp_path, mode, fault):
    calls, requests = [], []
    completed = bool(fault and fault.startswith('completed_'))

    async def fake_provider(context, name, query):
        requests.append(name)
        return await provider(context, name, query)

    class Sources(SourceSession):
        async def collect(self, url):
            requests.append(url)
            return await super().collect(url)

    class Model(FixtureModel):
        cache_identity = {'model_id': 'fixture-model', 'revision': 'v1'}

        async def complete(self, messages, **kwargs):
            phase = kwargs['response_format']['json_schema']['name']
            calls.append(phase)
            if phase == 'retrieval_query_plan':
                return ModelCompletion(json.dumps({'groups': [['telescope', 'observed']]}),
                                       'fixture-model', {}, 1, 'stop')
            if phase == 'evidence_answer' and calls.count(phase) == 1 and not completed:
                raise asyncio.CancelledError
            return await super().complete(messages, **kwargs)

    handler = partial(research_answer, search_handler=partial(search_web, provider_fetch=fake_provider),
                      source_handler=partial(fetch_sources, session_factory=Sources), model_factory=Model)
    store, runner = runtime(tmp_path, handler, 'research.answer')
    job = store.create_job('research.answer', {'query': 'telescope', 'providers': ['bing_rss'],
                           'fetch_top': 1, 'answer_backend': 'codex', 'evidence_selection': mode})['id']
    if completed:
        first = await runner.run(job)
        assert first['status'] == 'complete' and first['summary']['claims']
    else:
        with pytest.raises(asyncio.CancelledError):
            await runner.run(job)

    stage = {'context': 'full_evidence', 'planned': 'discovery_planned_evidence'}.get(mode, 'discovery_sources')
    checkpoint = store.checkpoint(job, stage)
    assert checkpoint and checkpoint['exhausted']
    source, = store.checkpoint(job, 'discovery_sources')['metadata']['summary']['evidence']
    before = calls.copy()
    reopened = Store(runner.paths.database)

    with reopened.connection() as db:
        if fault == 'missing_observation':
            db.execute('DELETE FROM observations WHERE job_id=? AND record_key=? AND content_hash=?',
                       (job, source['record_key'], source['content_hash']))
            assert db.execute('SELECT 1 FROM record_versions WHERE record_key=? AND content_hash=?',
                              (source['record_key'], source['content_hash'])).fetchone()
        elif fault == 'damaged_body':
            db.execute("UPDATE record_versions SET payload_json='{}' WHERE record_key=? AND content_hash=?",
                       (source['record_key'], source['content_hash']))
        elif fault == 'damaged_selection' or completed or fault == 'wrong_citation_position':
            stream = 'discovery_answer' if completed else stage
            meta = store.checkpoint(job, stream)['metadata']
            if completed:
                # Simulate recovery between the final answer commit and the job status commit.
                db.execute("UPDATE jobs SET status='interrupted' WHERE id=?", (job,))
            if fault == 'completed_without_evidence':
                meta['summary']['evidence'] = []
            elif fault == 'completed_unbound_quote':
                item = meta['summary']['evidence'][0]
                original = item['excerpt']
                item['excerpt'] = 'This report describes the observation and its limits.'
                start = item['excerpt_range']['start'] + original.index(item['excerpt'])
                item['excerpt_range'].update(start=start, end=start+len(item['excerpt']))
            elif fault == 'damaged_selection':
                meta['summary']['evidence'][0]['excerpt'] = 'Wrong passage from a saved cache'
            elif fault == 'completed_healthy':
                meta['summary']['limits'] = 'A separate station counted exactly 79 rain gauges.'
            elif fault == 'wrong_citation_position':
                meta['summary']['evidence'][0]['citation'] = 2
            db.execute('UPDATE checkpoints SET metadata_json=? WHERE job_id=? AND stream=?',
                       (json.dumps(meta), job, stream))

    fresh = JobRunner(reopened, runner.paths)
    fresh.register('research.answer', handler)
    reopened.resume_job(job, expected_status='interrupted')
    resumed = await fresh.run(job)
    summary = resumed['summary']
    metrics = summary['research_metrics']
    assert 'evidence_integrity' not in metrics['stages']
    integrity = metrics['diagnostics']['evidence_integrity']
    assert integrity['elapsed_ms'] >= 0
    assert integrity['status'] == (
        'failed' if fault in {'missing_observation', 'damaged_body', 'completed_without_evidence',
                              'completed_unbound_quote', 'wrong_citation_position'} else 'complete')
    if mode == 'context':
        assert metrics['diagnostics']['selected_evidence_integrity']['status'] == (
            'failed' if fault == 'damaged_selection' else 'complete')
    assert requests == ['bing_rss', 'https://source.test/report']
    assert reopened.checkpoint(job, stage)['revision'] == checkpoint['revision']
    if fault is None:
        assert summary['answer_status'] == 'grounded_output', summary
        assert summary['exact_support_quotes_validated'] and summary['evidence'][0]['reference'] == source['reference']
        assert calls == before + ['evidence_answer', 'claim_support_review']
    elif fault == 'completed_healthy':
        assert resumed['status'] == 'complete', summary
        assert summary['answer'] == first['summary']['answer']
        assert summary['limits'] == ''
        assert summary['answer_reused'] and summary['answer_model_calls_this_run'] == 0
        assert calls == before
    else:
        assert resumed['status'] == 'partial', summary
        assert summary['answer_status'] == 'evidence_integrity_failed', summary
        assert summary['answer'] is None and not summary['claims'] and not summary['evidence']
        assert calls == before
