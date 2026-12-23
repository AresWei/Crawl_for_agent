"""Candidate contract tests; none of these fixtures establish semantic accuracy."""
import json
import sys
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from research_crawler.analysis.comments import PROMPT_VERSION

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from comment_evidence_candidate import (
    ASPECT_DIMENSIONS, EVIDENCE_ANNOTATION_SCHEMA,
    comment_evidence_units, evidence_model_messages, validate_evidence_annotation,
)


def empty():
    return {**{name: {'label': 'unknown', 'evidence_id': None} for name in ('emotion', 'intent', 'stance')},
            'aspect_evidence': {name: None for name in ASPECT_DIMENSIONS}}


def test_candidate_preserves_original_ranges_and_production_default():
    text = '  第一段描述。\n实际操作步骤太复杂！'
    units = comment_evidence_units(text)
    assert [u['text'] for u in units] == ['第一段描述。', '实际操作步骤太复杂！']
    for unit in units:
        assert text[slice(*unit['source_range'])] == unit['text']
    output = empty()
    output['aspect_evidence']['usability'] = 1
    validated = validate_evidence_annotation(json.dumps(output), text, '')
    assert validated['labels']['aspects'] == [{'label': 'usability', 'quote': units[1]['text']}]
    assert validated['evidence_references'][0]['source_range'] == units[1]['source_range']
    assert not validated['semantic_accuracy_automatically_proven']
    assert PROMPT_VERSION == 'comments-2026-11-06.2'


def test_schema_aligns_unknown_and_nonempty_evidence_selection():
    validator = Draft202012Validator(EVIDENCE_ANNOTATION_SCHEMA['json_schema']['schema'])
    output = empty()
    assert validator.is_valid(output)
    output['intent'] = {'label': 'other', 'evidence_id': None}
    assert not validator.is_valid(output)
    output['intent'] = {'label': 'unknown', 'evidence_id': 0}
    assert not validator.is_valid(output)


@pytest.mark.parametrize('identifier', [-1, 100, True, '0'])
def test_invalid_ids_are_rejected_not_repaired_into_success(identifier):
    output = empty()
    output['aspect_evidence']['content'] = identifier
    with pytest.raises(ValueError):
        validate_evidence_annotation(json.dumps(output), '只有原文。', '')


def test_target_and_aspect_count_constraints_survive_conversion():
    output = empty()
    output['stance'] = {'label': 'support', 'evidence_id': 0}
    with pytest.raises(ValueError, match='target'):
        validate_evidence_annotation(json.dumps(output), '支持这个主张。', '')
    output = empty()
    for dimension in ASPECT_DIMENSIONS[:4]:
        output['aspect_evidence'][dimension] = 0
    with pytest.raises(ValueError, match='one to three'):
        validate_evidence_annotation(json.dumps(output), '真实文本。', '')


def test_units_keep_long_input_and_do_not_encode_comment_specific_keywords():
    text = '甲' * 500 + '\n第二句？'
    units = comment_evidence_units(text)
    assert all(0 < len(unit['text']) <= 240 and text[slice(*unit['source_range'])] == unit['text'] for unit in units)
    payload = json.loads(evidence_model_messages(text, '')[-1]['content'])
    assert payload == {'stance_target': None, 'evidence_units': units}
    result = validate_evidence_annotation(json.dumps(empty()), text, '')
    assert result['labels']['aspects'] == [{'label': 'unknown', 'quote': ''}]


def test_exact_span_does_not_prove_aspect_semantics():
    # Deliberately wrong semantics remain reviewable: no keyword-based semantic
    # filter claims to prove or silently "repair" a model judgment.
    output = empty()
    output['aspect_evidence']['price'] = 0
    result = validate_evidence_annotation(json.dumps(output), '天气很好。', '')
    assert result['labels']['aspects'][0]['label'] == 'price'
    assert not result['semantic_accuracy_automatically_proven']
