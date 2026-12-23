"""Search -> fetched source evidence -> local model, in one resumable job."""
from __future__ import annotations

import asyncio
import copy
from dataclasses import asdict
import hashlib
import json
import time

import httpx

from ..intelligence.grounded_answer import GENERATION_CONTRACT, GROUNDED_SCHEMA, generate_grounded_answer, in_question_language, render_public_grounded_limits, validate_answer
from ..core.jobs import BudgetExceeded, answer_backend_metadata, answer_unavailable_status
from ..core.store import validate_answer_params
from ..core.records import Record
from ..core.sessions import budget_for, controlled
from ..intelligence.model_types import LocalModelUnavailable, ModelCompletion
from ..search.remote import challenge_reason, scoped_context, search_web
from ..search.source_selection import select_excerpt, follow_candidates
from ..search.research_evidence import enrich_evidence
from ..search.planned_evidence import enrich_planned_evidence
from ..search.full_evidence import EvidenceIntegrityError, enrich_full_evidence, verify_exact_evidence
from ..intelligence.text_client import text_client
from ..intelligence.research_metrics import ResearchMetrics
from ..intelligence.evidence_coverage import build_evidence_coverage
from ..intelligence.question_gaps import public_question_gaps
from ..intelligence.answer_review import CONTRACT as REVIEW_CONTRACT
from ..intelligence.model_types import model_cache_identity as _model_identity
from ..web.document import extract_source
from ..web.runtime import LimitReached, WebSession
from ..core.crawl_safety import CrawlAccessPaused, held_sites, isolate_sites

CAPABILITIES = {
    "status": "bounded_public_providers", "source": "independently authored public RSS/HTML discovery",
    "implemented": ["web_search", "source_page_fetch", "local_model_cited_research_answer", "resume", "provider_failure_reporting"],
    "providers": ["brave_html", "bing_rss", "duckduckgo_html"], "paid_fallback": False, "codex_tool_backend": False,
    "answer_backends": ["codex", "api"], "ui_preferred_backend": "codex",
    "codex_account": {"network_required": True, "account_quota_used": True, "api_key_used": False},
    "jobs": {"web.search": {"query": "1..300 characters", "limit": "1..20, default 5"},
             "research.answer": {"query": "1..300 characters", "question": "optional 1..1500 characters",
                                 "fetch_top": "1..5, default 3", "limit": "1..20, default 5",
                                 "source_attempt_limit": "fetch_top..20, default min(20, fetch_top*3)",
                                 "answer_backend": "new jobs default codex; legacy local-model jobs end as backend unavailable",
                                 "evidence_selection": "lexical, hybrid, planned, or context (Codex/API)",
                                 "api_profile": "required named configured profile when answer_backend=api",
                                 "source_context_chars": "context mode: Codex default 96000/max120000; API default/max64000"}},
    "limits": ["public providers can block or change", "snippets are not full-page evidence", "citation IDs do not prove semantic accuracy"],
}


RESEARCH_SCHEMA = GROUNDED_SCHEMA
ANSWER_REUSE_VERSION = 'research-finished-answer-reuse-v1'
VALIDATED_ANSWER_STREAM = 'discovery_validated_answer_v1'
GENERATION_DRAFT_STREAM = 'discovery_generation_draft_v1'
INITIAL_REVIEW_STREAM = 'discovery_initial_review_v1'


def _draft_sha256(completed):
    return hashlib.sha256(completed.text.encode('utf-8')).hexdigest()


def _repair_failed(result):
    repair = result.get('claim_repair')
    return isinstance(repair,dict) and repair.get('status') == 'failed'


def _saved_generation(stage, key):
    if not stage or not stage['exhausted'] or stage['metadata'].get('answer_input_key') != key:
        return None
    data = stage['metadata'].get('draft')
    if not isinstance(data, dict):
        return None
    try:
        draft = ModelCompletion(**data)
    except TypeError:
        return None
    if (not isinstance(draft.text, str) or not draft.text or not isinstance(draft.usage, dict)
            or not isinstance(draft.model, str) or type(draft.latency_ms) not in {int, float}
            or not isinstance(draft.finish_reason, str) or draft.finish_reason == 'length'
            or (draft.served_model is not None and not isinstance(draft.served_model, str))):
        return None
    return draft


