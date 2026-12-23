"""Seeder cache evidence using real loopback HTTP, jobs and protected identities."""
from account_fixtures import save_collection_account, managed_login_params
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import httpx

from research_crawler.core.accounts import AccountStore, ProxyStore
from research_crawler.discovery import runtime as discovery
from research_crawler.discovery.cache import DiscoveryCache
from test_discovery_selection import runtime


@pytest.fixture
def cache_sites():
    state = {'lastmod': '2026-01-01', 'path': '/one'}
    requests, ports = [], []
    with ExitStack() as cleanup:
        for _ in range(2):
            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *args): pass
                def do_HEAD(self): self.respond(False)
                def do_GET(self): self.respond(True)
                def respond(self, body_allowed):
                    path = urlsplit(self.path).path
                    requests.append((self.server.server_port, self.command, path, self.headers.get('Cookie')))
                    status = 200
                    if path == '/robots.txt':
                        body = 'User-agent: *\nAllow: /'
                    elif path == '/sitemap.xml':
                        lastmod = '<lastmod>'+state['lastmod']+'</lastmod>' if state['lastmod'] else ''
                        body = '<urlset><url><loc>'+state['path']+'</loc>'+lastmod+'</url></urlset>'
                    elif path in ('/one', '/two'):
                        body = '<title>Actual fixture document</title>'
                    elif path == '/cc':
                        body = '{"url":"https://example.test/archived","timestamp":"20260101"}\n'
                    else: status, body = 404, 'Absent'
                    data = body.encode()
                    self.send_response(status)
                    self.send_header('Content-Type', 'text/html; charset=utf-8')
                    self.send_header('Content-Length', str(len(data)))
                    self.send_header('Set-Cookie', 'server_secret=not-for-cache; Path=/')
                    self.end_headers()
                    if body_allowed: self.wfile.write(data)
            server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            cleanup.callback(thread.join); cleanup.callback(server.server_close); cleanup.callback(server.shutdown)
            ports.append(server.server_port)
        yield 'http://127.0.0.1:'+str(ports[0]), ports, state, requests


async def run_job(store, runner, base, **options):
    params = {'url': base+'/sitemap.xml', 'sources': ['sitemap'], 'extract_head': True,
              'discovery_cache': True, 'validate_sitemap_lastmod': False, **options}
    job = store.create_job('web.seed', params)
    return job, await runner.run(job['id'])


@pytest.mark.asyncio
async def test_cross_job_hits_ttl_force_and_live_head_are_distinct(tmp_path, cache_sites, monkeypatch):
    base, _, _, requests = cache_sites
    clock = [1700000000.0]
    monkeypatch.setattr(discovery, 'DiscoveryCache', lambda ctx: DiscoveryCache(ctx, clock=lambda: clock[0]))
    store, runner = runtime(tmp_path)
    first_job, first = await run_job(store, runner, base, cache_ttl_hours=1)
    assert first['status'] == 'complete' and first['summary']['requests'] == 3
    first_docs = {row['payload']['kind']: row['payload'] for row in store.observations(first_job['id']) if row['kind'] == 'document'}
    second_job, second = await run_job(store, runner, base, cache_ttl_hours=1)
    assert second['status'] == 'complete' and second['summary']['requests'] == 1
    assert second['summary']['discovery_cache']['hits'] == 2
    for row in store.observations(second_job['id']):
        payload = row['payload']
        if row['kind'] == 'document' and payload['kind'] in ('sitemap', 'validate'):
            original = first_docs[payload['kind']]
            assert payload['source_fetched_at'] == original['source_fetched_at']
            assert payload['response_sha256'] == original['response_sha256']
            assert payload['cache']['source_job_id'] == first_job['id']
            assert payload['cache']['network_acquired_this_job'] is False
    assert second['summary']['results'][0]['live_checked_this_job'] is False
    _, live = await run_job(store, runner, base, extract_head=False, check_live=True, cache_ttl_hours=1)
    assert live['summary']['requests'] == 2
    assert requests[-1][1:3] == ('HEAD', '/one')
    _, live_hit = await run_job(store, runner, base, extract_head=False, check_live=True, cache_ttl_hours=1)
    assert live_hit['summary']['requests'] == 1 and live_hit['summary']['discovery_cache']['hits'] == 2
    _, forced = await run_job(store, runner, base, force=True, cache_ttl_hours=1)
    assert forced['summary']['requests'] == 3 and forced['summary']['discovery_cache']['hits'] == 0
    clock[0] += 3601
    _, expired = await run_job(store, runner, base, cache_ttl_hours=1)
    assert expired['summary']['requests'] == 3 and expired['summary']['discovery_cache']['hits'] == 0


