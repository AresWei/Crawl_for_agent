import json
import httpx
import pytest
from test_platform_discovery import setup
from research_crawler.platforms import discovery_stackexchange as provider

def question(qid=1):
    return {'question_id':qid,'title':'How?','body':'<p>Original question</p>','creation_date':1700000000,
        'link':f'https://stackoverflow.com/questions/{qid}','accepted_answer_id':10,'score':3,
        'owner':{'user_id':2,'display_name':'Source author','link':'https://stackoverflow.com/users/2'}}
def answer(aid=10):return {'answer_id':aid,'question_id':1,'body':'<p>Original answer</p>','is_accepted':True,'score':5,'creation_date':1700000001}
def comment(cid,post):return {'comment_id':cid,'post_id':post,'body':'Clarification','score':1,'creation_date':1700000002}
def response(items,more=False,**extras):return httpx.Response(200,json={'items':items,'has_more':more,'quota_remaining':100,**extras})

@pytest.mark.asyncio
async def test_question_answer_comment_frontier_resume_and_source_fields(tmp_path):
    calls=[]
    def respond(req):
        calls.append(req.url.path)
        assert req.url.params['filter']=='withbody' and 'key' not in req.url.params and not req.headers.get('cookie')
        path=req.url.path
        if path.endswith('/questions/1'):return response([question()])
        if path.endswith('/answers'):return response([answer()])
        return response([comment(20 if '/posts/1/' in path else 21,1 if '/posts/1/' in path else 10)])
    runner,store,job=setup(tmp_path,respond,{'platform':'stackexchange','mode':'detail','ids':['1'],'include_comments':True,'max_pages':1})
    first=await runner.run(job['id']);assert first['status']=='partial'
    for _ in range(3):
        store.transition(job['id'],'pending');result=await runner.run(job['id'])
    assert result['status']=='complete' and len(calls)==4 and len(set(calls))==4
    rows=store.observations(job['id']);assert {row['kind'] for row in rows}=={'question','answer','comment'}
    q=next(row for row in rows if row['kind']=='question');a=next(row for row in rows if row['kind']=='answer')
    assert q['payload']['accepted_answer_id']==10 and q['payload']['owner']['display_name']=='Source author'
    assert a['payload']['is_accepted'] and a['payload']['parent_question_id']==1 and a['source_date_field']=='creation_date'
    assert all(row['payload']['accepted_is_correctness'] is False for row in rows)
    assert all(len(row['coverage']['evidence']['response_sha256'])==64 for row in rows)

@pytest.mark.asyncio
async def test_record_cap_keeps_response_remainder_without_refetch(tmp_path):
    calls=[]
    def respond(req):calls.append(req);return response([question(1),question(2)])
    runner,store,job=setup(tmp_path,respond,{'platform':'stackexchange','mode':'questions','max_items':1})
    first=await runner.run(job['id']);assert first['status']=='partial' and first['summary']['buffered_remaining']==1
    original=runner.handlers['fixture']
    async def expanded(ctx):ctx.params['max_items']=2;return await original(ctx)
    runner.handlers['fixture']=expanded;store.transition(job['id'],'pending')
    assert (await runner.run(job['id']))['status']=='complete' and len(calls)==1
    assert len(store.observations(job['id']))==2

@pytest.mark.asyncio
async def test_provider_backoff_persists_across_jobs_and_resume(tmp_path,monkeypatch):
    clock=[1700000000.0];monkeypatch.setattr(provider.time,'time',lambda:clock[0]);calls=[]
    def respond(req):
        page=int(req.url.params['page']);calls.append(page)
        return response([question(page)],more=page==1,backoff=10 if page==1 else 0)
    runner,store,job=setup(tmp_path,respond,{'platform':'stackexchange','mode':'questions'})
    first=await runner.run(job['id']);assert first['status']=='partial' and first['summary']['reason']=='server_backoff' and calls==[1]
    another=store.create_job('fixture',{'platform':'stackexchange','mode':'search','query':'different request'})
    second=await runner.run(another['id']);assert second['summary']['reason']=='server_backoff' and calls==[1]
    clock[0]+=11;store.transition(job['id'],'pending')
    assert (await runner.run(job['id']))['status']=='complete' and calls==[1,2]

