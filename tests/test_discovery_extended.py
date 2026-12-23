import json
from urllib.parse import parse_qs, urlsplit
import httpx
import pytest
from test_seeding import setup
from research_crawler.discovery.archives import parse_wayback, parse_crt


@pytest.mark.asyncio
async def test_cc_pages_checkpoint_resume_no_page_replay(tmp_path, monkeypatch):
    requested=[]
    def respond(request):
        requested.append(str(request.url))
        assert request.url.host=='index.commoncrawl.org'
        assert request.url.params['url']=='site.test'
        if request.url.params.get('showNumPages'): return httpx.Response(200,json={'pages':3})
        page=int(request.url.params['page'])
        return httpx.Response(200,text=json.dumps({'url':f'https://site.test/{page}','status':'200','timestamp':'20250102030405'}))
    store,runner=setup(tmp_path,monkeypatch,respond)
    job=store.create_job('web.seed',{'url':'https://site.test','sources':['cc'],'cc_index':'CC-MAIN-2026-40','max_documents':1})
    result=await runner.run(job['id'])
    assert result['status']=='partial' and result['summary']['pending']==3
    for _ in range(3):
        store.transition(job['id'],'pending');result=await runner.run(job['id'])
    assert result['status']=='complete',result
    assert len(requested)==4 and len(set(requested))==4
    assert result['summary']['returned']==3
    assert all(not x['page_fetched'] for x in result['summary']['results'])
    assert not result['summary']['coverage']['full_domain_coverage']


@pytest.mark.asyncio
async def test_cc_page_cap_and_wayback_resume_are_explicit(tmp_path,monkeypatch):
    requests=[]
    def respond(request):
        requests.append(request)
        if request.url.host=='index.commoncrawl.org':
            if request.url.params.get('showNumPages'): return httpx.Response(200,json={'pages':5})
            return httpx.Response(200,text=json.dumps({'url':'https://site.test/cc','status':'200'}))
        assert request.url.host=='web.archive.org'
        assert request.url.params['matchType']=='host' and request.url.params['showResumeKey']=='true'
        header=['original','timestamp','mimetype','statuscode','digest']
        if 'resumeKey' not in request.url.params:
            return httpx.Response(200,json=[header,['https://site.test/a','20250102030405','text/html','200','a'],[],['site%29%2Fa+2025!']])
        assert request.url.params['resumeKey']=='site%29%2Fa+2025!'
        return httpx.Response(200,json=[header,['https://site.test/b','20260102030405','text/html','200','b']])
    store,runner=setup(tmp_path,monkeypatch,respond)
    cc=store.create_job('web.seed',{'url':'https://site.test','sources':['cc'],'cc_index':'CC-MAIN-2026-40','cc_max_pages':1})
    result=await runner.run(cc['id'])
    assert result['status']=='partial' and 'cc_page_budget' in result['summary']['coverage']['limits']
    wb=store.create_job('web.map',{'url':'https://site.test','sources':['wayback'],'max_documents':1})
    result=await runner.run(wb['id'])
    assert result['status']=='partial' and result['summary']['pending']==1
    store.transition(wb['id'],'pending');result=await runner.run(wb['id'])
    assert result['status']=='complete' and result['summary']['returned']==2
    assert result['summary']['results'][0]['archive_timestamp']=='20250102030405'
    assert all(not x['live_checked'] for x in result['summary']['results'])


@pytest.mark.asyncio
async def test_ct_candidates_never_expand_target_or_fetch_hosts(tmp_path,monkeypatch):
    requested=[]
    def respond(request):
        requested.append(str(request.url));assert request.url.host=='crt.sh'
        return httpx.Response(200,json=[{'id':42,'common_name':'*.site.test','name_value':'A.site.test\nsite.test\nattacker.test\nsite.test.attacker.test'}])
    store,runner=setup(tmp_path,monkeypatch,respond)
    job=store.create_job('web.map',{'url':'https://site.test','sources':['crt']})
    result=await runner.run(job['id'])
    assert result['status']=='complete',result
    assert len(requested)==1 and result['summary']['allowed_hosts']==['site.test']
    hosts={x['host']:x for x in result['summary']['host_candidates']}
    assert set(hosts)=={'site.test','a.site.test'}
    assert not hosts['a.site.test']['selected_for_collection'] and not hosts['a.site.test']['live_checked']
    assert {x['url'] for x in result['summary']['results']}=={'https://site.test/'}


@pytest.mark.asyncio
async def test_archive_redirect_never_carries_site_account_or_changes_service(tmp_path,monkeypatch):
    requested=[]
    def respond(request):
        requested.append(request.url.host)
        assert not request.headers.get('cookie')
        return httpx.Response(302,headers={'location':'https://outside.test/private'})
    store,runner=setup(tmp_path,monkeypatch,respond)
    job=store.create_job('web.map',{'url':'https://site.test','sources':['wayback'],'account':'absent-site-account'})
    result=await runner.run(job['id'])
    assert result['status']=='partial'
    assert requested==['web.archive.org']
    assert result['summary']['errors'][0]['reason']=='redirect_outside_selected_hosts'


@pytest.mark.asyncio
async def test_wayback_repeated_cursor_and_page_cap_not_complete(tmp_path,monkeypatch):
    def respond(request):
        return httpx.Response(200,json=[['original'],['https://site.test/a'],[],['same-cursor']])
    store,runner=setup(tmp_path,monkeypatch,respond)
    job=store.create_job('web.map',{'url':'https://site.test','sources':['wayback'],'wayback_max_pages':1})
    result=await runner.run(job['id'])
    assert result['status']=='partial' and 'wayback_page_budget' in result['summary']['coverage']['limits']
    repeat=store.create_job('web.map',{'url':'https://site.test','sources':['wayback'],'wayback_max_pages':3})
    result=await runner.run(repeat['id'])
    assert result['status']=='partial' and result['summary']['errors'][0]['reason']=='repeated_wayback_resume_key'


def test_archive_parsers_reject_malformed_payloads():
    with pytest.raises(ValueError): parse_wayback(json.dumps([['original'],['https://site.test'],[],[]]))
    with pytest.raises(ValueError): parse_wayback('{}')
    with pytest.raises(ValueError): parse_crt('{}','site.test')
