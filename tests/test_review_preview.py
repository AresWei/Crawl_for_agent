"""Independent regressions found while reviewing optional preview evidence."""
import asyncio

import httpx
import pytest

from test_preview import preview_job
from test_web import site, runtime


@pytest.mark.asyncio
async def test_job_deadline_during_preview_preserves_already_fetched_source(tmp_path, monkeypatch):
    from research_crawler.web import preview
    from research_crawler.web import runtime as runtime_module
    observed = []
    async def slow_preview(*args, **kwargs):
        observed.append(args[1])
        await asyncio.sleep(20)
    monkeypatch.setattr(preview, 'preview_links', slow_preview)
    monkeypatch.setattr(runtime_module, 'extract_document', lambda document, url, params:
        {'html': document, 'markdown': 'Source evidence', 'links': []})
    paths, store, runner = runtime(tmp_path)
    job = store.create_job('web.collect', {'raw_html': '<html><body>Source evidence</body></html>', 'render': 'http',
        'link_preview_config': {'max_links': 1}, 'max_pages': 1, 'max_seconds': 3})
    result = await runner.run(job['id'])
    assert result['status'] == 'partial'
    assert observed and observed[0]['source_fetched_at']
    records = store.observations(job['id'])
    assert len(records) == 1, 'Optional preview deadline discarded the successfully fetched source'
    assert 'Source evidence' in records[0]['payload']['markdown']


@pytest.mark.asyncio
async def test_head_end_literal_inside_script_does_not_claim_truncated_head_complete(tmp_path):
    html = b'<html><head><script>const marker="</head>";</script><title>Actual title</title></head><body>Body</body></html>'
    def responder(request):
        return httpx.Response(200, headers={'content-type': 'text/html'}, content=html)
    store, result = await preview_job(tmp_path, responder, {'max_links': 1})
    head = store.observations(result['id'])[0]['payload']['results'][0]
    assert head['head_data'].get('title') == 'Actual title', head
    assert head['coverage']['complete']
