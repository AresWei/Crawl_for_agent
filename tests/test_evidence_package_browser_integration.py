"""Real browser -> authenticated app -> exact SQLite capture -> offline ZIP."""
import pytest
import io
from urllib.parse import urlsplit
from zipfile import ZipFile

from playwright.sync_api import expect, sync_playwright

from research_crawler.core.records import Record
from research_crawler.intelligence.evidence_coverage import build_evidence_coverage
from test_workbench_evidence import HIDDEN, QUOTE, fixture, make_answer


@pytest.mark.browser
def test_reviewed_evidence_download_and_offline_review(fixture, tmp_path):
    from research_crawler.exports.evidence_package import verify_package

    client, _, _, _, store, _, source, _ = fixture
    answer = make_answer(source)
    answer['insufficient'] = False
    answer['evidence_coverage'] = build_evidence_coverage(answer)
    # A fresh terminal fixture publishes its actual reviewed answer.
    fixture_job = store.create_job('research.answer', {'query': 'package browser fixture'})['id']
    store.transition(fixture_job, 'running')
    row = Record('local_model', 'research_answer', fixture_job, '', answer)
    current = Record('web', 'page', source.native_id, source.url, {'markdown': 'New and not cited.'})
    store.commit_page(fixture_job, 'package-browser', [source, current, row], next_cursor=None, exhausted=True)
    store.transition(fixture_job, 'complete')
    observed = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, downloads_path=tmp_path)
        try:
            page = browser.new_page()
            def relay(route):
                req = route.request
                url = urlsplit(req.url)
                assert (url.scheme, url.netloc) == ('http', 'testserver')
                target = url.path + ('?' + url.query if url.query else '')
                response = client.request(req.method, target, headers=req.all_headers(),
                                          content=req.post_data_buffer)
                observed.append((url.path, response.status_code))
                route.fulfill(status=response.status_code, headers=dict(response.headers),
                              body=response.content)

            page.route('**/*', relay)
            page.goto('http://testserver/')
            page.evaluate('(id) => showJob(id)', fixture_job)
            button = page.get_by_role('button', name='\u4e0b\u8f7d\u79bb\u7ebf\u8bc1\u636e\u5305', exact=True)
            expect(button).to_have_count(1)
            with page.expect_download() as event:
                button.click()
            assert event.value.suggested_filename == 'research-evidence.zip'
            payload = event.value.path().read_bytes()
            assert (f'/api/jobs/{fixture_job}/export/evidence.zip', 200) in observed
            proof = verify_package(payload)
            assert proof['supports'][0]['quote'] == QUOTE
            assert proof['supports'][0]['reference'].endswith('@' + source.content_hash)
            assert HIDDEN.encode() not in payload
            assert b'New and not cited.' not in payload

            # The report must remain readable in an isolated offline browser context.
            with ZipFile(io.BytesIO(payload)) as bundle:
                html = bundle.read('report.html').decode('utf-8')
            offline = browser.new_context(offline=True)
            report = offline.new_page()
            attempted = []
            report.on('request', lambda request: attempted.append(request.url))
            report.set_content(html, wait_until='load')
            assert QUOTE in report.locator('body').inner_text()
            assert HIDDEN not in report.locator('body').inner_text()
            assert report.locator('b, img, script, iframe').count() == 0
            assert attempted == []
            offline.close()
        finally:
            browser.close()

