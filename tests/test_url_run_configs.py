from helpers.jobs import running_context
import asyncio
from contextlib import AsyncExitStack
import pytest
from test_web import runtime
from research_crawler.web.url_configs import ParamsContext


@pytest.mark.browser
@pytest.mark.asyncio
async def test_per_url_scripts_share_browser_and_budget_but_keep_capture_options(tmp_path):
    _,store,runner=runtime(tmp_path)
    files=[]
    for name in ['first','second']:
        path=tmp_path/(name+'.html');path.write_text('<html><body><p id="value">Original</p></body></html>',encoding='utf-8');files.append(str(path))
    job=store.create_job('web.collect',{'local_files':files,'max_pages':2,'browser_type':'chromium',
        'run_configs':[{'url_matcher':'*first.html','js_code':"document.querySelector('#value').textContent='First value';"},
                       {'url_matcher':'*second.html','js_code':"document.querySelector('#value').textContent='Second value';"}]})
    result=await runner.run(job['id']);assert result['status']=='complete',result
    rows=store.observations(job['id']);assert len(rows)==2
    assert 'First value' in rows[0]['payload']['markdown'] and 'Second value' in rows[1]['payload']['markdown']
    assert [row['payload']['run_configuration']['index'] for row in rows]==[0,1]
    assert result['summary']['browser_launches']==1 and result['summary']['run_configurations']==2


@pytest.mark.asyncio
async def test_per_url_extraction_cache_partitions_and_unmatched_source(tmp_path):
    _,store,runner=runtime(tmp_path)
    path=tmp_path/'source.html';path.write_text('<html><body><article>Research measurement source one.</article><aside>Different supporting source two.</aside></body></html>',encoding='utf-8')
    for selector,hit in [('article',0),('aside',0),('article',1)]:
        job=store.create_job('web.collect',{'local_files':[str(path)],'cache_mode':'enabled',
            'run_configs':[{'url_matcher':'*source.html','css_selector':selector}]})
        result=await runner.run(job['id']);assert result['status']=='complete',result
        assert result['summary']['cache_hits']==hit
        text=store.observations(job['id'])[0]['payload']['markdown']
        assert ('measurement' in text)==(selector=='article') and ('supporting' in text)==(selector=='aside')
    job=store.create_job('web.collect',{'local_files':[str(path)],'run_configs':[{'url_matcher':'*no-match*','css_selector':'article'}]})
    result=await runner.run(job['id']);assert result['status']=='partial'
    assert store.counts(job['id'])['records']==0 and result['summary']['failed']==1


@pytest.mark.asyncio
async def test_context_views_share_controls_and_model_state_without_replacing_resources(tmp_path):
    import copy
    from research_crawler.core.jobs import JobContext
    from research_crawler.core.sessions import budget_for,open_http
    paths,store,_=runtime(tmp_path);job=store.create_job('web.collect',{})
    async with AsyncExitStack() as resources:
        root=running_context(job['id'],{},store,paths,resources)
        one=ParamsContext(root,{'timeout_seconds':2});two=ParamsContext(root,{'timeout_seconds':7})
        assert budget_for(one) is budget_for(two)
        one._local_extraction_lock=asyncio.Lock();assert two._local_extraction_lock is one._local_extraction_lock
        child=copy.copy(one)
        async with AsyncExitStack() as temporary:
            child.resources=temporary;assert one.resources is resources and root.resources is resources
        a=await open_http(one,timeout=2);b=await open_http(two,timeout=7)
        assert a is not b and a.timeout.read==2 and b.timeout.read==7
    assert a.is_closed and b.is_closed