def _matches_answer(metadata, key, *, retry_repair=False):
    result = metadata.get('answer_result')
    return bool(key and metadata.get('answer_input_key') == key
                and metadata.get('answer_completed') and isinstance(result,dict)
                and not (retry_repair and _repair_failed(result)))


def answer_input_key(context, model, question, evidence):
    identity = _model_identity(context.paths.root, model)
    if not identity:
        return None  # Unknown injected/model identity cannot safely reuse a response.
    value = {'version':ANSWER_REUSE_VERSION, 'review_contract':REVIEW_CONTRACT,
             'generation_contract':GENERATION_CONTRACT,
             'answer_schema':GROUNDED_SCHEMA, 'question':question,
             'backend':context.params.get('answer_backend','local'), 'model_identity':identity,
             'api_profile':context.params.get('api_profile'),
             'evidence':evidence, 'selection':context.params.get('evidence_selection','lexical'),
             'source_context_chars':context.params.get('source_context_chars',96000),
             'max_tokens':context.params.get('max_tokens',640)}
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def _excerpt(payload, query):
    return select_excerpt(payload,query)[:3]


async def fetch_sources(context, found: dict, *, session_factory=WebSession) -> dict:
    maximum = int(context.params.get("fetch_top", 3))
    if not 1 <= maximum <= 5:
        raise ValueError("fetch_top must be 1..5")
    checkpoint = await context.checkpoint("discovery_sources")
    prior = checkpoint["metadata"].get("summary", {}) if checkpoint else {}
    evidence = list(prior.get("evidence", []))
    revision = checkpoint["revision"] if checkpoint else 0
    pages = list(prior.get('pages',[]))
    done = {item["requested_url"] for item in evidence} | {item['url'] for item in pages}
    errors = list(prior.get('errors', []))
    params = {**context.params, "render": "http", "max_requests": budget_for(context).maximum_requests,
              "max_html_bytes": min(2_000_000, int(context.params.get("max_html_bytes", 2_000_000))),
              "prune": True}
    session = session_factory(scoped_context(context, params))
    follow_limit = context.params.get('source_follow_links',3)
    if type(follow_limit) is not int or not 0<=follow_limit<=5:
        raise ValueError('source_follow_links must be an integer 0..5')
    attempt_limit = context.params.get('source_attempt_limit', min(20,maximum*3))
    if type(attempt_limit) is not int or not maximum <= attempt_limit <= 20:
        raise ValueError('source_attempt_limit must be an integer between fetch_top and 20')
    # fetch_top limits accepted evidence, not the search candidates we may inspect.
    selected = list(prior.get('queue',found['results'][:20]))
    queued = {hit['url'] for hit in selected}
    # A recovered search provider may add useful URLs after the old queue ended.
    # Keep acquired versions/citation order; add only bounded current search hits.
    for hit in found['results'][:20]:
        if hit['url'] not in queued:
            selected.append(hit)
            queued.add(hit['url'])
    if checkpoint and checkpoint['exhausted'] and (len(evidence)>=maximum or all(hit['url'] in done for hit in selected)):
        return dict(prior)
    # A full run of old failures must not consume every resumed attempt before
    # newly recovered provider URLs are tried. Keep failures for later retries.
    failed_urls = {error['url'] for error in errors}
    selected.sort(key=lambda hit: hit['url'] in failed_urls)
    followed = sum(bool(hit.get('parent_reference')) for hit in selected)
    summary = {"evidence": evidence, "errors": errors, "requested": len(selected),'pages':pages,'queue':selected,
               "fetched":len(pages),'accepted_for_answer':len(evidence),"source_scope":"response_html_excerpts"}
    attempted = 0
    for hit in selected:
        if len(evidence)>=maximum:
            break
        if hit["url"] in done:
            continue
        if attempted >= attempt_limit:
            break
        attempted += 1
        records = []
        try:
            remaining = budget_for(context).maximum_seconds - (time.monotonic() - budget_for(context).started)
            async with asyncio.timeout(max(.01, remaining)):
                document, final_url, status, artifacts, mode = await controlled(context, session.collect(hit["url"]))
            if challenge_reason(document):
                raise ValueError("challenge_required")
            if isinstance(status,int) and status>=400:
                raise ValueError('http_error_response')
            details = getattr(session, 'details', {}).get(hit["url"], {})
            payload = await controlled(context, asyncio.to_thread(extract_source, document, final_url, params, mode=mode,
                content_type=details.get('response_headers', {}).get('content-type')))
            payload.update({"requested_url": hit["url"], "final_url": final_url, "status_code": status,
                            "artifacts": artifacts, "render_mode": mode, "depth": 0})
            field, excerpt, span, selection = await controlled(context,asyncio.to_thread(select_excerpt,payload,found['query'],question=context.params.get('question')))
            record = Record("web", "page", hit["url"], final_url, payload,
                            coverage={"complete": True, "scope": "response_html", "dynamic_content_evaluated": False})
            records.append(record)
            # No mutation or await between these projections. Commit still
            # serializes and hashes its own payload snapshot independently.
            page_key, version = record.key, record.content_hash
            reference = f'record:{page_key}@{version}'
            pages.append({'url':hit['url'],'final_url':final_url,'reference':reference,'selection':selection,
                          'parent_reference':hit.get('parent_reference')})
            done.add(hit['url'])
            if followed < follow_limit and len(evidence)+int(selection['eligible']) < maximum:
                for target in follow_candidates(payload,found['query'],final_url,question=context.params.get('question')):
                    if target in queued:
                        continue
                    selected.append({'url':target,'reference':reference,'parent_reference':reference})
                    queued.add(target)
                    followed += 1
                    break  # At most one relevant same-host child per acquired page.
            if selection['eligible'] and len(evidence)<maximum:
                evidence.append({"citation": len(evidence) + 1, "url": final_url, "requested_url": hit["url"],
                "title": payload["title"], "reference": reference,
                "record_key": page_key, "content_hash": version, "source_date": None,
                "source_date_field": None, "observed_at": record.observed_at, "discovery_reference": hit["reference"],
                "excerpt": excerpt, "excerpt_field": field, "excerpt_range": span,
                "coverage": {**record.coverage, "answer_uses": "exact_bounded_excerpt"},'selection':selection})
            errors = [error for error in errors if error['url'] != hit['url']]
        except (httpx.HTTPError, TimeoutError, ValueError, LimitReached, BudgetExceeded) as exc:
            reason = str(exc) if isinstance(exc, ValueError) and str(exc) in {"challenge_required", "insufficient_page_text",'http_error_response'} else getattr(exc, "reason", type(exc).__name__)
            errors = [error for error in errors if error['url'] != hit['url']]
            errors.append({"url": hit["url"], "reason": reason})
        except CrawlAccessPaused as error:
            if held_sites(context) is None:
                raise
            errors = [item for item in errors if item['url'] != hit['url']]
            errors.append({"url": hit["url"], "reason": error.detail["reason"]})
        summary = {"evidence": evidence, "errors": errors, "requested": len(selected),'pages':pages,'queue':selected,
                   "fetched": len(pages), 'accepted_for_answer':len(evidence), "source_scope": "response_html_excerpts"}
        checkpoint = await context.commit_page("discovery_sources", records, next_cursor=None, exhausted=False,
            expected_revision=revision, metadata={"summary": summary})
        revision = checkpoint["revision"]
    if not evidence and held_sites(context) is not None:
        raise held_sites(context)
    summary.update(attempted_this_run=attempted, attempt_limit=attempt_limit,
                   pending=sum(hit['url'] not in done for hit in selected))
    await context.commit_page("discovery_sources", [], next_cursor=None,
        exhausted=not errors and (len(evidence)>=maximum or not summary['pending']),
        expected_revision=revision, metadata={"summary": summary})
    return summary


