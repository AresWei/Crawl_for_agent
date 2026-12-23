"""Synthetic development cases only. No baseline, model, answer key or network."""
from copy import deepcopy
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'research-blind-pack.py'
SPEC = importlib.util.spec_from_file_location('research_blind_pack', SCRIPT)
blind = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(blind)


def sha(obj):
    encoded = json.dumps(obj, ensure_ascii=False, separators=(',', ':'), sort_keys=True)
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()


def neutral():
    return {'schema': 'research-blind-neutral-v1', 'cases': [
        {'id': 'private-A', 'question': 'How many paper birds?',
         'category': 'private-category', 'labels': ['private-tag'],
         'evidence': [{'citation': 1, 'excerpt': '纸鸟 × 3', 'metadata': {'label': 'private-note'}}]},
        {'id': 'private-B', 'question': 'What color was the fourth bird?', 'evidence': []},
    ]}


def submissions(pack):
    rows = [{'id': case['id'], 'input_sha256': sha(case),
             'answer': '3 [1]' if case['evidence'] else 'Insufficient evidence.',
             'provenance': 'scripted_offline_fixture'} for case in reversed(pack['cases'])]
    return {'schema': 'research-blind-candidates-v1', 'pack_sha256': pack['pack_sha256'],
            'candidates': rows}


def test_issue_projects_only_visible_fields_and_breaks_source_identifiers():
    cases = neutral()
    original = deepcopy(cases)
    pack = blind.issue(cases)
    assert cases == original
    assert 'private-' not in json.dumps(pack)
    assert len(pack['cases']) == 2
    assert all(set(case) == {'id', 'question', 'evidence'} for case in pack['cases'])
    assert [case['evidence'] for case in pack['cases'] if case['evidence']] == [
        [{'citation': 1, 'excerpt': '纸鸟 × 3'}]]
    assert pack['pack_sha256'] == sha({'schema': 'research-blind-pack-v1', 'cases': pack['cases']})
    second = blind.issue(cases)
    assert not {c['id'] for c in pack['cases']} & {c['id'] for c in second['cases']}


@pytest.mark.parametrize('fault', ['duplicate_id', 'duplicate_content', 'invalid_citation', 'empty'])
def test_issue_rejects_ambiguous_inputs(fault):
    doc = neutral()
    first, second = doc['cases']
    if fault == 'duplicate_id':
        second['id'] = first['id']
    elif fault == 'duplicate_content':
        doc['cases'][1] = {**first, 'id': 'another-id'}
    elif fault == 'invalid_citation':
        first['evidence'][0]['citation'] = True
    else:
        doc['cases'] = []
    with pytest.raises(ValueError):
        blind.issue(doc)


def test_manifest_binds_canonical_candidates_and_is_not_a_score():
    pack = blind.issue(neutral())
    submitted = submissions(pack)
    sealed = blind.seal(pack, submitted)
    pin = sha(sealed['manifest'])
    assert pin == sealed['manifest_sha256']
    receipt = blind.verify(pack, sealed, pin)
    assert receipt['real_scoring'] == 'not_run' and receipt['score'] is None
    assert receipt['provenance_verified'] is False
    for entry, case, answer in zip(receipt['entries'], pack['cases'], sealed['candidates'], strict=True):
        assert set(answer) == {'id', 'answer'}
        assert entry['id'] == case['id'] == answer['id']
        assert entry['input_sha256'] == sha(case)
        assert entry['candidate_sha256'] == sha(answer)
    submitted['candidates'].reverse()
    assert blind.seal(pack, submitted) == sealed
    with pytest.raises(ValueError, match='Fixtures'):
        blind.seal(pack, submitted, require_real=True)
    with pytest.raises(ValueError, match='Fixtures'):
        blind.verify(pack, sealed, pin, require_real=True)


@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'unknown', 'pack', 'input', 'mixed',
                                   'blank', 'extra_field', 'untagged', 'false_origin'])
def test_seal_requires_complete_anonymous_bound_candidates(fault):
    pack = blind.issue(neutral())
    doc = submissions(pack)
    rows = doc['candidates']
    if fault == 'missing':
        rows.pop()
    elif fault == 'duplicate':
        rows[1] = deepcopy(rows[0])
    elif fault == 'unknown':
        rows[0]['id'] = 'unissued-id'
    elif fault == 'pack':
        doc['pack_sha256'] = '0' * 64
    elif fault == 'input':
        rows[0]['input_sha256'] = rows[1]['input_sha256']
    elif fault == 'mixed':
        rows[0]['provenance'] = 'real_model'
    elif fault == 'blank':
        rows[0]['answer'] = '   '
    elif fault == 'extra_field':
        rows[0]['model_identity'] = 'private'
    elif fault == 'untagged':
        del rows[0]['provenance']
    else:
        rows[0]['provenance'] = 'unknown'
    with pytest.raises(ValueError):
        blind.seal(pack, doc)


def test_declared_real_is_not_authenticated_or_scored():
    # Deliberately false declarations exercise trust boundaries, not actual model runs.
    pack = blind.issue(neutral())
    doc = submissions(pack)
    for row in doc['candidates']:
        row['provenance'] = 'real_model'
    sealed = blind.seal(pack, doc, require_real=True)
    receipt = blind.verify(pack, sealed, sealed['manifest_sha256'], require_real=True)
    assert not receipt['provenance_verified']
    assert receipt['real_scoring'] == 'not_run' and receipt['score'] is None