@pytest.mark.asyncio
async def test_sitemap_xml_lastmod_validation_and_unknown_signal(tmp_path, cache_sites):
    base, _, state, _ = cache_sites
    store, runner = runtime(tmp_path)
    first_job, first = await run_job(store, runner, base, validate_sitemap_lastmod=True)
    second_job, second = await run_job(store, runner, base, validate_sitemap_lastmod=True)
    assert first['status'] == second['status'] == 'complete'
    assert second['summary']['requests'] == 2  # robots + actual sitemap XML validation
    sitemap = next(row['payload'] for row in store.observations(second_job['id']) if row['kind']=='document' and row['payload']['kind']=='sitemap')
    assert sitemap['cache']['source_job_id'] == first_job['id']
    assert sitemap['cache']['validation']['method'] == 'GET'
    assert sitemap['cache']['validation']['outcome'] == 'lastmod_not_newer'
    state.update(lastmod='2026-02-01', path='/two')
    _, changed = await run_job(store, runner, base, validate_sitemap_lastmod=True)
    assert changed['status']=='complete' and changed['summary']['requests']==3
    assert {item['url'] for item in changed['summary']['results']} == {base+'/two'}
    state['lastmod'] = None
    third_job, unknown = await run_job(store, runner, base, validate_sitemap_lastmod=True)
    sitemap = next(row['payload'] for row in store.observations(third_job['id']) if row['kind']=='document' and row['payload']['kind']=='sitemap')
    assert unknown['status']=='complete'
    assert sitemap['cache']['validation']['outcome']=='lastmod_unavailable'
    assert sitemap['cache']['freshness_scope']=='ttl_only'


@pytest.mark.asyncio
async def test_account_and_proxy_content_rotation_partition_without_secrets(tmp_path, cache_sites):
    base, ports, _, requests = cache_sites
    store, runner = runtime(tmp_path)
    _, anonymous = await run_job(store, runner, base)
    accounts = AccountStore(runner.paths)
    def save_account(value):
        save_collection_account(runner.paths,'web', 'fixture', {'cookies': [{'name':'auth', 'value':value,
            'domain':'127.0.0.1', 'path':'/', 'expires':-1, 'secure':False, 'httpOnly':True, 'sameSite':'Lax'}]}, domains=['127.0.0.1'])
    save_account('private-one')
    _, first = await run_job(store, runner, base, account='fixture')
    _, hit = await run_job(store, runner, base, account='fixture')
    assert anonymous['summary']['requests']==first['summary']['requests']==3 and hit['summary']['requests']==1
    save_account('private-two')
    _, changed = await run_job(store, runner, base, account='fixture')
    assert changed['summary']['requests']==3
    proxies = ProxyStore(runner.paths)
    proxies.save('fixture-proxy', base)
    _, proxy_one = await run_job(store, runner, base, proxy_id='fixture-proxy')
    proxies.save('fixture-proxy', 'http://127.0.0.1:'+str(ports[1]))
    before = len(requests)
    _, proxy_two = await run_job(store, runner, base, proxy_id='fixture-proxy')
    assert proxy_one['summary']['requests']==proxy_two['summary']['requests']==3
    assert all(row[0]==ports[1] for row in requests[before:])
    for path in (runner.paths.root/'cache/discovery').glob('*.json'):
        text=path.read_text(encoding='utf-8')
        assert 'private-one' not in text and 'private-two' not in text and 'not-for-cache' not in text
        assert len(path.stem)==64


@pytest.mark.asyncio
async def test_cache_validation_respects_budget_and_pause_before_network(tmp_path, cache_sites):
    base, _, _, requests = cache_sites
    store, runner = runtime(tmp_path)
    await run_job(store, runner, base)
    before=len(requests)
    job, limited = await run_job(store, runner, base, max_requests=1, validate_sitemap_lastmod=True)
    assert limited['status']=='partial' and limited['summary']['reason']=='request_budget'
    assert len(requests)-before==1 and not store.checkpoint(job['id'],'url_seeding')['exhausted']
    paused=store.create_job('web.seed', {'url':base+'/sitemap.xml','sources':['sitemap'],'discovery_cache':True})
    original=runner.handlers['web.seed']
    async def request_pause(ctx):
        store.request_action(ctx.job_id,'pause')
        return await original(ctx)
    runner.handlers['web.seed']=request_pause
    before=len(requests)
    result=await runner.run(paused['id'])
    assert result['status']=='paused' and len(requests)==before


