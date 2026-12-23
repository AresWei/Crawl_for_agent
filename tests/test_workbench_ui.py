"""Synthetic Chromium checks of the workbench, including local-only evidence lookups."""
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from playwright.async_api import async_playwright


@pytest.mark.browser
@pytest.mark.asyncio
async def test_workbench_selection_polling_pages_and_bound_files():
    source = (Path(__file__).resolve().parents[1] / 'src/research_crawler/ui/app.js').read_text(encoding='utf-8-sig')
    source = source[:source.index('async function loadExportTargets')]
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content('<meta name="research-token" content="fixture"><div id="form-status"></div><div id="jobs"></div><section id="detail"><h2 id="detail-title"></h2><p id="detail-meta"></p><div id="actions"></div><div id="records"></div></section>')
            await page.add_script_tag(content=source)
            await page.evaluate(r"""() => {
              window.calls=[];window.revision=1;window.tick=1;window.pageFailure=false;
              handlers=['media.download','export.records'];
              const record=(id,index)=>({record_key:id+index,content_hash:'a'.repeat(64),kind:'page',source:'web',native_id:String(index),observed_at:'fixture',coverage:{},payload:{title:id+' record '+index,text:'Original source',media:[{}],llm_extraction:{status:'complete',records:[]},files:[{filename:'source.txt',path:'source.txt'}]}});
              window.fetch=async (url,options={})=>{
                calls.push({url,body:options.body});
                const id=/jobs\/([^/?]+)/.exec(url)?.[1];
                if(id==='A')await new Promise(resolve=>setTimeout(resolve,180));
                const offset=Number(new URL(url,'http://fixture').searchParams.get('offset')||0);
                if(url.includes('/records?')&&offset&&window.pageFailure){window.pageFailure=false;return {ok:false,json:async()=>({detail:'请重试当前页'})};}
                const records=Array.from({length:offset?1:20},(_,i)=>record(id,offset+i));
                const data=url.includes('/files/')?{}:url.includes('/records?')?{records,offset,limit:20,total:21,records_revision:revision,available_actions:['media.download','export.records',...(revision>1?['report.build']:[])]}:
                  /jobs\?/.test(url)||url.endsWith('/jobs')?{jobs:[{id:'A',kind:'web.collect',status:'complete',created_at:'2026-01-01',updated_at:tick,label:'Task A',params:{}},{id:'B',kind:'web.collect',status:'partial',created_at:'2026-01-01',updated_at:tick,label:'Task B',params:{}}]}:
                  {job:{id,kind:'web.collect',status:id==='A'?'complete':'partial',updated_at:tick,summary:{}},counts:{records:21,versions:21},records_revision:revision,resume_limits:{max_items:{can_increase:true,current:10,minimum:11,maximum:100}},records};
                return {ok:true,json:async()=>data,blob:async()=>new Blob(['fixture'])};
              };
              void showJob('A');void showJob('B');
            }""")
            await page.wait_for_timeout(300)
            assert await page.locator('#records h3').first.inner_text() == 'B record 0'
            await page.evaluate("""() => {window.keptRow=document.querySelector('#records article');window.keptInput=document.querySelector('#resume-max-items');keptInput.value='73';keptInput.focus();document.querySelector('#records details').open=true;window.tick++;}""")
            before = await page.evaluate("calls.filter(x=>x.url.includes('/records?')).length")
            await page.evaluate('refresh()')
            assert await page.evaluate("document.activeElement===keptInput && keptInput.value==='73' && document.querySelector('#records article')===keptRow && document.querySelector('#records details').open")
            assert await page.evaluate("calls.filter(x=>x.url.includes('/records?')).length") == before
            await page.evaluate("window.revision++; handlers.push('report.build'); refresh()")
            assert await page.evaluate("document.querySelector('#records article')===keptRow")
            assert await page.evaluate("document.activeElement===keptInput && keptInput.value==='73'")
            await page.locator('#records button').filter(has_text='保存').first.click()
            assert await page.evaluate("calls.some(x=>x.url.includes('/jobs/B/files/B0/0?content_hash='+ 'a'.repeat(64)))")
            await page.get_by_role('button', name='导出 JSON', exact=True).click()
            assert await page.evaluate("calls.some(x=>x.url==='/api/jobs/B/export/json?records_revision=2')")
            await page.evaluate('window.pageFailure=true')
            await page.get_by_role('button', name='下一页', exact=True).click()
            await page.wait_for_function("document.querySelector('#form-status').textContent==='请重试当前页'")
            assert await page.locator('#records h3').first.inner_text() == 'B record 0'
            await page.get_by_role('button', name='下一页', exact=True).click()
            await page.wait_for_function("document.querySelector('#records h3')?.textContent==='B record 20'")
            assert await page.locator('#records article').count() == 1
            assert await page.evaluate("calls.filter(x=>x.url.includes('/records?')).every(x=>x.url.includes('limit=20'))")
        finally:
            await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_workbench_displays_xhs_reply_and_media_gaps():
    source = (Path(__file__).resolve().parents[1] / 'src/research_crawler/ui/app.js').read_text(encoding='utf-8-sig')
    source = source[:source.index('async function loadExportTargets')]
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content('<meta name="research-token" content="fixture"><div id="records"></div>')
            await page.add_script_tag(content=source)
            await page.evaluate("""() => {
              const fixtures = [
                {kind:'comment',payload:{content:'根评论'},coverage:{replies:{requested:true,
                  complete:false,actual_count:1,expected_count:3,reason:'missing_reply_cursor'}}},
                {kind:'note',payload:{title:'帖子'},coverage:{media:{media_missing:[{kind:'live_photo',index:2}]}}},
                {kind:'media_asset',payload:{availability:'missing',media_kind:'video',files:[]},coverage:{}}
              ];
              document.getElementById('records').append(...fixtures.map((record,index) =>
                renderRecord({source:'xhs',native_id:String(index),url:'',...record},'fixture')));
            }""")
            assert await page.get_by_text('子回复已保存 1 条，平台显示 3 条 · 平台未提供下一页位置', exact=True).is_visible()
            assert await page.get_by_text('第 2 张实况图缺少动态文件地址', exact=True).is_visible()
            assert await page.get_by_text('帖子视频缺少可下载地址', exact=True).is_visible()
        finally:
            await browser.close()