@pytest.mark.parametrize('fault', ['answer', 'manifest', 'relabel_and_rehash', 'pack', 'wrong_pin'])
def test_verify_requires_unchanged_contents_and_independent_pin(fault):
    pack = blind.issue(neutral())
    sealed = blind.seal(pack, submissions(pack))
    pin = sealed['manifest_sha256']
    if fault == 'answer':
        sealed['candidates'][0]['answer'] = 'different answer'
    elif fault == 'manifest':
        sealed['manifest']['score'] = 1
    elif fault == 'relabel_and_rehash':
        sealed['manifest']['provenance'] = 'real_model'
        sealed['manifest_sha256'] = sha(sealed['manifest'])
    elif fault == 'pack':
        pack['cases'][0]['question'] += ' changed'
    else:
        pin = '0' * 64
    with pytest.raises(ValueError):
        blind.verify(pack, sealed, pin)


def test_cli_offline_roundtrip_new_files_only(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(blind, 'TEMP', tmp_path.resolve())
    source, pack, submitted, sealed = [str(tmp_path / name) for name in
                                       ('input.json', 'pack.json', 'candidates.json', 'sealed.json')]
    Path(source).write_text(json.dumps(neutral()), encoding='utf-8')
    assert blind.main(['issue', source, pack]) == 0
    public = json.loads(Path(pack).read_text(encoding='utf-8'))
    Path(submitted).write_text(json.dumps(submissions(public)), encoding='utf-8')
    capsys.readouterr()
    assert blind.main(['seal', pack, submitted, sealed]) == 0
    pin = json.loads(capsys.readouterr().out)['manifest_sha256']
    assert blind.main(['verify', pack, sealed, '--manifest-sha256', pin]) == 0
    assert json.loads(capsys.readouterr().out)['real_scoring'] == 'not_run'
    frozen = Path(sealed).read_bytes()
    with pytest.raises(SystemExit) as error:
        blind.main(['seal', pack, submitted, sealed])
    assert error.value.code == 2 and Path(sealed).read_bytes() == frozen
    with pytest.raises(ValueError, match='inside project'):
        blind._local(tmp_path / '..' / 'out.json')
    Path(source).write_text('{"id": 1, "id": 2}', encoding='utf-8')
    with pytest.raises(ValueError, match='Duplicate JSON key'):
        blind._read(Path(source))


@pytest.mark.parametrize('fault', [None, 'different_case', 'wrong_rubric_pin', 'fixture_require_real', 'quality_gate'])
def test_gate_cli_checks_both_pins_case_binding_and_real_score_boundary(tmp_path, monkeypatch, capsys, fault):
    monkeypatch.setattr(blind, 'TEMP', tmp_path.resolve())
    issued = blind.issue(neutral())
    sealed = blind.seal(issued, submissions(issued))
    ids = [case['id'] for case in issued['cases']]
    if fault == 'different_case':
        ids[0] = 'another-case'
    rubric = {'schema': 'research-blind-rubric-v1', 'cases': [
        {'id': case, 'key_points': ['x'], 'required_conflicts': [], 'required_gaps': []} for case in ids]}
    rubric_pin = sha(rubric)
    annotations = {'schema': 'research-blind-annotations-v1', 'manifest_sha256': sealed['manifest_sha256'],
                   'rubric_sha256': rubric_pin, 'cases': [
        {'id': case, 'key_points': {'x': 'covered'}, 'conflicts': {}, 'gaps': {},
         'published_assertions': []} for case in ids]}
    if fault == 'quality_gate':
        annotations['cases'][0]['key_points']['x'] = 'partial'
    docs = (issued, sealed, rubric, annotations)
    paths = [tmp_path / name for name in ['questions.json', 'sealed.json', 'rubric.json',
                                         'annotations.json', 'report.json']]
    for pth, doc in zip(paths[:4], docs, strict=True):
        pth.write_text(json.dumps(doc), encoding='utf-8')
    args = ['gate', *map(str, paths), '--manifest-sha256', sealed['manifest_sha256'],
            '--rubric-sha256', '0' * 64 if fault == 'wrong_rubric_pin' else rubric_pin]
    if fault == 'fixture_require_real':
        args.append('--require-real')
    if fault and fault != 'quality_gate':
        with pytest.raises(SystemExit) as error:
            blind.main(args)
        assert error.value.code == 2 and not paths[4].exists()
        assert {'different_case': 'case IDs', 'wrong_rubric_pin': 'Rubric pin',
                'fixture_require_real': 'Fixtures'}[fault] in capsys.readouterr().err
    else:
        assert blind.main(args) == (3 if fault == 'quality_gate' else 0)
        report = json.loads(paths[4].read_text(encoding='utf-8'))
        assert report['gate_passed'] is (fault != 'quality_gate')
        assert report['real_scoring'] == 'not_run'
        assert report['candidate_provenance_declared'] == 'scripted_offline_fixture'
        assert report['published_locator_coverage'] is None and not report['provenance_verified']
