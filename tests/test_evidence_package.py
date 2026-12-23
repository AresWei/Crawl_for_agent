"""Offline, synthetic evidence packages. No store, account, model or live website."""
import hashlib
from html.parser import HTMLParser
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

import pytest

from research_crawler.exports.evidence_package import (
    EvidencePackageError, MAX_MANIFEST_BYTES, MAX_PACKAGE_BYTES, MAX_REPORT_BYTES,
    build_package, verify_package,
)


def _support(index, quote, *, citation=1, key='a', version='b', day=1, start=30):
    return {'id': index, 'citation': citation, 'reference': f"record:{key*64}@{version*64}",
            'field': 'markdown', 'start': start, 'end': start+len(quote), 'quote': quote,
            'captured_at': f'2026-12-{day:02}T10:20:30.123+08:00'}


def _project(supports=None, *, gap=''):
    if supports is None:
        supports = [_support(0, '说明：服务尚未开通。')]
    return {'schema': 'research-evidence-package-v1', 'records_revision': '73',
            'answer_status': 'grounded_output' if supports else 'insufficient_evidence',
            'insufficient': bool(gap), 'limitations': gap,
            'claims': [{'index': 0, 'text': '服务状态以各次记录为准。', 'support_ids': list(range(len(supports)))}]
            if supports else [], 'supports': supports}


def _members(blob):
    with ZipFile(BytesIO(blob)) as archive:
        assert archive.namelist() == ['report.html', 'manifest.json']
        assert all(file.compress_type == ZIP_STORED for file in archive.infolist())
        return archive.read('report.html'), archive.read('manifest.json')


