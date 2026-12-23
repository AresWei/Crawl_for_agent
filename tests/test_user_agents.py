import asyncio
import json
import random

import httpx
import pytest

from research_crawler.web.user_agents import resolve_user_agent,UAGen,UserAgentGenerator,ONLINE_SOURCE

CHROME='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/123.0.1.2 Safari/537.36'


@pytest.mark.asyncio
async def test_explicit_consistency_defaults_and_snapshot_header_integrity():
    assert await resolve_user_agent({}) is None
    params={'user_agent':CHROME,'headers':{'user-agent':CHROME},'browser_options':{'user_agent':CHROME}}
    receipt=await resolve_user_agent(params)
    assert receipt['headers']['User-Agent']==CHROME and 'Chromium";v="123' in receipt['client_hints']
    snapshot=json.loads(json.dumps(receipt));snapshot['headers']={'Authorization':'do-not-send'}
    restored=await resolve_user_agent(params,snapshot)
    assert restored['headers']==receipt['headers'] and 'Authorization' not in restored['headers']
    with pytest.raises(ValueError,match='different configuration'):await resolve_user_agent({'user_agent':'different'},receipt)
    snapshot['user_agent']='tampered'
    with pytest.raises(ValueError,match='integrity'):await resolve_user_agent(params,snapshot)


@pytest.mark.asyncio
async def test_synthetic_constraints_and_resume_do_not_reselect(monkeypatch):
    params={'user_agent_mode':'synthetic','user_agent_generator_config':{'device_type':'desktop','os_type':'windows','browser_type':'chrome','num_browsers':1}}
    receipt=await resolve_user_agent(params)
    assert 'Windows NT 10.0' in receipt['user_agent'] and 'Chrome/' in receipt['user_agent']
    monkeypatch.setattr(random,'choice',lambda _:(_ for _ in ()).throw(AssertionError('Resume must retain selection')))
    assert (await resolve_user_agent(params,receipt))['user_agent']==receipt['user_agent']


@pytest.mark.asyncio
@pytest.mark.parametrize('params',[
    {'user_agent':'ok\r\nCookie: secret'},
    {'user_agent':'one','headers':{'User-Agent':'two'}},
    {'user_agent_mode':'random','user_agent':CHROME},
    {'user_agent_generator_config':{'min_version':100}},
    {'user_agent_mode':'synthetic','user_agent_generator_config':{'unknown':True}},
    {'user_agent_mode':'synthetic','user_agent_generator_config':{'device_type':'desktop','os_type':'ios'}},
    {'user_agent_mode':'synthetic','user_agent_generator_config':{'browser_type':'firefox','num_browsers':3}},
    {'user_agent_mode':'synthetic','user_agent_generator_config':{'device_brand':'not-source-data','os_type':'android'}},
    {'user_agent_mode':'random','user_agent_generator_config':{'pct_threshold':1}},
])
async def test_reject_conflicting_or_silently_ignored_source_options(params):
    with pytest.raises(ValueError):await resolve_user_agent(params)


@pytest.mark.asyncio
async def test_actual_valid_dataset_selection():
    pytest.importorskip('fake_useragent')
    receipt=await resolve_user_agent({'user_agent_mode':'random','user_agent_generator_config':{'browsers':['Chrome'],'os':['Windows'],'platforms':['desktop'],'min_version':120}})
    assert 'Chrome/' in receipt['user_agent'] and 'Windows' in receipt['user_agent']
    assert receipt['source']=='random'


@pytest.mark.asyncio
async def test_online_shared_client_filters_bounded_rows_and_resume_without_network():
    calls=[]
    def response(request):
        calls.append(str(request.url));assert str(request.url)==ONLINE_SOURCE
        rows=[{'ua':'Mozilla/5.0 Firefox/110.0','pct':99},{'ua':CHROME,'pct':20}]
        return httpx.Response(200,content=('<div id="most-common-desktop-useragents-json-csv"><div><textarea>'+json.dumps(rows)+'</textarea></div></div>').encode())
    params={'user_agent_mode':'online','user_agent_generator_config':{'browsers':['Chrome'],'min_version':120,'pct_threshold':10}}
    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        receipt=await resolve_user_agent(params,client=client)
        restored=await resolve_user_agent(params,receipt)
    assert receipt['user_agent']==CHROME and restored['user_agent']==CHROME
    assert len(calls)==1 and receipt['source_details']['rows']==2


@pytest.mark.asyncio
async def test_online_failure_has_explicit_fallback_without_exception_body():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request:httpx.Response(403,text='sensitive upstream body'))) as client:
        receipt=await resolve_user_agent({'user_agent_mode':'online','user_agent_generator_config':{'fallback':'SelectedFallback/1'}},client=client)
    assert receipt['user_agent']=='SelectedFallback/1' and receipt['source_details']['status']=='unavailable'
    assert 'sensitive' not in json.dumps(receipt)


def test_source_client_hints_contract_is_not_browser_attestation():
    assert UAGen.generate_client_hints('Firefox/120.0')=='""'
    assert 'Safari' in UAGen.generate_client_hints('Version/17.0 Safari/605.1.15')
    assert UserAgentGenerator().parse_user_agent(CHROME)=={'chrome':'123'}
