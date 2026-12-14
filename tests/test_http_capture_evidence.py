import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer

import pytest

from test_web import runtime
from research_crawler.search.local import LocalSearch
from research_crawler.search.semantic import _corpus


CHINESE='网页研究需要准确保存原始资料，中文编码识别可以帮助恢复历史网页中的标题与正文。'
ARTICLE='<html><title>Research article</title><body><article><h1>EvidenceMarker</h1><p>'+CHINESE*20+'</p></article></body></html>'
CHALLENGE='<html><title>Access challenge</title><body><p>EvidenceMarker Pardon Our Interruption</p><a href="/should-not-follow">Continue</a></body></html>'
ERROR='<html><title>Service unavailable</title><body><p>EvidenceMarker Temporary server error</p></body></html>'
SUSPECTED=CHALLENGE.replace('Pardon Our Interruption', 'Access Denied')


@pytest.fixture
def evidence_site():
    counts=Counter();state={'blocked':False}
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            counts[self.path]+=1
            status=200;ctype='text/html';body=ARTICLE
            if self.path=='/retry' and counts[self.path]==1:status=502;body=ERROR
            elif self.path=='/always-error':status=502;body=ERROR
            elif self.path=='/always-limited':status=429;body=CHALLENGE
            elif self.path=='/forbidden':status=403;body=CHALLENGE
            elif self.path=='/challenge':body=CHALLENGE
            elif self.path=='/mutable' and state['blocked']:body=SUSPECTED
            if self.path=='/meta':body=body.replace('<html>','<html><meta charset="gb18030">')
            data=body.encode('gb18030' if self.path in {'/legacy','/meta'} else 'utf-8')
            self.send_response(status);self.send_header('Content-Type',ctype)
            self.send_header('Content-Length',str(len(data)))
            if status in {429,502}:self.send_header('Retry-After','.02')
            self.end_headers();self.wfile.write(data)
        def log_message(self,*args):pass
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    yield f'http://127.0.0.1:{server.server_port}',counts,state
    server.shutdown();server.server_close();thread.join(2)


@pytest.mark.asyncio
async def test_real_http_legacy_charset_and_local_file(tmp_path,evidence_site):
    url,_,_=evidence_site
    _,store,runner=runtime(tmp_path)
    source=tmp_path/'local.html';source.write_bytes(ARTICLE.encode('utf-16'))
    for address,origin in [(url+'/legacy','detected'),(url+'/meta','html_meta'),(source.as_uri(),'bom')]:
        job=store.create_job('web.collect',{'urls':[address],'render':'http','max_pages':1})
        result=await runner.run(job['id'])
        assert result['status']=='complete',result
        payload=store.observations(job['id'])[0]['payload']
        assert CHINESE in payload['html'] and CHINESE in payload['markdown']
        assert payload['text_decoding']['source']==origin
        assert payload['text_decoding']['replacement_characters']==0


@pytest.mark.asyncio
async def test_error_original_retained_after_retries_and_not_used_for_answers(tmp_path,evidence_site):
    url,counts,_=evidence_site
    _,store,runner=runtime(tmp_path)
    for route,calls in [('/retry',2),('/always-error',2)]:
        job=store.create_job('web.collect',{'urls':[url+route],'render':'http','max_pages':1,
            'detect_blocking':True,'dispatch':{'max_retries':1,'max_delay':.03}})
        result=await runner.run(job['id'])
        assert counts[route]==calls
        payload=store.observations(job['id'])[0]['payload']
        if route=='/retry':
            assert result['status']=='complete',result
            assert payload['blocking']['status']=='clear'
            assert payload['source_usable'] is True
        else:
            assert result['status']=='partial',result
            assert payload['blocking']['status']=='suspected_block'
            assert result['summary']['reason']=='suspected_block'
            assert ERROR==payload['html'] and payload['source_usable'] is False
            assert payload['http_error_response'] is True
            chunks,meta=_corpus(store,{'source_job_id':job['id']})
            assert not chunks and meta['available_records']==0
    assert counts['/should-not-follow']==0
    found=LocalSearch(store).search('EvidenceMarker')
    assert len(found['results'])==1 and found['results'][0]['url'].endswith('/retry')


@pytest.mark.asyncio
@pytest.mark.parametrize('route,reason,status', [('/always-limited','rate_limited',429),
    ('/forbidden','access_denied',403),('/challenge','challenge',None)])
async def test_access_guard_stops_once_without_capturing_or_indexing_gate(tmp_path,evidence_site,route,reason,status):
    url,counts,_=evidence_site
    _,store,runner=runtime(tmp_path)
    params={'urls':[url+route],'render':'http','max_pages':1,'detect_blocking':True,
            'dispatch':{'max_retries':1,'max_delay':.03}}
    job=store.create_job('web.collect',params)
    result=await runner.run(job['id'])
    assert result['status']=='partial' and result['summary']['reason']==reason
    assert result['summary']['access_pause']['http_status']==status
    assert result['summary']['coverage_complete'] is False
    assert counts[route]==1 and counts['/should-not-follow']==0
    assert not store.observations(job['id'])
    chunks,meta=_corpus(store,{'source_job_id':job['id']})
    assert not chunks and meta['available_records']==0
    assert LocalSearch(store).search('EvidenceMarker')['results']==[]
    another=store.create_job('web.collect',params)
    assert (await runner.run(another['id']))['summary']['reason']==reason
    assert counts[route]==1


@pytest.mark.asyncio
async def test_new_block_page_removes_old_index_skips_models_and_page_cache(tmp_path,evidence_site):
    url,counts,state=evidence_site
    paths,store,runner=runtime(tmp_path)
    params={'urls':[url+'/mutable'],'render':'http','max_pages':2,'max_depth':1,'detect_blocking':True}
    job=store.create_job('web.collect',params)
    assert (await runner.run(job['id']))['status']=='complete'
    assert len(LocalSearch(store).search('EvidenceMarker')['results'])==1
    state['blocked']=True
    job=store.create_job('web.collect',{**params,'cache_mode':'enabled'})
    result=await runner.run(job['id'])
    assert result['status']=='partial',result
    assert counts['/should-not-follow']==0 and counts['/mutable']==2
    payload=store.observations(job['id'])[0]['payload']
    assert payload['html']==SUSPECTED
    assert payload['blocking']['blocked']
    assert not list((paths.root/'cache/web-pages').glob('*.json'))
    assert LocalSearch(store).search('EvidenceMarker')['results']==[]
    chunks,_=_corpus(store,{})
    assert chunks==[]


@pytest.mark.asyncio
async def test_cached_capture_is_reclassified_before_answer_use(tmp_path,monkeypatch):
    from research_crawler.web.cache import PageCache,utc_now
    from research_crawler.web.document import extract_document
    url='https://cache-fixture.invalid/'
    payload=extract_document(CHALLENGE,url,{})
    payload.update(final_url=url,requested_url=url,status_code=200,render_mode='http',
                   source_fetched_at=utc_now(),artifacts={},cache={'status':'hit'})
    monkeypatch.setattr(PageCache,'read',lambda self,address:(payload,'hit'))
    _,store,runner=runtime(tmp_path)
    job=store.create_job('web.collect',{'urls':[url],'render':'http','detect_blocking':True,'cache_mode':'enabled','max_pages':1})
    result=await runner.run(job['id'])
    assert result['status']=='partial',result
    row=store.observations(job['id'])[0]
    assert row['coverage']['cached'] is True and row['payload']['source_usable'] is False
    assert not LocalSearch(store).search('EvidenceMarker')['results']
