"""Canonical, local-only research evidence package v1.

The caller projects reviewed observations and enforces privacy before export.
This layer validates shape and consistency, not source truth or authorship.
The two-member ZIP and renderer are part of the v1 byte-level contract.
"""
from __future__ import annotations

import base64
from datetime import datetime
import hashlib
from html import escape
from io import BytesIO
import json
import re
import struct
from zipfile import ZIP_STORED, ZipFile, ZipInfo


SCHEMA = 'research-evidence-package-v1'
MAX_CLAIMS = 64
MAX_SUPPORTS = 256
MAX_QUOTE = 2048
MAX_TEXT = 8192
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_REPORT_BYTES = 4 * 1024 * 1024
MAX_PACKAGE_BYTES = MAX_REPORT_BYTES + MAX_MANIFEST_BYTES + 512
_MEMBERS = (('report.html', MAX_REPORT_BYTES), ('manifest.json', MAX_MANIFEST_BYTES))
_ROOT = {'schema', 'records_revision', 'answer_status', 'insufficient', 'limitations', 'claims', 'supports'}
_CLAIM = {'index', 'text', 'support_ids'}
_SUPPORT = {'id', 'citation', 'reference', 'field', 'start', 'end', 'quote', 'captured_at'}
_FIELDS = ('markdown', 'fit_markdown', 'text', 'content')


class EvidencePackageError(ValueError):
    """Rejected package. Do not include untrusted data in diagnostics."""


def _require(condition):
    if not condition:
        raise EvidencePackageError('Invalid or inconsistent research evidence package')


def _text(value, limit, *, allow_empty=False):
    _require(type(value) is str and len(value) <= limit and (allow_empty or value.strip()))
    _require(not re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]', value))


def _validate_supports(supports):
    citations, captures, passages = {}, {}, {}
    for index, item in enumerate(supports):
        _require(type(item) is dict and item.keys() == _SUPPORT)
        _require(type(item['id']) is int and item['id'] == index)
        citation, ref, field = item['citation'], item['reference'], item['field']
        _require(type(citation) is int and 0 < citation < 2**31 and field in _FIELDS)
        _require(type(ref) is str and re.fullmatch(r'record:[a-f0-9]{64}@[a-f0-9]{64}', ref))
        when = item['captured_at']
        _require(type(when) is str and len(when) <= 48 and when.isascii() and when.isprintable())
        try:
            _require(datetime.fromisoformat(when).tzinfo is not None)
        except ValueError:
            raise EvidencePackageError('Invalid capture timestamp') from None
        _require(citations.setdefault(citation, (ref, field)) == (ref, field))
        _require(captures.setdefault(ref, when) == when)
        start, end, quote = item['start'], item['end'], item['quote']
        _text(quote, MAX_QUOTE)
        _require(type(start) is int and type(end) is int and 0 <= start < end <= 2**53-1)
        _require(end - start == len(quote))  # Zero-based Unicode code points, end exclusive.
        passages.setdefault((ref, field), []).append((start, end, quote))

    # A version and field cannot say two different things at the same offset.
    for ranges in passages.values():
        left, right, text = 0, 0, ''
        for start, end, quote in sorted(ranges):
            if start < right:
                _require(text[start-left:end-left] == quote[:right-start])
            if end > right:
                left, right, text = start, end, quote


def _validate(data):
    _require(type(data) is dict and data.keys() == _ROOT and data['schema'] == SCHEMA)
    revision = data['records_revision']
    _require(type(revision) is str and re.fullmatch('[0-9]{1,20}', revision))
    claims, supports = data['claims'], data['supports']
    _require(type(claims) is list and len(claims) <= MAX_CLAIMS)
    _require(type(supports) is list and len(supports) <= MAX_SUPPORTS)
    _require(type(data['insufficient']) is bool and (claims or data['insufficient']))
    _require(data['answer_status'] == ('grounded_output' if claims else 'insufficient_evidence'))
    _text(data['limitations'], MAX_TEXT, allow_empty=not data['insufficient'])
    referenced = set()
    for index, claim in enumerate(claims):
        _require(type(claim) is dict and claim.keys() == _CLAIM)
        _require(type(claim['index']) is int and claim['index'] == index)
        _text(claim['text'], MAX_TEXT)
        ids = claim['support_ids']
        _require(type(ids) is list and 0 < len(ids) <= len(supports))
        _require(all(type(i) is int and 0 <= i < len(supports) for i in ids))
        _require(len(set(ids)) == len(ids))
        referenced.update(ids)
    _require(len(referenced) == len(supports))
    _validate_supports(supports)


