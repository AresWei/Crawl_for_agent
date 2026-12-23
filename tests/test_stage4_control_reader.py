"""Job-local SQLite control reads; all handlers and databases here are synthetic."""
import asyncio
from contextlib import closing
import copy
import sqlite3
import threading

import pytest

from research_crawler.core import research_control
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.store import Store


@pytest.fixture
def app(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    return store, JobRunner(store, paths), Store(store.path)


@pytest.fixture
def probes(monkeypatch):
    connections = []

    class Tracked(sqlite3.Connection):
        def __init__(self, path, **options):
            assert path.endswith("?mode=ro") and options["uri"]
            super().__init__(path, **options)
            assert self.autocommit is True
            self.owner = threading.get_ident()
            self.reads = []
            self.closed = False
            connections.append(self)

        def execute(self, sql, params=()):
            assert threading.get_ident() == self.owner
            assert not self.in_transaction and sql.startswith("SELECT requested_action")
            self.reads.append(params[0])
            return super().execute(sql, params)

        def close(self):
            assert not self.in_transaction and threading.get_ident() == self.owner
            super().close()
            self.closed = True

    monkeypatch.setattr(research_control, "connect", Tracked)
    return connections


def assert_released(store, probes):
    assert probes and all(p.closed for p in probes)
    with closing(sqlite3.connect(store.path, timeout=0)) as db:
        db.execute("BEGIN IMMEDIATE")
        db.rollback()


@pytest.mark.asyncio
async def test_parallel_research_sees_external_pause_and_cancel(app, probes):
    store, runner, external = app
    actions = ["pause", "cancel"]
    ids = [store.create_job("research.answer", {})["id"] for _ in actions]
    ready = {job: asyncio.Event() for job in ids}
    resume = asyncio.Event()

    async def handler(ctx):
        await ctx.checkpoint("discovery_answer")
        await ctx.check_control()
        ready[ctx.job_id].set()
        await resume.wait()
        # A new committed action must be seen by this exact read, not just
        # by the later terminal state transaction.
        await ctx.check_control()
        pytest.fail("committed control action was missed")

    runner.register("research.answer", handler)
    jobs = [asyncio.create_task(runner.run(job)) for job in ids]
    try:
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in ready.values())), 5)
        assert len(probes) == 2 and probes[0].owner != probes[1].owner
        for job, action in zip(ids, actions, strict=True):
            await asyncio.to_thread(external.request_action, job, action)
    finally:
        resume.set()
    results = await asyncio.wait_for(asyncio.gather(*jobs), 5)
    assert [row["status"] for row in results] == ["paused", "cancelled"]
    assert sorted(p.reads for p in probes) == sorted([[job] * 3 for job in ids])
    assert_released(store, probes)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_owner_only_and_release_on_success_or_error(app, probes, failure):
    store, runner, _ = app

    async def handler(ctx):
        await ctx.checkpoint("discovery_answer")
        await copy.copy(ctx).check_control()
        await asyncio.to_thread(asyncio.run, ctx.check_control())
        assert len(probes) == 1 and probes[0].reads == [ctx.job_id]
        await ctx.check_control()
        if failure:
            raise ValueError("handler fault")
        return {"status": "complete"}

    runner.register("research.answer", handler)
    job = store.create_job("research.answer", {})["id"]
    result = await runner.run(job)
    assert result["status"] == ("failed" if failure else "complete"), result.get("error")
    assert probes[0].reads == [job] * (2 if failure else 3)
    assert_released(store, probes)


@pytest.mark.asyncio
async def test_cancel_during_control_read_drains_and_closes_on_owner(app, probes, monkeypatch):
    store, runner, _ = app
    entered, release = threading.Event(), threading.Event()
    query = research_control.connect.execute

    def held_query(db, *args):
        if db.reads:
            entered.set()
            assert release.wait(5)
        return query(db, *args)

    monkeypatch.setattr(research_control.connect, "execute", held_query)

    async def handler(ctx):
        await ctx.checkpoint("discovery_answer")
        await ctx.check_control()
        pytest.fail("cancelled handler continued")

    runner.register("research.answer", handler)
    job = store.create_job("research.answer", {})["id"]
    task = asyncio.create_task(runner.run(job))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done() and not probes[0].closed
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert store.job(job)["status"] == "interrupted"
    assert_released(store, probes)


@pytest.mark.asyncio
async def test_readonly_unavailable_falls_back_only_for_active_research(app, monkeypatch):
    store, runner, external = app
    attempts = []

    def unavailable(*args, **kwargs):
        attempts.append(1)
        raise sqlite3.OperationalError("read-only WAL not available")

    monkeypatch.setattr(research_control, "connect", unavailable)

    async def handler(ctx):
        await ctx.checkpoint("test")
        await asyncio.to_thread(external.request_action, ctx.job_id, "pause")
        await ctx.check_control()
        pytest.fail("fallback missed pause")

    for kind in ("fixture", "research.answer"):
        runner.register(kind, handler)
        result = await runner.run(store.create_job(kind, {})["id"])
        assert result["status"] == "paused"
        assert len(attempts) == int(kind == "research.answer")
