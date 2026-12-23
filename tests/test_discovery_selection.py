"""Real loopback transport for finite discovery selections and resumed scoring."""
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import math
import threading

import pytest

from research_crawler.adapters.seeding import register
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.store import Store
from research_crawler.discovery.runtime import settings
from research_crawler.discovery.source_algorithms import SourceAlgorithms


@pytest.fixture
def sites():
    endpoints, observed = [], []
    with ExitStack() as cleanup:
        for _ in range(2):
            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_GET(self):
                    observed.append((self.headers['Host'], self.path))
                    status = 200
                    if self.path == '/robots.txt':
                        body = 'User-agent: *\nAllow: /'
                    elif self.path == '/sitemap.xml':
                        body = '<urlset><url><loc>/from_sitemap</loc></url></urlset>'
                    elif self.path == '/feed':
                        body = '<rss><channel><item><link>/from_feed</link></item></channel></rss>'
                    elif self.path in ('/', '/start'):
                        body = ('<html><head><link rel="preload" href="/preloaded_article">'
                                '<link rel="preload" href="/asset.js">'
                                '<link rel="preload" href="http://unselected.invalid/article"></head>'
                                '<body><a href="/telescope">Research</a><a href="/gardening">Garden</a></body></html>')
                    elif self.path == '/scoring':
                        body = '<a href="/one">One</a><a href="/two">Two</a>'
                    elif self.path == '/one':
                        body = '<title>telescope</title>'
                    elif self.path == '/two':
                        body = '<title>telescope garden</title>'
                    elif self.path == '/known':
                        body = '<title>Distinct real page</title><p>Actual useful content.</p>'
                    else:
                        status, body = 404, 'Absent fixture page'
                    encoded = body.encode()
                    self.send_response(status)
                    self.send_header('Content-Type', 'text/html; charset=utf-8')
                    self.send_header('Content-Length', str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)

            server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            cleanup.callback(thread.join)
            cleanup.callback(server.server_close)
            cleanup.callback(server.shutdown)
            endpoints.append(server.server_port)
        yield endpoints, observed


