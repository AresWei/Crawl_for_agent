import hashlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path

import pytest

from test_web import runtime
from research_crawler.web import runtime as web_runtime


@pytest.fixture
def adequacy_site():
    counts={}
    pages={
        '/static':b'<html><body><article><h1>Source title</h1><p>Complete original research with useful information.</p></article><script>window.analytics=true;</script></body></html>',
        '/dynamic':b'<html><body><div id="root">Loading...</div><script>document.querySelector("#root").innerHTML="<p>Dynamic source ready</p>";</script></body></html>',
        '/field':b'<html><body><article><h1>Existing title</h1><script>document.querySelector("article").insertAdjacentHTML("beforeend","<span class=amount>120</span>");</script></article></body></html>',
        '/challenge':b'<html><body><form id="challenge-form" action="?__cf_chl_f_tk=fixture"></form><script>window.challenge=true;</script></body></html>',
    }
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            counts[self.path]=counts.get(self.path,0)+1
            if self.path=='/slow':time.sleep(1.4)
            body=pages.get(self.path,b'not found')
            self.send_response(200 if self.path in pages else 404)
            self.send_header('Content-Type','text/html');self.send_header('Content-Length',str(len(body)))
            self.end_headers()
            try:self.wfile.write(body)
            except (BrokenPipeError,ConnectionResetError,ConnectionAbortedError):pass
        def log_message(self,*args):pass
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    worker=threading.Thread(target=server.serve_forever,daemon=True);worker.start()
    yield f'http://127.0.0.1:{server.server_port}',counts,pages
    server.shutdown();server.server_close();worker.join(timeout=2)


@pytest.mark.browser
@pytest.mark.asyncio
async def test_actual_static_script_baseline_vs_http_first_and_dynamic_once(tmp_path,adequacy_site,monkeypatch):
    base,counts,_=adequacy_site;_,store,runner=runtime(tmp_path)
    real=web_runtime.http_source_adequacy
    def old_predicate(document,url,params):
        result=real(document,url,params)
        result['browser_needed']=bool(web_runtime.BeautifulSoup(document,'lxml').find('script'))
        return result
    timings={}
    monkeypatch.setattr(web_runtime,'http_source_adequacy',old_predicate)
    baseline=store.create_job('web.collect',{'urls':[base+'/static'],'max_pages':1})
    start=time.perf_counter();before=await runner.run(baseline['id']);timings['old_predicate_seconds']=time.perf_counter()-start
    assert before['status']=='complete',before
    assert counts['/static']==2 and before['summary']['browser_launches']==1
    monkeypatch.setattr(web_runtime,'http_source_adequacy',real)
    current=store.create_job('web.collect',{'urls':[base+'/static'],'max_pages':1})
    start=time.perf_counter();after=await runner.run(current['id']);timings['new_seconds']=time.perf_counter()-start
    assert after['status']=='complete',after
    assert counts['/static']==3 and after['summary']['browser_launches']==0
    payload=store.observations(current['id'])[0]['payload']
    assert payload['capture_actions']['stop_reason']=='http_sufficient'
    assert payload['render_mode']=='http'
    dynamic=store.create_job('web.collect',{'urls':[base+'/dynamic'],'max_pages':1})
    actual=await runner.run(dynamic['id'])
    assert actual['status']=='complete',actual
    assert counts['/dynamic']==2 and actual['summary']['browser_launches']==1
    result=store.observations(dynamic['id'])[0]['payload']
    assert 'Dynamic source ready' in result['markdown']
    assert result['capture_actions']['steps']==['http_fetch','browser_fallback']
    assert 'http_probe' in result and result['render_mode']=='browser'
    report={'scope':'actual local HTTP and Chromium; baseline reproduces previous any-script predicate',
        'old':{'document_requests':2,'browser_launches':1},'new':{'document_requests':1,'browser_launches':0},
        'dynamic':{'document_requests':2,'browser_launches':1},**timings}
    target=Path(__file__).resolve().parents[1]/'artifacts/http-adequacy-local-benchmark.json'
    target.parent.mkdir(exist_ok=True)
    target.write_text(json.dumps(report,indent=2),encoding='utf-8')


