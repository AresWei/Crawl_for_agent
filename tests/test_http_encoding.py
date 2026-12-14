import codecs

import pytest

from research_crawler.web.http_encoding import BinaryContentError, decode_http_text


CHINESE = '中文网页采集与内容检索需要保留原始文字，正确识别字符编码，避免把中文变成乱码。'


def test_chinese_http_meta_and_xml_declarations():
    body = ('<p>' + CHINESE + '</p>').encode('gb18030')
    decoded = decode_http_text(body, {'Content-Type': 'text/html; charset="GB18030"'})
    assert decoded.text == '<p>' + CHINESE + '</p>'
    assert decoded.source == 'http_charset' and decoded.replacement_characters == 0
    for prefix, source in [('<meta charset="gb18030">', 'html_meta'),
                           ('<meta http-equiv="Content-Type" content="text/html;charset=gb18030">', 'html_meta'),
                           ('<?xml version="1.0" encoding="gb18030"?>', 'xml')]:
        decoded = decode_http_text(prefix.encode() + body)
        assert CHINESE in decoded.text and decoded.source == source
    assert 'text' not in decoded.evidence()


def test_bom_header_conflict_and_explicit_override():
    text = '<meta charset="gb18030"><p>中文</p>'
    decoded = decode_http_text(codecs.BOM_UTF8 + text.encode(), {'content-type': 'text/html; charset=latin1'})
    assert decoded.text == text and decoded.source == 'bom'
    assert 'conflicting_charset_declarations' in decoded.warnings
    decoded = decode_http_text(CHINESE.encode('utf-16'), {'content-type': 'text/plain'})
    assert decoded.text == CHINESE and decoded.encoding == 'utf-16'
    decoded = decode_http_text(CHINESE.encode('gb18030'), {'content-type': 'text/plain;charset=utf-8'}, encoding='gb18030')
    assert decoded.text == CHINESE and decoded.source == 'explicit'


def test_actual_detector_for_undeclared_chinese_and_real_confidence():
    pytest.importorskip('chardet')
    raw = ('<html><body>' + CHINESE * 8 + '</body></html>').encode('gb18030')
    decoded = decode_http_text(raw, {'content-type': 'text/html'})
    assert CHINESE in decoded.text and decoded.source == 'detected'
    assert decoded.detection['detector'] == 'chardet'
    assert isinstance(decoded.detection['confidence'], float)
    assert 0 < decoded.detection['confidence'] <= 1
    assert decoded.detection['sample_bytes'] == len(raw)
    assert decoded.replacement_characters == 0


def test_invalid_and_nontext_codecs_are_not_silently_accepted():
    for codec in ('not-a-codec', 'base64_codec', ''):
        with pytest.raises(ValueError):
            decode_http_text(b'hello', encoding=codec)
    decoded = decode_http_text('正常文字'.encode(), {'content-type': 'text/html;charset=made-up'})
    assert decoded.text == '正常文字' and 'invalid_http_charset' in decoded.warnings
    decoded = decode_http_text(b'\xff bad', detect=False)
    assert decoded.source == 'utf8_fallback' and decoded.replacement_characters == 1
    assert 'decoding_replacements' in decoded.warnings


def test_binary_response_is_not_returned_as_text():
    for raw, headers in [(b'abc', {'content-type': 'application/octet-stream'}),
                         (b'%PDF-1.7 fake', {}), (b'\x89PNG\r\n\x1a\nmore', {'content-type': 'text/html'}),
                         (b'abc\x00def', {})]:
        with pytest.raises(BinaryContentError):
            decode_http_text(raw, headers, encoding='utf-8')
    assert decode_http_text(b'{"value":1}', {'content-type': 'application/problem+json'}).text == '{"value":1}'


def test_meta_in_comment_or_script_is_not_a_declaration_and_sniff_is_bounded():
    raw = b'<!-- <meta charset="gb18030"> --><script>"<meta charset=gb18030>"</script><p>hello</p>'
    decoded = decode_http_text(raw)
    assert decoded.source == 'utf8_valid'
    raw = b' ' * 8192 + b'<meta charset=gb18030><p>hello</p>'
    assert decode_http_text(raw).source == 'utf8_valid'
