'use strict';
const token = document.querySelector('meta[name="research-token"]').content;
const $ = id => document.getElementById(id);
const states = {pending:'等待执行',running:'进行中',complete:'已完成',partial:'部分完成',auth_required:'需要登录',failed:'执行失败',paused:'已暂停',cancelled:'已取消',interrupted:'执行中断'};
const accessReasons = {
  rate_limited:'站点限流', shared_request_budget:'达到共享请求上限',
  access_denied:'站点拒绝访问', challenge:'站点要求验证', login_required:'站点要求登录',
};
const identityReasons = {
  protected_account:'主账号受保护，请使用授权的专用会话。',
  collection_session_not_approved:'会话未经专用登录授权。',
  legacy_authenticated_task_unbound:'旧任务没有可核对的身份绑定。可查看已采资料，继续采集请新建任务。',
  collection_identity_changed:'原会话或连接条件已变化，请核对授权后新建任务。',
  collection_route_changed:'原连接条件已变化，请核对授权后新建任务。',
  collection_route_unavailable:'原连接已不可用，请确认配置。',
  existing_browser_identity_unverified:'本任务需要独立的浏览器窗口。',
  existing_browser_state_unverified:'本任务需要从独立浏览器状态开始。',
  dedicated_login_opt_in_required:'请确认使用专用采集账号后登录。',
  media_identity_ambiguous:'无法确认来源任务的下载身份。',
};
let selected = null, polling = false, platformCaps = {}, accounts = [], handlers = [], exportTargets = [];
let detailState = null, jobListRequest = 0;
let answerAvailability = {codex:false,api:false};
let apiModelProfiles = [];
const homepageModes={
  'bili-trending':{platform:'bili',mode:'trending',label:'哔哩哔哩热搜'},
  'bili-homefeed':{platform:'bili',mode:'homefeed',label:'哔哩哔哩首页推荐'},
  'xhs-homefeed':{platform:'xhs',mode:'homefeed',label:'小红书首页推荐'}
};
async function api(path, options={}) {
  const response = await fetch('/api/'+path, {...options, headers:{'X-Research-Token':token,'Content-Type':'application/json',...(options.headers||{})}});
  const body = await response.json();
  if (!response.ok) throw Object.assign(new Error(typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail)),{status:response.status});
  return body;
}
function node(tag,text,className){const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(className)e.className=className;return e;}
function message(text,error=false){$('form-status').textContent=text;$('form-status').classList.toggle('error-text',error);}
function answerBackendParams(mode){
  const backend=$('answer-backend').value;
  return ['model','research'].includes(mode)?{answer_backend:backend,...(backend==='api'?{api_profile:$('api-profile')?.value||''}:{}),...(mode==='research'?{evidence_selection:'context'}:{})}:{};
}
function isPlatform(){return Object.hasOwn(platformCaps,$('mode').value);}
function updateAccounts(){
  const previous=$('account-select').value;
  $('account-select').replaceChildren(new Option('匿名访问',''));
  const platform=homepageModes[$('mode').value]?.platform||(isPlatform()?$('mode').value:$('mode').value==='bili-hot'?'bili':$('mode').value==='tieba-hot'?'tieba':$('mode').value.startsWith('reddit-')?'reddit':'web');
  for(const account of accounts.filter(a=>a.platform===platform && a.collection_allowed)) $('account-select').add(new Option(account.account,account.account));
  if([...$('account-select').options].some(o=>o.value===previous))$('account-select').value=previous;
}
function updateMode(){
  const mode=$('mode').value, platform=isPlatform(), local=['search','semantic','answer','model','research','web-search'].includes(mode);
  const fileMode=['ocr','transcribe'].includes(mode);
  const discovery=['seed','map'].includes(mode);
  const platformDiscovery=Object.hasOwn(homepageModes,mode)||['bili-hot','tieba-hot','reddit-hot','reddit-qa','qa-search','qa-detail'].includes(mode);
  const qa=['qa-search','qa-detail'].includes(mode);
  $('qa-options').hidden=!qa;
  $('web-options').hidden=!['web','web-semantic'].includes(mode);
  $('web-ua-value').required=['web','web-semantic'].includes(mode)&&$('web-ua-mode').value==='explicit';
  $('discovery-options').hidden=!discovery;
  for(const source of ['wayback','crt'])$('discovery-'+source).disabled=mode!=='map';
  $('retrieval-option').hidden=mode!=='model';
  $('answer-backend-option').hidden=!['model','research'].includes(mode);
  if(window.syncApiModelSelection)window.syncApiModelSelection();
  $('submit').disabled=['model','research'].includes(mode)?!handlers.includes(mode==='research'?'research.answer':'answer.model')||($('answer-backend').value==='api'&&!answerAvailability.api):!handlers.includes('web.collect');
  $('urls').required=!Object.hasOwn(homepageModes,mode)&&!['bili-hot','tieba-hot'].includes(mode);
  const noSourceInput=Object.hasOwn(homepageModes,mode)||['bili-hot','tieba-hot'].includes(mode);
  $('urls').hidden=noSourceInput;document.querySelector('label[for="urls"]').hidden=noSourceInput;
  $('platform-options').hidden=!platform;$('session-option').hidden=local||fileMode||discovery||qa;
  $('pages-option').hidden=local||mode==='media'||fileMode;$('comments-option').hidden=!platform;
  const operation=$('platform-mode').value;
  $('urls').placeholder=discovery?'输入一个网站或站点地图链接':fileMode?'每行一个完整文件路径':local?'输入问题或要查找的词句':platform?(operation==='search'?'搜索词，每行一个':operation==='creator'?'创作者主页链接或 ID，每行一个':'帖子链接或 ID，每行一个'):'https://…\n每行一个链接';
  document.querySelector('label[for="urls"]').textContent=fileMode?'本机文件路径':local?'查找内容':platform&&operation==='search'?'搜索词':'来源链接';
  if(qa)document.querySelector('label[for="urls"]').textContent=mode==='qa-search'?'搜索问题':'问题 ID';
  updateAccounts();
  if(mode==='semantic'){message('按语义检索本地资料，保留原文和实际读取范围。');return;}
  if(mode==='web-semantic'){message('读取网页后在本机分组；语义分组属于模型判断。');return;}
  if(Object.hasOwn(homepageModes,mode)){$('urls').placeholder='无需输入链接';message(mode==='xhs-homefeed'?'使用所选小红书账号读取首页摘要；完整正文请继续采集帖子详情。':mode==='bili-trending'?'读取当前热搜快照；热搜词不是视频或评论。':'读取首页推荐；有限样本不代表全部推荐内容。');return;}
  if(platformDiscovery){$('urls').placeholder=qa?(mode==='qa-search'?'搜索问题，例如 Python list comprehension':'问题数字 ID，每行一个'):['bili-hot','tieba-hot'].includes(mode)?'无需输入，读取公开热门列表':mode==='reddit-hot'?'社区名称，例如 AskScience':'Reddit 帖子链接';message(qa?'读取公开问题与社区回答；采纳状态和投票不代表事实正确率':mode==='tieba-hot'?'读取贴吧公开热议话题；话题不是帖子，也不是个性化动态':mode==='bili-hot'?'公开热门列表，不代表个性化首页':'按平台实际访问结果保存内容与覆盖限制');return;}
  if(discovery){message(mode==='seed'?'从 robots 与站点地图发现链接':'从站点地图与首页发现链接');return;}
  if(['model','research'].includes(mode)&&!answerAvailability[$('answer-backend').value]){message('所选回答方式暂不可用，已取得的来源仍会保留。');return;}
  message(mode==='ocr'?'在本机识别图片与 PDF 中的文字':mode==='transcribe'?'在本机转写音频与视频，保留时间码':mode==='research'?'搜索、读取来源，再按所选方式回答':mode==='web-search'?'查询公共搜索引擎，返回来源链接':mode==='media'?'保存图片、视频或音频的直接链接':mode==='model'?'根据已采集资料回答，并保留来源':local?'检索已采集原文，未进行联网搜索':platform?'已迁移源码；实际可用范围以平台返回为准':'可开始采集');
}
async function loadStatus(){
  try{
    const data=await api('status');handlers=data.handlers;platformCaps=data.modules.platforms?.capabilities||{};
    $('version').textContent='v'+data.version;
    for(const [code,cap] of Object.entries(platformCaps)){
      if(![...$('mode').options].some(o=>o.value===code))$('mode').add(new Option(cap.name,code));
      const option=[...$('mode').options].find(o=>o.value===code);option.textContent=cap.name;option.disabled=!cap.implemented;
    }
    for(const [mode,entry] of Object.entries(homepageModes)){
      if(![...$('mode').options].some(o=>o.value===mode))$('mode').add(new Option(entry.label,mode));
      document.querySelector(`#mode option[value="${mode}"]`).disabled=!data.modules.platform_discovery?.capabilities?.platforms?.[entry.platform]?.modes?.includes(entry.mode);
    }
    apiModelProfiles=data.model_api?.profiles||[];
    answerAvailability={codex:!!data.codex_model?.available,api:!!data.model_api?.configured};
    if(window.renderApiModelProfiles)window.renderApiModelProfiles(apiModelProfiles);
    document.querySelector('#mode option[value="model"]').textContent='已采集资料问答';
    document.querySelector('#mode option[value="model"]').disabled=!handlers.includes('answer.model');
    document.querySelector('#mode option[value="research"]').disabled=!handlers.includes('research.answer');
    document.querySelector('#mode option[value="web-search"]').disabled=!handlers.includes('web.search');
    document.querySelector('#mode option[value="media"]').disabled=!handlers.includes('media.download');
    for(const [mode,label] of [['seed','发现站点网址'],['map','探索网站结构']]){
      if(![...$('mode').options].some(o=>o.value===mode))$('mode').add(new Option(label,mode));
      document.querySelector(`#mode option[value="${mode}"]`).disabled=!handlers.includes('web.'+mode);
    }
    for(const [mode,label,handler] of [['bili-hot','Bilibili 热门内容','platform.discover'],['tieba-hot','贴吧热议话题','platform.discover'],['reddit-hot','Reddit 社区热门','platform.discover'],['reddit-qa','Reddit 问答讨论','platform.discover'],['qa-search','Stack Exchange 问题搜索','platform.discover'],['qa-detail','Stack Exchange 问题与回答','platform.discover']]){
      if(![...$('mode').options].some(o=>o.value===mode))$('mode').add(new Option(label,mode));
      document.querySelector(`#mode option[value="${mode}"]`).disabled=!handlers.includes(handler);
    }
    for(const [mode,label,handler] of [['semantic','本地语义检索','search.semantic'],['web-semantic','网页语义分组','web.collect']]){
      if(![...$('mode').options].some(o=>o.value===mode))$('mode').add(new Option(label,mode));
      document.querySelector(`#mode option[value="${mode}"]`).disabled=!handlers.includes(handler);
    }
    for(const [mode,handler] of [['ocr','media.ocr'],['transcribe','media.transcribe']]){
      if(![...$('mode').options].some(o=>o.value===mode))$('mode').add(new Option(mode==='ocr'?'识别图片与 PDF 文字':'转写音频与视频',mode));
      document.querySelector(`#mode option[value="${mode}"]`).disabled=!handlers.includes(handler);
    }
    const names={web:'通用网页',platforms:'平台采集',search:'本地检索',analysis:'来源问答',accounts:'账号与会话',discovery:'联网搜索',media:'媒体文件',media_analysis:'图片与语音识别',comment_reports:'评论分析与报告'};
    $('capabilities').replaceChildren();
    for(const [key,label] of Object.entries(names)){
      const ready=data.modules[key]?.status==='registered';let status=ready?'已接入':'开发中';
      if(key==='platforms')status=Object.values(platformCaps).filter(c=>c.implemented).length+' 个平台源码';
      if(key==='analysis')status=data.codex_model?.available?'Codex 账号可用':data.model_api?.configured?'模型 API 已配置':'回答后端未就绪';
      const li=node('li');li.append(node('span',label),node('em',status,ready?'ready':''));$('capabilities').append(li);
    }
    const codexRow=node('li');codexRow.append(node('span','Codex 账号'),node('em',data.codex_model?.available?'已登录 · 使用现有额度':'暂不可用',data.codex_model?.available?'ready':''));$('capabilities').append(codexRow);
    $('submit').disabled=!handlers.includes('web.collect');await loadAccounts();await loadExportTargets();updateMode();
  }catch(error){message('连接失败：'+error.message,true);}
}
async function loadAccounts(){
  accounts=(await api('accounts')).accounts;$('account-list').replaceChildren();
  const labels={not_logged_in:'尚未登录',saved_unverified:'已保存，待平台验证',revoked:'已撤销',verified:'最近校验通过',auth_required:'需要重新验证',validation_unknown:'暂时无法确认'};
  for(const account of accounts){
    const row=node('div',undefined,'account-row');
    const accountStatus=account.collection_protected?'主账号受保护':account.collection_allowed?(labels[account.status]||account.status):'尚未授权用于采集';
    row.append(node('span',(platformCaps[account.platform]?.name||account.platform)+' · '+account.account),node('span',accountStatus));
    if(handlers.includes('account.check')&&account.collection_allowed){
      const check=node('button','校验会话');check.type='button';check.addEventListener('click',async()=>{check.disabled=true;try{const job=await api('jobs',{method:'POST',body:JSON.stringify({kind:'account.check',params:{platform:account.platform,account:account.account,max_seconds:60}})});selectView(job.id);await refresh();}catch(error){message(error.message,true);}finally{check.disabled=false;}});row.append(check);
    }
    if(!account.collection_protected&&['auth_required','revoked','validation_unknown'].includes(account.status)&&handlers.includes('account.login')){
      const login=node('button','准备专用登录');login.type='button';login.addEventListener('click',()=>{
        $('account-platform').value=account.platform;$('account-name').value=account.account;
        $('collection-only').checked=false;$('collection-only').focus();
      });row.append(login);
    }
    if(account.status!=='revoked'){const revoke=node('button','撤销本机缓存');revoke.type='button';revoke.addEventListener('click',async()=>{try{await api(`accounts/${account.platform}/${account.account}`,{method:'DELETE'});await loadAccounts();}catch(error){message(error.message,true);}});row.append(revoke);}
    $('account-list').append(row);
  }
  updateAccounts();
}
async function loadJobs(){
  const request=++jobListRequest,data=await api('jobs?view=summary');
  if(request!==jobListRequest)return;
  const existing=new Map([...$('jobs').querySelectorAll('.job-row')].map(row=>[row.dataset.jobId,row]));
  const rows=[];
  for(const job of data.jobs){
    let row=existing.get(job.id);
    if(!row){row=node('div',undefined,'job-row');row.dataset.jobId=job.id;const button=node('button');button.type='button';button.dataset.jobId=job.id;button.addEventListener('click',()=>showJob(job.id));row.append(button,node('time'),node('span'));}
    const [button,time,badge]=row.children;
    const accountAction={'account.login':'登录','account.check':'校验会话'}[job.kind];
    const label=accountAction&&job.platform&&job.account?
      accountAction+' · '+(platformCaps[job.platform]?.name||job.platform)+' / '+job.account:job.label||job.kind;
    if(button.textContent!==label)button.textContent=label;
    const stamp=new Date(job.created_at).toLocaleString('zh-CN',{hour12:false});if(time.textContent!==stamp)time.textContent=stamp;
    const status=states[job.status]||job.status;if(badge.textContent!==status)badge.textContent=status;
    badge.className='badge '+job.status;button.setAttribute('aria-current',String(job.id===selected));rows.push(row);
  }
  reconcileChildren($('jobs'),rows.length?rows:[existing.size?node('p','还没有采集任务。','empty'):$('jobs').querySelector('.empty')||node('p','还没有采集任务。','empty')]);
}
function reconcileChildren(parent,children){
  const keep=new Set(children);for(const child of [...parent.children])if(!keep.has(child))child.remove();
  children.forEach((child,index)=>{if(parent.children[index]!==child)parent.insertBefore(child,parent.children[index]||null);});
}
function currentView(view){return detailState===view&&selected===view.id;}
function sourceParams(id,options={}){
  if(!detailState||selected!==id||detailState.id!==id||detailState.recordsRevision===undefined)throw new Error('请等待当前任务结果加载后重试。');
  return {source_job_id:id,source_records_revision:detailState.recordsRevision,...options};
}
async function followJob(view,id){if(!currentView(view))return;await showJob(id);await loadJobs();}
function fileUrl(jobId,record,index){
  return `/api/jobs/${encodeURIComponent(jobId)}/files/${encodeURIComponent(record.record_key)}/${index}?content_hash=${encodeURIComponent(record.content_hash||'')}`;
}
function sourceLink(url,title){if(!/^https?:\/\//i.test(url||''))return null;const a=node('a',title||url);a.href=url;a.target='_blank';a.rel='noopener noreferrer';return a;}
async function saveArtifact(jobId,record,index,name,size){
  try{
    const handle=size>16*1024*1024&&window.showSaveFilePicker?await window.showSaveFilePicker({suggestedName:name}):null;
    const response=await fetch(fileUrl(jobId,record,index),{headers:{'X-Research-Token':token}});
    if(!response.ok)throw new Error('文件暂不可用');
    if(handle){await response.body.pipeTo(await handle.createWritable());}
    else{const url=URL.createObjectURL(await response.blob()),a=document.createElement('a');a.href=url;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}
  }catch(error){if(error.name!=='AbortError')message(error.message,true);}
}
function orderTopicRecords(records){
  const isTopic=record=>['tieba','bili'].includes(record.source)&&record.kind==='topic';
  const rank=record=>Number.isInteger(record.coverage?.rank_at_observation)&&record.coverage.rank_at_observation>0?record.coverage.rank_at_observation:Infinity;
  const groups={};for(const record of records.filter(isTopic))(groups[record.source]??=[]).push(record);
  for(const group of Object.values(groups))group.sort((a,b)=>rank(a)-rank(b));
  return records.map(record=>isTopic(record)?groups[record.source].shift():record);
}
async function saveJobJson(id){
  try{
    const revision=encodeURIComponent(sourceParams(id).source_records_revision);
    const response=await fetch('/api/jobs/'+encodeURIComponent(id)+'/export/json?records_revision='+revision,
      {headers:{'X-Research-Token':token}});
    if(!response.ok){const error=await response.json();throw new Error(error.detail||'暂时无法导出。');}
    const url=URL.createObjectURL(await response.blob()),link=document.createElement('a');
    link.href=url;link.download='research-'+id+'.json';link.click();
    setTimeout(()=>URL.revokeObjectURL(url),1000);
  }catch(error){message(error.message,true);}
}
const replyCoverageReasons={
  reply_count_mismatch:'实采数和平台显示数有差异',
  missing_reply_pagination_flag:'平台未确认是否还有下一页',
  missing_reply_cursor:'平台未提供下一页位置',
  page_limit:'达到页数上限',
  record_limit:'达到子回复条数上限',
};
const taskResultReasons={
  backend_unavailable:'原任务所用的本地模型后端已移除，已保存的资料仍可查看。',
  child_limit:'评论或子回复仍有缺口，请查看对应记录',
  media_incomplete:'部分媒体未取得或未通过校验',
  required_fields_missing:'部分记录缺少必填字段',
  source_results_changed:'来源任务已有新结果，请打开来源任务后重新发起操作。',
};
function missingMediaLabel(kind,index){
  if(kind==='live_photo')return (Number.isInteger(index)?'第 '+index+' 张实况图':'实况图')+'缺少动态文件地址';
  return '帖子视频缺少可下载地址';
}
function validSourceRange(span){
  return span?.unit==='unicode_code_points'&&span.end_exclusive===true&&
    Number.isSafeInteger(span.start)&&Number.isSafeInteger(span.end)&&span.start>=0&&span.start<span.end;
}
function matchesLocator(item,source,support){
  const span=support.quote_range_in_source;
  return item?.citation===support.citation&&item.reference===source.reference&&item.field===source.excerpt_field&&
    validSourceRange(item.range)&&item.range.start===span.start&&item.range.end===span.end;
}
function hasReviewedCitation(record,job,claimIndex,support,source){
  const p=record.payload,coverage=p.evidence_coverage,items=coverage?.published_assertions?.items;
  const ids=p.claims[claimIndex].citations,span=support.quote_range_in_source,relative=support.quote_range_in_excerpt;
  const hash=value=>typeof value==='string'&&/^[0-9a-f]{64}$/.test(value);
  if(record.kind!=='research_answer'||record.source!=='local_model'||record.native_id!==job||
      !hash(record.record_key)||!hash(record.content_hash)||p.answer_backend!=='codex'||p.answer_status!=='grounded_output'||
      p.citation_ids_validated!==true||p.exact_support_quotes_validated!==true||
      coverage?.schema!=='research-evidence-coverage-v1'||!Array.isArray(items)||
      !Number.isSafeInteger(support.citation)||support.citation<1||!Array.isArray(ids)||!ids.includes(support.citation)||
      !source||source!==p.evidence[support.citation-1]||!p.evidence.every((entry,i)=>entry?.citation===i+1)||
      !hash(source.record_key)||!hash(source.content_hash)||typeof source.observed_at!=='string'||
      source.reference!=='record:'+source.record_key+'@'+source.content_hash||!source.observed_at||
      !['markdown','fit_markdown','text','content'].includes(source.excerpt_field)||
      typeof support.quote!=='string'||!support.quote.trim()||!validSourceRange(span)||
      typeof source.excerpt!=='string'||!validSourceRange(source.excerpt_range)||span.end>source.excerpt_range.end||
      !validSourceRange(relative)||relative.start!==span.start-source.excerpt_range.start||
      relative.end!==span.end-source.excerpt_range.start)return false;
  return items.some(unit=>unit?.claim_index===claimIndex&&unit.status==='reviewed_and_located'&&
    Array.isArray(unit.locators)&&unit.locators.some(item=>matchesLocator(item,source,support)));
}
// Display is derived text only. The exact verified passage and offsets remain available below.
function readingExcerpt(value,field){
  if(field!=='markdown'&&field!=='fit_markdown')return value;
  const simplified=value.split('\n').map(line=>line
    .replace(/^ {0,3}#{1,6}[ \t]+/,'')
    .replace(/\[([^\]\r\n]+)\]\(https?:\/\/[^\s)]+\)/g,'$1')
    .replace(/\*\*([^*\r\n]+)\*\*/g,'$1')).join('\n');
  return simplified.trim()?simplified:value;
}
function appendEvidencePeek(section,record,job,claimIndex,supportIndex,support,source,link){
  const controls=node('div',undefined,'citation-actions'),button=node('button','定位保存原文');
  button.type='button';
  controls.append(node('span','支持材料 ['+support.citation+']'),button);
  if(link)controls.append(link);
  const panel=node('div',undefined,'source-context');
  panel.setAttribute('role','status');
  section.append(controls,panel);
  button.addEventListener('click',async()=>{
    // Polling can retain this article while the job's observation revision changes.
    const view=detailState,revision=view?.recordsRevision;
    if(!view||!currentView(view)||view.id!==job||!button.isConnected||panel.hasAttribute('aria-busy'))return;
    if(view.progress?.records_revision!==revision||!/^[0-9]{1,20}$/.test(revision)){
      panel.textContent='任务结果正在更新，请稍后重试。';return;
    }
    const current=()=>currentView(view)&&view.recordsRevision===revision&&view.progress?.records_revision===revision&&
      button.isConnected&&panel.isConnected;
    panel.setAttribute('aria-busy','true');panel.textContent='正在核对保存的原文…';
    try{
      const path='jobs/'+encodeURIComponent(job)+'/evidence/'+record.record_key+'/'+claimIndex+'/'+supportIndex;
      const query=new URLSearchParams({content_hash:record.content_hash,records_revision:revision});
      const data=await api(path+'?'+query,{signal:view.controller.signal});
      if(!current())return;
      if(data?.records_revision!==revision||data.record_key!==source.record_key||data.content_hash!==source.content_hash||
          data.observed_at!==source.observed_at||!matchesLocator(data,source,support)||data.quote!==support.quote||
          typeof data.before!=='string'||typeof data.after!=='string'||
          typeof data.truncated_before!=='boolean'||typeof data.truncated_after!=='boolean'){
        panel.textContent='无法核验该版本的原文。';return;
      }
      // Offsets are Unicode code points, not JavaScript string indices. Use the verified slices verbatim.
      const viewText=readingExcerpt(data.quote,data.field);
      const label=node('p',viewText===data.quote?'原文摘录':'阅读摘录 · 原文见下方核验细节','source-label');
      const quote=node('blockquote'),mark=node('mark',viewText);
      mark.tabIndex=-1;quote.append(mark);
      const exact=node('details',undefined,'source-verification');
      const exactLabel=node('summary','原文与核验细节');
      const text=node('pre');
      text.textContent=(data.truncated_before?'…':'')+data.before+data.quote+data.after+(data.truncated_after?'…':'');
      exact.append(exactLabel,node('div','采集于 '+data.observed_at+' · '+data.field+' · Unicode 码点 ['+
        data.range.start+', '+data.range.end+')'),text,node('div','原文版本 SHA-256 · '+data.content_hash));
      const back=node('button','返回正文引文','citation-back');
      back.type='button';
      back.addEventListener('click',()=>{if(current())button.focus();});
      panel.replaceChildren(label,quote,back,exact);
      if(document.activeElement===button)mark.focus();
    }catch(error){
      if(!current())return;
      panel.textContent=({404:'无法核验该版本的原文。',409:'任务结果已更新，请刷新后重试。',
        422:'引用定位参数无效，请重新打开任务。'})[error.status]||'暂时无法读取原文，请重试。';
    }finally{if(current())panel.removeAttribute('aria-busy');}
  });
}
function appendEvidenceDownload(article,record,job){
  const p=record.payload,hash=value=>typeof value==='string'&&/^[0-9a-f]{64}$/.test(value);
  if(record.source!=='local_model'||record.kind!=='research_answer'||record.native_id!==job||
      !hash(record.record_key)||!hash(record.content_hash)||p.answer_backend!=='codex'||
      p.evidence_coverage?.schema!=='research-evidence-coverage-v1'||
      p.answer_status!=='grounded_output'||typeof p.insufficient!=='boolean'||
      !Array.isArray(p.claims)||!p.claims.length||p.citation_ids_validated!==true||p.exact_support_quotes_validated!==true)return;
  const controls=node('div',undefined,'citation-actions'),button=node('button','\u4e0b\u8f7d\u79bb\u7ebf\u8bc1\u636e\u5305');
  const status=node('span');
  button.type='button';status.setAttribute('role','status');controls.append(button,status);
  article.append(controls);
  button.addEventListener('click',async()=>{
    const view=detailState,revision=view?.recordsRevision;
    if(!view||!currentView(view)||view.id!==job||!button.isConnected||button.disabled)return;
    const current=()=>currentView(view)&&view.recordsRevision===revision&&
      view.progress?.records_revision===revision&&button.isConnected;
    if(!current()||!/^[0-9]{1,20}$/.test(revision)||
        !['complete','partial'].includes(view.progress?.job?.status)){
      status.textContent='\u7b49\u4efb\u52a1\u7ed3\u675f\u6216\u7ed3\u679c\u5237\u65b0\u540e\u518d\u4e0b\u8f7d\u3002';return;
    }
    button.disabled=true;status.textContent='\u6b63\u5728\u6838\u5bf9\u5f15\u6587\u548c\u539f\u6587\u7248\u672c\u3002';
    try{
      const query=new URLSearchParams({answer_key:record.record_key,content_hash:record.content_hash,records_revision:revision,view:'reading'});
      const response=await fetch('/api/jobs/'+encodeURIComponent(job)+'/export/evidence.zip?'+query,{headers:{'X-Research-Token':token},signal:view.controller.signal});
      if(!current())return;
      if(!response.ok)throw Object.assign(new Error(),{status:response.status});
      if(response.headers.get('Content-Type')?.split(';')[0]!=='application/zip')throw new Error();
      const proof=await response.blob();
      if(!current())return;
      if(!proof.size||proof.size>6*1024*1024+512)throw new Error();
      const url=URL.createObjectURL(proof),a=node('a');
      a.href=url;a.download='research-evidence.zip';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
      status.textContent='\u8bc1\u636e\u5305\u5df2\u4e0b\u8f7d\uff0c\u89e3\u538b\u540e\u6253\u5f00 report.html \u5373\u53ef\u79bb\u7ebf\u67e5\u770b\u3002';
    }catch(error){
      if(current())status.textContent=error.status===409?'\u4efb\u52a1\u7ed3\u679c\u5df2\u66f4\u65b0\uff0c\u8bf7\u5237\u65b0\u540e\u518d\u8bd5\u3002':
        '\u65e0\u6cd5\u68c0\u9a8c\u5e76\u5bfc\u51fa\u6b64\u7248\u672c\u7684\u8bc1\u636e\u3002';
    }finally{
      if(button.isConnected&&currentView(view)){button.disabled=false;if(!current())status.textContent='';}
    }
  });
}
function clearEvidencePeeks(){
  for(const panel of $('records').querySelectorAll('.source-context')){
    panel.replaceChildren();panel.removeAttribute('aria-busy');
  }
}
function renderRecord(record,recordJob){
  const p=record.payload, article=node('article',undefined,'record');
  if(record.kind==='media_asset'&&p.quality_selection){
    const chosen=p.quality_selection.selected||{};
    const observed=p.files?.find(f=>f.verification?.width&&f.verification?.height)?.verification;
    const dimensions=observed?`${observed.width} × ${observed.height}`:'';
    const label=dimensions||chosen.quality||'画质未核实';
    const receipt=[label];
    if(p.quality_selection.selection_reason==='explicit_lower_quality_fallback')receipt.push('采用较低档');
    if(p.files?.some(f=>f.verification?.status==='failed'))receipt.push('文件待核验');
    article.append(node('p',receipt.join(' · '),'metrics'));
  }
  const title=p.title||(record.source==='stackexchange'?({question:'社区问题',answer:'社区回答',comment:'社区评论'}[record.kind]):null)||({comment:'评论',evidence_answer:'来源证据摘录',answer:'模型回答',research_answer:'模型回答',search_result:'本地检索结果',semantic_result:'语义检索结果',media_asset:'媒体文件',ocr:'识别文字',transcript:'语音转写',report:'分析报告',comment_annotation:'评论标签',visual_claim:'画面分析',generate:'生成图片',edit:'参考图再创作'}[record.kind]||record.native_id);
  article.append(node('h3',title));const link=sourceLink(record.url,record.source==='tieba'&&record.kind==='topic'?'查看话题':undefined);if(link)article.append(link);
  if(Number.isInteger(p.article_page))article.append(node('p','文章第 '+p.article_page+' 页','metrics'));
  const fieldCheck=p.extraction_validation;
  if(fieldCheck){
    article.append(node('p',fieldCheck.total_rows?
      fieldCheck.complete_rows+'/'+fieldCheck.total_rows+' 条必填字段齐全':'未提取到结构化记录','metrics'));
    const gaps=fieldCheck.rows.filter(row=>row.missing_fields.length);
    if(gaps.length){
      const details=node('details'),list=node('ul');
      for(const row of gaps)list.append(node('li','第 '+row.index+' 条缺少 '+row.missing_fields.join('、')));
      details.append(node('summary','缺失字段'),list);article.append(details);
    }
  }
  const replies=record.coverage?.replies||p.reply_coverage;
  if(replies?.requested){
    const count='子回复已保存 '+replies.actual_count+' 条';
    const expected=Number.isInteger(replies.expected_count)?'，平台显示 '+replies.expected_count+' 条':'';
    const status=replies.complete?'已确认结束':replyCoverageReasons[replies.reason]||'覆盖未确认';
    article.append(node('p',count+expected+' · '+status,'metrics'));
  }
  for(const item of record.coverage?.media?.media_missing||[]){
    article.append(node('p',missingMediaLabel(item.kind,item.index),'metrics'));
  }
  if(record.kind==='media_asset'&&p.availability==='missing'){
    article.append(node('p',missingMediaLabel(p.media_kind,p.source_index),'metrics'));
  }
  if(record.source==='tieba'&&record.kind==='topic'){
    const raw=p.raw_topic||{},rank=record.coverage?.rank_at_observation,metrics=[];
    article.append(node('p','贴吧热议话题','metrics'));
    if(raw.topic_desc||raw.abstract)article.append(node('pre',raw.topic_desc||raw.abstract));
    if(rank!=null)metrics.push(`列表位置 ${rank}`);
    for(const key of ['idx_num','discuss_num'])if(raw[key]!=null)metrics.push(`${key} ${raw[key]}`);
    if(metrics.length)article.append(node('p',metrics.join(' · '),'metrics'));
    article.append(node('small','列表位置按本次榜单顺序；idx_num、discuss_num 保留平台原值，计数口径未核实，不作为评论数。'));
  }
  if(record.source==='bili'&&record.kind==='topic'){
    const rank=record.coverage?.rank_at_observation,heat=p.raw_topic?.heat_score,metrics=[];
    if(rank!=null)metrics.push(`热搜位置 ${rank}`);
    if(heat!=null)metrics.push(`heat_score ${heat}`);
    if(metrics.length)article.append(node('p',metrics.join(' · '),'metrics'));
    article.append(node('small','热度保留平台原值，不代表播放量或评论数。'));
  }
  if(p.source_usable===false)article.append(node('p',p.score_selection?.selected===false?'发现分数低于阈值 · 已排除当前结果':p.blocking?.blocked?'疑似拦截页 · 已排除检索与回答':'HTTP 请求未成功 · 已排除检索与回答','metrics'));
  const text=p.markdown||p.text||p.content||p.desc||(['answer','research_answer'].includes(record.kind)?p.answer:p.evidence?p.label:p.answer)||p.message||p.label||'';
  if(text)article.append(node('pre',text));
  const research=record.kind==='research_answer';
  const conflicts=research&&p.evidence_coverage?.review_conflict_rejections;
  if(Number.isSafeInteger(conflicts)&&conflicts>0)article.append(node('p','复核时有 '+conflicts+' 条候选结论因与上下文冲突被排除。','metrics'));
  if(research&&p.insufficient===true)article.append(node('p',p.limits?'证据不足：'+p.limits:'证据不足，尚不能完整回答。','metrics'));
  else if(p.limits)article.append(node('p',p.limits,'metrics'));
  else if(['answer','research_answer'].includes(record.kind)&&!p.answer)article.append(node('p','尚未生成有来源支持的回答。','metrics'));
  if(Array.isArray(p.claims)&&p.claims.some(claim=>claim?.supports?.length)){
    const section=node('details');section.append(node('summary','逐条核对引用'));
    for(const [claimIndex,claim] of p.claims.entries()){
      if(!claim)continue;
      section.append(node('p',claim.text));
      if(!Array.isArray(claim.supports))continue;
      for(const [supportIndex,support] of claim.supports.entries()){
        if(!support)continue;
        section.append(node('blockquote',support.quote));
        const source=Array.isArray(p.evidence)&&p.evidence.find(item=>item?.citation===support.citation);
        if(!source)continue;
        const live=research?'打开当前网页':'查看原文';
        const link=sourceLink(source.url,'['+support.citation+'] '+(source.title?source.title+(research?' · '+live:''):live));
        if(hasReviewedCitation(record,recordJob,claimIndex,support,source)){
          section.open=true;
          appendEvidencePeek(section,record,recordJob,claimIndex,supportIndex,support,source,link);
        }else if(link)section.append(link);
      }
    }
    article.append(section);
  }
  appendEvidenceDownload(article,record,recordJob);
  if(p.llm_extraction){const section=node('details');section.append(node('summary','模型结构化提取 · '+(p.llm_extraction.status==='complete'?'处理完成':'部分完成')),node('pre',JSON.stringify(p.llm_extraction.records?.map(r=>r.data)||[],null,2)),node('small','模型提取结果；请核对上方原文。'));article.append(section);}
  if(p.crawler){const section=node('details');section.append(node('summary','专用提取 · '+p.crawler.name),node('pre',JSON.stringify({records:p.crawler.records,limits:p.crawler.limits},null,2)));article.append(section);}
  if(p.local_content_filter){const result=p.local_content_filter,derived=result.mode==='local_html_markdown_transform',section=node('details');section.append(node('summary',(derived?'整理后的 Markdown':'相关原文')+' · '+(result.status==='complete'?'处理完成':'部分完成')),node('pre',(derived?result.derived_markdown:result.fit_markdown)||''),node('small',derived?'模型整理内容；引用指向原始 HTML，不代表语义已核验。上方原文保持不变。':'模型选择的原文片段；完整原文保留在上方。'));article.append(section);}
  if(p.adaptive){const section=node('details');section.append(node('summary','探索依据 · '+p.adaptive.documents+' 篇来源'),node('p',p.adaptive.query),node('pre',JSON.stringify(p.adaptive.metrics,null,2)),node('small','统计分数用于决定后续探索，不代表事实正确率或全站覆盖率。'));article.append(section);}
  if(p.schema_inference){const section=node('details');section.append(node('summary','自动提取规则 · '+(p.schema_inference.status==='complete'?'生成完成':'部分完成')),node('pre',JSON.stringify({schema:p.schema_inference.schema,records:p.schema_inference.records},null,2)));article.append(section);}
  if(p.llm_tables){const section=node('details');section.append(node('summary','表格提取 · '+(p.llm_tables.status==='complete'?'处理完成':'部分完成')));for(const table of p.llm_tables.tables||[]){section.append(node('pre',JSON.stringify({headers:table.headers,rows:table.rows},null,2)));if(String(table.extraction_method).includes('source_grid'))section.append(node('small','包含按原始单元格结构还原的内容；对应模型候选未通过校验。'));if(table.header_rows||table.nested_tables?.length){const structure=node('details');structure.append(node('summary','表头与嵌套关系'),node('pre',JSON.stringify({table_index:table.table_index,header_rows:table.header_rows,header_paths:table.header_paths,nested_tables:table.nested_tables},null,2)));section.append(structure);}}const rejected=(p.llm_tables.attempts||[]).filter(attempt=>attempt.status!=='complete');if(rejected.length){const diagnostic=node('details');diagnostic.append(node('summary','未采用的模型候选'),node('pre',JSON.stringify(rejected,null,2)));section.append(diagnostic);}section.append(node('small','值已回查来源单元格；结构关系与完整性仍需核对。'));article.append(section);}
  if(p.semantic_extraction){const section=node('details');section.append(node('summary','语义分组 · '+(p.semantic_extraction.status==='complete'?'处理完成':'部分完成')));for(const group of p.semantic_extraction.clusters||[]){section.append(node('pre',group.content));if(group.tags?.length)section.append(node('small',group.tags.join(' · ')));}section.append(node('small','分组与标签是模型判断；不代表已验证主题。'));article.append(section);}
  if(p.c4a_result){article.append(node('p','页面脚本：'+(p.c4a_result.success?'执行完成':p.c4a_result.status),'metrics'));if(p.c4a_result.errors?.length)article.append(node('pre',JSON.stringify(p.c4a_result.errors,null,2)));}
  if(p.model_claims)article.append(node('small','模型视觉描述，尚未核验；视频结果仅覆盖采样帧。'));
  if(p.frame_evidence?.timecode_seconds!=null)article.append(node('p',`视频 ${Number(p.frame_evidence.timecode_seconds).toFixed(2)} 秒`,'metrics'));
  if(p.link_preview){const section=node('details');section.append(node('summary','链接预览'),node('pre',JSON.stringify(p.link_preview.results||[],null,2)));article.append(section);}
  const facts={liked_count:'赞',video_comment:'评论',video_share_count:'分享',video_coin_count:'投币',video_favorite_count:'收藏',video_play_count:'播放'};
  const metrics=Object.entries(facts).filter(([key])=>p[key]!=null).map(([key,label])=>`${label} ${p[key]}`);if(metrics.length)article.append(node('p',metrics.join(' · '),'metrics'));
  const evidence=p.results||p.evidence||[];
  for(const item of Array.isArray(evidence)?evidence:[evidence]){
    if(!item)continue;
    const source=node('div',undefined,'evidence-source');
    const a=sourceLink(item.url,(item.citation?'['+item.citation+'] ':'')+(item.title||(research?'打开当前网页':item.url)));
    if(a)source.append(a);
    source.append(node('pre',item.excerpt||item.text||''));article.append(source);
  }
  if(p.labels){
    const words={positive:'正面',negative:'负面',neutral:'中性',mixed:'混合',unknown:'未知',praise:'赞扬',complaint:'抱怨',question:'提问',request:'请求',share:'分享',humor:'幽默',other:'其他',support:'支持',oppose:'反对',content:'内容',quality:'质量',usability:'易用性',price:'价格',service:'服务',creator:'创作者'};
    article.append(node('p',['情绪','意图','立场'].map((name,index)=>name+'：'+(words[p.labels[['emotion','intent','stance'][index]]?.label]||'未知')).join(' · '),'metrics'));
    article.append(node('small','模型标签属于分析判断；不代表全部评论或用户意见。'));
  }
  if(p.analysis?.segments){const transcript=p.analysis.segments.map(segment=>`${segment.start.toFixed(1)}–${segment.end.toFixed(1)} 秒  ${segment.text}`).join('\n');article.append(node('pre',transcript));}
  const files=p.files||Object.entries(p.artifacts||{}).sort(([a],[b])=>a.localeCompare(b)).map(([kind,path])=>({path,filename:path.split(/[\\/]/).pop(),role:kind}));files.forEach((file,index)=>{const filename=file.filename||file.path?.split(/[\\/]/).pop()||'artifact';article.append(node('small',file.path||filename));const button=node('button','保存 '+(file.role||filename));button.addEventListener('click',()=>saveArtifact(recordJob,record,index,filename,file.bytes||file.size||0));article.append(button);});
  files.forEach((file,index)=>{if(!/\.(png|jpe?g|webp)$/i.test(file.path||file.filename||''))return;const button=node('button','查看图片');button.type='button';button.addEventListener('click',async()=>{button.disabled=true;try{const response=await fetch(fileUrl(recordJob,record,index),{headers:{'X-Research-Token':token}});if(!response.ok)throw new Error('图片暂不可用');const url=URL.createObjectURL(await response.blob()),img=node('img');img.alt='任务图片';img.className='artifact-image';img.onload=img.onerror=()=>URL.revokeObjectURL(url);img.src=url;button.replaceWith(img);}catch(error){button.disabled=false;message(error.message,true);}});article.append(button);});

  article.append(node('small',`采集于 ${record.observed_at} · ${record.source} / ${record.kind}`));return article;
}
function selectView(id){
  selected=id;
  for(const button of $('jobs').querySelectorAll('button[data-job-id]'))button.setAttribute('aria-current',String(button.dataset.jobId===id));
  if(detailState?.id===id)return detailState;
  detailState?.controller.abort();
  detailState={id,controller:new AbortController(),progressRequest:0,recordsRequest:0,offset:0,limit:20,total:0,recordsRevision:undefined,availableActions:[],records:[],actionsSignature:null,progress:null,loading:null};
  $('detail').hidden=false;$('detail-title').textContent='正在读取任务';$('detail-meta').textContent='';$('actions').replaceChildren();$('records').replaceChildren();
  document.getElementById('records-pages')?.remove();
  return detailState;
}
function renderProgress(view){
  const id=view.id,data=view.progress;
    const summary=data.job.summary||{}, hold=data.job.status==='partial'?summary.access_pause:null;
    const waiting=!!hold?.resume_after&&hold.resume_after*1000>Date.now();
    const manual=!!hold&&!hold.resume_after;
    const identityNote=identityReasons[summary.reason]||(
      /^(?:collection_|media_(?:source|identity)_|invalid_collection_)/.test(summary.reason||'')?'采集身份或来源绑定待确认。':'');
    $('detail').hidden=false;$('detail-title').textContent=states[data.job.status]||data.job.status;
    const statusNotes=[`已保存 ${data.counts.records} 条记录`];
    if(data.job.status==='partial'){
      statusNotes.push(Number.isInteger(summary.pending)?`待处理 ${summary.pending} 项`:'待采数量未确认');
    }
    if(identityNote)statusNotes.push(identityNote);
    else if(hold){
      statusNotes.push(accessReasons[hold.reason]||'访问待确认');
      if(waiting)statusNotes.push('可继续时间 '+new Date(hold.resume_after*1000).toLocaleString('zh-CN'));
      if(manual)statusNotes.push('确认站点已恢复授权后继续');
    }else{
      if(data.job.error?.code)statusNotes.push(data.job.error.code);
      if(summary.reason)statusNotes.push(taskResultReasons[summary.reason]||summary.reason);
    }
    $('detail-meta').textContent=statusNotes.join(' · ');
    if(data.waiting_for_login)$('detail-meta').textContent='请在打开的浏览器中完成登录，再保存所选平台会话。';

  const signature=JSON.stringify([id,data.job.status,data.waiting_for_login,data.resume_limits,waiting,manual,identityNote,view.total>0,view.availableActions,exportTargets.map(t=>t.revision)]);
  if(signature!==view.actionsSignature){renderJobActions(view,{summary,hold,waiting,manual,identityNote});view.actionsSignature=signature;}
}
function renderJobActions(view,{summary,hold,waiting,manual,identityNote}){
  const id=view.id,data=view.progress;
  const actions=node('div');
    if(handlers.includes('export.remote')&&view.availableActions.includes('export.remote')&&exportTargets.length&&view.total&&!['pending','running'].includes(data.job.status)){
      const target=node('select');target.setAttribute('aria-label','导出数据库');
      for(const item of exportTargets)target.add(new Option(item.name+' · '+item.backend,item.name));
      const button=node('button','导出到数据库');button.addEventListener('click',async()=>{try{const job=await api('jobs',{method:'POST',body:JSON.stringify({kind:'export.remote',params:sourceParams(id,{target_name:target.value})})});await followJob(view,job.id);}catch(error){message(error.message,true);}});
      actions.append(target,button);
    }
    const allowed=data.job.status==='running'?['pause','cancel']:['partial','failed'].includes(data.job.status)?['resume']:['pending','paused','interrupted','auth_required'].includes(data.job.status)?['resume','cancel']:[];
    const itemLimit=data.resume_limits?.max_items;
    if(data.waiting_for_login)allowed.unshift('confirm-login');
    for(const action of allowed){
      if(action==='resume'&&identityNote)continue;
      const label={pause:'暂停',cancel:'取消',resume:manual?'确认已恢复访问并继续':itemLimit?.can_increase?'按原上限继续':'继续','confirm-login':'我已完成登录'}[action];
      const button=node('button',label);
      button.disabled=action==='resume'&&waiting;
      button.addEventListener('click',async()=>{
        try {
          const options={method:'POST'};
          if(action==='resume'&&manual)options.body=JSON.stringify({confirm_access:true});
          await api(`jobs/${id}/${action}`,options);
          await refresh();await loadAccounts();
        }catch(error){message(error.message,true);}
      });
      actions.append(button);
    }
    if(itemLimit?.can_increase&&!identityNote&&!manual&&!waiting){
      const group=node('div',undefined,'resume-limit'),label=node('label',`新上限（原 ${itemLimit.current}）`),input=node('input');
      input.type='number';input.required=true;input.min=String(itemLimit.minimum);input.max=String(itemLimit.maximum);input.step='1';
      input.value=String(Math.min(itemLimit.maximum,Math.max(itemLimit.minimum,itemLimit.current*2)));
      input.id='resume-max-items';input.setAttribute('aria-label','新的采集条数上限');label.append(input);
      const extend=node('button','提高上限并继续');extend.type='button';extend.id='resume-with-limit';
      extend.addEventListener('click',async()=>{
        if(!input.reportValidity()||!Number.isInteger(input.valueAsNumber))return;
        const nextLimit=input.valueAsNumber;extend.disabled=true;input.disabled=true;
        try{await api(`jobs/${id}/resume`,{method:'POST',body:JSON.stringify({max_items:nextLimit})});view.actionsSignature=null;await refresh();if(currentView(view))message(`已将采集条数上限提高到 ${nextLimit}，继续原任务。`);}
        catch(error){extend.disabled=false;input.disabled=false;message(error.message,true);}
      });
      group.append(label,extend);actions.append(group);
    }
    if(handlers.includes('media.download')&&view.availableActions.includes('media.download')){
      const lowerLabel=node('label'),lower=node('input');lower.type='checkbox';
      lowerLabel.append(lower,document.createTextNode('允许使用较低画质'));
      const media=node('button','保存帖子媒体');
      media.addEventListener('click',async()=>{
        media.disabled=true;
        try{
          const params=sourceParams(id,{max_files:20,max_bytes:100000000,allow_lower_quality:lower.checked});
          const job=await api('jobs',{method:'POST',body:JSON.stringify({kind:'media.download',params})});
          await followJob(view,job.id);
        }catch(error){message(error.message,true);media.disabled=false;}
      });
      actions.append(lowerLabel,media);
    }
    const labels={'comments.analyze':'分析评论','export.records':'导出更多格式','cache.export':'导出 Crawl4AI 缓存','report.build':'生成报告','media.ocr':'识别文件文字','media.transcribe':'转写媒体语音'};
    const nextJobs=Object.entries(labels).filter(([kind])=>view.availableActions.includes(kind));
    if(view.availableActions.includes('comments.analyze'))nextJobs.push(['comments.analyze','Codex 分析评论',{mode:'local_model',answer_backend:'codex',batch_size:3,max_seconds:600}]);
    for(const [kind,label,options] of nextJobs.filter(([kind])=>handlers.includes(kind))){const button=node('button',label);if(options?.answer_backend==='codex')button.title='使用已登录 Codex 账户的额度，分组分析评论';button.addEventListener('click',async()=>{try{const params=sourceParams(id,options);if(kind==='export.records')params.formats=['json','jsonl','csv','excel','sqlite','sqlite_native'];const job=await api('jobs',{method:'POST',body:JSON.stringify({kind,params})});await followJob(view,job.id);}catch(error){message(error.message,true);}});actions.append(button);}
    const download=node('button','导出 JSON');download.addEventListener('click',()=>saveJobJson(id));actions.append(download);

  const existing=new Map([...$('actions').children].map(child=>[child._renderShape,child]));
  const controls=[...actions.children].map(child=>{const shape=child.outerHTML,retained=existing.get(shape);if(retained)return retained;child._renderShape=shape;return child;});
  reconcileChildren($('actions'),controls);
}
function renderRecordPage(view){
  const existing=new Map([...$('records').querySelectorAll(':scope > article')].map(row=>[row.dataset.version,row]));
  const rows=orderTopicRecords(view.records).map(record=>{
    const key=record.record_key+':'+record.content_hash;
    const observation=JSON.stringify([record.observed_at,record.url,record.coverage]);
    let row=existing.get(key);
    if(!row||row._observation!==observation){row=renderRecord(record,view.id);row.dataset.version=key;row._observation=observation;}
    return row;
  });
  if(!rows.length){const data=view.progress,summary=data.job.summary||{};rows.push(node('p',data.waiting_for_login?'登录凭据不会出现在采集结果中。':data.job.status==='running'?'正在处理，结果会逐页保存。':summary.message||(['account.check','account.login'].includes(data.job.kind)&&data.job.status==='auth_required'?'请在账号与登录中重新登录所选平台。':summary.account?'会话已保存，平台有效性仍以校验结果为准。':'暂无已保存的内容。'),'empty'));}
  reconcileChildren($('records'),rows);
  let pager=$('records-pages');
  if(!pager){pager=node('nav',undefined,'record-pages');pager.id='records-pages';pager.setAttribute('aria-label','结果分页');
    const previous=node('button','上一页'),position=node('span'),next=node('button','下一页');previous.type=next.type='button';
    const move=delta=>{if(!currentView(view)||view.loading)return;const previousOffset=view.offset;view.offset=Math.max(0,view.offset+delta*view.limit);loadRecordPage(view).catch(error=>{if(currentView(view)&&error.name!=='AbortError'){view.offset=previousOffset;message(error.message,true);}});};
    previous.addEventListener('click',()=>move(-1));next.addEventListener('click',()=>move(1));pager.append(previous,position,next);$('records').after(pager);}
  pager.hidden=view.total<=view.limit;
  pager.children[0].disabled=view.offset===0;pager.children[2].disabled=view.offset+view.limit>=view.total;
  pager.children[1].textContent=`${view.total?view.offset+1:0}–${Math.min(view.offset+view.limit,view.total)} / ${view.total}`;
}
async function loadRecordPage(view){
  const offset=view.offset,revision=view.progress?.records_revision,key=JSON.stringify([offset,revision]);
  if(view.loading?.key===key)return view.loading.promise;
  const request=++view.recordsRequest;
  const promise=(async()=>{
    const data=await api(`jobs/${view.id}/records?offset=${offset}&limit=${view.limit}`,{signal:view.controller.signal});
    if(!currentView(view)||request!==view.recordsRequest||view.offset!==offset)return;
    if(view.recordsRevision!==data.records_revision)clearEvidencePeeks();
    view.records=data.records;view.total=data.total;view.recordsRevision=data.records_revision;view.availableActions=data.available_actions||[];
    if(view.offset>=view.total&&view.offset>0){view.offset=Math.max(0,Math.ceil(view.total/view.limit)-1)*view.limit;return loadRecordPage(view);}
    renderRecordPage(view);renderProgress(view);
  })();
  view.loading={key,promise};
  try{await promise;}finally{if(view.loading?.promise===promise)view.loading=null;}
}
async function showJob(id){
  const view=selectView(id),request=++view.progressRequest;
  try{
    const data=await api(`jobs/${id}?view=progress`,{signal:view.controller.signal});
    if(!currentView(view)||request!==view.progressRequest)return;
    const previousStatus=view.progress?.job.status;
    if(view.recordsRevision!==data.records_revision)clearEvidencePeeks();
    view.progress=data;renderProgress(view);
    if(view.recordsRevision===undefined||JSON.stringify(view.recordsRevision)!==JSON.stringify(data.records_revision))await loadRecordPage(view);
    else if(previousStatus!==data.job.status&&!view.records.length)renderRecordPage(view);
    if(currentView(view)&&previousStatus!==data.job.status&&['account.check','account.login'].includes(data.job.kind)&&!['pending','running'].includes(data.job.status))await loadAccounts();
  }catch(error){if(currentView(view)&&error.name!=='AbortError')message(error.message,true);}
}
async function refresh(){if(polling)return;polling=true;try{await loadJobs();if(selected)await showJob(selected);}catch(error){if(error.name!=='AbortError')message(error.message,true);}finally{polling=false;}}
async function loadExportTargets(){
  if(!handlers.includes('export.remote'))return;
  exportTargets=(await api('export-targets')).targets;
  $('database-list').replaceChildren();
  for(const target of exportTargets){
    const row=node('div',undefined,'account-row'),remove=node('button','移除配置');remove.type='button';
    row.append(node('span',target.name+' · '+target.backend),remove);
    remove.addEventListener('click',async()=>{try{await api('export-targets/'+encodeURIComponent(target.name),{method:'DELETE'});await loadExportTargets();}catch(error){$('database-message').textContent=error.message;}});
    $('database-list').append(row);
  }
}
{
  const webOptions=node('details');webOptions.id='web-options';webOptions.append(node('summary','网页设置'));
  const webFields=node('div',undefined,'field-row');webOptions.append(webFields);
  const engineLabel=node('label','浏览器'),engine=node('select');engine.id='web-engine';for(const [value,title] of [['','自动 / Chromium'],['firefox','Firefox'],['webkit','WebKit'],['patchright','Patchright Chromium']])engine.add(new Option(title,value));engineLabel.append(engine);webFields.append(engineLabel);
  for(const [id,title] of [['web-downloads','接收页面下载'],['web-diagnostics','保存浏览器诊断']]){const option=node('label'),input=node('input');input.type='checkbox';input.id=id;option.append(input,document.createTextNode(title));webFields.append(option);}
  const chunkLabel=node('label','文本分段'),chunkSelect=node('select');chunkSelect.id='web-chunking';for(const [value,title] of [['','默认'],['nlp_sentence','句子分段（NLTK）'],['nlp_topic','主题段落（TextTiling）']])chunkSelect.add(new Option(title,value));chunkLabel.append(chunkSelect);webFields.append(chunkLabel);
  const identityOptions=node('details');identityOptions.append(node('summary','代理与 User-Agent'));webOptions.append(identityOptions);
  const identityFields=node('div',undefined,'field-row');identityOptions.append(identityFields);
  const proxyLabel=node('label','已登记的代理别名'),proxyNames=node('input');proxyNames.id='web-proxy-names';proxyNames.placeholder='可选，多个别名用逗号分隔';proxyLabel.append(proxyNames);identityFields.append(proxyLabel);
  const proxyStrategyLabel=node('label','代理分配'),proxyStrategy=node('select');proxyStrategy.id='web-proxy-strategy';proxyStrategy.add(new Option('轮流分配','round_robin'));proxyStrategy.add(new Option('同一站点保持','sticky'));proxyStrategyLabel.append(proxyStrategy);identityFields.append(proxyStrategyLabel);
  const uaLabel=node('label','User-Agent'),uaMode=node('select');uaMode.id='web-ua-mode';for(const [value,title] of [['','默认'],['explicit','指定内容'],['random','本地浏览器资料库']])uaMode.add(new Option(title,value));uaLabel.append(uaMode);identityFields.append(uaLabel);
  const uaTextLabel=node('label','指定 User-Agent'),uaText=node('input');uaText.id='web-ua-value';uaTextLabel.hidden=true;uaTextLabel.append(uaText);identityFields.append(uaTextLabel);uaMode.addEventListener('change',()=>{uaTextLabel.hidden=uaMode.value!=='explicit';uaText.required=uaMode.value==='explicit';});
  const adaptiveLabel=node('label'),adaptive=node('input');adaptive.type='checkbox';adaptive.id='web-adaptive';adaptiveLabel.append(adaptive,document.createTextNode('按可用内存调度'));webFields.append(adaptiveLabel);
  const streamLabel=node('label'),stream=node('input');stream.type='checkbox';stream.id='web-stream';streamLabel.append(stream,document.createTextNode('先显示已完成页面'));webFields.append(streamLabel);
  const depthLabel=node('label','链接探索层数'),depth=node('input');depth.type='number';depth.id='web-depth';depth.min='0';depth.max='10';depth.value='0';depthLabel.append(depth);webFields.append(depthLabel);
  const topicLabel=node('label','自适应探索主题'),topic=node('input');topic.id='web-topic';topic.placeholder='可选：根据相关性与新增信息调整探索';topicLabel.append(topic);webOptions.append(topicLabel);
  const explorationLabel=node('label','探索方式'),exploration=node('select');exploration.id='web-exploration';exploration.add(new Option('词语统计','statistical'));exploration.add(new Option('本地语义','embedding'));explorationLabel.append(exploration);webFields.append(explorationLabel);
  const crawlerLabel=node('label','专用提取'),crawler=node('select');crawler.id='web-crawler';for(const [value,title] of [['','通用网页'],['amazon_product','Amazon 商品'],['google_search','Google 搜索结果'],['google_images','Google 图片结果']])crawler.add(new Option(title,value));crawlerLabel.append(crawler);webFields.append(crawlerLabel);
  const stitchLabel=node('label'),stitch=node('input');stitch.id='web-stitch';stitch.type='checkbox';stitchLabel.append(stitch,document.createTextNode('保存拼接长截图'));webFields.append(stitchLabel);
  const blockLabel=node('label'),block=node('input');block.id='web-detect-blocking';block.type='checkbox';blockLabel.append(block,document.createTextNode('标注疑似拦截页面'));webFields.append(blockLabel);
  const originalLabel=node('label'),original=node('input');original.id='web-original-response';original.type='checkbox';originalLabel.append(original,document.createTextNode('保存匿名网页的 HTTP 响应体'));webFields.append(originalLabel);
  engine.addEventListener('change',()=>{const limited=['firefox','webkit'].includes(engine.value);$('web-downloads').disabled=limited;if(limited)message('该浏览器在响应完成后计入字节预算。');});
  const c4aLabel=node('label','页面操作脚本（C4A）'),c4a=node('textarea');c4a.id='web-c4a';c4a.rows=3;c4a.placeholder='WAIT `#content` 5';c4aLabel.append(c4a);webOptions.append(c4aLabel);$('urls').after(webOptions);
  const discoveryOptions=node('details');discoveryOptions.id='discovery-options';discoveryOptions.hidden=true;discoveryOptions.append(node('summary','网址发现来源'));
  const qaOptions=node('div',undefined,'field-row');qaOptions.id='qa-options';qaOptions.hidden=true;const siteLabel=node('label','问答站点'),site=node('input');site.id='qa-site';site.value='stackoverflow';site.pattern='[a-z0-9][a-z0-9.\\-]{0,99}';siteLabel.append(site);qaOptions.append(siteLabel);const commentsLabel=node('label'),qaComments=node('input');qaComments.id='qa-comments';qaComments.type='checkbox';commentsLabel.append(qaComments,document.createTextNode('同时读取公开评论'));qaOptions.append(commentsLabel);webOptions.after(qaOptions);
  for(const [id,title] of [['cc','Common Crawl'],['wayback','互联网档案馆'],['crt','证书透明度记录']]){const row=node('label'),input=node('input');input.id='discovery-'+id;input.type='checkbox';row.append(input,document.createTextNode(title));discoveryOptions.append(row);}webOptions.after(discoveryOptions);
  const retrievalLabel=node('label','资料检索方式');retrievalLabel.id='retrieval-option';retrievalLabel.hidden=true;const retrieval=node('select');retrieval.id='model-retrieval';retrieval.add(new Option('文字匹配','lexical'));retrieval.add(new Option('语义匹配','semantic'));retrievalLabel.append(retrieval);webOptions.after(retrievalLabel);
  const answerLabel=node('label','回答方式');answerLabel.id='answer-backend-option';answerLabel.hidden=true;const answerBackend=node('select');answerBackend.id='answer-backend';answerBackend.add(new Option('Codex 账号（联网、使用现有额度）','codex'));const apiOption=new Option('模型 API（自主选择）','api');apiOption.disabled=true;answerBackend.add(apiOption);answerBackend.value='codex';answerBackend.addEventListener('change',updateMode);answerLabel.append(answerBackend);webOptions.after(answerLabel);
  const section=node('section',undefined,'account-section'),details=node('details'),form=node('form',undefined,'field-row');
  const cacheSection=node('section',undefined,'account-section'),cacheDetails=node('details'),cacheForm=node('form',undefined,'field-row');cacheDetails.append(node('summary','导入已有 Crawl4AI 缓存'));cacheSection.append(cacheDetails);cacheDetails.append(cacheForm);$('history').before(cacheSection);
  for(const [id,title,required] of [['cache-database','SQLite 文件路径',true],['cache-content-root','内容目录（文件式缓存）',false],['cache-identity','来源身份标签',true]]){const label=node('label',title),input=node('input');input.id=id;input.required=required;input.placeholder=id==='cache-identity'?'例如 public-research':'F:\\…';label.append(input);cacheForm.append(label);}
  const formatLabel=node('label','缓存格式'),format=node('select');format.id='cache-format';format.add(new Option('独立内容文件','files'));format.add(new Option('旧版内联字段','inline'));formatLabel.append(format);cacheForm.append(formatLabel);const cacheSubmit=node('button','导入为历史资料');cacheSubmit.type='submit';cacheForm.append(cacheSubmit);const cacheStatus=node('p','按指定文件导入，缓存时间不会当作原始采集时间。','account-help');cacheStatus.id='cache-status';cacheStatus.setAttribute('role','status');cacheDetails.append(cacheStatus);
  cacheForm.addEventListener('submit',async event=>{event.preventDefault();cacheSubmit.disabled=true;try{const params={database:$('cache-database').value.trim(),identity_scope:$('cache-identity').value.trim(),format:$('cache-format').value,max_records:100};if($('cache-content-root').value.trim())params.content_root=$('cache-content-root').value.trim();const job=await api('jobs',{method:'POST',body:JSON.stringify({kind:'cache.import',params})});selectView(job.id);cacheStatus.textContent='正在读取所选缓存';await refresh();}catch(error){cacheStatus.textContent=error.message;}finally{cacheSubmit.disabled=false;}});
  details.append(node('summary','数据库导出'));
  function field(title,id,type='text'){
    const label=node('label',title),input=node('input');input.id=id;input.type=type;input.autocomplete='off';label.append(input);form.append(label);return input;
  }
  field('配置名称','database-name').required=true;
  const backendLabel=node('label','类型'),backend=node('select');backend.id='database-backend';
  for(const [value,label] of [['mysql','MySQL'],['postgresql','PostgreSQL'],['mongodb','MongoDB']])backend.add(new Option(label,value));
  backendLabel.append(backend);form.append(backendLabel);
  field('连接地址','database-dsn','password').required=true;
  const database=field('MongoDB 数据库','database-database');database.parentElement.hidden=true;
  backend.addEventListener('change',()=>{database.parentElement.hidden=backend.value!=='mongodb';database.required=backend.value==='mongodb';});
  const submit=node('button','保存配置');submit.type='submit';form.append(submit);
  const status=node('p','凭据只保存到本机受保护配置中。保存配置不会连接数据库。','account-help');status.id='database-message';status.setAttribute('role','status');
  const list=node('div');list.id='database-list';details.append(form,status,list);section.append(details);$('history').before(section);
  form.addEventListener('submit',async event=>{
    event.preventDefault();submit.disabled=true;
    try{await api('export-targets',{method:'POST',body:JSON.stringify({name:$('database-name').value.trim(),backend:backend.value,dsn:$('database-dsn').value,database:database.value.trim()||null})});
      $('database-dsn').value='';status.textContent='配置已保存。选择采集任务后可导出到数据库。';await loadExportTargets();
    }catch(error){status.textContent=error.message;}finally{submit.disabled=false;}
  });
}
$('mode').addEventListener('change',updateMode);$('platform-mode').addEventListener('change',updateMode);
$('collect-form').addEventListener('submit',async event=>{
  if(['model','research'].includes($('mode').value)&&$('answer-backend').value==='api'&&(!answerAvailability.api||!$('api-profile')?.value)){event.preventDefault();message('请先保存并选择一个模型 API 配置。',true);return;}
  event.preventDefault();const values=$('urls').value.split(/\r?\n/).map(x=>x.trim()).filter(Boolean);if(!values.length&&!Object.hasOwn(homepageModes,$('mode').value)&&!['bili-hot','tieba-hot'].includes($('mode').value))return;
  const mode=$('mode').value;let body;
  if(isPlatform()){
    const operation=$('platform-mode').value,params={platform:mode,mode:operation,max_items:Number($('max-posts').value),max_pages:Number($('max-pages').value),max_comments:Number($('max-comments').value),include_replies:$('include-replies').checked,max_replies:Number($('max-comments').value)};
    params[operation==='search'?'keywords':operation==='creator'?'creators':'ids']=values;
    body={kind:'platform.collect',params};
  }else if(Object.hasOwn(homepageModes,mode)){
    const entry=homepageModes[mode];body={kind:'platform.discover',params:{platform:entry.platform,mode:entry.mode,max_items:20,max_pages:Number($('max-pages').value),max_seconds:120,max_requests:12}};
  }else if(['qa-search','qa-detail'].includes(mode)){
    const params={platform:'stackexchange',site:$('qa-site').value.trim(),mode:mode==='qa-search'?'search':'detail',max_pages:Number($('max-pages').value),max_items:40,include_answers:true,include_comments:$('qa-comments').checked,max_seconds:120};if(mode==='qa-search')params.query=$('urls').value.trim();else params.ids=values;body={kind:'platform.discover',params};
  }else if(['bili-hot','tieba-hot','reddit-hot','reddit-qa'].includes(mode)){
    const params={platform:mode==='bili-hot'?'bili':mode==='tieba-hot'?'tieba':'reddit',mode:mode==='reddit-qa'?'qa':'hot',max_pages:Number($('max-pages').value),max_items:20};if(mode!=='tieba-hot')params.max_comments=20;
    if(mode==='reddit-hot')params.subreddit=values[0];
    if(mode==='reddit-qa')params.ids=values;
    body={kind:'platform.discover',params};
  }else if(['seed','map'].includes(mode)){
    if(values.length!==1){message('每个网址发现任务需要一个网站链接',true);return;}
    body={kind:'web.'+mode,params:{url:values[0],max_documents:Number($('max-pages').value),max_urls:100,max_seconds:60}};
    body.params.sources=mode==='map'?['robots','sitemap','homepage']:['robots','sitemap'];
    for(const source of ['cc','wayback','crt'])if($('discovery-'+source).checked&&!$('discovery-'+source).disabled)body.params.sources.push(source);
  }else if(['ocr','transcribe'].includes(mode))body={kind:{ocr:'media.ocr',transcribe:'media.transcribe'}[mode],params:{files:values,max_seconds:600}};
  else if(mode==='media')body={kind:'media.download',params:{urls:values,max_files:20,max_bytes:100000000}};
  else if(mode==='research'||mode==='web-search')body={kind:mode==='research'?'research.answer':'web.search',params:{query:$('urls').value.trim(),question:$('urls').value.trim(),limit:5,fetch_top:3,max_seconds:mode==='research'?600:180,...answerBackendParams(mode)}};
  else if(['web','web-semantic'].includes(mode)){
    body={kind:'web.collect',params:{urls:values,max_pages:Number($('max-pages').value)}};
    body.params.stream=$('web-stream').checked;body.params.max_depth=Number($('web-depth').value);
    if($('web-topic').value.trim()){body.params.adaptive={query:$('web-topic').value.trim(),strategy:$('web-exploration').value};if($('web-exploration').value==='embedding')body.params.max_seconds=600;}
    if($('web-crawler').value){const name=$('web-crawler').value;body.params.crawler={name:name==='google_images'?'google_search':name,search_type:name==='google_images'?'image':'text'};body.params.max_seconds=600;}
    const engine=$('web-engine').value;if(engine){body.params.browser_type=engine==='patchright'?'chromium':engine;body.params.browser_provider=engine==='patchright'?'patchright':'playwright';}
    if($('web-downloads').checked&&!$('web-downloads').disabled)body.params.accept_downloads=true;
    if($('web-stitch').checked){body.params.screenshot=true;body.params.screenshot_mode='stitched';}
    if($('web-detect-blocking').checked)body.params.detect_blocking=true;
    if($('web-original-response').checked)body.params.capture_original_response=true;
    if($('web-diagnostics').checked){body.params.capture_network_requests=true;body.params.capture_console_messages=true;if(!['firefox','webkit'].includes(engine))body.params.fetch_ssl_certificate=true;}
    if($('web-c4a').value.trim())body.params.c4a_script=$('web-c4a').value.trim();
    if($('web-chunking').value)body.params.chunking={type:$('web-chunking').value};
    const proxyNames=$('web-proxy-names').value.split(/[,，]/).map(value=>value.trim()).filter(Boolean);if(proxyNames.length)body.params.proxy_policy={names:proxyNames,strategy:$('web-proxy-strategy').value};
    if($('web-ua-mode').value){body.params.user_agent_mode=$('web-ua-mode').value;if(body.params.user_agent_mode==='explicit')body.params.user_agent=$('web-ua-value').value.trim();}
    if($('web-adaptive').checked)body.params.dispatch={mode:'memory_adaptive'};
    if(mode==='web-semantic'){body.params.semantic_extraction={word_count_threshold:1,linkage_method:'average',max_dist:.4};body.params.max_seconds=600;}
  }
  else body={kind:{search:'search.local',semantic:'search.semantic',answer:'answer.local',model:'answer.model'}[mode],params:{query:$('urls').value.trim(),question:$('urls').value.trim(),limit:5,...(mode==='model'?{max_seconds:600,retrieval:$('model-retrieval').value,...answerBackendParams(mode)}:{})}};
  if((isPlatform()||Object.hasOwn(homepageModes,mode)||['web','web-semantic','media','bili-hot','tieba-hot','reddit-hot','reddit-qa'].includes(mode))&&$('account-select').value)body.params.account=$('account-select').value;
  if(window.researchPlatformOptions)window.researchPlatformOptions(body);
  $('submit').disabled=true;message('正在创建任务…');
  try{const job=await api('jobs',{method:'POST',body:JSON.stringify(body)});selectView(job.id);message('任务已开始');await refresh();}catch(error){message(error.message,true);}finally{$('submit').disabled=false;}
});
$('account-form').addEventListener('submit',async event=>{
  event.preventDefault();
  if(!$('collection-only').checked){message('请先确认使用授权的专用账号。',true);return;}
  try{
    const params={platform:$('account-platform').value,account:$('account-name').value.trim(),collection_only:true};
    if(params.account.toLowerCase()==='main'){message('主账号受保护，请填写专用会话别名。',true);return;}
    const job=await api('jobs',{method:'POST',body:JSON.stringify({kind:'account.login',params})});
    selectView(job.id);message('正在打开独立登录窗口');await refresh();
  }catch(error){message(error.message,true);}
});
$('refresh').addEventListener('click',refresh);loadStatus().then(refresh);
setInterval(()=>{if(!document.hidden)refresh();},2500);
