from account_fixtures import save_collection_account, managed_login_params
import asyncio
from contextlib import AsyncExitStack
import json

import httpx
import pytest

from research_crawler.core.accounts import AccountStore,PLATFORM_SITES
from research_crawler.core.jobs import JobContext
from research_crawler.core.crawl_safety import CrawlAccessPaused
from research_crawler.platforms.session_validation import validate_session,interpret
from test_web import runtime


class Signer:
    def sign_headers_get(self,**kwargs):return {'x-s':'fixture-signature','x-t':'123'}
    async def signed_headers(self,path):return {'x-zse-96':'fixture-signature'}


def setup(tmp_path,platform,**params):
    paths,store,_=runtime(tmp_path)
    accounts=AccountStore(paths)
    save_collection_account(paths,platform,'selected',{'cookies':[{'name':'fixture_session','value':'private-cookie-marker',
        'domain':'.'+('weibo.cn' if platform=='wb' else PLATFORM_SITES[platform][1][0]),'path':'/','expires':-1,'httpOnly':True,'secure':True,'sameSite':'Lax'}],'origins':[]})
    job=store.create_job('account.check',{'platform':platform,'account':'selected',**params})
    store.transition(job['id'],'running')
    return paths,store,job


@pytest.mark.asyncio
@pytest.mark.parametrize('platform,body',[
    ('bili',{'code':0,'data':{'isLogin':True,'uname':'private-person-marker'}}),
    ('wb',{'ok':1,'data':{'login':True,'uid':'private-person-marker'}}),
    ('xhs',{'data':{'result':{'success':True},'name':'private-person-marker'}}),
    ('zhihu',{'uid':'private-person-marker','name':'private-person-marker'}),
    ('ks',{'data':{'visionProfileUserList':{'result':1,'fols':[{'name':'private-person-marker'}]}}}),
])
async def test_source_positive_indicators_use_selected_shared_session_and_sanitized_result(tmp_path,platform,body):
    paths,store,job=setup(tmp_path,platform);requests=[]
    def respond(request):
        requests.append(request)
        assert request.headers.get('cookie')=='fixture_session=private-cookie-marker'
        if platform=='ks':
            assert request.method=='POST' and 'fols' not in request.content.decode()
        return httpx.Response(200,json=body)
    async with AsyncExitStack() as resources:
        ctx=JobContext(job['id'],job['params'],store,paths,resources)
        result=await validate_session(ctx,platform,'selected',transport=httpx.MockTransport(respond),signer=Signer())
        assert result['state']==('indeterminate' if platform in {'xhs','ks'} else 'valid') and result['network_used'] is True
        if platform in {'xhs','ks'}:assert result['reason_code']=='upstream_success_not_auth_proof'
        assert len(requests)==1 and ctx._network_budget.requests==1
        assert 'private-' not in json.dumps(result) and 'fixture-signature' not in json.dumps(result)
        assert len(ctx._http_clients)==1
        client=next(iter(ctx._http_clients.values()))
    assert client.is_closed


@pytest.mark.asyncio
@pytest.mark.parametrize('status,body,expected',[
    (200,{'code':0,'data':{'isLogin':False}},'auth_required'),
    (200,{'code':-101},'auth_required'),
    (401,{'secret':'private-person-marker'},'indeterminate'),
    (403,{'secret':'private-person-marker'},'indeterminate'),
    (429,{},'indeterminate'),
    (200,{'code':0,'data':{'isLogin':'true'}},'indeterminate'),
    (200,{'code':False,'data':{'isLogin':True}},'indeterminate'),
    (200,{},'indeterminate'),
    (503,{},'indeterminate'),
])
async def test_guest_and_ambiguous_responses_never_conflate_network_with_logout(tmp_path,status,body,expected):
    paths,store,job=setup(tmp_path,'bili');seen=[]
    def respond(request):
        seen.append(request)
        return httpx.Response(status,json=body)
    async with AsyncExitStack() as resources:
        ctx=JobContext(job['id'],job['params'],store,paths,resources)
        result=await validate_session(ctx,'bili','selected',transport=httpx.MockTransport(respond))
        assert len(seen)==1 and result['network_used'] is True
        if status in {401,403,429}:
            # The shared access gate stops before the validator sees response
            # content. Its durable denial must survive the probe's wrapper.
            assert result['reason_code']=='probe_unavailable_or_malformed_response'
            with pytest.raises(CrawlAccessPaused) as stopped:
                await ctx.check_control()
            assert stopped.value.detail['reason']=={401:'login_required',403:'access_denied',429:'rate_limited'}[status]
            assert stopped.value.detail['http_status']==status
            await validate_session(ctx,'bili','selected',transport=httpx.MockTransport(respond))
            assert len(seen)==1
    assert result['state']==expected and 'private-person-marker' not in json.dumps(result)
    assert AccountStore(paths).info('bili','selected')['status']=='saved_unverified'


