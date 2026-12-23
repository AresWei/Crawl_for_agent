"""Development-only regression: the visible limits field is not a facts channel."""
import asyncio
import copy

import pytest

from research_crawler.intelligence.grounded_answer import generate_grounded_answer
from test_grounded_answer_repair import BAD, EVIDENCE, GOOD, FixtureModel, checks

UNREVIEWED = 'A separate station counted exactly 79 rain gauges.'


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['abstain', 'partial', 'complete', 'legacy'])
async def test_public_limits_are_workflow_status_not_model_assertions(mode):
    claims = [] if mode in {'abstain','legacy'} else [copy.deepcopy(GOOD)]
    model = FixtureModel([{'claims': claims, 'insufficient': mode != 'complete', 'limits': UNREVIEWED}]
                         + ([checks(claims)] if claims else []))
    result = await generate_grounded_answer(model, 'Can the observation be established?', EVIDENCE,
                                            strict_public_limits=mode != 'legacy')
    assert UNREVIEWED in result['draft_output']  # audit only, never the displayed notes
    if mode == 'legacy':
        assert result['limits'] == UNREVIEWED
    else:
        assert UNREVIEWED not in result['limits']
        assert bool(result['limits']) is (mode != 'complete')
    assert bool(result['claims']) is bool(claims)
    assert len(model.calls) == 1 + bool(claims)


@pytest.mark.asyncio
async def test_public_progress_also_protects_a_partial_answer_before_repair_await():
    claims = [copy.deepcopy(GOOD), copy.deepcopy(BAD)]
    model = FixtureModel([{'claims': claims, 'insufficient': False, 'limits': UNREVIEWED},
                          checks(claims, [1])])
    progress = {}

    async def interrupt_after_publishable_partial(*_args):
        assert progress['claims'][0]['text'] == GOOD['text']
        assert UNREVIEWED not in progress['limits']
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await generate_grounded_answer(model, 'Can the observation be established?', EVIDENCE, progress=progress,
                                       strict_public_limits=True, on_initial_review_ready=interrupt_after_publishable_partial)
    assert progress['answer'] and len(model.calls) == 2
