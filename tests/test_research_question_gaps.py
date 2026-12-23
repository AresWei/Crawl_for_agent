"""Synthetic developer cases for safe references to unanswered questions."""
import copy
import json

import pytest

from research_crawler.intelligence.grounded_answer import generate_grounded_answer, render_public_grounded_limits
from research_crawler.intelligence.model_types import ModelCompletion
from research_crawler.intelligence.question_gaps import question_units, recorded_gaps, public_question_gaps
from test_grounded_answer_repair import EVIDENCE, GOOD, FixtureModel, checks


QUESTION = '哪些仪器在场？🧭 是否留有校准记录？能否确定次日是否有更换？'
GUESSED = 'Station B proved that a replacement occurred at 07:30.'


def test_question_spans_are_bounded_exact_unicode_slices():
    units = question_units(QUESTION)
    assert len(units) == 3
    assert [QUESTION[u['start']:u['end']] for u in units] == [u['text'] for u in units]
    assert len(question_units('What was checked, and when was it replaced?')) == 2
    assert question_units('a' * 1400) == []
    assert len(question_units('which one?' * 40)) == 6


@pytest.mark.parametrize('selection', [True, [True], [0], [4], ['2'], [2, 2], {'id': 2}, [2, None], []])
def test_invalid_gap_selection_never_renders_arbitrary_text(selection):
    assert recorded_gaps(question_units(QUESTION), selection) is None


def test_replayed_references_are_rederived_and_fail_closed_on_binding_change():
    record = recorded_gaps(question_units(QUESTION), [3, 2])
    current = {'insufficient':True, 'unresolved_question_refs': {**record, 'text':GUESSED}}
    result = public_question_gaps(current, QUESTION)
    assert [r['text'] for r in result] == [r['text'] for r in question_units(QUESTION)[1:]]
    assert GUESSED not in render_public_grounded_limits(current, QUESTION)
    assert public_question_gaps(current, QUESTION + '是否故障？') == []
    assert public_question_gaps({**current, 'insufficient':False}, QUESTION) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('selection, legacy', [([2], False), ([], False), (None, True)])
async def test_generation_displays_only_original_unresolved_question_parts(selection, legacy):
    claimed = copy.deepcopy(GOOD)
    answer = {'claims':[claimed], 'insufficient':True, 'limits': GUESSED}
    if not legacy:
        answer['unresolved_question_ids'] = selection
    model = FixtureModel([answer, checks([claimed])])
    result = await generate_grounded_answer(model, QUESTION, EVIDENCE, strict_public_limits=True)
    assert GUESSED not in result['limits']
    expected = question_units(QUESTION)[1]['text']
    assert (expected in result['limits']) is bool(selection)
    assert result['exact_support_quotes_validated'] and result['claims'][0]['text'] == claimed['text']
    inputs=json.loads(model.calls[0][0][-1]['content'])
    assert inputs['question_parts'][1] == {'id': 2,'question_text':expected}
    schema = model.calls[0][1]['response_format']['json_schema']['schema']
    assert schema['properties']['unresolved_question_ids']['items']['enum'] == [1,2,3]


@pytest.mark.asyncio
async def test_pre_gap_cached_draft_needs_only_review_and_never_echoes_old_note():
    raw=json.dumps({'claims':[GOOD],'insufficient':True,'limits':GUESSED})
    model=FixtureModel([checks([GOOD])])
    out=await generate_grounded_answer(model, QUESTION, EVIDENCE, strict_public_limits=True,
        saved_draft=ModelCompletion(raw,'scripted-test',{},1,'stop'))
    assert len(model.calls)==1 and out['claims']
    assert GUESSED not in out['limits'] and 'unresolved_question_refs' not in out
