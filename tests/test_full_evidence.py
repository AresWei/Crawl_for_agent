"""Current-job exact versions and bounded, non-prefix full-field expansion."""
import copy
import pytest
from research_crawler.core.records import Record
from research_crawler.search.full_evidence import enrich_full_evidence,STREAM
from test_remote_search import runtime


def source(record,text,start,end,*,citation=1,field='markdown'):
    return {'citation':citation,'record_key':record.key,'content_hash':record.content_hash,
        'reference':f'record:{record.key}@{record.content_hash}','url':record.url,
        'excerpt':text[start:end],'excerpt_field':field,
        'excerpt_range':{'start':start,'end':end,'unit':'unicode_code_points','end_exclusive':True},
        'source_date':None,'source_date_field':None,'coverage':{'complete':True,'scope':'response_html'}}


@pytest.mark.asyncio
async def test_full_fields_exact_versions_unchanged_citations_and_checkpoint_reuse(tmp_path):
    text='Heading\n正文 αβγ '*70
    original=Record('web','page','same','https://example.test/',{'markdown':'Different field','fit_markdown':text})
    newer=Record('web','page','same','https://example.test/',{'markdown':'Newer replacement must not be used','fit_markdown':'new version'})
    evidence=source(original,text,200,260,citation=4,field='fit_markdown');supplied={'evidence':[evidence]}
    before=copy.deepcopy(supplied)
    async def handler(ctx):
        await ctx.commit_page('source',[original,newer],next_cursor=None,exhausted=True)
        first=await enrich_full_evidence(ctx,supplied)
        second=await enrich_full_evidence(ctx,supplied)
        assert not first['selection']['cache_reused'] and second['selection']['cache_reused']
        assert (await ctx.checkpoint(STREAM))['revision']==1
        assert first['evidence']==second['evidence']
        return {'status':'complete','expanded':first}
    store,runner=runtime(tmp_path,handler)
    result=await runner.run(store.create_job('web.search',{})['id'])
    assert result['status']=='complete',result
    item=result['summary']['expanded']['evidence'][0]
    assert item['excerpt']==text and item['complete_field']
    assert item['citation']==4 and item['content_hash']==original.content_hash
    assert item['original_excerpt_range']==evidence['excerpt_range']
    assert item['field_characters']==len(text) and item['excerpt_range']['start']==0
    assert supplied==before and store.counts(result['id'])['versions']==2


@pytest.mark.asyncio
async def test_budget_keeps_small_document_full_and_fairly_expands_middle_spans(tmp_path):
    texts=['S'*100,'L'*450+'original-left-anchor'+'A'*531,'R'*450+'original-right-anchor'+'B'*529]
    records=[Record('web','page',str(i),f'https://source{i}.test/',{'markdown':text}) for i,text in enumerate(texts)]
    supplied={'evidence':[source(record,text,10,30,citation=i+1) if i==0 else source(record,text,450,470,citation=i+1)
        for i,(record,text) in enumerate(zip(records,texts))]}
    async def handler(ctx):
        await ctx.commit_page('source',records,next_cursor=None,exhausted=True)
        return {'status':'complete','expanded':await enrich_full_evidence(ctx,supplied)}
    store,runner=runtime(tmp_path,handler)
    result=await runner.run(store.create_job('web.search',{'source_context_chars':400})['id'])
    assert result['status']=='complete',result
    expanded=result['summary']['expanded'];items=expanded['evidence']
    assert expanded['selection']['status']=='partial' and expanded['selection']['selected_characters']==400
    assert items[0]['excerpt']==texts[0] and items[0]['complete_field']
    assert len(items[1]['excerpt'])==len(items[2]['excerpt'])==150
    for item,original,text in zip(items[1:],supplied['evidence'][1:],texts[1:]):
        span=item['excerpt_range'];assert span['start']>0
        assert span['start']<=450 and span['end']>=470
        assert item['excerpt']==text[span['start']:span['end']] and original['excerpt'] in item['excerpt']
        assert not item['coverage']['complete'] and not item['complete_field']


@pytest.mark.asyncio
async def test_version_from_another_job_or_wrong_original_range_is_rejected(tmp_path):
    record=Record('web','page','private-other-job','https://source.test/',{'markdown':'Original source from a different job only.'})
    evidence=source(record,record.payload['markdown'],0,20)
    async def handler(ctx):
        with pytest.raises(ValueError,match='not observed in this job'):
            await enrich_full_evidence(ctx,{'evidence':[evidence]})
        await ctx.commit_page('source',[record],next_cursor=None,exhausted=True)
        tampered=copy.deepcopy(evidence);tampered['excerpt']='x'*20
        with pytest.raises(ValueError,match='Original excerpt'):
            await enrich_full_evidence(ctx,{'evidence':[tampered]})
        assert await ctx.checkpoint(STREAM) is None
        return {'status':'complete'}
    store,runner=runtime(tmp_path,handler)
    seed=store.create_job('seed',{});store.transition(seed['id'],'running')
    store.commit_page(seed['id'],'source',[record],next_cursor=None,exhausted=True);store.transition(seed['id'],'complete')
    result=await runner.run(store.create_job('web.search',{})['id'])
    assert result['status']=='complete',result


@pytest.mark.asyncio
async def test_changed_budget_recomputes_and_invalid_budget_never_drops_original(tmp_path):
    text='a'*100+'original evidence'+'z'*200
    record=Record('web','page','one','https://source.test/',{'markdown':text})
    supplied={'evidence':[source(record,text,100,117)]}
    async def handler(ctx):
        await ctx.commit_page('source',[record],next_cursor=None,exhausted=True)
        first=await enrich_full_evidence(ctx,supplied)
        ctx.params['source_context_chars']=60
        second=await enrich_full_evidence(ctx,supplied)
        assert first['evidence'][0]['complete_field'] and not second['evidence'][0]['complete_field']
        assert not second['selection']['cache_reused']
        assert first['selection']['binding_sha256']!=second['selection']['binding_sha256']
        assert (await ctx.checkpoint(STREAM))['revision']==2
        for invalid in [True,120001,0]:
            ctx.params['source_context_chars']=invalid
            with pytest.raises(ValueError,match='integer'):await enrich_full_evidence(ctx,supplied)
        ctx.params['source_context_chars']=10
        with pytest.raises(ValueError,match='smaller than'):await enrich_full_evidence(ctx,supplied)
        assert (await ctx.checkpoint(STREAM))['revision']==2
        return {'status':'complete'}
    store,runner=runtime(tmp_path,handler)
    result=await runner.run(store.create_job('web.search',{})['id'])
    assert result['status']=='complete',result
