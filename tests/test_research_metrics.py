import asyncio
import json

import pytest

from research_crawler.intelligence.model_types import ModelCompletion
from research_crawler.intelligence.research_metrics import ResearchMetrics


@pytest.mark.asyncio
async def test_receipt_records_reported_model_and_only_allowed_numeric_usage():
    class Client:
        cache_identity = {'model_id': 'requested-model', 'api_key': 'not-forwarded'}

        async def complete(self, *_args, **_kwargs):
            return ModelCompletion('private-answer', 'requested-model',
                                   {'input_tokens': 12, 'output_tokens': True, 'private': 'not-forwarded'},
                                   100, 'stop', served_model='provider-snapshot-1')

    metrics = ResearchMetrics('api')
    model = metrics.attach_model(Client())
    await model.complete([{'content': 'private-prompt'}],
                         response_format={'json_schema': {'name': 'evidence_answer'}})
    receipt = metrics.finish()['model']
    call = receipt['calls'][0]
    assert receipt['configured_model'] == 'requested-model'
    assert receipt['cost_usd'] is None and receipt['reasoning_effort'] is None
    assert call['served_model'] == 'provider-snapshot-1'
    assert call['usage'] == {'input_tokens': 12}
    assert call['status'] == 'returned' and call['phase'] == 'generation'
    assert 'private' not in json.dumps(receipt) and 'not-forwarded' not in json.dumps(receipt)


@pytest.mark.asyncio
async def test_failed_and_cancelled_calls_are_not_reported_as_returned():
    class Client:
        async def complete(self, reason, **_kwargs):
            raise reason

    metrics = ResearchMetrics('codex')
    model = metrics.attach_model(Client())
    with pytest.raises(RuntimeError), metrics.stage('evidence_selection'):
        await model.complete(RuntimeError('private-provider-error'))
    with pytest.raises(asyncio.CancelledError), metrics.stage('grounding'):
        await model.complete(asyncio.CancelledError())
    receipt = metrics.finish()
    assert [c['status'] for c in receipt['model']['calls']] == ['failed', 'cancelled']
    assert receipt['stages']['evidence_selection']['status'] == 'failed'
    assert receipt['stages']['grounding']['status'] == 'cancelled'
    assert 'private-provider-error' not in json.dumps(receipt)
