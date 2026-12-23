import asyncio
from contextlib import asynccontextmanager

import pytest

from research_crawler.core.jobs import JobRunner, NeedsLogin
from research_crawler.core.paths import AppPaths
from research_crawler.core.records import Record
from research_crawler.core.store import Store


@pytest.mark.asyncio
async def test_pause_after_commit_releases_resources_and_resume_uses_checkpoint(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    lifecycle = []

    @asynccontextmanager
    async def resource():
        lifecycle.append("open")
        try:
            yield
        finally:
            lifecycle.append("close")

    async def handler(context):
        await context.resources.enter_async_context(resource())
        checkpoint = await context.checkpoint("pages")
        if checkpoint is None:
            store.request_action(context.job_id, "pause")
            await context.commit_page("pages", [Record("fixture", "page", "1", "", {})],
                                      next_cursor=2, exhausted=False)
        else:
            assert checkpoint["cursor"] == 2
            await context.commit_page("pages", [Record("fixture", "page", "2", "", {})],
                                      next_cursor=None, exhausted=True, expected_revision=checkpoint["revision"])
        return {"status": "complete"}

    runner.register("fixture", handler)
    job = store.create_job("fixture", {})
    assert (await runner.run(job["id"]))["status"] == "paused"
    assert lifecycle == ["open", "close"]
    assert store.counts(job["id"])["records"] == 1
    store.transition(job["id"], "pending")
    assert (await runner.run(job["id"]))["status"] == "complete"
    assert lifecycle == ["open", "close", "open", "close"]
    assert store.counts(job["id"])["records"] == 2


@pytest.mark.asyncio
async def test_login_failure_and_worker_interruption_are_distinct(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)

    async def login(context):
        raise NeedsLogin("xhs", "default", "private token must never appear in job error")

    started = asyncio.Event()

    async def long_running(context):
        started.set()
        await asyncio.Event().wait()

    runner.register("login", login)
    runner.register("long", long_running)
    auth = await runner.run(store.create_job("login", {})["id"])
    assert auth["status"] == "auth_required"
    assert "private" not in str(auth["error"])
    job = store.create_job("long", {})
    worker = asyncio.create_task(runner.run(job["id"]))
    await started.wait()
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker
    assert store.job(job["id"])["status"] == "interrupted"


@pytest.mark.asyncio
async def test_unimplemented_kind_is_not_reported_as_success(tmp_path):
    store = Store(tmp_path / "test.db")
    runner = JobRunner(store, AppPaths.discover(tmp_path))
    job = store.create_job("not-implemented", {})
    with pytest.raises(ValueError):
        await runner.run(job["id"])
    assert store.job(job["id"])["status"] == "pending"
