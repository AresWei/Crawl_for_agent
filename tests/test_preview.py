import asyncio
import hashlib
import json
from pathlib import Path

import httpx
import pytest

from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.records import Record
from research_crawler.core.store import Store
from research_crawler.web.preview import preview_links
from test_web import site, runtime


@pytest.mark.upstream_source
def test_preview_pure_source_manifest():
    root=Path(__file__).resolve().parents[1]
    directory=root/'src/research_crawler/web'
    manifest=json.loads((directory/'preview-source-manifest.json').read_text())
    assert hashlib.sha256((directory/manifest['target']).read_bytes()).hexdigest()==manifest['target_sha256']
    for item in manifest['sources']:
        source=root/'upstream/crawl4ai'/('crawl4ai-'+manifest['upstream_commit'])/'crawl4ai'/item['path']
        assert hashlib.sha256(source.read_bytes()).hexdigest()==item['sha256']


async def preview_job(tmp_path, responder, options, params=None):
    paths=AppPaths.discover(tmp_path);paths.initialize()
    store=Store(paths.database);runner=JobRunner(store,paths)
    links=[{'href':'https://site.test/a','url':'https://site.test/a','text':'A','external':False},
           {'href':'https://site.test/b','url':'https://site.test/b','text':'B','external':False},
           {'href':'https://other.test/c','url':'https://other.test/c','text':'C','external':True}]
    async def handler(ctx):
        result=await preview_links(ctx,{'final_url':'https://site.test/','links':links},options,transport=httpx.MockTransport(responder))
        await ctx.commit_page('heads',[Record('fixture','preview','1','https://site.test/',result)],next_cursor=None,exhausted=True)
        return result
    runner.register('fixture',handler)
    job=store.create_job('fixture',params or {})
    result=await runner.run(job['id'])
    return store,result


@pytest.mark.asyncio
async def test_preview_filters_hashes_source_scoring_and_header_scope(tmp_path):
    seen=[]
    def responder(request):
        seen.append(str(request.url))
        assert 'authorization' not in request.headers
        assert request.headers['range']=='bytes=0-65535'
        return httpx.Response(200,headers={'content-type':'text/html'},content=b'<html><head><title>Research paper</title><meta name="description" content="source research"></head><body>NOT CAPTURED</body></html>')
    store,result=await preview_job(tmp_path,responder,{'include_patterns':['*/a'],'query':'research'},
        {'headers':{'Authorization':'private-fixture'},'score_links':True})
    assert result['status']=='complete'
    payload=store.observations(result['id'])[0]['payload']
    assert seen==['https://site.test/a']
    head=payload['results'][0]
    assert head['head_data']['title']=='Research paper'
    assert 'NOT CAPTURED' not in head['head_html']
    assert hashlib.sha256(head['head_html'].encode()).hexdigest()==head['head_sha256']
    assert payload['links'][0]['contextual_score']==.5
    assert payload['links'][0]['head_extraction_status']=='valid'
    assert payload['coverage']['full_pages_fetched'] is False


@pytest.mark.asyncio
async def test_preview_cap_and_partial_range_do_not_claim_complete(tmp_path):
    def responder(request):
        return httpx.Response(206,headers={'content-type':'text/html','content-range':'bytes 0-1023/9000'},
            content=b'<html><head><title>Partial</title>'+b' '*990)
    store,result=await preview_job(tmp_path,responder,{'max_links':1,'max_head_bytes':1024})
    assert result['status']=='partial'
    payload=store.observations(result['id'])[0]['payload']
    assert payload['coverage']['omitted_by_limit']==1
    assert not payload['results'][0]['coverage']['complete']
    assert payload['results'][0]['error']=='head_byte_or_range_limit'


@pytest.mark.asyncio
async def test_preview_external_redirect_stays_excluded(tmp_path):
    seen=[]
    def responder(request):
        seen.append(str(request.url))
        return httpx.Response(302,headers={'location':'https://unselected.test/private'})
    store,result=await preview_job(tmp_path,responder,{'max_links':1})
    assert result['status']=='partial'
    assert seen==['https://site.test/a']
    assert store.observations(result['id'])[0]['payload']['results'][0]['error']=='external_redirect_excluded'


@pytest.mark.asyncio
async def test_web_preview_cache_separation_and_request_budget_preserve_page(tmp_path,site):
    base,counts,_=site
    paths,store,runner=runtime(tmp_path)
    job=store.create_job('web.collect',{'urls':[base],'render':'http','cache_mode':'enabled',
        'link_preview_config':{'max_links':1},'max_pages':1,'max_requests':1})
    result=await runner.run(job['id'])
    assert result['status']=='partial'
    records=store.observations(job['id'])
    assert len(records)==1 and 'Source evidence' in records[0]['payload']['markdown']
    assert counts=={'/':1}
    assert records[0]['payload']['link_preview']['status']=='partial'
    cache=list((tmp_path/'cache/web-pages').glob('*.json'))
    assert cache and 'link_preview' not in json.loads(cache[0].read_text(encoding='utf-8'))['payload']
    second=store.create_job('web.collect',{**job['params'],'max_requests':5})
    result=await runner.run(second['id'])
    assert result['status']=='complete',result
    assert result['summary']['cache_hits']==1
    assert counts=={'/':1,'/next':1}
