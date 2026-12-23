"""Independent regression cases for semantic coverage and browser diagnostics."""
from types import SimpleNamespace
import pytest
from research_crawler.web import semantic_enrichment
from research_crawler.web.browser_evidence import BrowserEvidence


@pytest.mark.asyncio
async def test_topic_truncation_marks_semantic_coverage_partial(monkeypatch):
    async def worker(context, request):
        return {'clusters':[{'section_indices':[0],'content':request['texts'][0],
            'topic_coverage':{'truncated':True,'max_tokens':64}}],
            'embedding':{'truncated_inputs':0}}
    monkeypatch.setattr(semantic_enrichment,'worker',worker)
    context=SimpleNamespace(params={'semantic_extraction':{'topic_labels':True}})
    payload={'markdown':'A source paragraph.','chunks':['A source paragraph.']}
    await semantic_enrichment.enrich(context,payload)
    assert payload['semantic_extraction']['status']=='partial'
    assert payload['semantic_extraction']['coverage']['complete'] is False


def test_network_event_redacts_known_secret_in_url_path():
    observer=object.__new__(BrowserEvidence)
    observer.pending_requests=set()
    observer.secrets={'selected-account-secret'}
    events=[]
    observer.emit=events.append
    class Request:
        url='https://example.org/session/selected-account-secret/profile'
        method='GET'
        resource_type='fetch'
        headers={}
        def is_navigation_request(self):return False
    observer.request(Request())
    assert 'selected-account-secret' not in events[0]['url']
