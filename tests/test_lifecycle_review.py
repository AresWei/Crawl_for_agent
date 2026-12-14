"""Independent regressions for observed core lifecycle failures.

These are local fixture/process checks, not web or platform acceptance.
"""

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path
import subprocess
import sys
import textwrap
import threading

import pytest

from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.store import Store


def runtime(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    return paths, store, JobRunner(store, paths)


@pytest.mark.asyncio
async def test_run_directory_setup_failure_is_persisted(tmp_path):
    paths, store, runner = runtime(tmp_path)

    async def collect(context):
        pytest.fail("Handler must not execute when its run directory cannot be created")

    runner.register("fixture", collect)
    job_id = store.create_job("fixture", {})["id"]
    paths.run(job_id).write_text("An existing file prevents directory creation", encoding="utf-8")

    result = await runner.run(job_id)

    assert result["status"] == "failed"
    assert store.job(job_id)["status"] == "failed"
    assert result["error"]["type"] == "FileExistsError"


@pytest.mark.asyncio
async def test_cancel_during_resource_close_survives_finalization(tmp_path):
    _, store, runner = runtime(tmp_path)
    closing = asyncio.Event()
    release_close = asyncio.Event()
    lifecycle = []

    @asynccontextmanager
    async def resource():
        try:
            yield
        finally:
            lifecycle.append("closing")
            closing.set()
            await release_close.wait()
            lifecycle.append("closed")

    async def collect(context):
        await context.resources.enter_async_context(resource())
        return {"status": "complete"}

    runner.register("fixture", collect)
    job_id = store.create_job("fixture", {})["id"]
    worker = asyncio.create_task(runner.run(job_id))
    try:
        await asyncio.wait_for(closing.wait(), timeout=3)
        store.request_action(job_id, "cancel")
    finally:
        release_close.set()

    result = await asyncio.wait_for(worker, timeout=3)
    assert lifecycle == ["closing", "closed"]
    assert result["status"] == "cancelled"


def test_abrupt_worker_death_recovers_without_losing_committed_page(tmp_path):
    paths, store, _ = runtime(tmp_path)
    script = textwrap.dedent("""
        import asyncio, os, sys
        from research_crawler.core.jobs import JobRunner
        from research_crawler.core.paths import AppPaths
        from research_crawler.core.records import Record
        from research_crawler.core.store import Store
        paths = AppPaths.discover(sys.argv[1])
        store = Store(paths.database)
        runner = JobRunner(store, paths)
        async def collect(context):
            await context.commit_page('pages', [Record('fixture', 'page', '1', '', {'text': 'saved'})],
                                      next_cursor=2, exhausted=False)
            os._exit(23)
        runner.register('fixture', collect)
        job = store.create_job('fixture', {})
        asyncio.run(runner.run(job['id']))
    """)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    child = subprocess.run([sys.executable, "-c", script, str(paths.root)],
                           env=env, capture_output=True, text=True, timeout=15)
    assert child.returncode == 23, child.stderr
    job_id = store.jobs()[0]["id"]
    assert store.job(job_id)["status"] == "running"

    store.recover_interrupted()

    assert store.job(job_id)["status"] == "interrupted"
    assert store.checkpoint(job_id, "pages")["cursor"] == 2
    assert store.counts(job_id)["records"] == 1
    store.transition(job_id, "pending")
    assert store.job(job_id)["status"] == "pending"


@pytest.mark.asyncio
async def test_recovery_preserves_a_live_owner(tmp_path):
    _, store, runner = runtime(tmp_path)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def collect(context):
        entered.set()
        await release.wait()
        return {"status": "complete"}

    runner.register("fixture", collect)
    job_id = store.create_job("fixture", {})["id"]
    worker = asyncio.create_task(runner.run(job_id))
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        store.recover_interrupted()
        assert store.job(job_id)["status"] == "running"
    finally:
        release.set()
        await asyncio.wait_for(worker, timeout=3)

    assert store.job(job_id)["status"] == "complete"


@pytest.mark.asyncio
async def test_cancel_during_running_claim_does_not_orphan_live_process_job(tmp_path, monkeypatch):
    _, store, runner = runtime(tmp_path)
    committed = threading.Event()
    release_claim = threading.Event()
    transition = store.transition

    def held_transition(job_id, target, **kwargs):
        result = transition(job_id, target, **kwargs)
        if target == "running":
            committed.set()
            assert release_claim.wait(3)
        return result

    monkeypatch.setattr(store, "transition", held_transition)

    async def collect(context):
        pytest.fail("An interrupted claim must not run the handler")

    runner.register("fixture", collect)
    job_id = store.create_job("fixture", {})["id"]
    worker = asyncio.create_task(runner.run(job_id))
    try:
        assert await asyncio.to_thread(committed.wait, 3)
        worker.cancel()
    finally:
        release_claim.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(worker, timeout=3)

    store.recover_interrupted()
    assert store.job(job_id)["status"] == "interrupted"


@pytest.mark.asyncio
async def test_cancel_accepted_before_final_commit_is_not_cleared(tmp_path, monkeypatch):
    _, store, runner = runtime(tmp_path)
    finalizing = threading.Event()
    release_final = threading.Event()
    transition = store.transition

    def held_transition(job_id, target, **kwargs):
        if target == "complete":
            finalizing.set()
            assert release_final.wait(3)
        return transition(job_id, target, **kwargs)

    monkeypatch.setattr(store, "transition", held_transition)

    async def collect(context):
        return {"status": "complete"}

    runner.register("fixture", collect)
    job_id = store.create_job("fixture", {})["id"]
    worker = asyncio.create_task(runner.run(job_id))
    try:
        assert await asyncio.to_thread(finalizing.wait, 3)
        store.request_action(job_id, "cancel")
    finally:
        release_final.set()

    result = await asyncio.wait_for(worker, timeout=3)
    assert result["status"] == "cancelled"
