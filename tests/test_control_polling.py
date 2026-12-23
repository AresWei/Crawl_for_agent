"""Bounded control polling on local synthetic response bodies."""
import asyncio
from contextlib import AsyncExitStack
from types import SimpleNamespace

import httpx
import pytest

import research_crawler.core.jobs as jobs
from research_crawler.core.jobs import JobContext, JobControl, BudgetExceeded
from research_crawler.core.crawl_safety import CrawlAccessPaused
from research_crawler.core.paths import AppPaths
from research_crawler.core.sessions import BudgetStream, budget_for


@pytest.mark.asyncio
async def test_fast_chunks_share_poll_but_quiet_body_and_latches_stop_promptly(tmp_path, monkeypatch):
    calls, pending = [], {"action": None}
    def requested_action(job_id):
        calls.append(job_id)
        return pending["action"]
    store = SimpleNamespace(requested_action=requested_action)
    context = JobContext("synthetic", {}, store, AppPaths(tmp_path), AsyncExitStack())
    budget = budget_for(context)
    # Freeze only the JobContext polling clock. asyncio's real timers remain
    # live, proving that a quiet-body timeout forces a persisted-control read.
    monkeypatch.setattr(jobs, "time", SimpleNamespace(monotonic=lambda: 100.0))

    class Fast(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(128):
                yield b"x"
    assert b"".join([part async for part in BudgetStream(Fast(), budget)]) == b"x" * 128
    assert calls == ["synthetic"]
    context._crawl_pause = CrawlAccessPaused({"reason": "rate_limited"})
    with pytest.raises(CrawlAccessPaused):
        await context.check_control(poll=True)
    del context._crawl_pause
    budget.reason = "network_byte_budget"
    with pytest.raises(BudgetExceeded):
        await context.check_control(poll=True)
    budget.reason = None
    assert len(calls) == 1

    started, closed = asyncio.Event(), asyncio.Event()
    class Quiet(httpx.AsyncByteStream):
        async def __aiter__(self):
            started.set()
            try:
                await asyncio.Event().wait()
                yield b"unreachable"
            finally:
                closed.set()
    async def consume():
        return [part async for part in BudgetStream(Quiet(), budget)]
    task = asyncio.create_task(consume())
    await started.wait()
    pending["action"] = "pause"
    with pytest.raises(JobControl) as error:
        await asyncio.wait_for(task, timeout=1.5)
    assert error.value.action == "pause"
    assert closed.is_set()
    assert len(calls) == 2
