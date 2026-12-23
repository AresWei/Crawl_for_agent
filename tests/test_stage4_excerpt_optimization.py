"""Differential checks for lexical excerpt ranking, not relevance benchmarks."""
import re

import pytest

from research_crawler.search import source_selection as selection


SPACES = (' \t\n\r\v\f\x1c\x1d\x1e\x1f\x85\xa0\u1680'
          + ''.join(map(chr, range(0x2000, 0x200b))) + '\u2028\u2029\u202f\u205f\u3000')


def test_each_window_counts_original_and_masked_unicode_without_rescanning_gaps():
    block = '🧭机密' + SPACES + 'e\u0301\u200b\ufeff ' + '[a](https://example.invalid)\n'
    text = block*21
    starts = {0, 1, 28, 36, 400, 412, 1039, len(text)-1, len(text)}
    for prose in (text, selection._prose_mask(text)):
        windows = list(selection._window_counts(text, prose, starts, 400))
        assert [row[0] for row in windows] == sorted(starts)
        for start, end, original, masked in windows:
            assert end == min(len(text), start+400)
            assert original == len(re.sub(r'\s', '', text[start:end]))
            assert masked == len(re.sub(r'\s', '', prose[start:end]))


def _baseline(payload, query, question, width):
    """Stage 3B score oracle: two independent regex counts and unfiltered term matches."""
    terms, extra = selection.query_terms(query), selection.query_terms(question)
    rows = []
    for field, text in payload.items():
        prose = selection._prose_mask(text)
        # All test inputs are below the boundary and stride sampling caps.
        starts = set(range(0, len(text), width//2))
        starts.update(m.end() for m in re.finditer(r'\n\s*\n|\n(?=#{1,6} )', text))
        for left in starts:
            excerpt, body = text[left:left+width], prose[left:left+width]
            matched = selection.matches(body, terms)
            bonus = selection.matches(body, extra)
            count = len(re.sub(r'\s', '', body))
            density = count/max(1, len(re.sub(r'\s', '', excerpt)))
            score = len(matched) + .65*len(set(bonus)-set(terms)) + .8*density + .1*min(1, count/600)
            rows.append((score, -left, field, excerpt, matched, bonus, density, count))
    return max(rows)


@pytest.mark.parametrize('width', [400, 401, 1400, 2200])
def test_exact_mixed_script_winner_matches_original_ranker(width):
    sentence = '🔭 天文观测 Café e\u0301 orbit class pass glass 17. telescope2 is not a match.\n\n'
    body = ('[Orbit class](https://host.invalid/telescope)\n' * 5
            + '~~~\nclass telescope orbit\n~~~\n  \n'
            + (sentence + SPACES + '\n# Heading\n') * 6
            + 'The telescope tracks orbits. 😀 中文观测，保留原文。' * 3)
    payload = {'markdown': body, 'fit_markdown': 'A note.\n\n' + body}
    query, question = '天文 telescope orbits', 'orbits classes class glass passes telescope'
    _, negative, field, excerpt, primary, bonus, density, count = _baseline(payload, query, question, width)
    chosen, quote, span, stats = selection.select_excerpt(payload, query, question, window_chars=width)
    assert (chosen, quote, span['start'], span['end']) == (field, excerpt, -negative, len(excerpt)-negative)
    assert quote == payload[chosen][span['start']:span['end']]
    assert stats['matched_terms'] == primary and stats['question_matched_terms'] == bonus
    assert stats['prose_density'] == round(density, 4)
    assert stats['eligible'] == (count >= 40 and len(primary) >= stats['required_terms'])


def test_ties_keep_original_field_and_earliest_offset_even_with_repeated_quotes():
    line = 'orbits 文🔭 e\u0301 ' * 120
    chosen, quote, span, info = selection.select_excerpt(
        {'markdown': line, 'fit_markdown': line}, 'orbit', 'orbit orbits', window_chars=400)
    assert chosen == 'markdown' and span['start'] == 0 and quote == line[:400]
    assert info['eligible'] and info['question_matched_terms'] == ['orbit', 'orbits']
