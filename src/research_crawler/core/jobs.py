from __future__ import annotations

import asyncio
import copy
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from .crawl_safety import CrawlAccessPaused
from .errors import describe, ignored_parameters
from .paths import AppPaths
from .records import Record
from .store import ResultsChanged, Store


class NeedsLogin(Exception):
    def __init__(self, platform: str, account: str, reason: str = "Login required"):
        super().__init__(reason)
        self.platform, self.account = platform, account


class JobControl(Exception):
    def __init__(self, action: str):
        self.action = action


class BudgetExceeded(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason
        self.summary = None


def answer_backend_metadata(params, summary, model=None):
    """Separate backend selection, retained output, and this run's API requests."""
    backend = params.get('answer_backend', 'local')
    attempted = getattr(model, 'requests_attempted', 0) if backend == 'api' else 0
    completed = getattr(model, 'requests_completed', 0) if backend == 'api' else 0
    attempted = attempted if type(attempted) is int and attempted >= 0 else 0
    completed = completed if type(completed) is int and completed >= 0 else 0
    used_now = bool(summary.get('model_used')) and not summary.get('answer_reused', False)
    metadata = {'answer_backend': backend, 'api_selected': backend == 'api',
                'api_key_used': bool(attempted), 'api_requests_attempted': attempted,
                'api_requests_completed': completed,
                'model_used_this_run': bool(completed) if backend == 'api' else used_now,
                'account_quota_used': backend == 'codex' and used_now}
    if backend == 'api':
        metadata['api_profile'] = params.get('api_profile')
    return metadata


def answer_unavailable_status(params):
    return {'codex': 'codex_account_unavailable', 'api': 'api_model_unavailable'}.get(
        params.get('answer_backend'), 'local_model_unavailable')


def removed_backend_summary(kind, params, previous):
    """Stop legacy model jobs before retrieval or cached completion can run."""
    model_job = kind in {'answer.model', 'research.answer'} or (
        kind == 'comments.analyze' and params.get('mode', 'local_model') != 'rules')
    if not model_job or params.get('answer_backend', 'local') != 'local':
        return None
    summary = copy.deepcopy(previous)
    summary.update(status='partial', reason='backend_unavailable',
        answer_status='backend_unavailable', answer_backend='local', backend_removed=True,
        insufficient=True, retained_previous_result=bool(previous),
        model_used_this_run=False, account_quota_used=False, api_selected=False,
        api_key_used=False, api_requests_attempted=0, api_requests_completed=0,
        message='本地模型已移除；已保留历史资料，本次未执行搜索或模型调用。请新建任务并明确选择可用后端。')
    return summary


@dataclass
class JobContext:
    job_id: str
    params: dict[str, Any]
    store: Store
    paths: AppPaths
    resources: AsyncExitStack
    answer_progress: dict | None = None
    answer_model_client: Any = None
    kind: str = ""

    def answer_budget_summary(self, reason: str) -> dict | None:
        """Snapshot already-settled answer progress without certifying completion."""
        if self.answer_progress is None:
            return None
        saved = copy.deepcopy(self.answer_progress)
        saved.update(status='partial',answer_status='budget_exceeded',insufficient=True,
            reason=reason,
            limits='达到任务预算；已保存来源及已核对的部分回答。' if saved.get('claims') else
                   '达到任务预算；已保留来源与草稿记录，未发布未核对的模型结论。')
        saved.update(answer_backend_metadata(self.params, saved, self.answer_model_client))
        return saved

    def _check_control_latches(self) -> None:
        access_pause = getattr(self, "_crawl_pause", None)
        if access_pause is not None:
            raise access_pause
        identity_denial = getattr(self, "_collection_identity_denial", None)
        if identity_denial is not None:
            raise identity_denial
        budget = getattr(self, "_network_budget", None)
        if budget is not None and budget.reason:
            raise BudgetExceeded(budget.reason)

    async def check_control(self, *, poll: bool = False) -> None:
        # Fast body chunks must observe in-memory stops immediately without
        # opening SQLite for every chunk. Request/commit boundaries retain an
        # unconditional persisted-control read, and quiet waits force a read.
        self._check_control_latches()
        if poll and time.monotonic() - getattr(self, "_control_polled_at", float("-inf")) < .2:
            return
        if not hasattr(self, "_control_poll_lock"):
            self._control_poll_lock = asyncio.Lock()
        async with self._control_poll_lock:
            self._check_control_latches()
            now = time.monotonic()
            if poll and now - getattr(self, "_control_polled_at", float("-inf")) < .2:
                return
            reader = getattr(self, "_research_reader", None)
            if reader is not None:
                action = await reader.read(self)
            else:
                action = await asyncio.to_thread(self.store.requested_action, self.job_id)
            if action:
                raise JobControl(action)
            self._control_polled_at = now
            self._check_control_latches()

    async def checkpoint(self, stream: str) -> dict | None:
        reader = getattr(self, "_research_reader", None)
        if reader is not None:
            reader.activate(self)
        await self.check_control()
        return await asyncio.to_thread(self.store.checkpoint, self.job_id, stream)

    async def commit_page(self, stream: str, records: list[Record], *, next_cursor: Any,
                          exhausted: bool, expected_revision: int = 0, metadata: dict | None = None) -> dict:
        # Finish the atomic data/checkpoint commit before honoring pause/cancel.
        result = await asyncio.to_thread(self.store.commit_page, self.job_id, stream, records,
            next_cursor=next_cursor, exhausted=exhausted, expected_revision=expected_revision, metadata=metadata)
        try:
            await self.check_control()
        except BudgetExceeded as error:
            # Preserve a handler's committed partial report, including provider
            # failures, when a latched budget stops further work after the commit.
            if metadata and isinstance(metadata.get("summary"), dict):
                error.summary = dict(metadata["summary"])
            raise
        return result


Handler = Callable[[JobContext], Awaitable[dict[str, Any]]]


class JobRunner:
    def __init__(self, store: Store, paths: AppPaths):
        self.store, self.paths = store, paths
        self.handlers: dict[str, Handler] = {}

    def register(self, kind: str, handler: Handler) -> None:
        if kind in self.handlers:
            raise ValueError(f"Handler already registered: {kind}")
        self.handlers[kind] = handler

    async def run(self, job_id: str) -> dict:
        from .collection_identity import CollectionIdentityDenied

        job = await asyncio.to_thread(self.store.job, job_id)
        handler = self.handlers.get(job["kind"])
        if handler is None:
            raise ValueError(f"No implementation registered for {job['kind']}; job was not started")
        # Cancelling to_thread does not stop its SQLite transaction. Settle the
        # claim first so a cancelled coroutine cannot leave a live-PID orphan.
        claim = asyncio.create_task(asyncio.to_thread(
            self.store.transition, job_id, "running", expected="pending"))
        try:
            await asyncio.shield(claim)
        except asyncio.CancelledError:
            try:
                await asyncio.shield(claim)
            except Exception:
                # A failed claim does not own the job and must not change it.
                pass
            else:
                await asyncio.shield(asyncio.to_thread(
                    self.store.transition, job_id, "interrupted", expected="running"))
            raise
        try:
            self.paths.run(job_id).mkdir(parents=True, exist_ok=True)
            async with AsyncExitStack() as stack:
                context = JobContext(job_id, job["params"], self.store, self.paths, stack, kind=job["kind"])
                if job["kind"] == "research.answer" and type(self.store) is Store:
                    from .research_control import ResearchControlReader
                    context._research_reader = ResearchControlReader(context)
                    stack.push_async_callback(context._research_reader.close)
                await context.check_control()
                # Bound the entire handler, including a quiet response body or
                # browser/signing wait. Resource cleanup runs outside the limit.
                maximum_seconds = max(1, min(7200, float(job["params"].get("max_seconds", 1800))))
                deadline = asyncio.timeout(maximum_seconds)
                try:
                    async with deadline:
                        summary = removed_backend_summary(job['kind'], job['params'], job['summary'])
                        if summary is None:
                            summary = await handler(context)
                            ignored = await asyncio.to_thread(ignored_parameters, job["params"], job["kind"])
                            if ignored:
                                summary = {**summary, "ignored_parameters": ignored}
                except TimeoutError:
                    if deadline.expired():
                        raise BudgetExceeded("time_budget") from None
                    raise
                await context.check_control()
            await context.check_control()
            target = summary.pop("status", "complete")
            if target not in {"complete", "partial"}:
                raise ValueError("Handlers must finish as complete or partial, or raise a typed failure")
            return await asyncio.to_thread(self.store.transition, job_id, target, expected="running", summary=summary)
        except JobControl as control:
            target = "paused" if control.action == "pause" else "cancelled"
            return await asyncio.to_thread(self.store.transition, job_id, target, expected="running")
        except NeedsLogin as error:
            return await asyncio.to_thread(self.store.transition, job_id, "auth_required", expected="running",
                error={"code": "auth_required", "platform": error.platform, "account": error.account})
        except CrawlAccessPaused as error:
            if error.summary is None and job["kind"] == "web.collect":
                error.summary = await asyncio.to_thread(self._collection_progress, job_id)
            partial = dict(error.summary or {})
            partial.pop("status", None)
            partial.update(reason=error.detail["reason"], coverage_complete=False, access_pause=error.detail)
            return await asyncio.to_thread(self.store.transition, job_id, "partial", expected="running", summary=partial)
        except CollectionIdentityDenied as error:
            summary = {"reason": error.reason, "coverage_complete": False}
            return await asyncio.to_thread(self.store.transition, job_id, "partial", expected="running", summary=summary)
        except ResultsChanged:
            return await asyncio.to_thread(self.store.transition, job_id, "partial", expected="running",
                summary={"reason": "source_results_changed", "coverage_complete": False})
        except BudgetExceeded as error:
            if error.summary is None:
                # asyncio.timeout has cancelled and awaited the handler before
                # reaching here; its answer-progress finally has already run.
                error.summary = context.answer_budget_summary(error.reason)
            if error.summary is None and job["kind"] == "web.collect":
                error.summary = await asyncio.to_thread(self._collection_progress, job_id)
            partial = dict(error.summary or {})
            partial.pop("status", None)
            partial.update(reason=error.reason, coverage_complete=False)
            return await asyncio.to_thread(self.store.transition, job_id, "partial", expected="running",
                summary=partial)
        except asyncio.CancelledError:
            # A worker interruption is not reported as a user cancellation or a successful task.
            await asyncio.shield(asyncio.to_thread(self.store.transition, job_id, "interrupted", expected="running"))
            raise
        except Exception as error:
            # Exception messages may contain upstream credentials or query strings. describe()
            # keeps the class, plus the text only when it is a fixed literal of this package.
            detail = describe(error)
            code = "invalid_parameters" if isinstance(error, ValueError) and "message" in detail else "handler_failed"
            return await asyncio.to_thread(self.store.transition, job_id, "failed", expected="running",
                error={"code": code, **detail})

    def _collection_progress(self, job_id: str) -> dict | None:
        """What a web task had saved when the outer deadline stopped it."""
        saved = self.store.checkpoint(job_id, "web")
        if saved is None or not isinstance(saved["cursor"], dict):
            return None
        cursor = saved["cursor"]
        return {"pages": len(cursor.get("visited", [])), "pending": len(cursor.get("pending", [])),
                "failed": len(cursor.get("failed", [])), "errors": saved["metadata"].get("errors", [])}