_STYLE = """body{margin:auto;max-width:48rem;padding:2rem 5%;color:#23352e;background:#fcfbf7;
font:1rem/1.75 system-ui,sans-serif;overflow-wrap:anywhere}
h1,h2{line-height:1.35}h2{margin-top:2rem}h3{font-size:1rem;margin:0}
article,footer{border-top:1px solid #c6d0c5;padding:1rem 0}article:target{border-top:3px solid #a74022}
p,blockquote{white-space:pre-wrap;unicode-bidi:isolate;margin:.6rem 0}
blockquote{padding:.7rem 1rem;background:#edf1e7;border-left:3px solid #254e3d}
small,code,footer{font-size:.875rem;color:#4b5e55}a{color:#254e3d;display:inline-block;margin-right:1rem}
a:focus-visible{outline:2px solid #a74022}code{display:block}footer{margin-top:2rem}
@media print{article{break-inside:avoid}body{color:#000;background:#fff}}"""


def _escaped(text):
    # HTML normalizes CR/LF even in preformatted text; preserve the original code points.
    return escape(text, quote=True).replace('\r', '&#13;')


def _render(data):
    style_hash = base64.b64encode(hashlib.sha256(_STYLE.encode()).digest()).decode('ascii')
    csp = f"default-src 'none'; base-uri 'none'; form-action 'none'; style-src 'sha256-{style_hash}'"
    claims, supports = data['claims'], data['supports']
    rows = [
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">',
        f'<meta http-equiv="Content-Security-Policy" content="{csp}">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<meta name="referrer" content="no-referrer">',
        f'<title>研究结论与原文摘录</title><style>{_STYLE}</style></head><body><main>',
        '<h1>研究结论与原文摘录</h1>',
        f"<small>结果修订号 {_escaped(data['records_revision'])} · {len(claims)} 条结论 · {len(supports)} 条引文</small>",
        '<h2>结论</h2>',
    ]
    for claim in claims:
        rows.append(f"<article><h3>结论 {claim['index']+1}</h3><p>{_escaped(claim['text'])}</p>")
        rows.extend(f'<a href="#quote-{i}">查看引文 {i+1}</a>' for i in claim['support_ids'])
        rows.append('</article>')
    if not claims:
        rows.append('<p>未发布事实结论。</p>')
    if data['insufficient'] or data['limitations']:
        rows.append('<h2>证据不足 · 尚待核实</h2>' if data['insufficient'] else '<h2>适用限制</h2>')
        rows.append(f"<p>{_escaped(data['limitations'])}</p>")
    if supports:
        rows.extend(['<h2>原文摘录</h2>', '<p>位置按 Unicode 码点从 0 计数，含起点，不含终点。来源标识中 @ 后是该版本的 SHA-256。</p>'])
    for item in supports:
        i = item['id']
        rows.extend([
            f'<article id="quote-{i}"><h3>引文 {i+1} · 来源 [{item["citation"]}]</h3>',
            f"<blockquote>{_escaped(item['quote'])}</blockquote>",
            f"<small>采集时间（非发布日期）：{_escaped(item['captured_at'])}<br>",
            f"原文字段：{_escaped(item['field'])} · 位置 [{item['start']}, {item['end']})</small>",
            f"<code>{_escaped(item['reference'])}</code></article>",
        ])
    rows.append('</main><footer>离线校验仅检查包内数据是否一致。摘要不是独立签名，不能证明来源真实、内容完整或结论正确。</footer></body></html>')
    return '\n'.join(rows).encode('utf-8')


