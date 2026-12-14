import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import httpx
import pytest

from test_web import runtime
from test_tls_evidence import tls_site
from research_crawler.core.sessions import open_http


@pytest.mark.asyncio
async def test_actual_form_and_json_posts_share_unified_pipeline(tmp_path):
    received=[]
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body=self.rfile.read(int(self.headers['Content-Length']))
            received.append((self.headers['Content-Type'],body))
            data='<html><title>表单结果</title><body><p>已收到搜索关键词</p></body></html>'.encode()
            self.send_response(200);self.send_header('Content-Type','text/html; charset=utf-8')
            self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
        def log_message(self,*args):pass
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        _,store,runner=runtime(tmp_path)
        for config in ({'data':{'q':'中文研究','tags':['a','b'],'blank':None}}, {'json':{'q':'中文研究'}}):
            job=store.create_job('web.collect',{'urls':[f'http://127.0.0.1:{server.server_port}/'],
                'http_config':{'method':'POST',**config},'max_pages':1})
            result=await runner.run(job['id'])
            assert result['status']=='complete',result
            assert store.observations(job['id'])[0]['payload']['title']=='表单结果'
        assert received[0][0]=='application/x-www-form-urlencoded'
        assert parse_qs(received[0][1].decode(),keep_blank_values=True)=={'q':['中文研究'],'tags':['a','b'],'blank':['']}
        assert received[1][0]=='application/json' and json.loads(received[1][1])=={'q':'中文研究'}
    finally:
        server.shutdown();server.server_close();thread.join(2)


@pytest.mark.asyncio
async def test_tls_verification_is_explicit_and_does_not_leak_to_other_scopes(tmp_path,tls_site):
    url,_,_=tls_site
    _,store,runner=runtime(tmp_path)
    async def probe(ctx):
        trusted=await open_http(ctx)
        insecure=await open_http(ctx,verify=False)
        assert trusted is not insecure and await open_http(ctx) is trusted
        with pytest.raises(httpx.ConnectError):await trusted.get(url)
        assert (await insecure.get(url)).status_code==200
        with pytest.raises(httpx.ConnectError):await trusted.get(url)
        return {'status':'complete'}
    runner.register('fixture.tls',probe)
    result=await runner.run(store.create_job('fixture.tls',{})['id'])
    assert result['status']=='complete',result
    job=store.create_job('web.collect',{'urls':[url],'http_config':{'verify_ssl':False},'max_pages':1})
    result=await runner.run(job['id'])
    assert result['status']=='complete',result
    assert 'Verified fixture source' in store.observations(job['id'])[0]['payload']['markdown']


@pytest.mark.asyncio
async def test_conflicting_payloads_fail_without_network(tmp_path):
    _,store,runner=runtime(tmp_path)
    job=store.create_job('web.collect',{'urls':['https://invalid.test/'],'render':'http',
        'http_json':{'a':1},'http_form':{'a':'b'}})
    result=await runner.run(job['id'])
    assert result['status']=='failed',result
    assert not store.observations(job['id'])
