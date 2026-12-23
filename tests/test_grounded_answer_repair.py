"""Bounded wording repair fixtures; no external model calls."""
import copy
import json
import asyncio
import httpx

import pytest

from research_crawler.intelligence.answer_review import assertion_units
from research_crawler.intelligence.grounded_answer import generate_grounded_answer,repair_rejected_claims
from research_crawler.intelligence.model_types import ModelCompletion
from research_crawler.core.jobs import BudgetExceeded

CAUSE='The asyncio components that enable structured concurrency, like asyncio.TaskGroup and asyncio.timeout(), are implemented using cancellation internally and might misbehave if a coroutine swallows asyncio.CancelledError.'
TRIGGER='The first time any of the tasks belonging to the group fails with an exception other than asyncio.CancelledError, the remaining tasks in the group are cancelled.'
EVIDENCE=[{'citation':1,'url':'https://example.test/frozen','excerpt':TRIGGER+'\n'+CAUSE+'\nCONTEXT_ONLY_NOT_POSITIVE',
           'excerpt_range':{'start':0,'end':len(TRIGGER+'\n'+CAUSE+'\nCONTEXT_ONLY_NOT_POSITIVE'),'unit':'unicode_code_points','end_exclusive':True}}]
GOOD={'text':'首次非 CancelledError 异常导致其余组内任务取消。','citations':[1],'supports':[{'citation':1,'quote':TRIGGER}]}
BAD={'text':'不应吞掉 CancelledError，因为 TaskGroup 和 asyncio.timeout() 内部依赖取消机制，吞掉该异常可能导致组件行为异常。',
     'citations':[1],'supports':[{'citation':1,'quote':CAUSE}]}
REVISED='TaskGroup 和 asyncio.timeout() 内部使用取消机制，吞掉 CancelledError 可能导致这些组件行为异常。'


def checks(claims,reject=()):
    return {'checks':[{'claim':i,'verdict':'unsupported' if i in reject else 'supported','reason':'fixture support judgment',
        'context_conflict':i in reject,'assertion_checks':[{'assertion':a['assertion'],'support_ids':[] if i in reject else [0],
            'reason':'fixture clause judgment','verdict':'unsupported' if i in reject else 'supported'}
            for a in assertion_units(c['text'])]} for i,c in enumerate(claims)]}


def original_review():
    return {'accepted':[copy.deepcopy(GOOD)],'rejected':[{'claim':copy.deepcopy(BAD),'review':checks([BAD],[0])['checks'][0]}]}


class FixtureModel:
    def __init__(self,replies):self.replies=list(replies);self.calls=[]
    async def complete(self,messages,**kwargs):
        self.calls.append((messages,kwargs))
        assert self.replies,'Unexpected additional model call'
        return ModelCompletion(json.dumps(self.replies.pop(0)), 'fixture',{},1,'stop')


@pytest.mark.asyncio
async def test_repair_retains_exact_quotes_and_reviews_once():
    revised={**copy.deepcopy(BAD),'text':REVISED}
    model=FixtureModel([{'repairs':[{'rejected_index':0,'text':REVISED}]},checks([revised])])
    original=original_review();snapshot=copy.deepcopy(original)
    record=await repair_rejected_claims(model,original,EVIDENCE)
    assert record['status']=='repaired' and record['model_calls']==2 and len(model.calls)==2
    result=record['accepted'][0]
    assert result['text']==REVISED and result['citations']==BAD['citations']
    assert [(s['citation'],s['quote']) for s in result['supports']]==[(1,CAUSE)]
    assert original==snapshot and record['original_rejected']==snapshot['rejected']
    assert 'CONTEXT_ONLY_NOT_POSITIVE' not in json.dumps(model.calls[0][0])
    assert record['review']['accepted'] and not record['semantic_accuracy_proven']


@pytest.mark.asyncio
@pytest.mark.parametrize('extra',[{'supports':[{'citation':1,'quote':'invented'}]},{'citations':[2]}])
async def test_cannot_change_or_add_quotation_fields(extra):
    model=FixtureModel([{'repairs':[{'rejected_index':0,'text':REVISED,**extra}]}])
    record=await repair_rejected_claims(model,original_review(),EVIDENCE)
    assert record['status']=='failed' and record['reason']=='repair_may_only_change_text'
    assert not record['accepted'] and len(model.calls)==1


