"""Exact, bounded quote splitting; no fetching or URL rewriting."""
import pytest

from research_crawler.exports.public_quote_segments import public_quote_segments


PAGE = 'https://www.w3.org/WAI/WCAG22/Understanding/target-size-minimum.html'
TARGET = 'https://w3.org/TR/WCAG22#target-size-minimum'


def test_native_links_preserve_each_original_unicode_slice_and_exact_gaps():
    body = '🔭 请核实 [SC 2.5.8]'
    middle = ' Café e\u0301 的 [pointer inputs]'
    end = ' count 24 by 24 [CSS pixels]'
    tail = ', except when:'
    gaps = [f'({TARGET})', f'({PAGE}#dfn-pointer-input)', f'({PAGE}#dfn-css-pixel)']
    quote = body + gaps[0] + middle + gaps[1] + end + gaps[2] + tail
    prefix = '🪐 版本 A\n'
    whole = prefix + quote + ' appendix'
    parts = public_quote_segments(quote, len(prefix), PAGE)
    assert [text for _, _, text in parts] == [body, middle, end, tail]
    assert parts[0][0] == len(prefix) and parts[-1][1] == len(prefix)+len(quote)
    assert all(whole[left:right] == text and 'w3.org' not in text for left, right, text in parts)
    assert [whole[first[1]:second[0]] for first, second in zip(parts, parts[1:])] == gaps


def test_same_host_link_at_end_and_plain_quote_are_never_trimmed_or_rewritten():
    plain = ' 📎 Original account of the [finding]'
    url = 'https://docs.example.org/Guide/section-2.html#note'
    assert public_quote_segments(plain+f'({url})', 99, 'https://docs.example.org/guide/') == [
        (99, 99+len(plain), plain)]
    quote = ' Plain evidence remains exactly the same. '
    assert public_quote_segments(quote, 13, PAGE) == [(13, 13+len(quote), quote)]


@pytest.mark.parametrize('target', [
    'https://evil.org/notes', 'https://w3.org.evil.org/news', 'https://api.w3.org/notes',
    'https://www.www.w3.org/news', 'http://w3.org/news', '//w3.org/news', '/news', '#notes',
    'https://name:pass@w3.org/news', 'https://w3.org:443/news', 'https://w3.org./news',
    'https://w3.org/safe?token=example', 'https://w3.org/clean?', 'https://w3.org/a#token',
    'https://w3.org/credentials/abc', 'https://w3.org/%2E/abc', 'https://w3.org/news#x%2F',
    'https://w3.org/../news', 'https://w3.org/a//b', 'https://w3.org/a/./b',
    'https://w3.org/safe#https://evil.org', 'https://w3.org/safe#n#x', 'https://w3.org/ab(1)',
    'https://w3.org/a\\b', 'https://w3.org/xx\n', 'https://w3.org/✈️',
])
def test_refuse_unsafe_destination_without_echo_or_partial_result(target):
    quote = f'Review the text [here]({TARGET}) and the [source]({target}) before approval.'
    with pytest.raises(ValueError) as exc:
        public_quote_segments(quote, 0, PAGE)
    assert target not in str(exc.value) and 'w3.org' not in str(exc.value)


@pytest.mark.parametrize('origin', [
    'http://www.w3.org/page', 'https://evil.org/page', 'https://w3.org:443/page',
    'https://user@w3.org/page', 'https://w3.org/site?session=hidden',
    'https://127.0.0.1/page', 'https://localhost/page', 'https://docs.internal/page',
])
def test_refuse_untrusted_or_unmatched_source_url(origin):
    with pytest.raises(ValueError):
        public_quote_segments(f'Original source [details]({TARGET}) remain available.', 0, origin)


@pytest.mark.parametrize('markup', [
    '!{link}', '\\{link}', '\x60{link}\x60', '[nested {link}]', '[outer [name]]({url})',
    '[label]({url} "title")', '[name](<{url}>)', '[name]( {url})', '[name]({url}',
    '[name]({url}))', '[]({url})', '[ ]({url})', '[name][ref]', '<a href="{url}">label</a>',
    '[https://evil.org/]({url})', '{link} https://evil.org', '{link} and [unclosed',
    '{link} and [ref]: elsewhere', '{link} and https%3A%2F%2Fevil.org', '{link} \u202e',
])
def test_refuse_ambiguous_or_mixed_markdown(markup):
    text = markup.format(url=TARGET, link=f'[label]({TARGET})')
    with pytest.raises(ValueError):
        public_quote_segments('Review the exact original ' + text + ' before approval.', 0, PAGE)


def test_equal_hosts_alone_do_not_establish_public_sources_or_general_aliases():
    for host in ('127.0.0.1', 'localhost', 'notes.internal', 'xn--site.org'):
        source = f'https://{host}/doc'
        with pytest.raises(ValueError):
            public_quote_segments(f'The official [specification]({source}#chapter) applies.', 0, source)
    with pytest.raises(ValueError):
        public_quote_segments('The official [specification](https://www.example.org/guide) applies.',
                              0, 'https://example.org/guide')


def test_bounds_and_context():
    for start in (True, -1, 2**53, 2.5):
        with pytest.raises(ValueError):
            public_quote_segments('Documented source information.', start, PAGE)
    for quote in ('a'*2049, f'[No context except the label]({TARGET})',
                  f'[a]({TARGET}) ok', f'Context [a]({TARGET}) '*9):
        with pytest.raises(ValueError):
            public_quote_segments(quote, 0, PAGE)
