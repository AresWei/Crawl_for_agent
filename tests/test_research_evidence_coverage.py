"""Use synthetic development-only cases; no holdout answers or real models."""
from copy import deepcopy

from research_crawler.intelligence.evidence_coverage import build_evidence_coverage


TEXT = 'The measure includes freight.'
QUOTE = 'Freight is included in this measure.'


def source(citation, version, origin):
    return {'citation': citation, 'record_key': 'measure', 'content_hash': version,
            'reference': f'record:measure@{version}', 'excerpt_field': 'body', 'excerpt': QUOTE,
            'excerpt_range': span(origin, origin + len(QUOTE))}


def span(start, end):
    return {'start': start, 'end': end, 'unit': 'unicode_code_points', 'end_exclusive': True}


def claim(citation, origin):
    return {'text': TEXT, 'citations': [citation], 'supports': [
        {'citation': citation, 'quote': QUOTE, 'quote_range_in_source': span(origin, origin + len(QUOTE))}]}


def review(accepted):
    return {'accepted': [accepted], 'checks': [{'claim': 0, 'verdict': 'supported', 'context_conflict': False,
            'assertion_checks': [{'assertion': 0, 'verdict': 'supported', 'support_ids': [0]}]}]}


def summary():
    original, repaired = claim(1, 4), claim(2, 100)
    first_review = review(original)
    first_review['rejected'] = [{'claim': {'text': 'Rejected, not published'},
                                 'review': {'context_conflict': True}}]
    return {'evidence': [source(1, 'v1', 4), source(2, 'v2', 100)], 'claims': [original, repaired],
            'exact_support_quotes_validated': True, 'insufficient': True, 'support_review': first_review,
            'claim_repair': {'review': review(repaired)}, 'evidence_selection': {'mode': 'planned',
                'groups': [{'group_index': 0, 'selected_citation': 2},
                           {'group_index': 1, 'selected_citation': 3}]}}


def test_coverage_keeps_retrieval_and_claim_local_support_versions_distinct():
    original = summary()
    before = deepcopy(original)
    coverage = build_evidence_coverage(original)
    assertions = coverage['published_assertions']
    assert assertions['count'] == assertions['located'] == 2
    one, two = [row['locators'][0] for row in assertions['items']]
    assert (one['reference'], one['range']['start']) == ('record:measure@v1', 4)
    assert (two['reference'], two['range']['start']) == ('record:measure@v2', 100)
    assert coverage['retrieval']['groups_matched'] == 1
    assert coverage['retrieval']['group_count'] == 2
    assert not coverage['retrieval']['is_semantic_proof']
    assert coverage['review_conflict_rejections'] == 1
    assert coverage['answer_completeness']['key_point_coverage'] is None
    assert original == before


def test_coverage_does_not_guess_when_locator_is_tampered_or_claims_not_aligned():
    original = summary()
    original['evidence'][1]['excerpt_range']['start'] -= 1
    assert build_evidence_coverage(original)['published_assertions']['located'] == 1
    original['claims'].reverse()
    assert build_evidence_coverage(original)['published_assertions']['located'] == 0


def test_abstention_is_not_100_percent_coverage():
    result = build_evidence_coverage({'claims': [], 'insufficient': True})
    assert result['published_assertions']['locator_coverage'] is None
    assert result['answer_completeness']['status'] == 'insufficient_evidence_reported'