@pytest.mark.asyncio
async def test_second_rejection_is_final_without_loop():
    revised={**copy.deepcopy(BAD),'text':REVISED}
    model=FixtureModel([{'repairs':[{'rejected_index':0,'text':REVISED}]},checks([revised],[0])])
    record=await repair_rejected_claims(model,original_review(),EVIDENCE)
    assert record['status']=='not_repaired' and record['rejected'] and not record['accepted']
    assert record['original_rejected'][0]['claim']==BAD and len(model.calls)==2


@pytest.mark.asyncio
@pytest.mark.parametrize('review',[{'accepted':[],'rejected':[{'claim':BAD}]},{'accepted':[GOOD],'rejected':[]}])
async def test_not_attempted_without_mixed_valid_claims(review):
    model=FixtureModel([])
    record=await repair_rejected_claims(model,review,EVIDENCE)
    assert record['status']=='not_attempted' and not model.calls


@pytest.mark.asyncio
async def test_unverified_original_quote_is_not_repaired():
    review=original_review();review['rejected'][0]['claim']['supports'][0]['quote']='fabricated original source quote'
    model=FixtureModel([])
    record=await repair_rejected_claims(model,review,EVIDENCE)
    assert record['status']=='failed' and not model.calls


@pytest.mark.asyncio
async def test_production_keeps_initial_draft_review_and_partial_state():
    draft={'claims':[GOOD,BAD],'insufficient':True,'limits':'Implementation details not covered.'}
    revised={**copy.deepcopy(BAD),'text':REVISED}
    model=FixtureModel([draft,checks([GOOD,BAD],[1]),{'repairs':[{'rejected_index':0,'text':REVISED}]},checks([revised])])
    result=await generate_grounded_answer(model,'What happens and why?',EVIDENCE)
    assert len(model.calls)==4 and len(result['claims'])==2
    assert result['status']=='partial' and result['insufficient']
    assert json.loads(result['draft_output'])==draft
    assert len(result['support_review']['rejected'])==1 and len(result['rejected_claims'])==1
    assert result['claim_repair']['accepted'][0]['text']==REVISED
    assert REVISED in result['answer'] and BAD['text'] not in result['answer']


@pytest.mark.asyncio
async def test_production_can_disable_extra_calls():
    model=FixtureModel([{'claims':[GOOD,BAD],'insufficient':False,'limits':''},checks([GOOD,BAD],[1])])
    result=await generate_grounded_answer(model,'question',EVIDENCE,repair_rejections=False)
    assert len(model.calls)==2 and len(result['claims'])==1 and result['status']=='partial'
    assert 'claim_repair' not in result


@pytest.mark.asyncio
@pytest.mark.parametrize('stage',['rewrite','second_review'])
@pytest.mark.parametrize('failure',['cancel','budget','network'])
async def test_optional_repair_failure_preserves_already_reviewed_answer(stage,failure):
    progress={}
    draft={'claims':[GOOD,BAD],'insufficient':False,'limits':''}
    replies=[draft,checks([GOOD,BAD],[1])]
    if stage=='second_review':replies.append({'repairs':[{'rejected_index':0,'text':REVISED}]})
    class FailingModel(FixtureModel):
        async def complete(self,messages,**kwargs):
            if not self.replies:
                # This must already be visible before the optional await fails.
                assert progress['answer']==GOOD['text']+' [1]'
                assert progress['claims'][0]['text']==GOOD['text']
                assert len(progress['claims'])==1 and progress['status']=='partial'
                if failure=='cancel':raise asyncio.CancelledError()
                if failure=='budget':raise BudgetExceeded('fixture time budget exhausted')
                raise httpx.ReadError('fixture connection lost')
            return await super().complete(messages,**kwargs)
    model=FailingModel(replies)
    if failure=='cancel':
        with pytest.raises(asyncio.CancelledError):
            await generate_grounded_answer(model,'question',EVIDENCE,progress=progress)
    else:
        result=await generate_grounded_answer(model,'question',EVIDENCE,progress=progress)
        assert result is progress and result['claim_repair']['status']=='failed'
        assert result['claim_repair']['error_type']==('BudgetExceeded' if failure=='budget' else 'ReadError')
    assert progress['answer']==GOOD['text']+' [1]' and len(progress['claims'])==1
    assert progress['citation_ids_validated'] and progress['exact_support_quotes_validated']
    assert progress['insufficient'] and progress['support_review']['rejected']
    assert json.loads(progress['draft_output'])==draft
