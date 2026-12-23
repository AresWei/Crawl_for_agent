import asyncio
from contextlib import AsyncExitStack
import hashlib
import json

import pytest

from test_search import runtime
from research_crawler.core.jobs import JobContext
from research_crawler.core.paths import AppPaths
from research_crawler.core.records import Record
from research_crawler.search.semantic import retrieve_semantic
from research_crawler.web.semantic_runtime import SemanticRuntime


def add_source(store, record):
    job = store.create_job('fixture.collect', {})
    store.transition(job['id'], 'running')
    store.commit_page(job['id'], 'fixture', [record], next_cursor=None, exhausted=True)
    store.transition(job['id'], 'complete')
    return job['id']


@pytest.fixture
def semantic_environment(tmp_path, monkeypatch):
    store, runner = runtime(tmp_path)
    runtime_dir = tmp_path / 'runtime'
    runtime_dir.mkdir(exist_ok=True)
    manifest = {'files': [{'path': 'fixture-model', 'sha256': 'fixture', 'bytes': 0}],
                'pooling': 'fixture', 'max_tokens': 128, 'dimensions': 2}
    (runtime_dir / 'semantic-model-manifest.json').write_text(json.dumps(manifest))
    calls = []

    async def encode(self, request, timeout=120):
        calls.append(request)
        coverage = [{'text_sha256': hashlib.sha256(text.encode()).hexdigest(),
            'input_characters': len(text), 'input_tokens': len(text), 'encoded_tokens': min(20, len(text)),
            'truncated': len(text) > 20, 'encoded_character_range': {'start': 0, 'end': min(20, len(text)),
                'unit': 'unicode_code_points', 'end_exclusive': True}} for text in request['texts']]
        query = request['query']
        query_coverage = {'text_sha256': hashlib.sha256(query.encode()).hexdigest(), 'input_characters': len(query),
            'input_tokens': len(query), 'encoded_tokens': len(query), 'truncated': False,
            'encoded_character_range': {'start': 0, 'end': len(query), 'unit': 'unicode_code_points', 'end_exclusive': True}}
        return {'embeddings': [[1., 0.] for _ in request['texts']], 'input_coverage': coverage,
                'query_embedding': [1., 0.], 'query_coverage': query_coverage,
                'embedding': {'fixture': True}, 'metrics': {}}

    monkeypatch.setattr(SemanticRuntime, 'arun', encode)
    return store, runner, calls


@pytest.mark.asyncio
async def test_semantic_version_scope_cache_and_exact_reference(tmp_path, semantic_environment):
    store, runner, calls = semantic_environment
    old = Record('web', 'page', 'one', 'https://example.test/old', {'text': 'Original evidence'}, observed_at='2026-01-01T00:00:00Z')
    source = add_source(store, old)
    add_source(store, Record('web', 'page', 'one', 'https://example.test/new', {'text': 'New evidence'}, observed_at='2026-01-02T00:00:00Z'))
    for origin in ('local_model', 'local_search', 'comment_analysis', 'derived_exports', 'local_creation', 'web_search'):
        add_source(store, Record(origin, 'result', origin, '', {'text': 'Generated claim'}))
    params = {'query': '查询', 'source_job_id': source}
    for iteration in range(2):
        job = store.create_job('search.semantic', params)
        result = await runner.run(job['id'])
        assert result['status'] == 'complete', result
        summary = result['summary']
        hit = summary['results'][0]
        assert hit['content_hash'] == old.content_hash and hit['source_job_id'] == source
        assert hit['excerpt'] == old.payload[hit['excerpt_field']][hit['excerpt_range']['start']:hit['excerpt_range']['end']]
        assert hit['encoded_source_range'] == hit['excerpt_range']
        assert summary['index']['available_records'] == 1
        assert summary['cache']['hits'] == iteration
        assert len(calls[-1]['texts']) == 1 - iteration
        assert calls[-1]['batch_size'] == 1 and calls[-1]['query'] == '查询'
    # A new globally latest version cannot hit the old-version cache key.
    job = store.create_job('search.semantic', {'query': '查询'})
    summary = (await runner.run(job['id']))['summary']
    assert summary['index']['available_records'] == 1
    assert summary['results'][0]['excerpt'] == 'New evidence'
    assert summary['cache']['misses'] == 1
    # A later textless version disappears from lexical indexing, but must not
    # erase the older source job from a specifically scoped semantic retrieval.
    add_source(store, Record('web', 'page', 'one', 'https://example.test/later', {'html': '<img>'}, observed_at='2026-01-03T00:00:00Z'))
    job = store.create_job('search.semantic', params)
    summary = (await runner.run(job['id']))['summary']
    assert summary['results'][0]['content_hash'] == old.content_hash
    manifest_path = tmp_path / 'runtime/semantic-model-manifest.json'
    manifest = json.loads(manifest_path.read_text())
    manifest['files'][0]['sha256'] = 'new-model-identity'
    manifest_path.write_text(json.dumps(manifest))
    job = store.create_job('search.semantic', params)
    summary = (await runner.run(job['id']))['summary']
    assert summary['cache']['misses'] == 1


@pytest.mark.asyncio
async def test_semantic_cap_truncation_and_lease_released_for_embedded_call(tmp_path, semantic_environment):
    store, _, _ = semantic_environment
    add_source(store, Record('web', 'page', 'long', '', {'text': '证据原文 ' * 60}))
    add_source(store, Record('web', 'page', 'other', '', {'text': '另一证据 ' * 60}))
    job = store.create_job('fixture', {})
    async with AsyncExitStack() as resources:
        context = JobContext(job['id'], {}, store, AppPaths(tmp_path), resources)
        params = {'query': '证据', 'max_records': 1, 'max_chunks': 1, 'chunk_chars': 80}
        first = await retrieve_semantic(context, params)
        second = await asyncio.wait_for(retrieve_semantic(context, params), 3)
        assert first['status'] == 'partial' and second['status'] == 'partial'
        assert 'chunk_limit_reached' in first['coverage_limits']
        assert 'record_limit_reached' in first['coverage_limits']
        assert 'document_embedding_token_truncation' in first['coverage_limits']
        assert first['results'][0]['encoded_source_range']['end'] == 20
        assert first['results'][0]['excerpt_range']['end'] == 80
        assert second['truncated_chunks'] == 1 and second['cache']['hits'] == 1


@pytest.mark.asyncio
async def test_semantic_worker_failure_never_becomes_literal_success(semantic_environment, monkeypatch):
    store, runner, _ = semantic_environment
    add_source(store, Record('web', 'page', 'one', '', {'text': 'matching phrase'}))
    async def fail(*args, **kwargs):
        raise RuntimeError('fixture unavailable model')
    monkeypatch.setattr(SemanticRuntime, 'arun', fail)
    job = store.create_job('search.semantic', {'query': 'matching phrase'})
    result = await runner.run(job['id'])
    assert result['status'] == 'failed'
    assert store.counts(job['id'])['records'] == 0
