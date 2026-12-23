import json
from functools import partial

import pytest

from research_crawler.search.remote import search_web, SearchProviderError
from research_crawler.search.source_selection import select_excerpt, follow_candidates
from test_remote_search import runtime


def test_question_reorders_explanations_without_counting_fences_or_navigation():
    menu='[Orion server embedded database](https://docs.test/orion-server)\n'*50
    code='```sql\n'+('Orion server embedded database;\n'*80)+'```\n\n'
    text=menu+code+'# Orion overview\n\nOrion runs inside the application. It is embedded and does not need an independent server. '*8
    field,excerpt,span,selection=select_excerpt({'markdown':text},'Orion','Does it need a server or run embedded?')
    assert 'does not need an independent server' in excerpt
    assert span['start']>=len(menu+code)
    assert excerpt==text[span['start']:span['end']]
    assert selection['eligible'] and not selection['semantic_support_proven']
    assert not select_excerpt({'markdown':menu+code},'Orion server embedded')[3]['eligible']


def test_question_is_ranking_not_cross_language_rejection_and_window_is_bounded():
    text='A telescope collects light to observe distant astronomical objects. It can reveal stars too faint to see unaided.'
    field,excerpt,span,selection=select_excerpt({'markdown':text},'telescope','望远镜有什么功能？',window_chars=2200)
    assert selection['eligible'] and excerpt==text[span['start']:span['end']]
    assert len(excerpt)<=2200
    with pytest.raises(ValueError):
        select_excerpt({'markdown':text},'telescope',window_chars=2201)


def test_real_links_allow_opt_in_external_and_preserve_functional_query():
    payload={'links':[
        {'url':'https://site.test/download','text':'Orion download'},
        {'url':'https://docs.test/reference?version=3&mode=full#intro','text':'Orion embedded server architecture'},
        {'url':'https://name:secret@evil.test/','text':'Orion embedded server'},
        {'url':'javascript:alert(1)','text':'Orion embedded server'}]}
    assert follow_candidates(payload,'Orion','https://site.test/')==['https://site.test/download']
    chosen=follow_candidates(payload,'Orion','https://site.test/','embedded server',allow_external=True)
    assert chosen==['https://docs.test/reference?version=3&mode=full','https://site.test/download']


@pytest.mark.asyncio
async def test_search_ranks_full_returned_pool_before_output_limit(tmp_path):
    calls=[]
    async def provider(ctx,name,query):
        calls.append(name)
        return {'results':[
            {'title':'Orion downloads','snippet':'Release packages','url':'https://site.test/download','provider':name},
            {'title':'Orion transaction isolation','snippet':'Isolation controls transaction visibility','url':'https://docs.test/transactions','provider':name}],
            'response_url':'https://search.test/','response_sha256':'fixture','response_bytes':100,'http_status':200}
    store,runner=runtime(tmp_path,partial(search_web,provider_fetch=provider))
    result=await runner.run(store.create_job('web.search',{'query':'Orion transaction isolation','limit':1})['id'])
    summary=result['summary']
    assert summary['results'][0]['url']=='https://docs.test/transactions'
    assert summary['results'][0]['provider_rank']==2
    assert len(summary['result_candidates'])==2 and calls==['brave_html']
    reference=summary['results'][0]
    with store.connection() as db:
        row=db.execute('SELECT payload_json FROM record_versions WHERE record_key=? AND content_hash=?',(reference['record_key'],reference['content_hash'])).fetchone()
    assert json.loads(row[0])['provider_rank']==2


@pytest.mark.asyncio
async def test_generic_full_cap_does_not_hide_fallback_and_resume_reuses_candidates(tmp_path):
    calls=[]
    async def provider(ctx,name,query):
        calls.append(name)
        if name=='duckduckgo_html':
            raise SearchProviderError('challenge_required')
        return {'results':[{'title':'Orion home','snippet':'Orion software','url':'https://site.test/','provider':name}],
            'response_url':'https://search.test/','response_sha256':'fixture','response_bytes':100,'http_status':200}
    store,runner=runtime(tmp_path,partial(search_web,provider_fetch=provider))
    job=store.create_job('web.search',{'query':'Orion transaction isolation','limit':1})
    first=await runner.run(job['id'])
    assert first['status']=='partial' and calls==['brave_html','bing_rss','duckduckgo_html']
    assert first['summary']['relevant_returned']==0
    store.transition(job['id'],'pending')
    second=await runner.run(job['id'])
    assert calls==['brave_html','bing_rss','duckduckgo_html','duckduckgo_html']
    assert second['summary']['result_candidates']==first['summary']['result_candidates']
    assert second['summary']['results']==first['summary']['results']

@pytest.mark.asyncio
async def test_relevant_engine_first_result_not_displaced_by_keyword_stuffing(tmp_path):
    async def provider(ctx,name,query):
        return {'results':[
            {'title':'Orion transaction isolation','snippet':'Reference manual.','url':'https://docs.test/','provider':name},
            {'title':'Orion transaction isolation defaults connections','snippet':'All query words repeated.','url':'https://other.test/','provider':name}],
            'response_url':'https://search.test/','response_sha256':'fixture','response_bytes':100,'http_status':200}
    store,runner=runtime(tmp_path,partial(search_web,provider_fetch=provider))
    result=await runner.run(store.create_job('web.search',{'query':'Orion transaction isolation defaults connections','limit':1})['id'])
    assert result['summary']['results'][0]['url']=='https://docs.test/'


def test_plural_query_and_entity_only_long_query_are_distinguished():
    explanation='Foreign key constraints preserve consistency between related tables. A constraint protects references to the parent table.'
    assert select_excerpt({'markdown':explanation},'foreign keys constraints')[3]['eligible']
    generic='Orion is used with Python and Orion3. This introductory tutorial lists supported programming languages and downloads.'
    assert not select_excerpt({'markdown':generic},'Orion foreign keys disabled default PRAGMA Python Orion3')[3]['eligible']
