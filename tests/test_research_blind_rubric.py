"""Synthetic annotations only: gate arithmetic, immutable bindings and fail-closed shape checks."""
from copy import deepcopy
import hashlib
import json

import pytest

from research_crawler.intelligence.blind_rubric import digest, evaluate_annotations


MANIFEST = 'a' * 64


def documents():
    # Repeated labels across cases are local. Unequal counts distinguish point
    # coverage from an unweighted mean of two per-case percentages.
    rubric = {'schema': 'research-blind-rubric-v1', 'cases': []}
    notes = {'schema': 'research-blind-annotations-v1', 'manifest_sha256': MANIFEST, 'cases': []}
    for case_id, count in [('a', 9), ('b', 1)]:
        points = [f'p{i}' for i in range(1, count + 1)]
        rubric['cases'].append({'id': case_id, 'key_points': points,
                                'required_conflicts': ['c1'], 'required_gaps': ['g1']})
        notes['cases'].append({
            'id': case_id, 'key_points': dict.fromkeys(points, 'covered'),
            'conflicts': {'c1': 'present'}, 'gaps': {'g1': 'present'},
            'published_assertions': [{'id': f'x-{case_id}', 'locatable': True, 'supported': True}],
        })
    notes['rubric_sha256'] = digest(rubric)
    return rubric, notes


def evaluate(rubric, notes):
    return evaluate_annotations(rubric, notes, expected_manifest_sha256=MANIFEST,
                                expected_rubric_sha256=digest(rubric))


def test_exact_ninety_percent_passes_without_counting_partial_credit_or_order():
    rubric, notes = documents()
    notes['cases'][1]['key_points']['p1'] = 'partial'
    notes['cases'].reverse()
    before = deepcopy((rubric, notes))
    result = evaluate(rubric, notes)
    assert result['key_point_coverage'] == pytest.approx(0.90)
    assert result['published_locator_coverage'] == 1.0
    assert result['gate_passed'] is True
    assert result['real_scoring'] == 'not_run'
    assert result['provenance_verified'] is False
    assert result['totals']['points_partial'] == 1 and result['totals']['points_missing'] == 0
    assert result['annotations_sha256'] == digest(notes)
    assert (rubric, notes) == before

    notes['cases'][1]['key_points']['p2'] = 'missing'
    result = evaluate(rubric, notes)
    assert result['key_point_coverage'] == pytest.approx(0.80)
    assert result['checks']['key_point_coverage'] is False
    assert result['totals']['points_partial'] == 1 and result['totals']['points_missing'] == 1
    assert result['gate_passed'] is False


def test_display_rounding_must_not_pass_a_result_below_the_gate():
    rubric, notes = documents()
    # 899 / 999 rounds to 90.0% at one decimal place, but must fail.
    points = [f'p{i}' for i in range(998)]
    rubric['cases'][0].update(key_points=points, required_conflicts=[], required_gaps=[])
    notes['cases'][0].update(key_points={p: 'covered' if i < 898 else 'missing'
                                       for i, p in enumerate(points)}, conflicts={}, gaps={})
    notes['rubric_sha256'] = digest(rubric)
    result = evaluate(rubric, notes)
    assert result['key_point_coverage'] == pytest.approx(899 / 999)
    assert result['checks']['key_point_coverage'] is False
    assert result['gate_passed'] is False


@pytest.mark.parametrize('empty', ['cases', 'points'])
def test_empty_denominators_cannot_pass_by_vacuous_agreement(empty):
    rubric, notes = documents()
    if empty == 'cases':
        rubric['cases'].clear()
        notes['cases'].clear()
    else:
        for case, verdict in zip(rubric['cases'], notes['cases'], strict=True):
            case['key_points'].clear()
            verdict['key_points'].clear()
    notes['rubric_sha256'] = digest(rubric)
    with pytest.raises(ValueError):
        evaluate(rubric, notes)


@pytest.mark.parametrize('field, check', [
    ('locatable', 'published_assertions_locatable'),
    ('supported', 'published_assertions_supported'),
    ('conflicts', 'required_conflicts_reported'),
    ('gaps', 'required_gaps_reported'),
])
def test_each_mandatory_check_can_veto_perfect_point_coverage(field, check):
    rubric, notes = documents()
    row = notes['cases'][0]
    if field in ('locatable', 'supported'):
        row['published_assertions'][0][field] = False
    else:
        row[field][field[0] + '1'] = 'missing'
    result = evaluate(rubric, notes)
    assert result['key_point_coverage'] == 1.0
    assert result['published_locator_coverage'] == (0.5 if field == 'locatable' else 1.0)
    assert result['checks'][check] is False
    assert result['gate_passed'] is False
    assert result['real_scoring'] == 'not_run'