def _evidence_integrity_partial():
    return dict(status='partial', answer_status='evidence_integrity_failed', insufficient=True,
                reason='exact_collected_evidence_unverifiable', evidence=[], answer=None, claims=[],
                citation_ids_validated=False, exact_support_quotes_validated=False, model_used=False,
                limits='无法核对引文与本任务保存的原始来源版本，未发布回答。')


async def research_answer(context, *, search_handler=search_web, source_handler=fetch_sources, model_factory=None):
    isolate_sites(context)
    validate_answer_params('research.answer', context.params)
    question = context.params.get("question", context.params.get("query", ""))
    if not isinstance(question, str) or not question.strip() or len(question) > 1500:
        raise ValueError("question must contain 1..1500 characters")
    if not 1 <= int(context.params.get("fetch_top", 3)) <= 5:
        raise ValueError("fetch_top must be 1..5")
    metrics = getattr(context, '_research_metrics', None)
    if metrics is None:
        metrics = ResearchMetrics(context.params.get('answer_backend', 'local'), fixture=model_factory is not None)
    elif model_factory is not None:
        metrics.data['model']['execution'] = 'fixture'
    checkpoint = await context.checkpoint("discovery_answer")
    codex = context.params.get('answer_backend') == 'codex'
    if checkpoint and checkpoint["exhausted"] and context.params.get('answer_backend') != 'api':
        saved_summary = checkpoint["metadata"]["summary"]
        if codex:
            try:
                with metrics.stage('evidence_integrity', diagnostic=True):
                    saved_evidence = saved_summary.get('evidence')
                    await verify_exact_evidence(context, saved_evidence)
                    if saved_summary.get('answer') and not saved_summary.get('claims'):
                        raise EvidenceIntegrityError('Saved answer has no checked claims')
                    validate_answer(json.dumps(saved_summary), saved_evidence, require_support=True)
            except (ValueError, TypeError):
                failure = dict(_evidence_integrity_partial(), question=question,
                               research_metrics=metrics.finish(reused=False))
                failure['evidence_coverage'] = build_evidence_coverage(failure)
                return {**failure, **answer_backend_metadata(context.params, failure)}
            replay = dict(saved_summary, answer_reused=True, answer_model_calls_this_run=0,
                          research_metrics=metrics.finish(reused=True))
            if replay.get('answer_status') in {'grounded_output', 'insufficient_evidence'}:
                replay['limits'] = render_public_grounded_limits(replay, question)
                replay['unresolved_subquestions'] = public_question_gaps(replay, question)
            replay['evidence_coverage'] = build_evidence_coverage(replay)
            return {**replay, **answer_backend_metadata(context.params, replay)}
        return {**saved_summary, 'research_metrics':metrics.finish(reused=True)}
    with metrics.stage('search'):
        found = await search_handler(context)
    if found['results']:
        with metrics.stage('collection'):
            sources = await source_handler(context, found)
    else:
        sources = {'evidence': [], 'errors': [], 'requested': 0, 'fetched': 0}
    evidence = sources["evidence"]
    answer_key = None
    answer_result = None
    model = None
    summary = {"status": "partial", "mode": "web_research_local_model", "question": question,
               "query": found["query"], "search": found, "sources": sources, "evidence": evidence,
               "network_search_used": True, "model_used": False, "answer": None, "claims": [],
               "citation_ids_validated": False, "semantic_accuracy_automatically_proven": False}
    summary.update(answer_backend_metadata(context.params, summary))
    # The outer scheduling/control owner can cancel this coroutine at a budget
    # boundary. Share only the real progress; generate_once merges its audited
    # result in finally before controlled() finishes settling cancellation.
    summary['research_metrics'] = metrics.data
    context.answer_progress = summary
    if not evidence:
        summary.update(answer_status="no_fetched_evidence", insufficient=True,
                       limits="没有成功读取的来源正文；搜索摘要不足以替代来源回答。")
    else:
        try:
            # Validate raw collection before a planned selector can call the model.
            if codex:
                with metrics.stage('evidence_integrity', diagnostic=True):
                    await verify_exact_evidence(context, evidence)
            model = model_factory(context.paths.root) if model_factory else text_client(
                context.paths.root, context.params.get('answer_backend', 'local'),
                **({'api_profile': context.params['api_profile']} if context.params.get('answer_backend') == 'api' else {}))
            context.answer_model_client = model
            with metrics.stage('model_setup'):
                model = await context.resources.enter_async_context(model)
            measured = metrics.attach_model(model)
            if context.params.get('evidence_selection')=='context':
                if context.params.get('answer_backend') not in {'codex', 'api'}:
                    raise ValueError('Full source context requires the Codex or API backend')
                selection_context = context
                if context.params.get('answer_backend') == 'api':
                    selection_context = scoped_context(context, {**context.params,
                        'source_context_chars': context.params.get('source_context_chars', 64000)})
                with metrics.stage('evidence_selection'):
                    selected = await enrich_full_evidence(selection_context,sources)
            elif context.params.get('evidence_selection')=='planned':
                with metrics.stage('evidence_selection'):
                    selected = await enrich_planned_evidence(context,measured,sources,question,found['query'])
            else:
                with metrics.stage('evidence_selection'):
                    selected = await enrich_evidence(context,sources,question=question,query=found['query'])
            selected_evidence = selected['evidence']
            # Selection caches may carry additional or expanded excerpts. A
            # lexical return reuses the already verified evidence list.
            if codex and not selected_evidence:
                raise EvidenceIntegrityError('Selection lost all collected evidence')
            if codex and selected_evidence is not evidence:
                with metrics.stage('selected_evidence_integrity', diagnostic=True):
                    await verify_exact_evidence(context, selected_evidence)
            evidence = selected_evidence
            summary.update(evidence=evidence,evidence_selection=selected['selection'])
            summary['mode'] = {'codex': 'web_research_codex_account', 'api': 'web_research_api_model'}.get(
                context.params.get('answer_backend'), 'web_research_local_model')
            answer_key = answer_input_key(context,model,question,evidence)
            cached = checkpoint['metadata'] if checkpoint else {}
            validated_stage = None
            resumable_codex = bool(answer_key and context.params.get('answer_backend') == 'codex')
            if resumable_codex and not _matches_answer(cached, answer_key, retry_repair=True):
                validated_stage = await context.checkpoint(VALIDATED_ANSWER_STREAM)
                if validated_stage and validated_stage['exhausted']:
                    cached = validated_stage['metadata']
            if _matches_answer(cached, answer_key, retry_repair=resumable_codex):
                answer_result = copy.deepcopy(cached['answer_result'])
                summary.update(answer_result,answer_reused=True,answer_model_calls_this_run=0)
            else:
                draft_args = {}
                if resumable_codex:
                    draft_stage = await context.checkpoint(GENERATION_DRAFT_STREAM)
                    saved_draft = _saved_generation(draft_stage, answer_key)

                    async def on_draft_ready(completed):
                        await context.commit_page(
                            GENERATION_DRAFT_STREAM, [], next_cursor=None, exhausted=True,
                            expected_revision=draft_stage['revision'] if draft_stage else 0,
                            metadata={'answer_input_key': answer_key, 'draft': asdict(completed)})

                    review_stage = await context.checkpoint(INITIAL_REVIEW_STREAM)
                    receipt = None
                    if saved_draft and review_stage and review_stage['exhausted']:
                        saved = review_stage['metadata']
                        if (saved.get('answer_input_key') == answer_key
                                and saved.get('draft_sha256') == _draft_sha256(saved_draft)):
                            receipt = saved.get('receipt')

                    async def on_initial_review_ready(completed,review):
                        raw = {field:review[field] for field in
                               ('review_contract','request_sha256','raw_output','usage','latency_ms')}
                        await context.commit_page(
                            INITIAL_REVIEW_STREAM, [], next_cursor=None, exhausted=True,
                            expected_revision=review_stage['revision'] if review_stage else 0,
                            metadata={'answer_input_key': answer_key, 'draft_sha256': _draft_sha256(completed),
                                      'receipt':raw})

                    metrics.data['reused_generation'] = saved_draft is not None
                    metrics.data['reused_initial_review'] = False
                    draft_args.update(saved_draft=saved_draft, on_draft_ready=on_draft_ready,
                                      saved_initial_review=receipt,on_initial_review_ready=on_initial_review_ready)

                async def generate_once():
                    nonlocal answer_result
                    progress = {}
                    try:
                        result = await generate_grounded_answer(measured,question,evidence,
                            max_tokens=context.params.get('max_tokens',640),progress=progress,
                            strict_public_limits=codex,**draft_args)
                        if (result.get('answer_status') in {'grounded_output','insufficient_evidence'}
                                and result.get('exact_support_quotes_validated')
                                and not (resumable_codex and _repair_failed(result))):
                            answer_result = copy.deepcopy(result)
                            if resumable_codex:
                                # Save only a finished, checked result before the
                                # final delivery transaction. No observations are
                                # emitted until normal delivery succeeds.
                                await context.commit_page(
                                    VALIDATED_ANSWER_STREAM, [], next_cursor=None, exhausted=True,
                                    expected_revision=validated_stage['revision'] if validated_stage else 0,
                                    metadata={'answer_input_key': answer_key, 'answer_completed': True,
                                              'answer_result': answer_result})
                        return result
                    finally:
                        # Include the finished draft/review even if the enclosing
                        # control check raises immediately after model completion.
                        summary.update(progress)
                        if resumable_codex:
                            metrics.data['reused_initial_review'] = bool(
                                progress.get('support_review',{}).get('reused_initial_review'))
                        summary.update(answer_backend_metadata(context.params, summary, model))
                with metrics.stage('grounding'):
                    summary.update(await controlled(context,generate_once()))
                summary['answer_reused']=False
            if found['status']=='partial' or sources['errors']:
                summary['status']='partial'
        except EvidenceIntegrityError:
            summary.update(_evidence_integrity_partial())
            summary['sources'] = {**sources, 'evidence': []}
        except LocalModelUnavailable:
            summary.update(status='partial',answer_status=answer_unavailable_status(context.params),
                           insufficient=True, limits="所选回答后端当前不可用；已保留来源及已核对的部分回答。" if summary.get('claims') else "所选回答后端当前不可用；已保留搜索与原文证据。")
        except BudgetExceeded as exc:
            summary.update(status='partial',answer_status="budget_exceeded", insufficient=True, reason=exc.reason,
                           limits="达到任务预算；已保存来源及已核对的部分回答。" if summary.get('claims') else "达到任务预算；已保留搜索与原文证据，未发布模型结论。")
        except (ValueError, TypeError, httpx.HTTPError):
            summary.update(status='partial',answer_status="invalid_or_truncated_model_output", insufficient=True,
                           limits="后续模型响应或引用校验失败；已保存来源及此前核对的部分回答。" if summary.get('claims') else "模型响应或引用校验失败，未发布其结论。")
    summary.update(answer_backend_metadata(context.params, summary, model))
    if codex:
        if summary.get('answer_status') in {'grounded_output', 'insufficient_evidence'}:
            summary['limits'] = render_public_grounded_limits(summary, question)
            summary['unresolved_subquestions'] = public_question_gaps(summary, question)
        summary['evidence_coverage'] = build_evidence_coverage(summary)
    if isinstance(summary.get('limits'), str):
        summary['limits'] = in_question_language(summary['limits'], question)
    metrics.finish(reused=bool(summary.get('answer_reused')))
    summary.update(requests=budget_for(context).requests, network_bytes=budget_for(context).bytes,
                   elapsed_seconds=round(time.monotonic() - budget_for(context).started, 3))
    record = Record("local_model", "research_answer", context.job_id, "", summary,
                    coverage={"generated": True, "scope": "fetched_source_excerpts", "evidence_count": len(summary['evidence'])})
    await context.commit_page("discovery_answer", [record], next_cursor=None, exhausted=summary["status"] == "complete",
        expected_revision=checkpoint["revision"] if checkpoint else 0,
        metadata={"summary":dict(summary), 'answer_input_key':answer_key,
                  'answer_completed':bool(answer_key and answer_result is not None), 'answer_result':answer_result})
    return summary


def register(runner):
    runner.register("web.search", search_web)
    slot = asyncio.Semaphore(1)
    async def scheduled(context):
        context._research_metrics = ResearchMetrics(context.params.get('answer_backend', 'local'))
        with context._research_metrics.stage('queue'):
            await slot.acquire()
        try:
            return await research_answer(context)
        finally:
            slot.release()
    async def handler(context):
        try:
            return await controlled(context, scheduled(context))
        except BudgetExceeded as error:
            saved = context.answer_budget_summary(error.reason)
            if saved is not None:
                error.summary = saved
            raise
    runner.register("research.answer", handler)
