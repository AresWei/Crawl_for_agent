"""Apply the fixed release thresholds to independent, sealed blind annotations.

This is arithmetic and artifact validation, not an automated semantic judge.
It never authenticates runtime provenance or declares a live model score.
"""
import hashlib
import json
import re

RUBRIC = 'research-blind-rubric-v1'
ANNOTATIONS = 'research-blind-annotations-v1'
REPORT = 'research-blind-gate-v1'
_MAX_CASES = 500
_MAX_ITEMS = 1000


def digest(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(',', ':'), allow_nan=False).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _fields(value, *keys):
    _require(isinstance(value, dict) and set(value) == set(keys), 'Unexpected or missing fields')


def _token(value):
    _require(isinstance(value, str) and 0 < len(value) <= 160 and value == value.strip() and bool(value),
             'Expected a nonblank identifier')
    return value


def _sha(value):
    _require(isinstance(value, str) and bool(re.fullmatch(r'[0-9a-f]{64}', value)), 'Invalid SHA-256 pin')
    return value


def _list(value, limit, *, minimum=0):
    _require(isinstance(value, list) and minimum <= len(value) <= limit, 'Invalid list size')
    return value


def _ids(value, *, required=False):
    ids = [_token(key) for key in _list(value, _MAX_ITEMS, minimum=int(required))]
    _require(len(ids) == len(set(ids)), 'Duplicate item ID')
    return set(ids)


def _verdicts(value, expected, allowed):
    _require(isinstance(value, dict) and set(value) == expected, 'Missing or extra annotation IDs')
    _require(all(isinstance(item, str) and item in allowed for item in value.values()), 'Unknown verdict')
    return value


def evaluate_annotations(rubric, annotations, *, expected_manifest_sha256, expected_rubric_sha256):
    """Reject incomplete observations; no weighted or rounded-away hard failures."""
    expected_manifest = _sha(expected_manifest_sha256)
    expected_rubric = _sha(expected_rubric_sha256)
    _fields(rubric, 'schema', 'cases')
    _fields(annotations, 'schema', 'manifest_sha256', 'rubric_sha256', 'cases')
    _require(rubric['schema'] == RUBRIC and annotations['schema'] == ANNOTATIONS, 'Unknown contract version')
    _require(digest(rubric) == expected_rubric and annotations['rubric_sha256'] == expected_rubric,
             'Rubric pin mismatch')
    _require(annotations['manifest_sha256'] == expected_manifest, 'Candidate manifest pin mismatch')

    cases = {}
    for case in _list(rubric['cases'], _MAX_CASES, minimum=1):
        _fields(case, 'id', 'key_points', 'required_conflicts', 'required_gaps')
        key = _token(case['id'])
        _require(key not in cases, 'Duplicate rubric case')
        cases[key] = (_ids(case['key_points'], required=True), _ids(case['required_conflicts']),
                      _ids(case['required_gaps']))

    records = {}
    for row in _list(annotations['cases'], _MAX_CASES, minimum=1):
        _fields(row, 'id', 'key_points', 'conflicts', 'gaps', 'published_assertions')
        key = _token(row['id'])
        _require(key in cases and key not in records, 'Unknown or duplicate annotated case')
        points, conflicts, gaps = cases[key]
        point_review = _verdicts(row['key_points'], points, {'covered', 'partial', 'missing'})
        conflict_review = _verdicts(row['conflicts'], conflicts, {'present', 'missing'})
        gap_review = _verdicts(row['gaps'], gaps, {'present', 'missing'})
        seen = set()
        evidence = supported = 0
        for claim in _list(row['published_assertions'], _MAX_ITEMS):
            _fields(claim, 'id', 'locatable', 'supported')
            claim_id = _token(claim['id'])
            _require(claim_id not in seen, 'Duplicate published assertion')
            _require(type(claim['locatable']) is bool and type(claim['supported']) is bool,
                     'Assertion verdicts require booleans')
            seen.add(claim_id)
            evidence += claim['locatable']
            supported += claim['supported']
        records[key] = {
            'points_total': len(points), 'points_covered': sum(v == 'covered' for v in point_review.values()),
            'points_partial': sum(v == 'partial' for v in point_review.values()),
            'points_missing': sum(v == 'missing' for v in point_review.values()),
            'conflicts_missing': sum(v == 'missing' for v in conflict_review.values()),
            'gaps_missing': sum(v == 'missing' for v in gap_review.values()),
            'published': len(seen), 'located': evidence, 'supported': supported,
        }
    _require(set(records) == set(cases), 'Missing annotated case')

    totals = {name: sum(row[name] for row in records.values()) for name in next(iter(records.values()))}
    checks = {
        'key_point_coverage': totals['points_covered'] * 10 >= totals['points_total'] * 9,
        'published_assertions_locatable': totals['located'] == totals['published'],
        'published_assertions_supported': totals['supported'] == totals['published'],
        'required_conflicts_reported': totals['conflicts_missing'] == 0,
        'required_gaps_reported': totals['gaps_missing'] == 0,
    }
    return {'schema': REPORT, 'manifest_sha256': expected_manifest, 'rubric_sha256': expected_rubric,
            'annotations_sha256': digest(annotations), 'totals': totals,
            'gate_passed': all(checks.values()), 'checks': checks,
            'key_point_coverage': totals['points_covered'] / totals['points_total'],
            'published_locator_coverage': totals['located'] / totals['published'] if totals['published'] else None,
            'cases': [{'id': key, **records[key]} for key in sorted(records)],
            'real_scoring': 'not_run', 'provenance_verified': False}
