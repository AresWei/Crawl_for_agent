"""Per-attempt Research Crawler telemetry, without prompt or evidence logging."""
from contextlib import contextmanager
import asyncio
import re
import time


_STAGES = {
    'retrieval_query_plan': 'retrieval_plan',
    'evidence_answer': 'generation',
    'claim_support_review': 'review',
    'same_quote_claim_repair': 'repair',
}
_USAGE_KEYS = {
    'input_tokens', 'cached_input_tokens', 'output_tokens', 'reasoning_tokens',
    'prompt_tokens', 'completion_tokens', 'total_tokens',
    'cache_read_input_tokens', 'cache_creation_input_tokens',
}
_ID = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.:/@-]{0,159}')


def _identifier(value):
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


class ResearchMetrics:
    def __init__(self, backend, *, fixture=False):
        self.started = time.perf_counter()
        self.data = {
            'schema': 'research-attempt-v1',
            'stages': {},
            'model': {
                'selected_backend': backend,
                'execution': 'fixture' if fixture else 'configured_backend',
                'configured_model': None,
                'reasoning_effort': None,
                'calls': [],
                'cost_usd': None,
            },
            'reused_answer': False,
        }

    @contextmanager
    def stage(self, name, *, diagnostic=False):
        start = time.perf_counter()
        state = 'complete'
        try:
            yield
        except asyncio.CancelledError:
            state = 'cancelled'
            raise
        except Exception:
            state = 'failed'
            raise
        finally:
            # New measurement detail must not change the five-stage benchmark.
            bucket = self.data.setdefault('diagnostics', {}) if diagnostic else self.data['stages']
            bucket[name] = {
                'elapsed_ms': round((time.perf_counter() - start) * 1000, 3),
                'status': state,
            }

    def attach_model(self, client):
        identity = getattr(client, 'cache_identity', None)
        if isinstance(identity, dict):
            self.data['model']['configured_model'] = _identifier(identity.get('model_id'))
            self.data['model']['reasoning_effort'] = _identifier(identity.get('requested_reasoning_effort'))
        return MeteredModel(client, self.data['model']['calls'])

    def finish(self, *, reused=False):
        self.data['reused_answer'] = reused
        self.data['elapsed_ms_before_persist'] = round((time.perf_counter() - self.started) * 1000, 3)
        return self.data


class MeteredModel:
    def __init__(self, client, calls):
        self.client = client
        self.calls = calls

    def __getattr__(self, name):
        return getattr(self.client, name)

    async def complete(self, messages, **kwargs):
        spec = kwargs.get('response_format')
        schema = spec.get('json_schema') if isinstance(spec, dict) else None
        phase = _STAGES.get(schema.get('name'), 'other') if isinstance(schema, dict) else 'other'
        call = {'phase': phase, 'status': 'failed', 'served_model': None, 'usage': {}}
        self.calls.append(call)
        start = time.perf_counter()
        try:
            result = await self.client.complete(messages, **kwargs)
            call['status'] = 'returned'
            call['served_model'] = _identifier(getattr(result, 'served_model', None))
            usage = getattr(result, 'usage', None)
            if isinstance(usage, dict):
                call['usage'] = {k: v for k, v in usage.items()
                                 if k in _USAGE_KEYS and type(v) is int and v >= 0}
            return result
        except asyncio.CancelledError:
            call['status'] = 'cancelled'
            raise
        finally:
            call['elapsed_ms'] = round((time.perf_counter() - start) * 1000, 3)