def runtime(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    register(runner)
    return store, runner


@pytest.mark.asyncio
async def test_selected_hosts_have_independent_local_sources_and_preload(tmp_path, sites):
    ports, requests = sites
    origins = [f'http://127.0.0.1:{ports[0]}', f'http://localhost:{ports[1]}']
    store, runner = runtime(tmp_path)
    job = store.create_job('web.map', {'url': origins[0]+'/start',
        'allowed_hosts': [f'localhost:{ports[1]}'],
        'sources': ['robots', 'sitemap', 'homepage', 'feed', 'probe'],
        'probe_paths': ['/known'], 'max_documents': 30})
    result = await runner.run(job['id'])
    assert result['status'] == 'complete', result
    summary = result['summary']
    urls = {item['url'] for item in summary['results']}
    for origin in origins:
        assert {origin+path for path in ('/from_sitemap', '/from_feed', '/known', '/preloaded_article')} <= urls
        host = origin.removeprefix('http://')
        assert {(host, path) for path in ('/robots.txt', '/sitemap.xml', '/feed', '/known')} <= set(requests)
    assert (origins[0].removeprefix('http://'), '/start') in requests
    assert (origins[1].removeprefix('http://'), '/') in requests
    assert not any(url.endswith('asset.js') or 'unselected.invalid' in url for url in urls)
    assert summary['requests'] == len(requests) and summary['network_bytes'] > 0
    assert all(item['discovery_evidence'] for item in summary['results'])
    checkpoint = store.checkpoint(job['id'], 'domain_mapping')
    assert checkpoint['exhausted'] and checkpoint['cursor']['pending'] == []


@pytest.mark.asyncio
async def test_threshold_is_inclusive_and_filters_persisted_urls(tmp_path, sites):
    ports, _ = sites
    base = f'http://127.0.0.1:{ports[0]}'
    exact = SourceAlgorithms()._calculate_url_relevance_score('telescope', base+'/telescope')
    store, runner = runtime(tmp_path)
    for threshold, expected in ((exact, {base+'/telescope'}), (math.nextafter(exact, math.inf), set())):
        job = store.create_job('web.map', {'url': base+'/', 'sources': ['homepage'],
            'query': 'telescope', 'score_threshold': threshold})
        result = await runner.run(job['id'])
        assert result['status'] == 'complete', result
        assert {item['url'] for item in result['summary']['results']} == expected
        observed = [row for row in store.observations(job['id']) if row['kind'] == 'url']
        assert {row['url'] for row in observed} == expected
        assert all(row['payload']['score_selection']['selected'] for row in observed)
        assert result['summary']['score_filter']['comparison'] == '>='


@pytest.mark.asyncio
async def test_partial_bm25_results_revoke_previous_selection_on_resume(tmp_path, sites):
    ports, requests = sites
    base = f'http://127.0.0.1:{ports[0]}'
    store, runner = runtime(tmp_path)
    job = store.create_job('web.map', {'url': base+'/scoring', 'sources': ['homepage'],
        'query': 'telescope', 'bm25': True, 'extract_head': True,
        'score_threshold': .5, 'max_documents': 3})
    first = await runner.run(job['id'])
    assert first['status'] == 'partial', first
    assert {item['url'] for item in first['summary']['results']} == {base+'/one', base+'/two'}
    assert first['summary']['score_filter']['status'] == 'partial'
    assert first['summary']['pending'] == 1
    store.transition(job['id'], 'pending')
    second = await runner.run(job['id'])
    assert second['status'] == 'complete', second
    assert {item['url'] for item in second['summary']['results']} == {base+'/two'}
    rows = [row for row in store.observations(job['id']) if row['kind'] == 'url']
    one = [row for row in rows if row['url'] == base+'/one']
    assert len(one) == 2 and one[0]['payload']['score_selection']['selected'] is True
    assert one[-1]['payload']['score_selection']['selected'] is False
    assert one[-1]['payload']['source_usable'] is False and one[-1]['coverage']['eligible'] is False
    assert len(requests) == 4 and len(set(requests)) == 4
    assert store.checkpoint(job['id'], 'domain_mapping')['exhausted']


def test_threshold_rejects_nonfinite_and_missing_query():
    for threshold in (True, '0.5', math.inf, math.nan):
        with pytest.raises(ValueError, match='score_threshold'):
            settings({'url': 'https://fixture.test', 'query': 'fixture', 'score_threshold': threshold}, True)
    with pytest.raises(ValueError, match='requires a query'):
        settings({'url': 'https://fixture.test', 'score_threshold': .5}, True)


@pytest.mark.asyncio
async def test_latched_request_budget_keeps_filtered_partial_candidates(tmp_path, sites):
    ports, requests = sites
    base = f'http://127.0.0.1:{ports[0]}'
    store, runner = runtime(tmp_path)
    job = store.create_job('web.map', {'url': base+'/scoring', 'sources': ['homepage'],
        'query': 'telescope', 'bm25': True, 'extract_head': True,
        'score_threshold': .5, 'max_documents': 10, 'max_requests': 2})
    result = await runner.run(job['id'])
    assert result['status'] == 'partial', result
    summary = result['summary']
    assert summary['reason'] == 'request_budget' and summary['coverage_complete'] is False
    assert {item['url'] for item in summary['results']} == {base+'/one', base+'/two'}
    assert summary['score_filter']['status'] == 'partial'
    assert summary['requests'] == len(requests) == 2
    assert [path for _, path in requests] == ['/robots.txt', '/scoring']
    checkpoint = store.checkpoint(job['id'], 'domain_mapping')
    assert not checkpoint['exhausted'] and checkpoint['metadata']['summary']['reason'] == 'request_budget'
    assert checkpoint['cursor']['score_filter'] == summary['score_filter']
    urls = [row for row in store.observations(job['id']) if row['kind'] == 'url']
    assert {row['url'] for row in urls} == {base+'/one', base+'/two'}
    assert all(row['payload']['score_selection']['selected'] for row in urls)
