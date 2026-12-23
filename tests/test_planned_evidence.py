import asyncio
import json
from types import SimpleNamespace

import pytest

from research_crawler.core.jobs import BudgetExceeded, JobControl
from research_crawler.search.planned_evidence import enrich_planned_evidence


GROUPS = [['hydrate', 'session', 'default'], ['rotate_token', 'active', 'transaction'],
          ['flush_cache', 'rollback', 'deferred']]
QUESTION = 'hydrate 的会话默认行为是什么？活跃事务内 rotate_token 的条件是什么？flush_cache 的延迟回滚如何处理？'
QUERY = 'hydrate rotate_token flush_cache'


def fixture(tmp_path):
    originals, rows = [], []
    for index, group in enumerate(GROUPS):
        original = f'This source describes the lifecycle of component {index}, preserving its acquired version and provenance.'
        navigation = '\n'.join('[' + ' '.join(group) + '](https://menu.invalid/item)' for _ in range(20))
        prose = ('This section documents ' + ' '.join(group) + '. The condition applies only in the stated lifecycle '
                 'and should be read together with the rest of this explanatory paragraph, without inferring a broader guarantee.')
        text = original + '\n\n' + navigation + '\n\n' + ('An unrelated explanatory section supplies background. ' * 35) + '\n\n' + prose
        row = {'job_id': 'owned', 'record_key': f'r{index}', 'content_hash': f'v{index}',
               'source': 'web', 'kind': 'page', 'payload': {'markdown': text}}
        rows.append(row)
        # A newer same-key row is deliberately not the selected version.
        rows.append({**row, 'content_hash': 'newer', 'payload': {'markdown': 'Unrelated revised page'}})
        originals.append({'record_key': row['record_key'], 'content_hash': row['content_hash'],
            'citation': index + 1, 'url': f'https://source.test/{index}', 'observed_at': 'original-time',
            'reference': f"record:{row['record_key']}@{row['content_hash']}", 'excerpt': original,
            'excerpt_field': 'markdown', 'excerpt_range': {'start': 0, 'end': len(original)}, 'coverage': {}})
    checkpoints = {}
    class Store:
        def observations(self, job_id, **kwargs):
            assert job_id == 'owned' and kwargs == {'limit': 1000}
            return rows
    async def check_control():
        pass
    async def checkpoint(stream):
        return checkpoints.get(stream)
    async def commit(stream, records, **kwargs):
        assert not records
        revision = checkpoints.get(stream, {}).get('revision', 0)
        assert kwargs['expected_revision'] == revision
        result = {'revision': revision + 1, **kwargs}
        checkpoints[stream] = result
        return result
    context = SimpleNamespace(job_id='owned', paths=SimpleNamespace(root=tmp_path), store=Store(),
        params={}, check_control=check_control, checkpoint=checkpoint, commit_page=commit)
    class Model:
        cache_identity = {'model_id': 'mock-model', 'revision': 'one'}
        calls = 0
        async def complete(self, messages, **kwargs):
            self.calls += 1
            assert kwargs['max_tokens'] == 192 and kwargs['temperature'] == 0
            assert 'Unrelated revised page' not in json.dumps(messages)
            assert 'source.test' not in json.dumps(messages)
            assert json.loads(messages[1]['content']) == {'question': QUESTION, 'query': QUERY}
            return SimpleNamespace(text=json.dumps({'groups': GROUPS}), model='mock-model', usage={'completion_tokens': 30},
                                   latency_ms=1, finish_reason='stop')
    return context, Model(), {'evidence': originals}, rows, checkpoints