# The view marker picks one canonical renderer, never an unverified template.
# Keep _render and _STYLE untouched so original v1 archives still compare byte-for-byte.
_READING_PREFIX = '<!doctype html><html lang="zh-CN" data-view="reading">'
_READING_STYLE = """*{box-sizing:border-box}html{background:#f5f5ef;color:#1e312d;
font:100%/1.75 system-ui,"Microsoft YaHei",sans-serif;overflow-wrap:anywhere}
body{margin:auto;max-width:49rem;padding:clamp(1rem,4vw,2.25rem)}
header{border-top:4px solid #155744;padding-top:1rem}
h1,h2,h3{line-height:1.45;margin:0}h1{font-size:clamp(1.55rem,4vw,2.1rem);letter-spacing:.015em}
h2{font-size:1.18rem;margin:2rem 0 .75rem}h3{font-size:1rem;color:#205747}
p,blockquote,pre{white-space:pre-wrap;unicode-bidi:isolate;margin:.55rem 0}
p,blockquote{font-size:1.0625rem}small,code,footer,summary,.note{font-size:.9rem;color:#485e56}
header small{display:block;margin-top:.45rem}article,aside{scroll-margin-top:1rem;margin:.75rem 0;
padding:clamp(.875rem,3vw,1.4rem);background:#fff;border:1px solid #d3ded6;border-radius:.65rem}
article:target{border-color:#377765}article:focus,a:focus-visible,summary:focus-visible{
outline:3px solid #a33b1c;outline-offset:3px}
aside{background:#fbf0d7;border-color:#dfc891}aside h2{color:#704112;margin:0}
aside p{margin-bottom:0;font-size:1rem}.note{margin-top:1rem}
nav{display:flex;gap:.45rem;flex-wrap:wrap;margin-top:.8rem}
a,summary{min-height:44px;cursor:pointer;line-height:1.5;padding:.65rem .75rem}
a{display:inline-flex;min-width:44px;align-items:center;justify-content:center;
background:#e7f1eb;color:#145443;text-decoration:underline;text-underline-offset:.18em;
font-size:.94rem;border-radius:.4rem}
a:hover,summary:hover{background:#d9eae1}blockquote{margin:.75rem 0;padding-left:.85rem;
border-left:3px solid #8fb3a4;line-height:1.7}details{border-top:1px solid #e0e7e0;margin-top:.85rem}
summary{display:list-item;padding-left:.2rem;color:#345748}
code,pre{font-family:ui-monospace,monospace;font-size:.875rem;overflow-wrap:anywhere;display:block}
pre{padding:.65rem;background:#f3f5f2}footer{margin-top:2.25rem;padding-top:1rem;border-top:1px solid #cdd7ce}
@media print{body{max-width:none;padding:0}html,article,aside{color:#000;background:#fff}
article,aside{break-inside:avoid}nav,summary{display:none}h2{break-after:avoid}}
@media (forced-colors:active){article:focus,a:focus-visible,summary:focus-visible{outline-color:Highlight}}"""

# Only hide a heading prefix and paired strong delimiters in Markdown fields.
# Never concatenate fragments, parse links, expand HTML, or alter stored quotes.
_MD_HEADING = re.compile(r'^#{1,6}[ \t]+(?=\S)')
_MD_STRONG = re.compile(r'(?<![\\*\w])\*\*([^*\r\n]+?)\*\*(?!\*)')


def _reading_quote(item):
    quote = item['quote']
    if item['field'] not in ('markdown', 'fit_markdown'):
        return _escaped(quote), False
    chunks, cursor = [], 0
    heading = _MD_HEADING.match(quote)
    if heading:
        cursor = heading.end()
        chunks.append(f'<span hidden>{_escaped(heading[0])}</span>')
    for strong in _MD_STRONG.finditer(quote, cursor):
        if strong[1] != strong[1].strip():
            continue
        chunks.extend([_escaped(quote[cursor:strong.start()]), '<span hidden>**</span>',
                       f'<strong>{_escaped(strong[1])}</strong>', '<span hidden>**</span>'])
        cursor = strong.end()
    chunks.append(_escaped(quote[cursor:]))
    return ''.join(chunks), bool(cursor)


