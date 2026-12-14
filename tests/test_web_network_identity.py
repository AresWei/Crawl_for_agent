"""Real loopback origin and forwarding proxies exercise the shared job runtime."""
import asyncio
import http.client
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from test_web import runtime
from research_crawler.core.accounts import ProxyStore
from research_crawler.web.configs import normalize_params
from research_crawler.web.user_agents import UserAgentGenerator


@pytest.fixture
def identity_network():
    counts={};observed=[];entered=threading.Event();release=threading.Event()
    class Origin(BaseHTTPRequestHandler):
        def do_GET(self):
            counts[self.path]=counts.get(self.path,0)+1
            if self.path=='/slow':entered.set();release.wait(8)
            status=502 if self.path in {'/retry','/resume'} and counts[self.path]==1 else 200
            data=b'<html><body><article>Original research evidence.</article><aside>Supporting source evidence.</aside></body></html>'
            self.send_response(status);self.send_header('Content-Type','text/html');self.send_header('Content-Length',str(len(data)));self.end_headers()
            try:self.wfile.write(data)
            except (BrokenPipeError,ConnectionResetError):pass
        def log_message(self,*args):pass
    servers=[ThreadingHTTPServer(('127.0.0.1',0),Origin)]
    def proxy(alias):
        class Forwarder(BaseHTTPRequestHandler):
            def do_GET(self):
                target=urlsplit(self.path)
                observed.append((alias,target.path,self.headers.get('User-Agent')))
                assert target.hostname=='127.0.0.1'
                conn=http.client.HTTPConnection(target.hostname,target.port,timeout=10)
                try:
                    conn.request('GET',target.path or '/',headers={'User-Agent':self.headers.get('User-Agent','')})
                    response=conn.getresponse();data=response.read()
                    self.send_response(response.status);self.send_header('Content-Type','text/html');self.send_header('Content-Length',str(len(data)));self.end_headers()
                    try:self.wfile.write(data)
                    except (BrokenPipeError,ConnectionResetError):pass
                finally:conn.close()
            def log_message(self,*args):pass
        return Forwarder
    servers.extend(ThreadingHTTPServer(('127.0.0.1',0),proxy(name)) for name in ('one','two'))
    threads=[threading.Thread(target=server.serve_forever,daemon=True) for server in servers]
    for thread in threads:thread.start()
    yield f'http://127.0.0.1:{servers[0].server_port}',servers[1:],observed,entered,release
    release.set()
    for server in servers:server.shutdown();server.server_close()
    for thread in threads:thread.join(timeout=2)


def configure(tmp_path,network):
    paths,store,runner=runtime(tmp_path)
    for name,server in zip(('one','two'),network[1]):ProxyStore(paths).save(name,f'http://127.0.0.1:{server.server_port}')
    return store,runner


def params(base,paths):
    return {'urls':[base+path for path in paths],'render':'http','concurrency':1,'max_pages':10,
        'proxy_policy':{'names':['one','two']},'user_agent_mode':'synthetic',
        'user_agent_generator_config':{'device_type':'desktop','os_type':'windows','browser_type':'chrome','num_browsers':1}}


@pytest.mark.asyncio
async def test_actual_proxy_retry_and_css_scopes_share_one_ua(tmp_path,identity_network,monkeypatch):
    base,_,observed,_,_=identity_network;store,runner=configure(tmp_path,identity_network)
    original=UserAgentGenerator.generate;selections=[]
    def generate(self,**options):selections.append(1);return original(self,**options)
    monkeypatch.setattr(UserAgentGenerator,'generate',generate)
    options=params(base,['/retry','/second'])
    options.update(dispatch={'max_retries':1,'max_delay':.01},run_configs=[
        {'url_matcher':'*/retry','css_selector':'article'},{'url_matcher':'*','css_selector':'aside'}])
    job=store.create_job('web.collect',options);result=await runner.run(job['id'])
    assert result['status']=='complete',result
    assert [(name,path) for name,path,_ in observed]==[('one','/retry'),('one','/retry'),('two','/second')]
    assert len(selections)==1 and len({ua for _,_,ua in observed})==1
    cursor=store.checkpoint(job['id'],'web')['cursor']
    assert len(cursor['user_agents'])==1 and len(cursor['proxy_policies'])==1
    assert result['summary']['requests']==3
    identity=store.observations(job['id'])[0]['payload']['network_identity']
    assert identity['proxy']['alias']=='one' and identity['user_agent']['source']=='synthetic'
    assert set(identity['user_agent'])=={'source','config_sha256','choice_sha256','limitations'}