@pytest.mark.browser
@pytest.mark.asyncio
async def test_requested_field_missing_from_http_uses_browser_once(tmp_path,adequacy_site):
    base,counts,_=adequacy_site;_,store,runner=runtime(tmp_path)
    schema={'baseSelector':'article','fields':[{'name':'amount','selector':'.amount','type':'text'}]}
    job=store.create_job('web.collect',{'urls':[base+'/field'],'schema':schema,'max_pages':1})
    result=await runner.run(job['id'])
    assert result['status']=='complete',result
    payload=store.observations(job['id'])[0]['payload']
    assert payload['extracted']==[{'amount':'120'}]
    assert payload['capture_actions']['http_adequacy']['missing_requested']==['schema_records']
    assert counts['/field']==2 and result['summary']['browser_launches']==1


@pytest.mark.asyncio
async def test_original_body_capture_is_bounded_exact_private_and_not_cached(tmp_path,adequacy_site):
    base,counts,pages=adequacy_site;_,store,runner=runtime(tmp_path)
    job=store.create_job('web.collect',{'urls':[base+'/static'],'capture_original_response':True,
        'original_response_max_bytes':32,'cache_mode':'enabled','max_pages':1})
    result=await runner.run(job['id'])
    assert result['status']=='partial' and result['summary']['reason']=='original_response_byte_budget',result
    payload=store.observations(job['id'])[0]['payload'];receipt=payload['original_response']
    body=Path(receipt['path']).read_bytes()
    assert body==pages['/static'][:32]
    assert receipt['received_sha256']==hashlib.sha256(pages['/static']).hexdigest()
    assert receipt['captured_sha256']==hashlib.sha256(body).hexdigest()
    assert receipt['private_job_artifact'] and receipt['contains_headers'] is False and receipt['wire_bytes'] is False
    assert not list((tmp_path/'cache/web-pages').glob('*.json'))
    assert payload['cache']['status']=='bypassed' and counts['/static']==1


@pytest.mark.asyncio
async def test_supplied_identity_capture_rejected_before_request(tmp_path,adequacy_site):
    base,counts,_=adequacy_site;_,store,runner=runtime(tmp_path)
    job=store.create_job('web.collect',{'urls':[base+'/static'],'capture_original_response':True,'headers':{'Authorization':'fixture'}})
    assert (await runner.run(job['id']))['status']=='failed'
    assert counts=={}


@pytest.mark.asyncio
async def test_challenge_never_triggers_browser_fallback(tmp_path,adequacy_site,monkeypatch):
    base,counts,_=adequacy_site;_,store,runner=runtime(tmp_path)
    async def forbidden(*args,**kwargs):raise AssertionError('Must not retry access challenge in a browser')
    monkeypatch.setattr(web_runtime.WebSession,'browse',forbidden)
    job=store.create_job('web.collect',{'urls':[base+'/challenge'],'max_pages':1})
    result=await runner.run(job['id'])
    assert result['status']=='partial' and result['summary']['reason']=='challenge',result
    assert result['summary']['access_pause']['reason']=='challenge'
    assert counts['/challenge']==1
    cursor=store.checkpoint(job['id'],'web')['cursor']
    assert cursor['pending'][0]['url']==base+'/challenge' and cursor['visited']==[]


def test_selected_empty_content_is_not_filled_by_unrelated_body_and_media_is_usable():
    assess=web_runtime.http_source_adequacy
    doc='<html><body><p>Unrelated usable text</p><div id="requested"></div><script>window.fixture=true</script></body></html>'
    assert assess(doc,'https://test/',{'css_selector':'#requested'})['browser_needed'] is True
    assert assess('<body><img src="/photo.jpg"><script>window.analytics=true</script></body>','https://test/',{})['sufficient'] is True
    assert assess('<body>OK<script>window.analytics=true</script></body>','https://test/',{})['browser_needed'] is False


@pytest.mark.asyncio
async def test_http_timeout_does_not_retry_in_browser(tmp_path,adequacy_site,monkeypatch):
    base,counts,_=adequacy_site;_,store,runner=runtime(tmp_path)
    async def forbidden(*args,**kwargs):raise AssertionError('A transport timeout is not a dynamic content signal')
    monkeypatch.setattr(web_runtime.WebSession,'browse',forbidden)
    job=store.create_job('web.collect',{'urls':[base+'/slow'],'timeout_seconds':1,'max_seconds':5,'max_pages':1})
    result=await runner.run(job['id'])
    assert result['status']=='partial',result
    assert counts['/slow']==1 and store.counts(job['id'])['records']==0
