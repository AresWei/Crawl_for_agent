"""Public Brave HTML parser contract, based on the 2026-11-07 saved responses."""
import pytest
import httpx
from research_crawler.search.remote import parse_results,SearchProviderError,search_web
from research_crawler.search import remote
from research_crawler.core.sessions import open_http as shared_http
from test_remote_search import runtime

# Minimal observed DOM shape, with unrelated panels to prove evidence separation.
HTML='''<html><title>Orion transactions - Brave Search</title>
<div class="snippet" id="llm-snippet"><a href="https://unverified.test"><div class="title">Generated answer</div></a></div>
<div class="snippet" data-type="ad"><div class="result-content"><a href="https://ad.test"><div class="title">Orion ad</div></a></div></div>
<div class="snippet" data-type="web" data-pos="1"><div class="result-content">
<a href="https://docs.test/transactions?version=3#details"><div class="title">Orion transaction isolation</div></a>
<div class="generic-snippet">Orion transaction isolation controls visibility across database connections.</div>
</div><a class="inline-qa-card" href="https://unverified.test">Answer copied from elsewhere</a></div></html>'''


def test_brave_only_organic_cards_not_generated_answer_ad_or_inline_qa():
    results=parse_results('brave_html',HTML)
    assert len(results)==1
    assert results[0]['url']=='https://docs.test/transactions?version=3'
    assert results[0]['title']=='Orion transaction isolation'
    assert results[0]['snippet']=='Orion transaction isolation controls visibility across database connections.'
    assert results[0]['source_date'] is None
    with pytest.raises(SearchProviderError,match='unexpected_response'):
        parse_results('brave_html','<html><title>Consent</title><p>Please continue</p></html>')
    with pytest.raises(SearchProviderError,match='challenge_required'):
        parse_results('brave_html','<html><title>Verify you are human</title></html>')


@pytest.mark.asyncio
async def test_real_request_provider_falls_back_to_brave_with_shared_budget(tmp_path,monkeypatch):
    calls=[]
    def respond(request):
        calls.append(request)
        if request.url.host=='www.bing.com':
            return httpx.Response(200,text='<rss><channel><title>Search</title><item><title>Orion</title><link>https://site.test/</link><description>Orion home page</description></item></channel></rss>')
        assert request.url.host=='search.brave.com'
        assert request.url.params['source']=='web' and request.url.params['q']=='Orion transaction isolation'
        return httpx.Response(200,text=HTML)
    async def fixture_http(ctx,**kwargs):
        return await shared_http(ctx,transport=httpx.MockTransport(respond),**kwargs)
    monkeypatch.setattr(remote,'open_http',fixture_http)
    store,runner=runtime(tmp_path,search_web)
    result=await runner.run(store.create_job('web.search',{'query':'Orion transaction isolation','limit':1,'max_requests':2,
        'providers':['bing_rss','brave_html']})['id'])
    summary=result['summary']
    assert result['status']=='complete' and summary['requests']==2
    assert [r.url.host for r in calls]==['www.bing.com','search.brave.com']
    assert summary['results'][0]['provider']=='brave_html'
    assert summary['results'][0]['coverage']['source_page_fetched'] is False
    assert len(summary['result_candidates'])==2


@pytest.mark.asyncio
async def test_default_relevant_brave_result_stops_after_one_shared_request(tmp_path,monkeypatch):
    calls=[]
    def respond(request):
        calls.append(request)
        assert request.url.host=='search.brave.com', 'Relevant Brave result must stop fallback requests'
        return httpx.Response(200,text=HTML)
    async def fixture_http(ctx,**kwargs):
        return await shared_http(ctx,transport=httpx.MockTransport(respond),**kwargs)
    monkeypatch.setattr(remote,'open_http',fixture_http)
    store,runner=runtime(tmp_path,search_web)
    # A budget larger than one proves the engine stops on relevance, not exhaustion.
    result=await runner.run(store.create_job('web.search',{'query':'Orion transaction isolation','limit':1,'max_requests':5})['id'])
    summary=result['summary']
    assert result['status']=='complete' and len(calls)==summary['requests']==1
    assert [attempt['provider'] for attempt in summary['providers']]==['brave_html']
    assert summary['provider_failures']==[]
    assert summary['results'][0]['url']=='https://docs.test/transactions?version=3'
