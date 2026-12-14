"""A collected source has one local identity across the queue, page and answer."""
import pytest

from research_crawler.adapters import discovery
from research_crawler.core.records import Record
from test_remote_search import runtime


@pytest.mark.asyncio
async def test_discovery_reuses_only_the_current_page_version(tmp_path, monkeypatch):
    root = 'https://example.invalid/root'
    child = 'https://example.invalid/telescope/detail'
    reads = []

    class TrackedPage(Record):
        @property
        def content_hash(self):
            reads.append(self.native_id)
            return super().content_hash

    class Pages:
        def __init__(self, context):
            pass

        async def collect(self, url):
            title = 'Overview' if url == root else 'Details'
            link = '<a href="/telescope/detail">Telescope details</a>' if url == root else ''
            body = f'<p>🔭 {title}: the telescope recorded a series of observations. 原始数据。</p>'
            return f'<html><body>{body}{link}</body></html>', url + '?view=1', 200, {}, 'http'

    async def handler(context):
        found = {'query': 'telescope', 'results': [{'url': root, 'reference': 'fixture:root'}]}
        return await discovery.fetch_sources(context, found, session_factory=Pages)

    monkeypatch.setattr(discovery, 'Record', TrackedPage)
    store, runner = runtime(tmp_path, handler)
    job = store.create_job('web.search', {'query': 'telescope', 'fetch_top': 2, 'source_follow_links': 1})
    result = await runner.run(job['id'])
    assert result['status'] == 'complete'
    saved = {r['native_id']: r for r in store.observations(job['id'])}
    assert set(saved) == {root, child}
    summary = result['summary']
    assert summary['queue'][1]['parent_reference'] == summary['pages'][0]['reference']
    assert summary['pages'][1]['parent_reference'] == summary['pages'][0]['reference']
    for page, evidence in zip(summary['pages'], summary['evidence'], strict=True):
        row = saved[page['url']]
        source = Record('web', 'page', page['url'], row['url'], row['payload'])
        assert source.content_hash == evidence['content_hash'] == row['content_hash']
        assert source.key == evidence['record_key'] == row['record_key']
        assert page['reference'] == evidence['reference'] == f'record:{source.key}@{source.content_hash}'
        span = evidence['excerpt_range']
        assert source.payload[evidence['excerpt_field']][span['start']:span['end']] == evidence['excerpt']
    assert reads == [root, child]