@pytest.mark.asyncio
async def test_quota_zero_preserves_returned_source_and_stops_next_page(tmp_path):
    calls=[]
    def respond(req):calls.append(req);return response([question()],True,quota_remaining=0)
    runner,store,job=setup(tmp_path,respond,{'platform':'stackexchange','mode':'questions'})
    result=await runner.run(job['id'])
    assert result['status']=='partial' and result['summary']['reason']=='quota_exhausted'
    assert len(calls)==1 and len(store.observations(job['id']))==1

@pytest.mark.asyncio
async def test_missing_selected_question_is_not_empty_success(tmp_path):
    runner,store,job=setup(tmp_path,lambda req:response([]),{'platform':'stackexchange','mode':'detail','ids':['123']})
    result=await runner.run(job['id'])
    assert result['status']=='partial' and result['summary']['missing_question_ids']==['123']
    assert not store.checkpoint(job['id'],'discovery:stackexchange')['exhausted']

@pytest.mark.asyncio
async def test_pause_after_page_commit_keeps_child_routes_and_no_request_replay(tmp_path):
    calls=[]
    def respond(req):calls.append(req.url.path);return response([answer()] if req.url.path.endswith('/answers') else [question()])
    runner,store,job=setup(tmp_path,respond,{'platform':'stackexchange','mode':'detail','ids':['1']})
    original=store.commit_page;paused=[False]
    def commit(*args,**kwargs):
        result=original(*args,**kwargs)
        if args[2] and not paused[0]:paused[0]=True;store.request_action(job['id'],'pause')
        return result
    store.commit_page=commit
    assert (await runner.run(job['id']))['status']=='paused'
    store.transition(job['id'],'pending');assert (await runner.run(job['id']))['status']=='complete'
    assert calls==['/2.3/questions/1','/2.3/questions/1/answers']

@pytest.mark.asyncio
async def test_http_retry_after_blocks_different_route_without_automatic_retry(tmp_path):
    calls=[]
    def respond(req):calls.append(req);return httpx.Response(429,headers={'Retry-After':'30'},text='rate limited')
    runner,store,job=setup(tmp_path,respond,{'platform':'stackexchange','mode':'questions'})
    first=await runner.run(job['id'])
    assert first['status']=='partial' and first['summary']['reason']=='rate_limited'
    assert first['summary']['access_pause']['http_status']==429
    another=store.create_job('fixture',{'platform':'stackexchange','mode':'detail','ids':['9']})
    second=await runner.run(another['id'])
    assert second['status']=='partial' and second['summary']['reason']=='rate_limited' and len(calls)==1
    assert second['summary']['access_pause']['signal']==first['summary']['access_pause']['signal']
    assert not store.observations(job['id']) and not store.observations(another['id'])

@pytest.mark.asyncio
async def test_search_and_comment_pages_follow_explicit_has_more(tmp_path):
    calls=[]
    def respond(req):
        calls.append((req.url.path,int(req.url.params['page'])))
        if req.url.path.endswith('/search/advanced'):
            assert req.url.params['q']=='source question' and req.url.params['sort']=='relevance'
            return response([question()])
        page=int(req.url.params['page'])
        return response([comment(30+page,1)],more=page==1)
    runner,store,job=setup(tmp_path,respond,{'platform':'stackexchange','mode':'search','query':'source question','include_comments':True})
    result=await runner.run(job['id'])
    assert result['status']=='complete'
    assert calls==[('/2.3/search/advanced',1),('/2.3/posts/1/comments',1),('/2.3/posts/1/comments',2)]
    rows=store.observations(job['id']);assert len(rows)==3
    # A missing permalink uses its actual API response URL, never a guessed host.
    assert next(row for row in rows if row['kind']=='comment')['url'].startswith(provider.BASE+'/posts/1/comments?')

@pytest.mark.asyncio
async def test_api_error_body_backoff_is_obeyed_on_non_200(tmp_path):
    calls=[]
    def respond(req):calls.append(req);return httpx.Response(400,json={'error_id':502,'error_name':'throttle_violation','backoff':10})
    runner,store,job=setup(tmp_path,respond,{'platform':'stackexchange','mode':'questions'})
    assert (await runner.run(job['id']))['status']=='partial'
    another=store.create_job('fixture',{'platform':'stackexchange','mode':'search','query':'different'})
    assert (await runner.run(another['id']))['summary']['reason']=='server_backoff' and len(calls)==1