def _render_reading(data):
    style_hash = base64.b64encode(hashlib.sha256(_READING_STYLE.encode()).digest()).decode('ascii')
    csp = f"default-src 'none'; base-uri 'none'; form-action 'none'; style-src 'sha256-{style_hash}'"
    claims, supports = data['claims'], data['supports']
    backlinks = [[] for _ in supports]
    rows = [
        _READING_PREFIX + '<head><meta charset="utf-8">',
        f'<meta http-equiv="Content-Security-Policy" content="{csp}">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<meta name="referrer" content="no-referrer">',
        f'<title>研究结论与原文摘录</title><style>{_READING_STYLE}</style></head><body><main>',
        '<header><h1>研究结论与原文摘录</h1>',
        f'<small>{len(claims)} 条结论 · {len(supports)} 条引文 · 修订 {_escaped(data["records_revision"])}</small></header>',
    ]
    if data['insufficient']:
        rows.append('<aside aria-labelledby="gap"><h2 id="gap">证据不足 · 尚待核实</h2>'
                    f'<p>{_escaped(data["limitations"])}</p></aside>')
    rows.append('<h2>结论</h2>')
    if not claims:
        rows.append('<p>未发布事实结论。</p>')
    for claim in claims:
        n = claim['index']
        rows.append(f'<article id="claim-{n}" tabindex="-1" aria-labelledby="c-{n}">'
                    f'<h3 id="c-{n}">结论 {n+1}</h3><p>{_escaped(claim["text"])}</p>'
                    f'<nav aria-label="结论 {n+1} 对应的引文">')
        for i in claim['support_ids']:
            backlinks[i].append(n)
            rows.append(f'<a href="#quote-{i}">查看引文 {i+1}</a>')
        rows.append('</nav></article>')
    if not data['insufficient'] and data['limitations']:
        rows.append(f'<h2>适用限制</h2><p class="note">{_escaped(data["limitations"])}</p>')
    if supports:
        rows.append('<h2>原文摘录</h2>')
    for item in supports:
        i = item['id']
        snippet, formatted = _reading_quote(item)
        rows.extend([
            f'<article id="quote-{i}" tabindex="-1" aria-labelledby="q-{i}">'
            f'<h3 id="q-{i}">引文 {i+1} · 来源 {item["citation"]}</h3>',
            f'<blockquote>{snippet}</blockquote>',
            f'<small>采集于 {_escaped(item["captured_at"][:10])}（非发布日期）</small>',
            '<details><summary>核对原文与版本</summary>',
        ])
        if formatted:
            rows.append(f'<pre>{_escaped(item["quote"])}</pre>')
        rows.extend([
            f'<small>采集时间：{_escaped(item["captured_at"])}<br>'
            f'原文字段：{_escaped(item["field"])} · 位置 [{item["start"]}, {item["end"]})<br>'
            '从 0 计 Unicode 码点，含起点，不含终点。@ 后为版本 SHA-256。</small>',
            f'<code>{_escaped(item["reference"])}</code></details>',
            f'<nav aria-label="引文 {i+1} 对应的结论">',
        ])
        rows.extend(f'<a href="#claim-{n}">返回结论 {n+1}</a>' for n in backlinks[i])
        rows.append('</nav></article>')
    rows.append('</main><footer>离线校验仅检查包内数据是否一致。摘要不是独立签名，不能证明来源真实、内容完整或结论正确。</footer></body></html>')
    return '\n'.join(rows).encode('utf-8')


def _json(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def _receipt(content):
    return {'bytes': len(content), 'sha256': hashlib.sha256(content).hexdigest()}


def build_package(projection: dict, *, reading: bool = False) -> bytes:
    """Build only from the narrow, previously reviewed projection. Never serialize a store row."""
    _require(type(reading) is bool)
    _validate(projection)
    canonical = _json(projection)
    _require(len(canonical) <= MAX_MANIFEST_BYTES)
    report = _render_reading(projection) if reading else _render(projection)
    _require(len(report) <= MAX_REPORT_BYTES)
    manifest = _json({**projection, 'integrity': {
        'projection': _receipt(canonical), 'report_html': _receipt(report)}})
    _require(len(manifest) <= MAX_MANIFEST_BYTES)
    output = BytesIO()
    with ZipFile(output, 'w', allowZip64=False) as archive:
        for (name, _), content in zip(_MEMBERS, (report, manifest), strict=True):
            info = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = ZIP_STORED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, content)
    _require(output.tell() <= MAX_PACKAGE_BYTES)
    return output.getvalue()


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result)
        result[key] = value
    return result


# Only read two uncompressed ZIP local file headers (APPNOTE 4.3.7). Never
# allocate an untrusted central directory, inflate data, or extract a path.
# All other bytes, including the directory and both CRCs, must match a fresh build.
_LOCAL_HEADER = struct.Struct('<4s5H3I2H')


def _read_members(blob):
    offset = 0
    for name, limit in _MEMBERS:
        sig, _, flags, method, _, _, _, packed, length, size, extra = _LOCAL_HEADER.unpack_from(blob, offset)
        _require(sig == b'PK\x03\x04' and flags == 0 and method == ZIP_STORED and extra == 0)
        _require(0 < packed == length <= limit)
        offset += _LOCAL_HEADER.size
        _require(blob[offset:offset+size] == name.encode('ascii'))
        offset += size
        _require(offset + length <= len(blob))
        yield blob[offset:offset+length].decode('utf-8')
        offset += length


def verify_package(data: bytes) -> dict:
    """Return the projection for a byte-exact v1 package, not an assertion of authenticity."""
    _require(type(data) is bytes and len(data) <= MAX_PACKAGE_BYTES)
    try:
        report, manifest = _read_members(data)
        projection = json.loads(manifest, object_pairs_hook=_unique_keys)
        _require(type(projection) is dict and 'integrity' in projection)
        del projection['integrity']
        _require(build_package(projection, reading=report.startswith(_READING_PREFIX)) == data)
    except (ValueError, RecursionError, struct.error):
        raise EvidencePackageError('Invalid or inconsistent research evidence package') from None
    return projection
