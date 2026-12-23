import json
import pytest
from research_crawler.intelligence.answer_review import review_claims,review_packets,assertion_units,SupportReviewError
from research_crawler.intelligence.model_types import ModelCompletion


def fixtures():
    evidence=[{'citation':1,'excerpt':'Feature A is disabled by default. The following is a hypothetical example, not demonstrated behavior.'},
              {'citation':2,'excerpt':'Feature B applies to each connection. An unrelated action follows.'}]
    claims=[{'text':'A默认关闭，而且每次修改立即生效。','citations':[1],
             'supports':[{'citation':1,'quote':'Feature A is disabled by default.'}]},
            {'text':'B作用于每个连接。','citations':[2],
             'supports':[{'citation':2,'quote':'Feature B applies to each connection.'}]}]
    return claims,evidence


class Reviewer:
    def __init__(self,modify=None):self.modify=modify;self.messages=None;self.kwargs=None
    async def complete(self,messages,**kwargs):
        self.messages=messages;self.kwargs=kwargs
        packets=json.loads(messages[-1]['content'])['claim_packets']
        checks=[{'claim':p['claim'],'assertion_checks':[{'assertion':a['assertion'],'support_ids':[0],
            'reason':'Fixture exact support','verdict':'supported'} for a in p['assertion_units']],
            'context_conflict':False,'reason':'Fixture overall','verdict':'supported'} for p in packets]
        if self.modify:self.modify(checks)
        return ModelCompletion(json.dumps({'checks':checks}),'fixture',{},1,'stop')


@pytest.mark.asyncio
async def test_packets_scope_positive_quotes_and_keep_complete_veto_context():
    claims,evidence=fixtures();model=Reviewer()
    result=await review_claims(model,claims,evidence)
    body=json.loads(model.messages[-1]['content']);packets=body['claim_packets']
    assert 'sources' not in body
    assert packets[0]['positive_supports']==[{'support_id':0,'citation':1,'quote':claims[0]['supports'][0]['quote']}]
    assert packets[0]['context_for_contradictions_only']==[{'citation':1,'excerpt':evidence[0]['excerpt']}]
    assert 'Feature B' not in json.dumps(packets[0])
    assert 'Feature A' not in json.dumps(packets[1])
    assert len(packets[0]['assertion_units'])==2
    for p in packets:
        for atom in p['assertion_units']:
            span=atom['claim_range'];assert p['text'][span['start']:span['end']]==atom['text']
    schema=model.kwargs['response_format']['json_schema']['schema']['properties']['checks']
    assert schema['minItems']==schema['maxItems']==2
    assert model.kwargs['max_tokens']==1024 and model.kwargs['temperature']==0
    assert result['review_contract'].startswith('selected-supports')


@pytest.mark.asyncio
@pytest.mark.parametrize('failure',['unsupported','uncertain','context_conflict'])
async def test_positive_overall_cannot_override_failed_atomic_check_or_context(failure):
    claims,evidence=fixtures()
    def modify(checks):
        if failure=='context_conflict':checks[0]['context_conflict']=True
        else:checks[0]['assertion_checks'][1]['verdict']=failure
    result=await review_claims(Reviewer(modify),claims,evidence)
    assert result['accepted']==[claims[1]]
    assert result['rejected'][0]['claim']==claims[0]
    assert result['checks'][0]['reported_verdict']=='supported'
    assert result['checks'][0]['verdict']=='unsupported'


@pytest.mark.asyncio
@pytest.mark.parametrize('failure',['missing','duplicate','foreign_support','empty_support','missing_context'])
async def test_incomplete_or_foreign_atomic_support_fails_closed(failure):
    claims,evidence=fixtures()
    def modify(checks):
        check=checks[0]
        if failure=='missing':check['assertion_checks'].pop()
        elif failure=='duplicate':check['assertion_checks'][1]['assertion']=0
        elif failure=='foreign_support':check['assertion_checks'][0]['support_ids']=[1]
        elif failure=='empty_support':check['assertion_checks'][0]['support_ids']=[]
        elif failure=='missing_context':del check['context_conflict']
    with pytest.raises(SupportReviewError) as caught:
        await review_claims(Reviewer(modify),claims,evidence)
    assert caught.value.raw_output


def test_selected_quote_cannot_borrow_another_claim_source():
    claims,evidence=fixtures()
    claims[0]['supports'][0]['quote']=claims[1]['supports'][0]['quote']
    with pytest.raises(ValueError,match='exact quote'):
        review_packets(claims,evidence)


def test_bounded_units_do_not_drop_tail_assertions():
    text='，'.join('事实'+str(i) for i in range(12))+'。'
    units=assertion_units(text)
    assert len(units)==8
    assert units[-1]['text'].endswith('事实11。')
    assert ''.join(unit['text'] for unit in units)==text


@pytest.mark.asyncio
@pytest.mark.parametrize('source_chars',[96000,120000])
async def test_full_context_repeated_by_three_claims_is_transmitted_once(source_chars):
    quote='The selected source states this particular fact.'
    excerpt=quote+'\n'+'文'*(source_chars-len(quote)-1)
    evidence=[{'citation':1,'excerpt':excerpt}]
    claims=[{'text':'该条事实'+str(index)+'。','citations':[1],'supports':[{'citation':1,'quote':quote}]} for index in range(3)]
    model=Reviewer()
    result=await review_claims(model,claims,evidence)
    body=json.loads(model.messages[-1]['content'])
    assert body['contradiction_contexts']=={'1':{'citation':1,'excerpt':excerpt}}
    assert len(body['claim_packets'])==3
    for packet in body['claim_packets']:
        assert packet['context_for_contradictions_only']==[{'citation':1,'context_ref':'1'}]
        assert packet['positive_supports']==[{'support_id':0,'citation':1,'quote':quote}]
    assert result['request_input_chars']==sum(len(message['content']) for message in model.messages)
    assert result['request_input_chars']<200000
    assert result['context_transport']=='deduplicated_veto_only'
    assert len(result['accepted'])==3


@pytest.mark.asyncio
async def test_deduplicated_context_references_do_not_expand_other_claim_sources():
    claims,evidence=fixtures()
    claims.insert(1,{**claims[0],'text':'A默认关闭。'})
    model=Reviewer();await review_claims(model,claims,evidence)
    body=json.loads(model.messages[-1]['content'])
    assert set(body['contradiction_contexts'])=={'1'}
    for packet in body['claim_packets'][:2]:
        assert packet['context_for_contradictions_only']==[{'citation':1,'context_ref':'1'}]
        assert all(s['citation']==1 for s in packet['positive_supports'])
    last=body['claim_packets'][2]
    assert last['context_for_contradictions_only']==[{'citation':2,'excerpt':evidence[1]['excerpt']}]
    assert all(s['citation']==2 for s in last['positive_supports'])
    assert 'veto channel' in model.messages[0]['content'] and 'CANNOT fill any missing positive fact' in model.messages[0]['content']