@pytest.mark.asyncio
async def test_each_condition_gets_prose_exact_version_not_navigation_and_resume_has_no_new_call(tmp_path):
    context, model, sources, rows, checkpoints = fixture(tmp_path)
    first = await enrich_planned_evidence(context, model, sources, QUESTION, QUERY)
    assert first['evidence'][:3] == sources['evidence']
    assert len(first['evidence']) == 6 and first['selection']['additional_passages'] == 3
    assert sum(len(item['excerpt']) for item in first['evidence']) <= 7500
    assert all(group['reason'] == 'novel_keyword_match' for group in first['selection']['groups'])
    assert first['selection']['semantic_support_proven'] is False
    for index, item in enumerate(first['evidence'][3:]):
        assert item['record_key'] == f'r{index}' and item['content_hash'] == f'v{index}'
        assert 'This section documents ' + ' '.join(GROUPS[index]) in item['excerpt']
        assert 'menu.invalid' not in item['excerpt']
        assert item['observed_at'] == 'original-time'
        row = next(row for row in rows if (row['record_key'], row['content_hash']) == (item['record_key'], item['content_hash']))
        span = item['excerpt_range']
        assert row['payload'][item['excerpt_field']][span['start']:span['end']] == item['excerpt']
    second = await enrich_planned_evidence(context, model, sources, QUESTION, QUERY)
    assert second == first and model.calls == 1
    assert checkpoints['discovery_query_plan']['metadata']['inputs']['source_versions'] == [['r0', 'v0'], ['r1', 'v1'], ['r2', 'v2']]
    model.cache_identity = {'model_id': 'mock-model', 'revision': 'two'}
    await enrich_planned_evidence(context, model, sources, QUESTION, QUERY)
    assert model.calls == 2


@pytest.mark.asyncio
async def test_committed_plan_survives_pause_without_repeating_completion(tmp_path):
    context, model, sources, rows, checkpoints = fixture(tmp_path)
    commit = context.commit_page
    async def pause_after_commit(stream, *args, **kwargs):
        result = await commit(stream, *args, **kwargs)
        if stream == 'discovery_query_plan':
            raise JobControl('pause')
        return result
    context.commit_page = pause_after_commit
    with pytest.raises(JobControl):
        await enrich_planned_evidence(context, model, sources, QUESTION, QUERY)
    assert model.calls == 1 and 'discovery_query_plan' in checkpoints
    context.commit_page = commit
    result = await enrich_planned_evidence(context, model, sources, QUESTION, QUERY)
    assert model.calls == 1 and len(result['evidence']) == 6


@pytest.mark.asyncio
async def test_codex_completion_marker_and_old_valid_json_recover_without_another_call(tmp_path):
    context,model,sources,rows,checkpoints=fixture(tmp_path)
    complete=model.complete
    async def cli_complete(*args,**kwargs):
        result=await complete(*args,**kwargs);result.finish_reason='completed';return result
    model.complete=cli_complete
    first=await enrich_planned_evidence(context,model,sources,QUESTION,QUERY)
    assert first['selection']['query_plan']['status']=='valid'
    plan=checkpoints['discovery_query_plan']['metadata']['plan']
    plan.update(status='invalid',groups=[],reason='invalid_or_truncated_query_plan')
    checkpoints.pop('discovery_planned_evidence')
    recovered=await enrich_planned_evidence(context,model,sources,QUESTION,QUERY)
    assert model.calls==1 and len(recovered['evidence'])==6
    assert recovered['selection']['query_plan']['completion_marker_revalidated']


@pytest.mark.asyncio
async def test_exact_version_or_span_mismatch_never_uses_model_or_newer_page(tmp_path):
    context, model, sources, rows, checkpoints = fixture(tmp_path)
    rows[:] = [row for row in rows if row['content_hash'] != 'v0']
    with pytest.raises(ValueError, match='Exact current-job'):
        await enrich_planned_evidence(context, model, sources, QUESTION, QUERY)
    assert model.calls == 0 and not checkpoints


@pytest.mark.asyncio
async def test_invalid_plan_is_cached_without_becoming_facts_or_retried(tmp_path):
    context, model, sources, rows, checkpoints = fixture(tmp_path)
    async def invalid(messages, **kwargs):
        model.calls += 1
        return SimpleNamespace(text='{"groups":[["The answer is true","added_fact"]]}', model='mock-model',
                               usage={}, latency_ms=1, finish_reason='stop')
    model.complete = invalid
    for _ in range(2):
        result = await enrich_planned_evidence(context, model, sources, QUESTION, QUERY)
        assert result['evidence'] == sources['evidence']
        assert result['selection']['reason'] == 'invalid_or_truncated_query_plan'
    assert model.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('error', [JobControl('cancel'), BudgetExceeded('time_budget')])
async def test_control_interrupts_pending_model_and_never_commits_a_plan(tmp_path, error):
    context, model, sources, rows, checkpoints = fixture(tmp_path)
    started, cancelled = asyncio.Event(), asyncio.Event()
    async def pending(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
    async def control():
        if started.is_set():
            raise error
    model.complete = pending
    context.check_control = control
    with pytest.raises(type(error)):
        await enrich_planned_evidence(context, model, sources, QUESTION, QUERY)
    assert cancelled.is_set() and not checkpoints
