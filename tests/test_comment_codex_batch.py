import json

import pytest
from jsonschema import Draft202012Validator

from research_crawler.adapters.comment_reports import analyze_comments
from research_crawler.analysis.comments import unknown_labels
from research_crawler.intelligence.model_types import ModelCompletion
from test_comment_reports import runtime


def model_fixture(calls, transform=None):
    class Model:
        cache_identity = {'model_id': 'codex-chatgpt-default', 'provider': 'codex_chatgpt', 'api_key_used': False}
        def __init__(self, root):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def complete(self, messages, **kwargs):
            content = json.loads(messages[-1]['content'])
            calls.append(content)
            assert len(content['comments']) <= 3 and kwargs['max_tokens'] == 1024
            assert 'NEVER_EXPORT_THIS' not in json.dumps(messages)
            values = {}
            for item in content['comments']:
                labels = unknown_labels()
                labels['aspects'] = [{'label': 'content', 'quote': item['comment']}]
                values[item['id']] = labels
            if transform:
                transform(values, calls)
            Draft202012Validator(kwargs['response_format']['json_schema']['schema']).validate(values)
            return ModelCompletion(json.dumps(values, ensure_ascii=False), 'codex-chatgpt-default',
                {'prompt_tokens': 30, 'completion_tokens': 70, 'total_tokens': 100, 'account_quota_used': True}, 10, 'completed')
    return Model


def attach(runner, model):
    async def handler(context):
        return await analyze_comments(context, model_factory=model)
    runner.handlers['comments.analyze'] = handler


def job_params(source, records):
    return {'source_job_id': source['id'], 'record_keys': [item.key for item in records], 'answer_backend': 'codex'}


@pytest.mark.asyncio
async def test_thirteen_frozen_comments_use_five_calls_with_per_item_provenance_and_usage_once(tmp_path):
    texts = tuple(f'这是第{index}条作品内容的独立描述。' for index in range(13))
    store, runner, source, records, _ = runtime(tmp_path, texts=texts, source_status='complete')
    calls = []
    attach(runner, model_fixture(calls))
    job = store.create_job('comments.analyze', job_params(source, records))
    result = await runner.run(job['id'])
    assert result['status'] == 'complete' and len(calls) == 5
    assert [len(call['comments']) for call in calls] == [3, 3, 3, 3, 1]
    annotations = store.observations(job['id'])
    assert len(annotations) == 13
    for row in annotations:
        payload = row['payload']
        evidence = payload['evidence']
        assert payload['method_version'] == 'comments-2026-11-06.2'
        assert payload['answer_backend'] == 'codex' and payload['network_required']
        assert not payload['api_key_used'] and payload['interpretation_not_fact']
        source_record = next(record for record in records if record.key == evidence['record_key'])
        assert evidence['content_hash'] == source_record.content_hash
        assert payload['labels']['aspects'][0]['quote'] == evidence['text']
        assert payload['batch_provenance']['source_content_hash'] == evidence['content_hash']
        receipt = store.checkpoint(job['id'], payload['batch_provenance']['checkpoint'])['metadata']['receipt']
        assert receipt['identity']['provider'] == 'codex_chatgpt'
    assert sum(row['payload']['usage'].get('total_tokens', 0) for row in annotations) == 500
    assert sum(row['payload']['latency_ms'] for row in annotations) == 50


@pytest.mark.asyncio
async def test_cross_comment_quote_rejected_and_explicit_resume_retries_only_invalid_comment(tmp_path):
    store, runner, source, records, _ = runtime(tmp_path, texts=('第一段叙事。', '另一个人物经历。', '不同主题场景。'), source_status='complete')
    calls = []
    def wrong_quote(values, all_calls):
        if len(all_calls) == 1:
            values['c1']['aspects'][0]['quote'] = '第一段叙事。'
    attach(runner, model_fixture(calls, wrong_quote))
    job = store.create_job('comments.analyze', job_params(source, records))
    first = await runner.run(job['id'])
    assert first['status'] == 'partial'
    assert first['summary']['counts']['valid_annotations'] == 2
    assert store.checkpoint(job['id'], 'comments.analyze')['cursor']['retry_indices'] == [1]
    store.transition(job['id'], 'pending')
    second = await runner.run(job['id'])
    assert second['status'] == 'complete' and len(calls) == 2
    assert calls[1]['comments'] == [{'id': 'c1', 'comment': '另一个人物经历。'}]
    assert store.counts(job['id'])['records'] == 3


@pytest.mark.asyncio
async def test_pause_after_saved_batch_response_resumes_without_second_cli_call(tmp_path):
    store, runner, source, records, _ = runtime(tmp_path, source_status='complete')
    calls = []
    attach(runner, model_fixture(calls))
    job = store.create_job('comments.analyze', job_params(source, records))
    commit = store.commit_page
    paused = False
    def pause(*args, **kwargs):
        nonlocal paused
        result = commit(*args, **kwargs)
        if args[0] == job['id'] and args[1].startswith('comments.batch:') and not paused:
            paused = True
            store.request_action(job['id'], 'pause')
        return result
    store.commit_page = pause
    assert (await runner.run(job['id']))['status'] == 'paused'
    assert len(calls) == 1 and store.counts(job['id'])['records'] == 0
    store.transition(job['id'], 'pending')
    assert (await runner.run(job['id']))['status'] == 'complete'
    assert len(calls) == 1 and store.counts(job['id'])['records'] == 3


@pytest.mark.asyncio
async def test_skipped_credentials_never_enter_codex_batch_and_backend_is_pinned(tmp_path):
    store, runner, source, records, _ = runtime(tmp_path, texts=('作品信息。', 'Cookie: PRIVATE_SECRET'), source_status='complete')
    calls = []
    attach(runner, model_fixture(calls))
    job = store.create_job('comments.analyze', job_params(source, records))
    assert (await runner.run(job['id']))['status'] == 'partial'
    assert len(calls) == 1 and len(calls[0]['comments']) == 1
    assert 'PRIVATE_SECRET' not in json.dumps(calls)
    # Explicit backend changes cannot resume into a different transport.
    async def changed(context):
        context.params = {**context.params, 'answer_backend': 'local'}
        return await analyze_comments(context, model_factory=model_fixture(calls))
    runner.handlers['comments.analyze'] = changed
    store.transition(job['id'], 'pending')
    assert (await runner.run(job['id']))['status'] == 'failed'
    assert len(calls) == 1
