import httpx
import pytest
from types import SimpleNamespace

from test_web import runtime
from research_crawler.core.sessions import open_http
from research_crawler.web.runtime import WebSession


@pytest.mark.asyncio
@pytest.mark.parametrize('code,expected_method,expected_body',[(302,'GET',b''),(303,'GET',b''),(307,'POST',b'source-body'),(308,'POST',b'source-body')])
async def test_redirect_method_body_and_cross_origin_credentials(tmp_path,code,expected_method,expected_body):
    seen=[]
    def respond(request):
        seen.append(request)
        if request.url.host=='first.test':
            assert request.headers['x-fixture-source']=='selected-origin'
            assert 'authorization' not in request.headers
            return httpx.Response(code,headers={'location':'https://second.test/final'})
        assert request.method==expected_method and request.content==expected_body
        assert 'authorization' not in request.headers and 'x-api-key' not in request.headers
        return httpx.Response(200,content=b'<p>Redirect evidence</p>',headers={'content-type':'text/html'})
    paths,store,runner=runtime(tmp_path)
    async def collect(context):
        session=WebSession(context)
        session.client=await open_http(context,headers=context.params['headers'],transport=httpx.MockTransport(respond))
        data,url,status,encoding,headers=await session.http_bytes('https://first.test/start')
        assert data==b'<p>Redirect evidence</p>' and url=='https://second.test/final'
        return {'status':'complete','requests':session.requests}
    runner.register('fixture.redirect',collect)
    job=store.create_job('fixture.redirect',{'http_method':'POST','http_body':'source-body',
        'headers':{'x-fixture-source':'selected-origin'}})
    result=await runner.run(job['id'])
    assert result['status']=='complete',result
    assert result['summary']['requests']==2 and len(seen)==2

    # Unit-level redirect construction keeps the sensitive-header stripping
    # contract covered without passing credentials through the guarded job API.
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(code, headers={'location':'https://second.test/final'}))) as client:
        request=client.build_request('POST','https://first.test/start',content=b'source-body',headers={
            'authorization':'Bearer synthetic-unit-token','proxy-authorization':'Basic synthetic-unit-proxy',
            'x-api-key':'synthetic-unit-key'})
        redirect=await WebSession._http_once(SimpleNamespace(client=client,params={}),request)
        assert redirect.method==expected_method and await redirect.aread()==expected_body
        assert str(redirect.url)=='https://second.test/final'
        assert all(name not in redirect.headers for name in ('authorization','proxy-authorization','x-api-key'))


@pytest.mark.asyncio
async def test_inline_credentials_stop_before_redirect_transport(tmp_path):
    _,store,runner=runtime(tmp_path)
    seen=[]
    async def collect(context):
        client=await open_http(context,headers=context.params['headers'],transport=httpx.MockTransport(
            lambda request: seen.append(request) or httpx.Response(302,headers={'location':'https://second.test/final'})))
        await client.get('https://first.test/start')
        return {'status':'complete'}
    runner.register('fixture.redirect_guard',collect)
    for header in ('authorization','proxy-authorization','cookie'):
        job=store.create_job('fixture.redirect_guard',{'headers':{header:'synthetic-unit-credential'}})
        result=await runner.run(job['id'])
        assert result['status']=='partial' and result['summary']['reason']=='inline_collection_credentials'
        assert seen==[] and store.counts(job['id'])['records']==0