@asynccontextmanager
async def _evidence_page():
    ui = Path(__file__).resolve().parents[1] / 'src/research_crawler/ui'
    source = (ui / 'app.js').read_text(encoding='utf-8-sig')
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page(viewport={'width': 390, 'height': 780})
            page.set_default_timeout(5000)
            await page.set_content('<meta name="research-token" content="fixture"><div id="form-status"></div>'
                                   '<div id="jobs"></div><section id="detail"><h2 id="detail-title"></h2>'
                                   '<p id="detail-meta"></p><div id="actions"></div><div id="records"></div></section>')
            await page.add_style_tag(content=(ui / 'style.css').read_text(encoding='utf-8-sig'))
            await page.add_script_tag(content=source[:source.index('async function loadExportTargets')])
            await page.evaluate(r"""async () => {
              window.calls=[];window.revision='17';window.statusCode=200;window.hold=false;
              const stamp='2026-12-12T14:00:02.120+00:00';
              const quote='🧭 e\u0301 <img src=x onerror="window.injected=true"> 原文。';
              const before='🦊 第二次出现：',after=' <em>尾注</em>';
              const span=(start,end)=>({start,end,unit:'unicode_code_points',end_exclusive:true});
              const start=500+[...before].length,end=start+[...quote].length;
              const evidence=[1,2].map(citation=>{
                const key=String(citation).repeat(64),hash=(citation===1?'b':'c').repeat(64);
                return {citation,record_key:key,content_hash:hash,reference:'record:'+key+'@'+hash,
                  url:'https://fixture.invalid/live/'+citation,title:'<b>来源 '+citation+'</b>',
                  observed_at:stamp,excerpt_field:'markdown',excerpt_range:span(500,end+[...after].length),
                  excerpt:before+quote+after};
              });
              const supports=evidence.map(({citation})=>({citation,quote,quote_range_in_source:span(start,end),
                quote_range_in_excerpt:span(start-500,end-500)}));
              const claims=[{text:'第一条',citations:[1],supports:supports.slice(0,1)},
                {text:'<i>第二条</i>',citations:[1,2],supports}];
              const items=claims.map((claim,claim_index)=>({claim_index,assertion:0,status:'reviewed_and_located',
                locators:claim.supports.map(({citation})=>({citation,reference:evidence[citation-1].reference,
                  field:'markdown',range:span(start,end)}))}));
              window.answer={answer_backend:'codex',answer_status:'grounded_output',answer:'结论 [1][2]',
                claims,evidence,citation_ids_validated:true,exact_support_quotes_validated:true,
                evidence_coverage:{schema:'research-evidence-coverage-v1',review_conflict_rejections:0,
                  published_assertions:{items}},draft_output:'private draft'};
              window.proof={...items[1].locators[1],record_key:evidence[1].record_key,content_hash:evidence[1].content_hash,
                observed_at:stamp,before,quote,after,truncated_before:true,truncated_after:true};
              window.fetch=async (url,options={})=>{
                const id=url.split('/')[3],rev=revision;
                const ok=data=>({ok:true,status:200,json:async()=>data});
                if(url.includes('/evidence/')){
                  calls.push([url,options.method||'GET',options.headers['X-Research-Token']]);
                  const response=statusCode===200?ok({...proof,records_revision:rev}):
                    {ok:false,status:statusCode,json:async()=>({detail:'private diagnostic'})};
                  // Ignore AbortSignal on purpose: a late reply still must not render or move focus.
                  if(hold)await new Promise(resolve=>{window.release=resolve;});
                  return response;
                }
                if(url.includes('/records?'))return ok({records_revision:rev,total:1,records:[{
                  native_id:id,record_key:'a'.repeat(64),content_hash:'d'.repeat(64),kind:'research_answer',
                  source:'local_model',observed_at:stamp,payload:structuredClone(answer)}]});
                if(url.endsWith('?view=progress'))return ok({records_revision:rev,counts:{records:1},
                  job:{id,kind:'research.answer',status:'complete',summary:{}}});
                calls.push([url]);throw Error('Unexpected request');
              };
              await showJob('A');
            }""")
            yield page
        finally:
            await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_workbench_locates_captured_citation_with_keyboard_and_inert_unicode():
    async with _evidence_page() as page:
        buttons = page.get_by_role('button', name='定位保存原文', exact=True)
        assert await buttons.count() == 3
        assert await page.evaluate('calls') == []
        assert '冲突' not in await page.locator('#records').inner_text()
        link = page.locator('details a[href="https://fixture.invalid/live/2"]')
        assert await link.get_attribute('target') == '_blank'
        await buttons.nth(2).focus()
        await page.keyboard.press('Enter')
        mark = page.locator('#records mark')
        await mark.wait_for()
        assert await page.evaluate('calls') == [[
            f"/api/jobs/A/evidence/{'a'*64}/1/1?content_hash={'d'*64}&records_revision=17", 'GET', 'fixture']]
        assert await mark.evaluate("el=>el===document.activeElement && el.textContent===proof.quote")
        pane = page.locator('.source-context').filter(has=page.locator('mark'))
        disclosure = pane.locator('.source-verification')
        assert await disclosure.get_attribute('open') is None
        assert 'c'*64 not in await pane.inner_text()
        assert await disclosure.locator('pre').evaluate('el=>el.textContent.includes(proof.before+proof.quote+proof.after)')
        assert await buttons.nth(2).evaluate('el=>el.getBoundingClientRect().height>=44')
        await pane.get_by_role('button', name='返回正文引文').focus()
        await page.keyboard.press('Enter')
        assert await buttons.nth(2).evaluate('el=>el===document.activeElement')
        await disclosure.locator('summary').click()
        text = await page.locator('#records').inner_text()
        start, end = await page.evaluate('[proof.range.start,proof.range.end]')
        for expected in ('<i>第二条</i>', '<b>来源 2</b>', '支持', '2026-12-12T14:00:02.120+00:00',
                         'c'*64, 'markdown', f'[{start}, {end})'):
            assert expected in text
        assert 'private draft' not in text
        assert await page.locator('#records img, #records em, #records b, #records i').count() == 0
        assert await page.evaluate('!window.injected && document.documentElement.scrollWidth<=innerWidth')
        await page.evaluate("revision='18'; showJob('A')")
        assert await mark.count() == 0
        await buttons.last.click()
        await mark.wait_for()
        assert await page.evaluate("calls.at(-1)[0].endsWith('records_revision=18')")