@pytest.mark.asyncio
async def test_cc_snapshot_cache_and_disk_cap_use_shared_http(tmp_path, cache_sites, monkeypatch):
    base, _, _, requests=cache_sites
    monkeypatch.setitem(discovery.SERVICE_HOSTS,'cc',None)  # Fixture uses selected loopback HTTP, not the production HTTPS index.
    store,runner=runtime(tmp_path)
    async def handler(ctx):
        cache=DiscoveryCache(ctx)
        item={'kind':'cc','url':base+'/cc'}
        config=discovery.settings({'url':base,'sources':['cc']},False)
        async def local_index(context, selected, options):
            # Actual loopback fixture endpoint; production CC host routing is
            # separately exercised by the existing archive integration tests.
            return await discovery.fetch_document(context, {**selected,'kind':'sitemap'}, options)
        response=await cache.acquire(item,config,local_index)
        assert json.loads(response['content'])['url']=='https://example.test/archived'
        await cache.save(item,response,config)
        return {'status':'complete','cache':cache.evidence(),'receipt':response['cache']}
    runner.register('cache.fixture',handler)
    async def run(**params):
        return await runner.run(store.create_job('cache.fixture',{'discovery_cache':True,**params})['id'])
    first=await run();second=await run()
    assert first['status']==second['status']=='complete'
    assert first['summary']['cache']['misses']==1 and second['summary']['cache']['hits']==1
    assert len(requests)==1 and second['summary']['receipt']['network_acquired_this_job'] is False
    directory=runner.paths.root/'cache/discovery'
    next(directory.glob('*.json')).write_text('invalid JSON',encoding='utf-8')
    repaired=await run()
    assert repaired['status']=='complete' and repaired['summary']['cache']['misses']==1 and len(requests)==2
    # A bounded full directory skips optional cache writes without hiding data.
    (directory/('f'*64+'.json')).write_bytes(b'x'*1024)
    forced=await run(force=True,discovery_cache_max_bytes=1024)
    assert forced['status']=='complete' and forced['summary']['cache']['write_skips']==1


@pytest.mark.asyncio
async def test_cached_redirect_cannot_cross_primary_host_scope(tmp_path, monkeypatch):
    from test_seeding import setup
    requested=[]
    def respond(request):
        requested.append(str(request.url))
        if request.url.path=='/robots.txt':return httpx.Response(404)
        if request.url.path=='/sitemap.xml':
            return httpx.Response(200,text='<sitemapindex><sitemap><loc>https://b.test/shared.xml</loc></sitemap></sitemapindex>')
        if request.url.host=='b.test':return httpx.Response(302,headers={'location':'https://a.test/final.xml'})
        assert request.url.host=='a.test' and request.url.path=='/final.xml'
        return httpx.Response(200,text='<urlset><url><loc>https://a.test/article</loc></url></urlset>')
    store,runner=setup(tmp_path,monkeypatch,respond)
    common={'sources':['sitemap'],'allowed_hosts':['b.test'],'discovery_cache':True,'validate_sitemap_lastmod':False}
    first=await runner.run(store.create_job('web.seed',{'url':'https://a.test/sitemap.xml',**common})['id'])
    assert first['status']=='complete'
    params={'url':'https://c.test/sitemap.xml',**common}
    async def other_primary():
        before=len(requested);job=store.create_job('web.seed',params);result=await runner.run(job['id'])
        assert result['status']=='partial' and result['summary']['returned']==0
        assert 'https://b.test/shared.xml' in requested[before:]
        assert 'https://a.test/final.xml' not in requested[before:]
        docs=[row for row in store.observations(job['id']) if row['kind']=='document']
        assert all(row['url']!='https://a.test/final.xml' for row in docs)
    await other_primary()  # Same explicit B, different primary => different key.
    directory=runner.paths.root/'cache/discovery'
    cached=next(json.loads(path.read_text()) for path in directory.glob('*.json')
                if json.loads(path.read_text())['response']['url']=='https://a.test/final.xml')
    cache=DiscoveryCache(SimpleNamespace(params=params,paths=runner.paths))
    key=cache.key({'kind':'sitemap','url':'https://b.test/shared.xml'},discovery.settings(params,False))
    cached['key']=key
    (directory/(key+'.json')).write_text(json.dumps(cached),encoding='utf-8')
    await other_primary()  # Even a correctly keyed transplanted entry is rechecked.
