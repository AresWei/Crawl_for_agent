import asyncio
from datetime import datetime, timezone
import time
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from research_crawler.web.dispatch import DispatchMemoryPressure, DispatchPolicy, retry_after_seconds
from test_web import runtime


def test_title_prefixed_fragment_preserves_body_without_counting_metadata_or_shells():
    from research_crawler.web.runtime import http_source_adequacy

    text = 'Retained local HTTP source evidence for bounded dispatch.'
    fragment = '<html><title>Source after backoff</title><article><p>' + text + '</p></article></html>'
    result = http_source_adequacy(fragment, 'https://fixture.test/article', {})
    assert result['sufficient'] is True
    assert result['body_characters'] == len(text)
    assert result['missing_requested'] == [] and result['browser_needed'] is False
    for document in (
        '<html><title>Metadata is not body evidence</title><meta name="description" content="A source"></html>',
        '<html><title>Shell</title><article>Loading...</article><script>fetch("/content")</script></html>',
        '<html><title>Hidden</title><article hidden>Hidden source text</article></html>',
    ):
        assert http_source_adequacy(document, 'https://fixture.test/article', {})['sufficient'] is False
    missing = http_source_adequacy(fragment, 'https://fixture.test/article', {'css_selector': '.absent'})
    assert missing['sufficient'] is False and missing['missing_requested'] == ['css_selector']


@pytest.mark.asyncio
async def test_host_serialization_global_overlap_and_delay():
    policy = DispatchPolicy({'dispatch': {'base_delay': [.03, .03]}})
    active, peak, hosts, starts = 0, 0, {}, []

    async def operation(host):
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        hosts[host] = hosts.get(host, 0) + 1
        assert hosts[host] == 1
        starts.append((host, time.monotonic()))
        await asyncio.sleep(.01)
        hosts[host] -= 1
        active -= 1
        return host

    results = await asyncio.gather(*[policy.run(f'https://{host}/{i}', lambda h=host: operation(h))
                                     for i, host in enumerate(['one.test', 'one.test', 'two.test'])])
    assert results == ['one.test', 'one.test', 'two.test']
    assert peak == policy.stats()['peak_active'] == 2
    one = [stamp for host, stamp in starts if host == 'one.test']
    assert one[1] - one[0] >= .025
    assert policy.stats()['active'] == 0


@pytest.mark.asyncio
async def test_memory_hysteresis_timeout_and_control():
    samples = iter([96, 88, 84])
    policy = DispatchPolicy({'dispatch': {'mode': 'memory_adaptive', 'check_interval': .01}}, memory_reader=lambda: next(samples))
    assert await policy.capacity() == 2
    assert policy.stats()['memory_pressure_events'] == 1
    assert policy.stats()['memory_wait_seconds'] >= .015
    blocked = DispatchPolicy({'dispatch': {'mode': 'memory_adaptive', 'memory_wait_timeout': .02, 'check_interval': .01}}, memory_reader=lambda: 96)
    with pytest.raises(DispatchMemoryPressure):
        await blocked.capacity()
    assert blocked.stats()['started'] == 0

    class Context:
        async def check_control(self):
            raise asyncio.CancelledError()
    blocked.context = Context()
    with pytest.raises(asyncio.CancelledError):
        await blocked.capacity()


def error(status, **headers):
    response = httpx.Response(status, headers=headers, request=httpx.Request('GET', 'https://one.test/'))
    return httpx.HTTPStatusError('fixture', request=response.request, response=response)


