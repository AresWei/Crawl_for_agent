import json
from functools import partial

import pytest

from research_crawler.adapters.analysis import validate_answer
from research_crawler.adapters.discovery import fetch_sources,research_answer
from research_crawler.intelligence.model_types import ModelCompletion
from research_crawler.search.remote import search_web
from research_crawler.search.source_selection import select_excerpt,follow_candidates
from research_crawler.intelligence.answer_review import review_claims
from test_remote_search import runtime,provider,SourceSession,Model


def test_selects_body_fact_after_long_navigation_preserving_range():
    navigation='[SQLite foreign keys](https://sqlite.test/foreign) '*80
    fact='Foreign keys are disabled by default. PRAGMA foreign_keys enables enforcement for each connection. '
    text=navigation+'\n\n'+fact*8
    field,excerpt,span,selection=select_excerpt({'markdown':text},'SQLite foreign keys disabled default pragma')
    assert selection['eligible'] and fact in excerpt
    assert excerpt==text[span['start']:span['end']]
    assert span['start']>0
    assert not select_excerpt({'markdown':'SQLite downloads and source code repositories. '*40},'SQLite foreign keys disabled default PRAGMA')[3]['eligible']
    assert not select_excerpt({'markdown':fact},'the and what')[3]['eligible']
    assert select_excerpt({'markdown':'The C language is a programming language used for system software.'},'C')[3]['eligible']


def test_exact_quotes_required_for_every_citation():
    evidence=[{'excerpt':'Foreign keys are disabled by default.'}]
    value={'claims':[{'text':'A claim','citations':[1],'supports':[{'citation':1,'quote':'Foreign keys are disabled by default.'}]}],
           'insufficient':False,'limits':''}
    validate_answer(json.dumps(value),evidence,require_support=True)
    value['claims'][0]['supports'][0]['quote']='An invented quote not in the supplied source.'
    with pytest.raises(ValueError,match='not in'):
        validate_answer(json.dumps(value),evidence,require_support=True)
    del value['claims'][0]['supports']
    with pytest.raises(ValueError,match='requires exact'):
        validate_answer(json.dumps(value),evidence,require_support=True)


def test_follow_links_prioritizes_specific_terms_over_repeated_site_name():
    links=[{'url':f'https://sqlite.test/{name}.html','text':'SQLite '+name} for name in ('about','download','index','version')]
    links.append({'url':'https://sqlite.test/pragma.html','text':'Pragmas'})
    assert follow_candidates({'links':links},'SQLite foreign keys PRAGMA','https://sqlite.test/') [0]=='https://sqlite.test/pragma.html'


@pytest.mark.asyncio
async def test_unsupported_review_filters_claim_and_duplicate_indices_fail():
    class Reviewer:
        async def complete(self,*args,**kwargs):
            return ModelCompletion(json.dumps({'checks':[{'claim':0,'verdict':'unsupported','reason':'Example setting is not default behavior.',
                'assertion_checks':[{'assertion':0,'support_ids':[],'reason':'Example setting is not default behavior.','verdict':'unsupported'}],
                'context_conflict':False}]}),'fixture',{},1,'stop')
    claims=[{'text':'Default is off','citations':[1],'supports':[{'citation':1,'quote':'PRAGMA foreign_keys=OFF;'}]}]
    review=await review_claims(Reviewer(),claims,[{'citation':1,'excerpt':'PRAGMA foreign_keys=OFF;'}])
    assert not review['accepted'] and len(review['rejected'])==1
    with pytest.raises(ValueError,match='incomplete'):
        await review_claims(Reviewer(),claims*2,[{'citation':1,'excerpt':'PRAGMA foreign_keys=OFF;'}])


@pytest.mark.asyncio
async def test_research_excludes_unrelated_pages_without_model_call(tmp_path):
    class Unrelated(SourceSession):
        async def collect(self,url):
            return '<p>Shopping cart navigation and daily fashion sales. This text contains no useful research evidence.</p>',url,200,{},'http'
    Model.calls=0
    handler=partial(research_answer,search_handler=partial(search_web,provider_fetch=provider),
        source_handler=partial(fetch_sources,session_factory=Unrelated),model_factory=Model)
    store,runner=runtime(tmp_path,handler,'research.answer')
    result=await runner.run(store.create_job('research.answer',{'query':'telescope','limit':1})['id'])
    assert result['status']=='partial' and result['summary']['answer'] is None
    assert result['summary']['sources']['pages'][0]['selection']['reason']=='low_query_relevance'
    assert Model.calls==0


@pytest.mark.asyncio
async def test_research_follows_real_same_host_link_and_marks_abstention_partial(tmp_path):
    calls=[]
    class Linked(SourceSession):
        async def collect(self,url):
            calls.append(url)
            if url.endswith('/report'):
                return '<p>Research navigation</p><a href="https://source.test/telescope-observations">Telescope observations</a><a href="https://unrelated.test/telescope">Telescope external</a>',url,200,{},'http'
            return await super().collect(url)
    class Abstain(Model):
        async def complete(self,messages,**kwargs):
            assert 'distant star' in messages[-1]['content']
            return ModelCompletion(json.dumps({'claims':[],'insufficient':True,'limits':'No answer to the requested question.'}),
                'fixture',{},1,'stop')
    handler=partial(research_answer,search_handler=partial(search_web,provider_fetch=provider),
        source_handler=partial(fetch_sources,session_factory=Linked),model_factory=Abstain)
    store,runner=runtime(tmp_path,handler,'research.answer')
    result=await runner.run(store.create_job('research.answer',{'query':'telescope','limit':1})['id'])
    assert calls==['https://source.test/report','https://source.test/telescope-observations']
    assert result['status']=='partial' and result['summary']['answer_status']=='insufficient_evidence'
    assert result['summary']['evidence'][0]['discovery_reference']==result['summary']['sources']['pages'][0]['reference']
    assert result['summary']['sources']['pages'][1]['parent_reference']
