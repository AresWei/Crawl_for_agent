import json
import hashlib
import threading
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path

import pytest

from test_web import runtime


@pytest.fixture
def diagnostic_site():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith('/data'):
                body=b'{"message":"response evidence","token":"sensitive-fixture-value"}'
                mime='application/json'
            else:
                body=b'''<html><head><title>Diagnostic fixture</title></head><body><p>Original body retained.</p>
                <script>console.log('console evidence Bearer sensitive-fixture-value');
                fetch('/data?token=sensitive-fixture-value', {headers:{Authorization:'Bearer sensitive-fixture-value'}}).then(r=>r.json()).then(()=>{document.body.dataset.ready='yes'});
                setTimeout(()=>{throw new Error('error evidence token=sensitive-fixture-value')},10);</script></body></html>'''
                mime='text/html'
            self.send_response(200);self.send_header('Content-Type',mime)
            self.send_header('Content-Length',str(len(body)));self.send_header('Set-Cookie','secret=sensitive-fixture-value')
            self.end_headers();self.wfile.write(body)
        def log_message(self,*args):pass
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    worker=threading.Thread(target=server.serve_forever,daemon=True);worker.start()
    yield f'http://127.0.0.1:{server.server_port}'
    server.shutdown();server.server_close();worker.join(timeout=2)


@pytest.mark.asyncio
async def test_supplied_authorization_is_rejected_before_observation(tmp_path, monkeypatch):
    from research_crawler.core import sessions
    def forbidden_provider(*args, **kwargs):
        pytest.fail('Unapproved identity must not start a browser')
    monkeypatch.setattr(sessions, 'provider_runtime', forbidden_provider)
    _,store,runner=runtime(tmp_path)
    job=store.create_job('web.collect',{'urls':['http://127.0.0.1:1/'],'render':'browser',
        'headers':{'Authorization':'Bearer synthetic-fixture-only'},'capture_network_requests':True})
    result=await runner.run(job['id'])
    assert result['status']=='partial'
    assert result['summary']=={'reason':'unapproved_browser_identity_options','coverage_complete':False}
    assert store.observations(job['id'])==[]


@pytest.mark.browser
@pytest.mark.asyncio
async def test_real_browser_events_redacted_body_tls_and_artifact(tmp_path,diagnostic_site):
    paths,store,runner=runtime(tmp_path)
    job=store.create_job('web.collect',{'urls':[diagnostic_site],'max_pages':1,'max_seconds':30,
        'capture_network_requests':True,'capture_console_messages':True,'capture_response_bodies':True,
        'fetch_ssl_certificate':True,
        'wait_for':'js:document.body.dataset.ready === "yes"','settle_ms':100})
    result=await runner.run(job['id'])
    assert result['status']=='complete',result
    record=store.observations(job['id'])[0]
    assert 'Original body retained.' in record['payload']['markdown']
    evidence=record['payload']['browser_evidence']
    raw=Path(evidence['artifact']).read_bytes()
    assert hashlib.sha256(raw).hexdigest()==evidence['sha256']
    assert b'sensitive-fixture-value' not in raw
    data=json.loads(raw)
    assert data['tls']['status']=='not_tls'
    events=data['events']
    assert any(e['event_type']=='console' and 'console evidence' in e['text'] for e in events)
    assert any(e['event_type']=='pageerror' and 'error evidence' in e['text'] for e in events)
    assert any(e['event_type']=='response_body' and 'response evidence' in e['text'] for e in events)
    assert all('set-cookie' not in e.get('headers',{}) and 'authorization' not in e.get('headers',{}) for e in events)
    assert all('sensitive-fixture-value' not in e.get('url','') for e in events)


@pytest.mark.browser
@pytest.mark.asyncio
async def test_browser_event_cap_partial_keeps_original(tmp_path,diagnostic_site):
    paths,store,runner=runtime(tmp_path)
    job=store.create_job('web.collect',{'urls':[diagnostic_site],'max_pages':1,'capture_network_requests':True,
        'capture_console_messages':True,'max_capture_events':2,'wait_for':'js:document.body.dataset.ready === "yes"'})
    result=await runner.run(job['id'])
    assert result['status']=='partial' and result['summary']['reason']=='browser_observation_limit',result
    record=store.observations(job['id'])[0]
    assert 'Original body retained.' in record['payload']['markdown']
    coverage=record['payload']['browser_evidence']['coverage']
    assert coverage['events']==2 and coverage['omitted_events']>0


@pytest.mark.browser
@pytest.mark.asyncio
async def test_shared_session_listeners_do_not_accumulate(tmp_path,diagnostic_site):
    paths,store,runner=runtime(tmp_path)
    job=store.create_job('web.collect',{'urls':[diagnostic_site,diagnostic_site+'/second'],
        'max_pages':2,'capture_console_messages':True,'session_id':'one-page','settle_ms':100})
    result=await runner.run(job['id'])
    assert result['status']=='complete',result
    records=store.observations(job['id'])
    assert len(records)==2
    for record in records:
        evidence=json.loads(Path(record['payload']['browser_evidence']['artifact']).read_text(encoding='utf-8'))
        assert len([e for e in evidence['events'] if e['event_type']=='console'])==1


@pytest.mark.browser
@pytest.mark.asyncio
async def test_response_body_option_alone_activates_observation(tmp_path,diagnostic_site):
    paths,store,runner=runtime(tmp_path)
    job=store.create_job('web.collect',{'urls':[diagnostic_site],'max_pages':1,'render':'http',
        'capture_response_bodies':True,'wait_for':'js:document.body.dataset.ready === "yes"'})
    result=await runner.run(job['id'])
    assert result['status']=='complete',result
    payload=store.observations(job['id'])[0]['payload']
    assert payload['render_mode']=='browser'
    data=json.loads(Path(payload['browser_evidence']['artifact']).read_text(encoding='utf-8'))
    assert any(item['event_type']=='response_body' for item in data['events'])
