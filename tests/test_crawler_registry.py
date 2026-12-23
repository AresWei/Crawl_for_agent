import json
from pathlib import Path
import pytest
from playwright.async_api import async_playwright
from research_crawler.web.crawlers import prepare_crawler_params,enrich_crawler,list_crawlers,CrawlerHub,BaseCrawler
from test_web import runtime

HTML='<main><article class="card"><h2>Actual title</h2><a href="https://source.example/article">Read</a><p>Original snippet</p><time>Today</time></article></main>'
SCHEMA={'baseSelector':'.card','fields':[{'name':'title','selector':'h2','type':'text'},{'name':'link','selector':'a','type':'attribute','attribute':'href'},{'name':'snippet','selector':'p','type':'text'},{'name':'date','selector':'time','type':'text'}]}


def test_registry_and_url_encoding_preserve_explicit_sources():
    assert {x['name'] for x in list_crawlers()}=={'google_search','amazon_product'}
    assert CrawlerHub.get('google_search').meta['version']=='1.0.0'
    assert CrawlerHub.get('evil.module') is None
    with pytest.raises(TypeError):
        class InvalidCrawler(BaseCrawler):
            def run(self,url=''):return {}
    config={'name':'google_search','query':'solar & wind','page_start':2,'page_length':20}
    params=prepare_crawler_params({'crawler':config})
    assert 'q=solar+%26+wind' in params['urls'][0] and 'start=20' in params['urls'][0]
    assert 'urls' not in config
    explicit=prepare_crawler_params({'urls':['https://fixture.example/'],'crawler':config})
    assert explicit['urls']==['https://fixture.example/']
    with pytest.raises(ValueError):prepare_crawler_params({'crawler':{'name':'evil.module'}})
    with pytest.raises(ValueError):prepare_crawler_params({'crawler':{**config,'schema_cache_path':'C:/unscoped'}})


@pytest.mark.asyncio
async def test_explicit_schema_reads_original_and_missing_section_is_partial():
    config={'name':'google_search','sections':['organic_schema'],'schemas':{'organic_schema':SCHEMA}}
    payload={'html':HTML,'final_url':'https://fixture.example/'}
    result=await enrich_crawler(payload,config)
    assert result['status']=='complete' and result['records'][0]['title']=='Actual title'
    assert result['records'][0]['link']=='https://source.example/article' and payload['html']==HTML
    missing={**config,'schemas':{'organic_schema':{**SCHEMA,'baseSelector':'.absent'}}}
    result=await enrich_crawler(payload,missing)
    assert result['status']=='partial' and result['records']==[]


@pytest.mark.asyncio
async def test_google_text_without_explicit_schema_is_partial_not_model_generated():
    result=await enrich_crawler({'html':HTML,'final_url':'https://fixture.example/'},{'name':'google_search','sections':['organic_schema']})
    assert result['status']=='partial' and result['records']==[]
    assert result['sections']['organic_schema']['schema_origin']=='explicit_schema_required'


@pytest.mark.asyncio
async def test_amazon_real_fields_and_stub_is_never_fabricated():
    config={'name':'amazon_product'}
    html='<span id="productTitle">Actual cup</span><div id="corePrice_feature_div"><span class="a-offscreen">$12.00</span></div><script type="application/ld+json">{"@type":"Product","name":"Structured cup","offers":{"price":"12.00"}}</script>'
    result=await enrich_crawler({'html':html,'final_url':'https://fixture.example/'},config)
    assert result['status']=='complete' and result['records'][0]['product']['name']=='Actual cup'
    assert result['records'][0]['product']['price']=='$12.00'
    assert result['records'][1]['source']['script_sha256']
    missing=await enrich_crawler({'html':'<html><p>Not a product</p></html>'},config)
    assert missing['status']=='partial' and not missing['records']
    assert 'Test Amazon Product' not in json.dumps(result)


@pytest.mark.asyncio
async def test_challenge_stops_before_schema_extraction():
    result=await enrich_crawler({'html':'<title>Robot Check</title>'},{'name':'google_search'})
    assert result['limits']==['challenge_required'] and result['records']==[]


@pytest.mark.browser
@pytest.mark.asyncio
async def test_original_google_image_field_mapping_in_actual_browser():
    params=prepare_crawler_params({'raw_html':'<html></html>','crawler':{'name':'google_search','search_type':'image','max_records':1}})
    script=params['js_code'][-1]['code']
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(headless=True)
        try:
            page=await browser.new_page()
            await page.set_content('<div data-docid="image-1"><span class="toI8Rb">Real image title</span><span class="guK3rf">Source</span><a class="EZAeBe" href="https://source.example/page">Open</a></div>')
            await page.evaluate('''() => {const key=Symbol('fixture');window.W_jd={entry:{[key]:{data:[null,[null,'image-1',['https://img.example/thumb.jpg',50,80],['https://img.example/full.jpg',500,800],null,null,null,null,null,{'2000':['','source.example']}]]}}};}''')
            await page.evaluate('() => {'+script+'}')
            html=await page.content()
            result=await enrich_crawler({'html':html,'final_url':'https://fixture.example/'},params['crawler'])
            assert result['status']=='complete' and result['records'][0]['imageWidth']==800
            assert result['records'][0]['link']=='https://source.example/page'
            assert result['records'][0]['position']==1
            assert result['source']['field']=='captured_dom_with_explicit_derived_image_marker'
            await page.evaluate('delete window.W_jd')
            await page.evaluate('() => {'+script+'}')
            missing=await enrich_crawler({'html':await page.content()},params['crawler'])
            assert missing['status']=='partial' and not missing['records']
        finally:await browser.close()


@pytest.mark.asyncio
async def test_registry_uses_single_job_source_and_partial_coverage(tmp_path):
    _,store,runner=runtime(tmp_path)
    for html,expected in [(HTML,'complete'),('<p>No results here</p>','partial')]:
        job=store.create_job('web.collect',{'raw_html':html,'crawler':{'name':'google_search',
            'sections':['organic_schema'],'schemas':{'organic_schema':SCHEMA}}})
        result=await runner.run(job['id'])
        assert result['status']==expected,result
        row=store.observations(job['id'])[0]
        assert row['payload']['html']==html and row['payload']['crawler']['status']==expected
        assert row['coverage']['complete']==(expected=='complete')
    assert store.job(job['id'])['summary']['reason']=='crawler_extraction_partial'
