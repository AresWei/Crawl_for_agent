"""Behaviour that replaced the removed local model, image generation, vision and word cloud."""
import json

import pytest

from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.records import Record
from research_crawler.core.store import Store
from research_crawler.intelligence.model_types import ModelUnavailable
from research_crawler.intelligence.text_client import text_client
from research_crawler.service import build_runner


def store_for(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    return Store(paths.database), paths


def test_removed_handlers_are_not_registered(tmp_path):
    store, paths = store_for(tmp_path)
    runner, modules = build_runner(store, paths)
    for kind in ("creation.generate", "creation.edit", "media.vision", "comments.wordcloud"):
        assert kind not in runner.handlers
    for kind in ("web.collect", "platform.collect", "research.answer", "answer.model",
                 "comments.analyze", "export.records", "export.remote", "media.ocr", "media.transcribe"):
        assert kind in runner.handlers
    assert all(module["status"] == "registered" for module in modules.values())


@pytest.mark.parametrize("kind", ["answer.model", "research.answer"])
def test_new_jobs_cannot_select_the_removed_local_model(tmp_path, kind):
    store, _ = store_for(tmp_path)
    with pytest.raises(ValueError, match="local model was removed"):
        store.create_job(kind, {"query": "q", "question": "q?", "answer_backend": "local"})
    assert store.create_job(kind, {"query": "q", "question": "q?"})["params"]["answer_backend"] == "codex"


def test_legacy_local_jobs_end_as_unavailable_instead_of_switching_backend(tmp_path):
    with pytest.raises(ModelUnavailable):
        text_client(tmp_path, "local")


def test_comment_analysis_spends_quota_only_when_a_backend_is_chosen(tmp_path):
    store, _ = store_for(tmp_path)
    plain = store.create_job("comments.analyze", {"source_job_id": "a" * 32})
    chosen = store.create_job("comments.analyze", {"source_job_id": "a" * 32, "answer_backend": "codex"})
    assert plain["params"]["mode"] == "rules"
    assert chosen["params"]["mode"] == "local_model" and chosen["params"]["answer_backend"] == "codex"
    with pytest.raises(ValueError, match='explicit answer_backend=codex'):
        store.create_job('comments.analyze', {'source_job_id': 'a' * 32, 'mode': 'local_model'})


@pytest.mark.asyncio
@pytest.mark.parametrize('kind,stream', [
    ('answer.model', 'model_answer'), ('research.answer', 'discovery_answer'),
    ('comments.analyze', 'comments.analyze')])
@pytest.mark.parametrize('backend', [None, 'local'])
@pytest.mark.parametrize('saved_checkpoint', [False, True])
async def test_legacy_resume_stops_before_handler_and_preserves_evidence(tmp_path, kind, stream, backend, saved_checkpoint):
    store, paths = store_for(tmp_path)
    job = store.create_job(kind, {'query': 'fixture', 'answer_backend': 'codex'})
    store.transition(job['id'], 'running')
    previous = {'answer': 'Previously saved evidence', 'model_used': True}
    if saved_checkpoint:
        store.commit_page(job['id'], stream,
            [Record('fixture', 'page', 'old', 'https://example.test/', {'text': 'Saved source'})],
            next_cursor=None, exhausted=True, metadata={'summary': {'status': 'complete', **previous}})
    store.transition(job['id'], 'partial', summary=previous)
    legacy = {'query': 'fixture'}
    if backend is not None:
        legacy['answer_backend'] = backend
    with store.connection() as db:
        db.execute('UPDATE jobs SET params_json=? WHERE id=?', (json.dumps(legacy), job['id']))
    checkpoint = store.checkpoint(job['id'], stream)
    records = store.workbench_records(job['id'], 0, 10)
    runner = JobRunner(store, paths)
    async def forbidden(context):
        pytest.fail('A removed backend must stop before retrieval, checkpoint reuse or model construction')
    runner.register(kind, forbidden)
    store.resume_job(job['id'])
    result = await runner.run(job['id'])
    assert result['status'] == 'partial' and result['error'] is None
    assert result['params'] == legacy
    summary = result['summary']
    assert summary['reason'] == summary['answer_status'] == 'backend_unavailable'
    assert summary['answer'] == previous['answer'] and summary['retained_previous_result']
    assert not summary['model_used_this_run'] and not summary['account_quota_used'] and not summary['api_key_used']
    assert store.checkpoint(job['id'], stream) == checkpoint
    assert store.workbench_records(job['id'], 0, 10) == records


@pytest.mark.asyncio
@pytest.mark.parametrize('kind,params', [
    ('comments.analyze', {'mode': 'rules'}),
    ('comments.analyze', {'mode': 'rules', 'answer_backend': 'local'}),
    ('comments.analyze', {'answer_backend': 'codex'}),
    ('answer.model', {'answer_backend': 'codex'}),
    ('research.answer', {'answer_backend': 'api', 'api_profile': 'fixture'})])
async def test_retained_backends_and_legacy_rules_reach_their_handler(tmp_path, kind, params):
    store, paths = store_for(tmp_path)
    job = store.create_job(kind, {'query': 'fixture', 'answer_backend': 'codex'})
    store.transition(job['id'], 'running')
    store.transition(job['id'], 'partial')
    with store.connection() as db:
        db.execute('UPDATE jobs SET params_json=? WHERE id=?', (json.dumps(params), job['id']))
    calls = []
    async def fixture(context):
        calls.append(context.params)
        return {'status': 'complete', 'fixture_only': True}
    runner = JobRunner(store, paths)
    runner.register(kind, fixture)
    store.resume_job(job['id'])
    assert (await runner.run(job['id']))['status'] == 'complete'
    assert calls == [params]
