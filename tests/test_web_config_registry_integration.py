import pytest
from test_web import runtime


@pytest.mark.browser
@pytest.mark.asyncio
async def test_nested_configs_drive_real_browser_viewport_scripts_and_wait(tmp_path):
    _,store,runner=runtime(tmp_path)
    job=store.create_job('web.collect',{'raw_html':'<html><body><p id="value">Before</p></body></html>',
        'browser_config':{'browser_type':'chromium','viewport_width':480,'viewport_height':600},
        'run_config':{'process_in_browser':True,'js_code':"document.querySelector('#value').textContent='After '+innerWidth;",
                      'wait_for':"js:() => document.querySelector('#value').textContent === 'After 480'",'page_timeout':15000}})
    result=await runner.run(job['id'])
    assert result['status']=='complete',result
    record=store.observations(job['id'])[0]['payload']
    assert 'After 480' in record['markdown'] and record['render_mode']=='browser'
    assert record['javascript_execution']['success']


@pytest.mark.asyncio
async def test_registry_enriches_cached_original_without_generated_cache_fields(tmp_path):
    paths,store,runner=runtime(tmp_path)
    source=tmp_path/'product.html'
    source.write_text('<html><body><h1 id="productTitle">Actual source kettle</h1><span id="priceblock_ourprice">19.95</span></body></html>',encoding='utf-8')
    params={'local_files':[str(source)],'cache_mode':'enabled','crawler':{'name':'amazon_product'}}
    for index in range(2):
        job=store.create_job('web.collect',params);result=await runner.run(job['id'])
        assert result['status']=='complete',result
        payload=store.observations(job['id'])[0]['payload']
        assert payload['crawler']['records'][0]['product']['name']=='Actual source kettle'
        assert payload['crawler']['records'][0]['product']['price']=='19.95'
        assert result['summary']['cache_hits']==index
    import json
    cache_files=list((paths.root/'cache/web-pages').rglob('*.json'))
    assert cache_files
    for file in cache_files:
        cached=json.loads(file.read_text())
        assert 'crawler' not in cached.get('payload',{})


@pytest.mark.asyncio
async def test_empty_product_source_is_partial_not_stub_success(tmp_path):
    _,store,runner=runtime(tmp_path)
    job=store.create_job('web.collect',{'raw_html':'<html><body>No product data here.</body></html>',
        'crawler':{'name':'amazon_product'}})
    result=await runner.run(job['id'])
    assert result['status']=='partial' and result['summary']['reason']=='crawler_extraction_partial'
    payload=store.observations(job['id'])[0]['payload']
    assert not payload['crawler']['records'] and payload['html']
