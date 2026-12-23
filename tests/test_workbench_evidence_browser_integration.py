"""Exercise the real workbench and real ASGI evidence endpoint on a local stored job."""
import pytest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from test_workbench_evidence import HIDDEN, QUOTE, fixture


@pytest.mark.browser
def test_workbench_click_highlights_stored_version_through_real_service(fixture):
    client, _, route_path, params, _, job, original, _ = fixture
    requests = []
    blocked = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page()

            def relay(route):
                request = route.request
                url = urlsplit(request.url)
                if (url.scheme, url.netloc) != ('http', 'testserver'):
                    blocked.append(url.netloc)
                    route.abort()
                    return
                target = url.path + ('?' + url.query if url.query else '')
                # No mocked payloads: every allowed request runs through the real app.
                response = client.request(request.method, target, headers=request.all_headers(),
                                          content=request.post_data_buffer)
                requests.append((url.path, response.status_code))
                route.fulfill(status=response.status_code, headers=dict(response.headers),
                              body=response.content)

            page.route('**/*', relay)
            page.goto('http://testserver/', wait_until='load')
            page.evaluate('(id) => showJob(id)', job)
            button = page.get_by_role('button', name='\u5b9a\u4f4d\u4fdd\u5b58\u539f\u6587', exact=True)
            expect(button).to_have_count(1)
            button.focus()
            page.keyboard.press('Enter')
            mark = page.locator('#records mark')
            expect(mark).to_have_text(QUOTE)
            proof = page.locator('.source-verification')
            assert proof.get_attribute('open') is None
            assert original.content_hash not in page.locator('#records').inner_text()
            expect(proof.locator('summary')).to_be_visible()
            proof.locator('summary').click()
            assert original.content_hash in page.locator('#records').inner_text()
            assert QUOTE in proof.locator('pre').text_content()
            assert 'New page, not the source.' not in mark.locator('..').inner_text()
            assert mark.locator('b').count() == 0
            assert HIDDEN not in mark.locator('..').inner_text()
            assert (route_path + '/0/0', 200) in requests
            assert not blocked
        finally:
            browser.close()