@pytest.mark.asyncio
async def test_retry_bound_retry_after_and_idempotency():
    attempts = []
    async def operation():
        attempts.append(time.monotonic())
        if len(attempts) == 1:
            raise error(429, **{'Retry-After': '.04'})
        return 'source'
    policy = DispatchPolicy({'dispatch': {'max_retries': 2, 'max_delay': .04}})
    assert await policy.run('https://one.test/', operation, retry_allowed=True) == 'source'
    assert len(attempts) == 2 and attempts[1] - attempts[0] >= .035
    assert policy.stats()['retries'] == 1

    for method, status, headers in [('POST', 429, {}), ('GET', 403, {}), ('GET', 503, {}),
                                    ('GET', 429, {'cf-mitigated':'challenge'})]:
        calls = []
        async def forbidden():
            calls.append(1)
            raise error(status, **headers)
        fresh = DispatchPolicy({'dispatch': {'max_retries': 2, 'max_delay': .01}})
        with pytest.raises(httpx.HTTPStatusError):
            await fresh.run('https://one.test/', forbidden, method=method, retry_allowed=True)
        assert len(calls) == 1

    calls = []
    async def unavailable():
        calls.append(1)
        raise error(502)
    limited = DispatchPolicy({'dispatch': {'max_retries': 2, 'max_delay': .01}})
    with pytest.raises(httpx.HTTPStatusError):
        await limited.run('https://one.test/', unavailable, retry_allowed=True)
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_retry_after_above_bound_is_not_shortened_and_wait_cancels():
    policy = DispatchPolicy({'dispatch': {'max_retries': 2, 'max_delay': .01}})
    async def denied():
        raise error(429, **{'Retry-After': '60'})
    with pytest.raises(httpx.HTTPStatusError):
        await policy.run('https://one.test/a', denied, retry_allowed=True)
    called = []
    async def next_page():
        called.append(1)
    task = asyncio.create_task(policy.run('https://one.test/b', next_page))
    await asyncio.sleep(.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert called == []
    assert policy.stats()['retry_after_exceeds_limit'] == 1
    assert policy.stats()['active'] == 0
    resumed = DispatchPolicy({})
    resumed.restore_state(policy.checkpoint_state())
    resumed_task = asyncio.create_task(resumed.run('https://one.test/c', next_page))
    await asyncio.sleep(.02)
    resumed_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await resumed_task
    assert called == []


@pytest.mark.asyncio
async def test_cancel_inflight_releases_slots_without_owning_frontier():
    policy = DispatchPolicy({})
    entered = asyncio.Event()
    pending = {'url': 'https://one.test/', 'depth': 0}
    async def operation():
        entered.set()
        await asyncio.Event().wait()
    task = asyncio.create_task(policy.run(pending, operation))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert pending == {'url':'https://one.test/','depth':0}
    assert await policy.run(pending, lambda: asyncio.sleep(0, result='resumed')) == 'resumed'
    assert policy.stats()['cancelled'] == 1


def test_dispatch_configs_are_first_match_data_only_and_bounded():
    policy = DispatchPolicy({'dispatch': {'url_configs': [
        {'pattern': ['https://*.test/*', '*article*'], 'match_mode':'and', 'options': {'max_retries': 1}},
        {'pattern': '*', 'options': {'max_retries': 0}}]}})
    assert policy.select_config('https://one.test/article')['max_retries'] == 1
    assert policy.select_config('https://one.test/page')['max_retries'] == 0
    assert DispatchPolicy({'dispatch': {'url_configs': []}}).select_config('https://one.test/') is None
    for spec in [{'max_retries': 6}, {'base_delay': [2, 1]}, {'max_delay': float('nan')},
                 {'retry_statuses': [403]}, {'url_configs': [{'pattern':'*','options': {'http_method': 'POST'}}]}]:
        with pytest.raises(ValueError):
            DispatchPolicy({'dispatch': spec})
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert retry_after_seconds('Thu, 01 Jan 2026 00:00:05 GMT', now=now) == 5
    assert retry_after_seconds('nonsense') is None


@pytest.fixture
def retry_site():
    calls = {}
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls[self.path] = calls.get(self.path, 0) + 1
            code = 429 if self.path == '/embargo' else 502 if self.path == '/retry' and calls[self.path] == 1 else 403 if self.path == '/denied' else 200
            body = b'<html><title>Source after backoff</title><article><p>Retained local HTTP source evidence for bounded dispatch.</p></article></html>'
            self.send_response(code)
            self.send_header('Content-Type','text/html')
            self.send_header('Content-Length',str(len(body)))
            if code == 429:
                self.send_header('Retry-After','60' if self.path == '/embargo' else '.02')
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread = threading.Thread(target=server.serve_forever,daemon=True)
    thread.start()
    yield f'http://127.0.0.1:{server.server_port}', calls
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


@pytest.mark.asyncio
async def test_collect_http_retry_shared_budget_and_atomic_frontier(tmp_path, retry_site):
    base, calls = retry_site
    _, store, runner = runtime(tmp_path)
    job = store.create_job('web.collect', {'urls':[base+'/retry',base+'/next'], 'render':'http',
        'max_pages':1, 'dispatch': {'max_retries':1,'max_delay':.02}})
    first = await runner.run(job['id'])
    assert first['status'] == 'partial', first
    assert first['summary']['requests'] == 2
    assert first['summary']['dispatch']['retries'] == 1
    assert calls['/retry'] == 2
    assert store.counts(job['id'])['records'] == 1
    cursor = store.checkpoint(job['id'],'web')['cursor']
    assert [item['url'] for item in cursor['pending']] == [base+'/next']
    assert cursor['visited'] == [base+'/retry'] and cursor['failed'] == []
    store.transition(job['id'],'pending')
    second = await runner.run(job['id'])
    assert second['status'] == 'complete', second
    assert calls == {'/retry':2,'/next':1}
    denied = store.create_job('web.collect', {'urls':[base+'/denied'],'render':'http','dispatch':{'max_retries':3}})
    result = await runner.run(denied['id'])
    assert result['status'] == 'partial'
    assert result['summary']['reason'] == 'access_denied'
    assert result['summary']['access_pause']['http_status'] == 403
    assert calls['/denied'] == 1


@pytest.mark.asyncio
async def test_collect_memory_pause_preserves_pending_for_resume(tmp_path, retry_site, monkeypatch):
    import research_crawler.web.dispatch as module
    from types import SimpleNamespace
    base, calls = retry_site
    _, store, runner = runtime(tmp_path)
    job = store.create_job('web.collect', {'urls':[base+'/next'],'render':'http',
        'dispatch':{'mode':'memory_adaptive','memory_wait_timeout':.02,'check_interval':.01}})
    monkeypatch.setattr(module.psutil,'virtual_memory',lambda: SimpleNamespace(percent=96))
    paused = await runner.run(job['id'])
    assert paused['status'] == 'partial', paused
    assert paused['summary']['reason'] == 'memory_pressure'
    assert calls == {}
    cursor = store.checkpoint(job['id'],'web')['cursor']
    assert len(cursor['pending']) == 1 and cursor['failed'] == []
    monkeypatch.setattr(module.psutil,'virtual_memory',lambda: SimpleNamespace(percent=50))
    store.transition(job['id'],'pending')
    resumed = await runner.run(job['id'])
    assert resumed['status'] == 'complete', resumed
    assert calls == {'/next':1}
    final = store.checkpoint(job['id'],'web')['cursor']
    assert final['pending'] == final['failed'] == [] and final['visited'] == [base+'/next']
    assert store.counts(job['id'])['records'] == 1


@pytest.mark.asyncio
async def test_collect_resume_honors_server_embargo_and_cancel_persists_it(tmp_path, retry_site):
    base, calls = retry_site
    _, store, runner = runtime(tmp_path)
    job = store.create_job('web.collect', {'urls':[base+'/embargo',base+'/next'], 'render':'http',
        'max_pages':1, 'dispatch': {'max_retries':1,'max_delay':.02}})
    first = await runner.run(job['id'])
    assert first['status'] == 'partial' and first['summary']['reason'] == 'rate_limited'
    state = store.checkpoint(job['id'],'web')['cursor']
    hold = first['summary']['access_pause']
    deadline = hold['resume_after']
    assert deadline > time.time() + 50
    assert hold['http_status'] == 429 and hold['scope'] == 'host:127.0.0.1'
    assert [entry['url'] for entry in state['pending']] == [base+'/embargo',base+'/next']
    assert state['visited'] == state['failed'] == [] and store.counts(job['id'])['records'] == 0
    with pytest.raises(ValueError, match="waiting period"):
        store.resume_job(job['id'])
    assert calls == {'/embargo':1}
    store.transition(job['id'],'cancelled')
    assert store.job(job['id'])['status'] == 'cancelled'
    peer = store.create_job('web.collect', {'urls':[base+'/next'], 'render':'http'})
    result = await runner.run(peer['id'])
    assert result['status'] == 'partial' and result['summary']['reason'] == 'rate_limited'
    assert result['summary']['access_pause']['signal'] == hold['signal']
    assert result['summary']['access_pause']['resume_after'] == deadline
    assert calls == {'/embargo':1} and store.counts(peer['id'])['records'] == 0
    assert store.checkpoint(job['id'],'web')['cursor'] == state
