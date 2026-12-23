import json

import pytest

from research_crawler.adapters.comment_reports import complete_mixed_quote_context
from research_crawler.analysis.comments import unknown_labels, validate_annotation


def sample(text):
    evidence = {'text': text, 'text_characters': len(text), 'text_truncated': False,
                'credentials_redacted': False, 'record_key': 'original', 'content_hash': 'version'}
    labels = unknown_labels()
    labels['emotion'] = {'label': 'mixed', 'quote': text.split('；')[0]}
    return labels, evidence


def test_mixed_context_keeps_exact_entire_input_without_changing_judgment_or_raw_labels():
    text = '外层做工精细；内侧连接松动。'
    original, evidence = sample(text)
    selected, contexts = complete_mixed_quote_context(original, evidence)
    assert original['emotion']['quote'] == '外层做工精细'
    assert selected['emotion'] == {'label': 'mixed', 'quote': text}
    assert all(selected[key] == original[key] for key in ('intent', 'stance', 'aspects'))
    context = contexts['emotion']
    assert context['status'] == 'complete_context'
    assert not context['label_judgment_changed'] and not context['semantic_support_proven']
    span = context['range']
    assert evidence['text'][span['start']:span['end']] == selected['emotion']['quote']
    assert validate_annotation(json.dumps(selected), text, '') == selected


@pytest.mark.parametrize('reason', ['long', 'truncated', 'redacted'])
def test_incomplete_input_or_overlong_comment_preserves_original_quote_and_marks_gap(reason):
    text = 'This part seems acceptable; another condition is unclear.'
    original, evidence = sample(text)
    if reason == 'long':
        evidence['text'] = text * 5
        evidence['text_characters'] = len(evidence['text'])
    elif reason == 'truncated':
        evidence['text_truncated'] = True
    else:
        evidence['credentials_redacted'] = True
    selected, contexts = complete_mixed_quote_context(original, evidence)
    assert selected == original
    assert contexts['emotion']['status'] == 'incomplete'
    assert contexts['emotion']['range'] is None
    assert not contexts['emotion']['semantic_support_proven']


def test_same_rule_applies_to_mixed_stance_with_target_and_leaves_other_emotion_unchanged():
    text = 'I support the objective, but oppose this implementation.'
    labels = unknown_labels()
    labels['stance'] = {'label': 'mixed', 'quote': 'I support the objective'}
    _, evidence = sample(text)
    selected, contexts = complete_mixed_quote_context(labels, evidence)
    assert selected['emotion'] == labels['emotion']
    assert selected['stance']['quote'] == text and set(contexts) == {'stance'}
    validate_annotation(json.dumps(selected), text, 'proposal')
