"""Omit only audited inline Markdown destinations from already verified quotes."""
from __future__ import annotations

import re
import unicodedata


_LINK = re.compile(r'\[([^\[\]]{1,128})\]\(([^()\s]{1,512})\)')
_DNS_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')
_PATH_PART = re.compile(r'[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)*')
_PRIVATE = re.compile(r'token|bearer|auth|passw|passwd|credential|session|cookie|secret|private|'
                      r'api[-_]?key|access[-_]?key|signature|sk-|github_pat_|gh[pousr]_|AKIA|[a-z0-9]{28,}', re.I)
_RESIDUAL = re.compile(r'://|//|(?:https?|mailto|javascript|file|data):|www\.|'
                       r'[a-z0-9-]{1,63}\.[a-z]{2,63}\b', re.I | re.ASCII)


def _require(condition):
    if not condition:
        raise ValueError('Unverified public quote segment')


def _host(url):
    # An allowlist grammar, not general URL parsing: nothing may be unescaped,
    # discarded as userinfo, silently stripped or resolved against a base.
    _require(type(url) is str and len(url) <= 2048 and url.isascii() and url.startswith('https://'))
    location, hash_mark, fragment = url[8:].partition('#')
    raw_host, _, path = location.partition('/')
    host = raw_host.lower()
    labels = host.split('.')
    _require(len(host) <= 253 and len(labels) >= 2 and labels[-1].isalpha()
             and len(labels[-1]) >= 2 and labels[-1] not in {
                 'local', 'localhost', 'internal', 'test', 'invalid', 'example', 'onion', 'arpa', 'lan', 'home'}
             and all(_DNS_LABEL.fullmatch(label) and not label.startswith('xn--') for label in labels))
    _require(not _PRIVATE.search(location + '#' + fragment))
    if path:
        _require(not path.startswith('/') and all(
            len(part) <= 96 and _PATH_PART.fullmatch(part) for part in path.removesuffix('/').split('/')))
    if hash_mark:
        _require(re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_-]{0,95}', fragment))
    # A specific audited public alias, not a blanket subdomain rule.
    return 'w3.org' if host == 'www.w3.org' else host


def public_quote_segments(quote: str, start: int, source_url: str) -> list[tuple[int, int, str]]:
    """Return exact, nonempty (absolute start, exclusive end, text) source slices.

    The caller verifies the version and Markdown field first and applies the
    full privacy policy to all retained text afterward. No link is followed.
    Unrecognized syntax rejects the entire quote, never a partial selection.
    """
    _require(type(quote) is str and len(quote) <= 2048 and len(quote.strip()) >= 12
             and type(start) is int and 0 <= start <= 2**53-1-len(quote))
    _require(not any(unicodedata.category(c) in {'Cf', 'Cc', 'Cs', 'Zl', 'Zp'} for c in quote)
             and not re.search(r'[\\<>\x60]|%[0-9a-fA-F]{2}|&(?:#\w+|\w+);', quote))
    result = []
    narrative = []
    cursor = 0
    origin = None
    for link in _LINK.finditer(quote):
        label, destination = link.groups()
        before = quote[cursor:link.start()]
        _require(len(result) < 8 and not before.endswith('!')
                 and not quote.startswith((')', '('), link.end())
                 and label == label.strip() and any(c.isalnum() for c in label)
                 and not re.search(r'[!*#|:~]', label))
        if origin is None:
            origin = _host(source_url)
        _require(_host(destination) == origin)
        stop = link.end(1) + 1  # retain the closing bracket, exclude the opening parenthesis
        result.append((start+cursor, start+stop, quote[cursor:stop]))
        narrative.append(before)
        cursor = link.end()
    if cursor < len(quote):
        tail = quote[cursor:]
        _require(any(c.isalnum() for c in tail))
        result.append((start+cursor, start+len(quote), tail))
        narrative.append(tail)
    prose = ''.join(narrative)
    retained = ''.join(text for _, _, text in result)
    _require('[' not in prose and ']' not in prose and len(retained.strip()) >= 12
             and sum(c.isalnum() for c in prose) >= 4
             and not _RESIDUAL.search(unicodedata.normalize('NFKC', retained)))
    return result