@pytest.mark.asyncio
async def test_failed_source_resume_restores_actual_proxy_and_ua_without_generation(tmp_path,identity_network,monkeypatch):
    base,_,observed,_,_=identity_network;store,runner=configure(tmp_path,identity_network)
    job=store.create_job('web.collect',params(base,['/resume']))
    assert (await runner.run(job['id']))['status']=='partial'
    def forbidden(*args,**kwargs):raise AssertionError('Resume must not regenerate a User-Agent')
    monkeypatch.setattr(UserAgentGenerator,'generate',forbidden)
    store.transition(job['id'],'pending')
    result=await runner.run(job['id']);assert result['status']=='complete',result
    assert len(observed)==2 and observed[0]==observed[1]


@pytest.mark.asyncio
async def test_cancel_before_response_preserves_selection_for_resume(tmp_path,identity_network,monkeypatch):
    base,_,observed,entered,release=identity_network;store,runner=configure(tmp_path,identity_network)
    job=store.create_job('web.collect',params(base,['/slow']))
    task=asyncio.create_task(runner.run(job['id']))
    try:
        assert await asyncio.to_thread(entered.wait,5)
        store.request_action(job['id'],'pause')
        result=await asyncio.wait_for(task,5);assert result['status']=='paused',result
        cursor=store.checkpoint(job['id'],'web')['cursor']
        assert len(cursor['user_agents'])==1 and len(cursor['proxy_policies'])==1 and cursor['pending']
        def forbidden(*args,**kwargs):raise AssertionError('Paused source must retain identity')
        monkeypatch.setattr(UserAgentGenerator,'generate',forbidden)
        release.set();store.transition(job['id'],'pending')
        result=await runner.run(job['id']);assert result['status']=='complete',result
        assert observed[0]==observed[1]
    finally:
        release.set()
        if not task.done():task.cancel()
        await asyncio.gather(task,return_exceptions=True)


@pytest.mark.asyncio
async def test_per_url_explicit_ua_overrides_enclosing_generator(tmp_path,identity_network):
    base,_,observed,_,_=identity_network;store,runner=configure(tmp_path,identity_network)
    options=params(base,['/first','/second'])
    options['run_configs']=[{'url_matcher':'*/first','user_agent':'ResearchFirst/1'},
                            {'url_matcher':'*','user_agent':'ResearchSecond/2'}]
    job=store.create_job('web.collect',options);result=await runner.run(job['id'])
    assert result['status']=='complete',result
    assert [ua for _,_,ua in observed]==['ResearchFirst/1','ResearchSecond/2']
    assert len(store.checkpoint(job['id'],'web')['cursor']['user_agents'])==2


def test_typed_configuration_maps_source_ua_and_proxy_fields():
    result=normalize_params({'browser_config':{'user_agent_mode':'synthetic','user_agent_generator_config':{'num_browsers':1}},
        'run_config':{'proxy_rotation_strategy':{'names':['one','two']}}})
    assert result['user_agent_mode']=='synthetic' and result['user_agent_generator_config']=={'num_browsers':1}
    assert result['proxy_policy']=={'names':['one','two']}


@pytest.mark.asyncio
async def test_per_url_generator_overrides_inherited_explicit_but_rejects_same_scope_conflict(tmp_path,identity_network):
    base,_,observed,_,_=identity_network;store,runner=configure(tmp_path,identity_network)
    options={'urls':[base+'/first'],'render':'http','user_agent':'Enclosing/1',
        'headers':{'User-Agent':'Enclosing/1'},'browser_options':{'user_agent':'Enclosing/1'},
        'run_configs':[{'user_agent_mode':'synthetic','user_agent_generator_config':{'num_browsers':1}}]}
    job=store.create_job('web.collect',options);result=await runner.run(job['id'])
    assert result['status']=='complete',result
    receipt=store.observations(job['id'])[0]['payload']['network_identity']['user_agent']
    assert receipt['source']=='synthetic'
    options['run_configs'][0]['user_agent']='Conflicting/2'
    job=store.create_job('web.collect',options);result=await runner.run(job['id'])
    assert result['status']=='partial' and result['summary']['failed']==1