def test_abstention_has_no_locator_denominator_and_cannot_earn_missing_points():
    rubric, notes = documents()
    for row in notes['cases']:
        row['published_assertions'] = []
        row['key_points'] = dict.fromkeys(row['key_points'], 'missing')
    result = evaluate(rubric, notes)
    assert result['published_locator_coverage'] is None
    assert result['checks']['published_assertions_locatable'] is True
    assert result['key_point_coverage'] == 0.0 and result['gate_passed'] is False


def test_digest_uses_the_same_canonical_json_as_the_pack():
    rubric, _ = documents()
    raw = json.dumps(rubric, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    assert digest(rubric) == hashlib.sha256(raw.encode('utf-8')).hexdigest()


@pytest.mark.parametrize('fault', ['pinned_manifest', 'pinned_rubric', 'manifest', 'rubric', 'edited_rubric',
                                   'both_malformed'])
def test_annotations_require_both_independent_pins_and_the_actual_rubric(fault):
    rubric, notes = documents()
    manifest_pin, rubric_pin = MANIFEST, digest(rubric)
    if fault == 'pinned_manifest':
        manifest_pin = 'f' * 64
    elif fault == 'pinned_rubric':
        rubric_pin = 'e' * 64
    elif fault == 'manifest':
        notes['manifest_sha256'] = 'b' * 64
    elif fault == 'rubric':
        notes['rubric_sha256'] = 'c' * 64
    elif fault == 'edited_rubric':
        rubric['cases'][0]['key_points'].reverse()
    else:
        manifest_pin = notes['manifest_sha256'] = 'not-a-digest'
    with pytest.raises(ValueError):
        evaluate_annotations(rubric, notes, expected_manifest_sha256=manifest_pin,
                             expected_rubric_sha256=rubric_pin)


@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'foreign', 'duplicate_assertion'])
def test_incomplete_or_ambiguous_case_alignment_is_not_scored(fault):
    rubric, notes = documents()
    rows = notes['cases']
    if fault == 'missing':
        rows.pop()
    elif fault == 'duplicate':
        rows[1] = deepcopy(rows[0])
    elif fault == 'foreign':
        rows[1]['id'] = 'unissued'
    else:
        assertions = rows[0]['published_assertions']
        assertions.append(deepcopy(assertions[0]))
    with pytest.raises(ValueError):
        evaluate(rubric, notes)


@pytest.mark.parametrize('path, bad', [
    (('schema',), 'unknown'),
    (('score',), 1.0),
    (('cases', 0, 'extra'), True),
    (('cases', 0, 'key_points'), {'p1': 'covered'}),
    (('cases', 0, 'key_points', 'p1'), 'yes'),
    (('cases', 0, 'conflicts'), {}),
    (('cases', 0, 'conflicts', 'c1'), 'partial'),
    (('cases', 0, 'gaps'), {'g1': 'present', 'g2': 'missing'}),
    (('cases', 0, 'gaps', 'g1'), True),
    (('cases', 0, 'published_assertions'), {}),
    (('cases', 0, 'published_assertions', 0, 'locatable'), 1),
    (('cases', 0, 'published_assertions', 0, 'supported'), 'true'),
    (('cases', 0, 'published_assertions', 0, 'id'), '   '),
    (('cases', 0, 'published_assertions', 0, 'confidence'), 1),
])
def test_malformed_annotations_are_not_coerced_to_verdicts(path, bad):
    rubric, notes = documents()
    node = notes
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = bad
    with pytest.raises(ValueError):
        evaluate(rubric, notes)


@pytest.mark.parametrize('field, invalid', [
    ('id', 'a'), ('key_points', ['p1', 'p1']), ('required_conflicts', ['c1', 'c1']),
    ('required_gaps', ['g1', 'g1']), ('required_gaps', ['  ']), ('weights', {}),
])
def test_even_correctly_pinned_rubrics_require_unique_and_known_labels(field, invalid):
    rubric, notes = documents()
    rubric['cases'][1][field] = invalid
    notes['rubric_sha256'] = digest(rubric)
    with pytest.raises(ValueError):
        evaluate(rubric, notes)