@pytest.mark.browser
@pytest.mark.asyncio
async def test_workbench_evidence_errors_and_unreviewed_citations_fail_closed():
    async with _evidence_page() as page:
        buttons = page.get_by_role('button', name='定位保存原文', exact=True)
        for status, explanation in [(404, '无法核验'), (409, '已更新'), (422, '参数'), (503, '重试')]:
            await page.evaluate('code=>window.statusCode=code', status)
            await buttons.last.click()
            assert explanation in await page.locator('#records').inner_text()
            assert 'private diagnostic' not in await page.locator('#records').inner_text()
            assert await page.locator('mark').count() == 0
        await page.evaluate("window.statusCode=200; proof.content_hash='f'.repeat(64)")
        await buttons.last.click()
        assert '无法核验' in await page.locator('#records').inner_text()
        assert await page.locator('mark').count() == 0
        await page.evaluate("""async () => {
          answer.insufficient=true;answer.limits='待核实：费用';answer.evidence_coverage.review_conflict_rejections=1;
          answer.evidence_coverage.published_assertions.items[0].status='unmapped';
          answer.evidence_coverage.published_assertions.items[1].locators[1].range.start++;
          await showJob('B');
        }""")
        assert await buttons.count() == 1
        text = await page.locator('#records').inner_text()
        assert '冲突' in text and '证据不足' in text and '待核实：费用' in text
        await page.evaluate("delete answer.claims[1].supports[0].quote_range_in_excerpt; showJob('unaligned')")
        assert await page.locator('details button').count() == 0
        await page.evaluate("delete answer.evidence_coverage; showJob('legacy')")
        assert await page.locator('details button').count() == 0
        assert await page.locator('details a').count() == 3


@pytest.mark.browser
@pytest.mark.asyncio
async def test_workbench_ignores_late_citation_when_revision_job_or_owner_changes():
    async with _evidence_page() as page:
        buttons = page.get_by_role('button', name='定位保存原文', exact=True)
        await page.evaluate("window.hold=true")
        for change in ("revision='18';await showJob('A')", "await showJob('B')",
                       "document.querySelector('#records article').remove()"):
            await buttons.last.click()
            await page.evaluate("""async () => {
              """ + change + """;
              document.querySelector('#actions button').focus();
              release();await new Promise(resolve=>setTimeout(resolve,0));
            }""")
            assert await page.locator('#records mark').count() == 0
            assert await page.evaluate("document.activeElement===document.querySelector('#actions button')")
        calls = await page.evaluate("calls.map(([url])=>url)")
        assert len(calls) == 3 and calls[1].endswith('records_revision=18') and '/jobs/B/' in calls[2]
