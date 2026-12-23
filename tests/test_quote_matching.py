import pytest
from research_crawler.intelligence.quote_matching import match_quote


def assert_original(quote,excerpt):
    result=match_quote(quote,excerpt)
    assert result is not None
    span=result['span']
    assert result['quote']==excerpt[span['start']:span['end']]
    assert result['provided_quote']==quote
    return result


def test_exact_has_precedence_and_keeps_original_case_and_punctuation():
    text='prefix. The answer is NOT 42. suffix.'
    result=assert_original('The answer is NOT 42.',text)
    assert result['match_method']=='exact' and result['span']['start']==8


def test_formatting_whitespace_and_balanced_link_destination_map_to_raw_span():
    text='Prefix: **CancelledError** propagates through [the caller](https://example.test/a(b)?v=3 "Docs").\nIt keeps *its state* and `cancelled()` returns **True**. Tail.'
    quote='CancelledError propagates through the caller. It keeps its state and cancelled() returns True.'
    result=assert_original(quote,text)
    assert result['match_method']=='markdown_display'
    assert result['quote'].startswith('**CancelledError**')
    assert 'https://example.test/a(b)?v=3' in result['quote']
    assert result['quote'].endswith('**True**.')


@pytest.mark.parametrize('quote',[
    'The answer is 43.', 'The answer is 42.', 'the answer is NOT 42.',
    'The answer is NOT forty-two.', 'The answer is NOT 42',
])
def test_changed_numbers_negation_case_and_paraphrase_are_not_normalized(quote):
    # Last entry is an ordinary exact substring; presence alone is not entailment.
    found=match_quote(quote,'The answer is **NOT** 42.')
    if quote.endswith('42'):
        assert found and found['quote']=='The answer is **NOT** 42'
    else:assert found is None


@pytest.mark.parametrize('source,changed',[
    ('Use `a*b*c` here.', 'Use abc here.'),
    ('Use `x ** 2` here.', 'Use x  2 here.'),
    ('Code:\n```python\nvalue = "**literal**"\n```', 'value = "literal"'),
    ('A \\*literal\\* marker.', 'A literal marker.'),
    ('A [label](unfinished destination', 'A label'),
    ('a*b*c is multiplication.', 'abc is multiplication.'),
    ('Keep `x  y` unchanged.', 'Keep x y unchanged.'),
])
def test_code_escapes_unbalanced_links_and_meaningful_characters_are_protected(source,changed):
    assert match_quote(changed,source) is None


def test_inline_code_delimiters_are_display_only_but_content_is_not_rewritten():
    result=assert_original('Call f(x*2) then return True.','Call `f(x*2)` then return **True**.')
    assert result['quote']=='Call `f(x*2)` then return **True**.'
    assert match_quote('Call f(x+2) then return True.','Call `f(x*2)` then return **True**.') is None


def test_prepare_claims_keeps_display_quote_and_excludes_changed_number():
    import json
    from research_crawler.intelligence.grounded_answer import prepare_claims,validate_answer
    excerpt='The **limit** is 12 requests.\nThe limit applies to each task.'
    evidence=[{'citation':1,'excerpt':excerpt,'excerpt_range':{
        'start':100,'end':100+len(excerpt),'unit':'unicode_code_points','end_exclusive':True}}]
    valid={'text':'每个任务上限为12次请求。','citations':[1],
           'supports':[{'citation':1,'quote':'The limit is 12 requests. The limit applies to each task.'}]}
    invalid={'text':'每个任务上限为13次请求。','citations':[1],
             'supports':[{'citation':1,'quote':'The limit is 13 requests. The limit applies to each task.'}]}
    draft={'claims':[valid,invalid],'insufficient':False,'limits':''}
    prepared,rejections=prepare_claims(json.dumps(draft),evidence)
    assert [c['text'] for c in prepared['claims']]==[valid['text']]
    assert prepared['insufficient'] is True and len(rejections)==1
    assert rejections[0]['claim']==invalid and 'not in' in rejections[0]['reason']
    support=prepared['claims'][0]['supports'][0]
    assert support['quote']==excerpt and support['quote_match']=='markdown_display'
    assert support['provided_quote']==valid['supports'][0]['quote']
    assert support['quote_range_in_excerpt']['start']==0
    assert support['quote_range_in_excerpt']['end']==len(excerpt)
    assert support['quote_range_in_source']['start']==100
    assert support['quote_range_in_source']['end']==100+len(excerpt)
    validate_answer(json.dumps(prepared),evidence,require_support=True)
    assert draft['claims']==[valid,invalid]  # The original model record was not rewritten.
