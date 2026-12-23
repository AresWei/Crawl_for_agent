"""Read-first evidence reports must preserve exact text, backwards verification, and keyboard access."""
import base64
import hashlib
import json
import re

import pytest
from playwright.sync_api import sync_playwright, expect

from research_crawler.exports.evidence_package import EvidencePackageError, build_package, verify_package
from test_evidence_package import _members, _project, _receipt, _Structure, _support, _zip


def test_reader_is_canonical_and_preserves_legacy_format():
    projection = _project([_support(0, '## 一段**有据可查**的材料。')], gap='已知材料不足。')
    old = build_package(projection)
    readable = build_package(projection, reading=True)
    assert old != readable
    assert old == build_package(projection, reading=False)
    assert readable == build_package(dict(reversed(projection.items())), reading=True)
    assert verify_package(old) == verify_package(readable) == projection
    report, manifest = _members(readable)
    legacy_report, legacy_manifest = _members(old)
    canon = json.loads(manifest)
    previous = json.loads(legacy_manifest)
    assert canon['integrity']['projection'] == previous['integrity']['projection']
    assert canon['integrity']['report_html'] == _receipt(report)
    assert canon.keys() == previous.keys() and b'data-view="reading"' not in legacy_report
    assert b'data-view="reading"' in report
    with pytest.raises(EvidencePackageError):
        build_package(projection, reading=1)
    # An altered return link with an independently recalculated hash still isn't our canonical package.
    for edited in [report + b'<script>fake()</script>', report.replace(b'#claim-0', b'#claim-1'),
                   report.replace(b'view="reading"', b'view="broken"')]:
        assert edited != report
        canon['integrity']['report_html'] = _receipt(edited)
        rehashed = json.dumps(canon, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
        with pytest.raises(EvidencePackageError):
            verify_package(_zip(edited, rehashed))


def test_reader_handles_inert_untrusted_text_and_insufficiency():
    text = '## **🧭 说明：**\r\nCafe\u0301 <img src="x"/> & \'</blockquote><script>hi!</script>'
    projection = _project([_support(0, text)], gap='未核实：</p><iframe src=x> 后续。')
    projection['claims'][0]['text'] = '<b>不要执行</b>。'
    report, _ = _members(build_package(projection, reading=True))
    structure = _Structure()
    structure.feed(report.decode())
    assert text in ''.join(structure.text)
    assert projection['claims'][0]['text'] in ''.join(structure.text)
    assert not set(structure.tags) & {'script', 'img', 'iframe', 'object', 'form', 'link', 'svg', 'base'}
    assert "default-src 'none'" in structure.policy and "base-uri 'none'" in structure.policy
    style = re.search(rb'<style>(.*?)</style>', report, re.S).group(1)
    assert base64.b64encode(hashlib.sha256(style).digest()).decode() in structure.policy
    assert all(link.startswith('#') and link[1:] in structure.ids for link in structure.links)
    assert len(structure.ids) == len(set(structure.ids))
    assert '证据不足' in report.decode()
    empty = _project([], gap='材料不足，无法确认。')
    archive = build_package(empty, reading=True)
    assert verify_package(archive) == empty
    html = _members(archive)[0].decode()
    assert '未发布事实结论' in html and empty['limitations'] in html
    assert '<blockquote' not in html and 'href="#quote-' not in html


@pytest.mark.browser
def test_reader_keyboard_roundtrip_and_technical_details(tmp_path):
    quote = '## **原文片段**：🧭 中文验收\r\n一段原文。'
    projection = _project([_support(0, quote), _support(1, '### 另一个来源', citation=2, key='c', version='d')])
    projection['claims'].append({'index': 1, 'text': '第二条结论。', 'support_ids': [0]})
    html, _ = _members(build_package(projection, reading=True))
    path = tmp_path / 'report.html'
    path.write_bytes(html)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            context = browser.new_context(offline=True, viewport={'width': 320, 'height': 700})
            page = context.new_page()
            requests, errors = [], []
            page.on('request', lambda r: requests.append(r.url) if r.url.startswith(('http:', 'https:')) else None)
            page.on('pageerror', lambda exc: errors.append(str(exc)))
            page.goto(path.as_uri())
            assert not page.locator('details[open]').count()
            assert projection['supports'][0]['reference'] not in page.locator('body').inner_text()
            assert page.locator('#quote-0 blockquote').text_content() == quote
            assert '**' not in page.locator('#quote-0 blockquote').inner_text()
            assert '##' not in page.locator('#quote-0 blockquote').inner_text()
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            for claim in projection['claims']:
                index = claim['index']
                for selected in claim['support_ids']:
                    for src, target in [(f'claim-{index}', f'quote-{selected}'),
                                        (f'quote-{selected}', f'claim-{index}')]:
                        link = page.locator(f'#{src} a[href="#{target}"]')
                        assert min(link.bounding_box()[k] for k in ('width', 'height')) >= 44
                        link.focus()
                        page.keyboard.press('Enter')
                        expect(page.locator('#' + target)).to_be_focused()
                        assert page.evaluate('location.hash') == '#' + target
            summary = page.locator('#quote-0 summary')
            assert summary.bounding_box()['height'] >= 44
            summary.focus()
            page.keyboard.press('Enter')
            expect(page.locator('#quote-0 details[open]')).to_be_visible()
            assert projection['supports'][0]['reference'] in page.locator('#quote-0').inner_text()
            assert page.locator('#quote-0 details pre').text_content() == quote
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            assert not errors and not requests
            context.close()
        finally:
            browser.close()