def _receipt(data):
    return {'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()}


def test_conflicting_captures_preserve_both_versions_and_deterministic_receipts():
    payload = _project([_support(0, '周一：服务已开放。'),
                        _support(1, '周二：服务暂停。', citation=5, version='c', day=2)])
    blob = build_package(payload)
    assert build_package(dict(reversed(payload.items()))) == blob
    assert verify_package(blob) == payload
    report, manifest = _members(blob)
    decoded = json.loads(manifest)
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    assert decoded.pop('integrity') == {'projection': _receipt(canonical), 'report_html': _receipt(report)}
    assert decoded == payload
    html = report.decode()
    for item in payload['supports']:
        assert all(item[field] in html for field in ('quote', 'reference', 'captured_at', 'field'))
        assert f"[{item['start']}, {item['end']})" in html
    assert '冲突' not in html and '非发布日期' in html and '不是独立签名' in html


def test_partial_claim_and_abstention_remain_distinct_from_full_coverage():
    gap = '公开范围仍不明确，<缺口> 待核实。'
    partial = _project(gap=gap)
    empty = _project([], gap=gap)
    for payload in (partial, empty):
        blob = build_package(payload)
        assert verify_package(blob) == payload
        html = _members(blob)[0].decode()
        assert '证据不足' in html and '&lt;缺口&gt;' in html
        assert ('服务状态以各次记录为准。' in html) == bool(payload['claims'])
        assert ('<blockquote' in html) == bool(payload['supports'])


class _Structure(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags, self.text, self.links, self.ids = [], [], [], []
        self.policy = ''

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        attributes = dict(attrs)
        assert not any(k.startswith('on') or k in {'src', 'srcset', 'action', 'style'} for k in attributes)
        if 'href' in attributes:
            self.links.append(attributes['href'])
        if 'id' in attributes:
            self.ids.append(attributes['id'])
        if attributes.get('http-equiv') == 'Content-Security-Policy':
            self.policy = attributes['content']

    def handle_data(self, data):
        self.text.append(data)


def test_multisource_markup_and_codepoints_stay_inert_with_local_links_only():
    quote = '🧭 Cafe\u0301 <img src=x onerror=alert(1)> & "\' \r\n尾。'
    claim = '</p><script>untrusted()</script>'
    payload = _project([_support(0, quote), _support(1, '🌐', key='d', version='e', citation=8)])
    payload['claims'].append({'index': 1, 'text': claim, 'support_ids': [1]})
    blob = build_package(payload)
    assert verify_package(blob) == payload
    report, _ = _members(blob)
    parser = _Structure()
    parser.feed(report.decode())
    assert quote in ''.join(parser.text) and claim in ''.join(parser.text)
    assert not set(parser.tags) & {'script', 'img', 'iframe', 'object', 'form', 'link', 'svg', 'base'}
    assert "default-src 'none'" in parser.policy and "base-uri 'none'" in parser.policy
    assert len(parser.links) >= 3 and all(link.startswith('#') and link[1:] in parser.ids for link in parser.links)
    assert len(parser.ids) == len(set(parser.ids))
    payload['supports'][0]['end'] += 1  # A UTF-16 offset after an astral character is not a code-point range.
    with pytest.raises(EvidencePackageError):
        build_package(payload)


@pytest.mark.parametrize('change', [
    lambda p: p.update(headers={'cookie': 'must-not-escape'}),
    lambda p: p['claims'][0].update(raw_review='must-not-escape'),
    lambda p: p['supports'][0].update(url='must-not-escape'),
    lambda p: p['supports'][0].update(reference='record:bad@ref'),
    lambda p: p['supports'][0].update(field='headers'),
    lambda p: p['supports'][0].update(captured_at='2026-12-12T09:30:00'),
    lambda p: p['supports'][0].update(citation=True),
    lambda p: p['supports'][0].update(start=-1),
    lambda p: p['supports'][0].update(id=False),
    lambda p: p['claims'][0].update(index=1),
    lambda p: p['claims'][0].update(support_ids=[False]),
    lambda p: p['claims'][0].update(support_ids=[0, 0]),
    lambda p: p['claims'][0].update(support_ids=[1]),
    lambda p: p['claims'][0].update(support_ids=[]),
    lambda p: p['claims'][0].update(text='\ud800'),
    lambda p: p['supports'].append(_support(1, '孤立引文')),
    lambda p: p.update(answer_status='insufficient_evidence'),
    lambda p: p.update(insufficient=True, limitations=''),
    lambda p: p.update(records_revision='x'),
])
def test_unverifiable_or_private_shape_never_produces_a_partial_package(change):
    payload = _project()
    change(payload)
    with pytest.raises(EvidencePackageError) as error:
        build_package(payload)
    assert 'must-not-escape' not in str(error.value)


def test_repeated_source_constraints_and_overlaps_use_code_points():
    first = _support(0, '🦊开放日期')
    second = _support(1, '开放日期待定', start=31)
    payload = _project([first, second])
    assert verify_package(build_package(payload)) == payload
    for altered in (dict(second, quote='关闭日期待定'), dict(second, reference='record:'+'d'*64+'@'+'f'*64),
                    dict(second, captured_at='2026-12-02T12:00:00Z')):
        with pytest.raises(EvidencePackageError):
            build_package(_project([first, altered]))


def _zip(report, manifest, *, filename='manifest.json', method=ZIP_STORED, extra=False):
    stream = BytesIO()
    with ZipFile(stream, 'w') as archive:
        for name, body in [('report.html', report), (filename, manifest)]:
            info = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, body, compress_type=method)
        if extra:
            archive.writestr('cookies.txt', 'not allowed')
    return stream.getvalue()


def test_verification_rejects_noncanonical_archives_and_regenerates_the_report():
    blob = build_package(_project())
    report, manifest = _members(blob)
    assert _zip(report, manifest) == blob  # Isolate changes from timestamps or platform headers.
    # Even an internally rehashed edit to the report cannot override the projection.
    changed = report + b'<script>changed()</script>'
    decoded = json.loads(manifest)
    decoded['integrity']['report_html'] = _receipt(changed)
    rehashed = json.dumps(decoded, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    with pytest.warns(UserWarning, match='Duplicate name'):
        duplicate = _zip(report, manifest, filename='report.html')
    for bad in [duplicate, _zip(report, manifest, extra=True), _zip(report, manifest, filename='../manifest.json'),
                _zip(report, manifest, method=ZIP_DEFLATED), _zip(changed, rehashed),
                _zip(report, manifest.replace(b'"id":0', b'"id":0,"id":0')),
                _zip(report, manifest.replace(b'"end":', b'"end":true,"old_end":')),
                _zip(report, b'\xff'), _zip(b'\xff', manifest),
                _zip(report, b'['*2000 + b']'*2000),
                _zip(report, b' '* (MAX_MANIFEST_BYTES+1)), _zip(b' '* (MAX_REPORT_BYTES+1), manifest),
                blob[:-1], blob+b'extra', blob.replace(b'report.html', b'badpayload!'),
                b'X'*(MAX_PACKAGE_BYTES+1), b'']:
        with pytest.raises(EvidencePackageError):
            verify_package(bad)


def test_projection_limits_allow_the_last_valid_element_and_reject_one_more():
    payload = _project([_support(i, 'a'*2048, start=i*2048) for i in range(256)])
    payload['claims'].extend({'index': i, 'text': 'b'*8192, 'support_ids': [0]} for i in range(1, 64))
    assert verify_package(build_package(payload)) == payload
    with pytest.raises(EvidencePackageError):
        build_package({**payload, 'claims': payload['claims']+[{'index': 64, 'text': 'c', 'support_ids': [0]}]})
    with pytest.raises(EvidencePackageError):
        build_package(_project(payload['supports']+[_support(256, 'x', start=256*2048)]))
    with pytest.raises(EvidencePackageError):
        build_package(_project([_support(0, 'a'*2049)]))


def test_size_limits_apply_to_encoded_manifest_and_escaped_report():
    payload = _project()
    for symbol in ('🌐', "'"):
        payload['claims'] = [{'index': i, 'text': symbol*8192, 'support_ids': [0]} for i in range(64)]
        if symbol == "'":
            payload['supports'] = [_support(i, symbol*2048, start=i*2048) for i in range(240)]
            payload['claims'][0]['support_ids'] = list(range(240))
        with pytest.raises(EvidencePackageError):
            build_package(payload)


def test_offline_verifier_cli_does_not_print_content_or_tracebacks(tmp_path):
    script = Path(__file__).parents[1]/'scripts/verify-research-evidence.py'
    target = tmp_path/'evidence.zip'
    for valid in (True, False):
        target.write_bytes(build_package(_project()) if valid else b'private text')
        result = subprocess.run([sys.executable, '-B', str(script), str(target)], cwd=tmp_path,
                                text=True, encoding='utf-8', capture_output=True, timeout=15)
        assert result.returncode == (0 if valid else 1)
        assert result.stdout.strip() or result.stderr.strip()
        assert 'private text' not in result.stderr and 'Traceback' not in result.stderr
        assert '服务状态' not in result.stdout