@pytest.mark.asyncio
async def test_malformed_challenge_size_limit_and_timeout_are_indeterminate(tmp_path):
    async def timeout(request):await asyncio.sleep(2);return httpx.Response(200,json={})
    handlers=[lambda r:httpx.Response(200,text='<html>challenge secret</html>'),
              lambda r:httpx.Response(200,headers={'cf-mitigated':'challenge'},json={'code':0,'data':{'isLogin':True}}),
              lambda r:httpx.Response(200,content=b'x'*262145),timeout]
    reasons=[]
    for index,handler in enumerate(handlers):
        # A challenge hold is intentionally shared by jobs in one runtime;
        # unrelated malformed/size/timeout fixtures need independent runtimes.
        paths,store,job=setup(tmp_path/str(index),'bili',validation_timeout_seconds=1)
        async with AsyncExitStack() as resources:
            ctx=JobContext(job['id'],job['params'],store,paths,resources)
            result=await validate_session(ctx,'bili','selected',transport=httpx.MockTransport(handler))
            assert result['state']=='indeterminate'
            reasons.append(result['reason_code'])
            if index==1:
                with pytest.raises(CrawlAccessPaused) as stopped:
                    await ctx.check_control()
                assert stopped.value.detail['reason']=='challenge'
                assert stopped.value.detail['http_status']==200
    assert reasons==['probe_unavailable_or_malformed_response','probe_unavailable_or_malformed_response','response_byte_limit','network_unavailable']


@pytest.mark.asyncio
@pytest.mark.parametrize('platform',['dy','tieba'])
async def test_source_cookie_only_checks_do_not_assert_remote_login(tmp_path,platform):
    paths,store,job=setup(tmp_path,platform)
    async with AsyncExitStack() as resources:
        ctx=JobContext(job['id'],job['params'],store,paths,resources)
        result=await validate_session(ctx,platform,'selected',transport=httpx.MockTransport(lambda r:pytest.fail('No endpoint exists in source')))
    assert result['state']=='indeterminate' and result['reason_code']=='source_has_no_remote_auth_check'
    assert not result['network_used']


@pytest.mark.asyncio
async def test_missing_revoked_and_cancelled_state(tmp_path):
    paths,store,job=setup(tmp_path,'bili')
    async with AsyncExitStack() as resources:
        ctx=JobContext(job['id'],job['params'],store,paths,resources)
        async def cancelled(request):raise asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await validate_session(ctx,'bili','selected',transport=httpx.MockTransport(cancelled))
    AccountStore(paths).revoke('bili','selected')
    async with AsyncExitStack() as resources:
        ctx=JobContext(job['id'],job['params'],store,paths,resources)
        result=await validate_session(ctx,'bili','selected')
    assert result['state']=='auth_required' and not result['network_used']


def test_business_login_indicators_remain_strict():
    assert interpret('wb',{'ok':1,'data':{'login':False}})[0]=='auth_required'
    assert interpret('xhs',{'code':-100})[0]=='auth_required'
    assert interpret('zhihu',{'error':{'code':100}})[0]=='auth_required'
    assert interpret('zhihu',{'error':{'code':403}})[0]=='indeterminate'
    assert interpret('ks',{'data':{'visionProfileUserList':{'result':True}}})[0]=='indeterminate'


@pytest.mark.asyncio
async def test_main_site_cookie_is_not_sent_to_different_weibo_domain(tmp_path):
    paths,store,job=setup(tmp_path,'wb')
    save_collection_account(paths,'wb','selected',{'cookies':[{'name':'fixture','value':'secret','domain':'.weibo.com','path':'/','expires':-1,'secure':True}],'origins':[]})
    async with AsyncExitStack() as resources:
        ctx=JobContext(job['id'],job['params'],store,paths,resources)
        result=await validate_session(ctx,'wb','selected',transport=httpx.MockTransport(lambda r:pytest.fail('Do not attempt a known anonymous probe')))
    assert result['state']=='indeterminate' and result['reason_code']=='selected_state_has_no_endpoint_cookies'
    assert result['network_used'] is False


@pytest.mark.asyncio
@pytest.mark.parametrize('platform',['xhs','zhihu'])
async def test_actual_existing_signer_wiring_with_only_network_mocked(tmp_path,platform):
    paths,store,job=setup(tmp_path,platform)
    state=AccountStore(paths).state(platform,'selected')
    state['cookies'].append({'name':'a1' if platform=='xhs' else 'd_c0',
        'value':'test_local_signature_cookie','domain':'.xiaohongshu.com' if platform=='xhs' else '.zhihu.com',
        'path':'/','expires':-1,'httpOnly':True,'secure':True,'sameSite':'Lax'})
    save_collection_account(paths,platform,'selected',state)
    seen=[]
    def respond(request):
        seen.append(request)
        if platform=='xhs':
            assert request.headers.get('x-s') and request.headers.get('x-t')
            return httpx.Response(200,json={'data':{'result':{'success':True}}})
        assert request.headers.get('x-zse-96') and request.headers.get('x-zst-81')
        assert request.url.path=='/api/v4/me'
        return httpx.Response(200,json={'uid':'fixture_identity','name':'fixture_name'})
    async with AsyncExitStack() as resources:
        ctx=JobContext(job['id'],job['params'],store,paths,resources)
        result=await validate_session(ctx,platform,'selected',transport=httpx.MockTransport(respond))
    assert len(seen)==1,result
    assert result['state']==('indeterminate' if platform=='xhs' else 'valid'),result
    assert 'test_local_signature_cookie' not in json.dumps(result)
