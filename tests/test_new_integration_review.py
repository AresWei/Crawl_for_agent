"""Independent integration checks; fake drivers/models are not live acceptance."""
import asyncio
import json

import pytest

from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.records import Record
from research_crawler.core.store import Store
from research_crawler.exports import remote_jobs
from research_crawler.exports.remote import RemoteTargetStore
from research_crawler.intelligence.model_types import ModelCompletion
from research_crawler.search.local import LocalSearch
from research_crawler.web.runtime import collect_web


@pytest.mark.parametrize("model,key,field", [("XhsNote", "note_id", "image_list"),
    ("XhsNote", "note_id", "tag_list"), ("XhsNoteComment", "comment_id", "pictures")])
def test_xhs_sql_projection_keeps_upstream_json_text_format(model, key, field):
    from research_crawler.exports import remote_models
    from research_crawler.exports.remote_sql import project_values
    payload = {key: "1", field: "first,second"}
    values = project_values(getattr(remote_models, model).__table__, payload, key, "1")
    # Frozen upstream store/xhs/_store_impl.py always json.dumps these fields,
    # including the comma-separated strings emitted by store/xhs/__init__.py.
    assert json.loads(values[field]) == payload[field]


@pytest.mark.parametrize("action", ["pause", "cancel"])
async def test_remote_user_control_interrupts_quiet_batch(tmp_path, monkeypatch, action):
    paths = AppPaths(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    source = store.create_job("fixture", {})
    store.transition(source["id"], "running")
    store.commit_page(source["id"], "fixture", [Record("web", "page", "p", "", {"text": "source"})],
                      next_cursor=None, exhausted=True)
    store.transition(source["id"], "complete")
    RemoteTargetStore(paths).save("target", "postgresql", "postgresql://user:private@localhost/db")
    entered, closed, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class WaitingWriter:
        async def write_batch(self, *args, **kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        async def close(self):
            closed.set()

    async def open_writer(_):
        return WaitingWriter()

    monkeypatch.setattr(remote_jobs, "open_writer", open_writer)
    runner = JobRunner(store, paths)
    remote_jobs.register(runner)
    job = store.create_job("export.remote", {"source_job_id": source["id"], "target_name": "target"})
    running = asyncio.create_task(runner.run(job["id"]))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        store.request_action(job["id"], action)
        done, _ = await asyncio.wait({running}, timeout=1.5)
        assert done, "API/store control must interrupt an awaiting remote batch"
        assert running.result()["status"] == ("paused" if action == "pause" else "cancelled")
        assert cancelled.is_set() and closed.is_set()
        assert store.checkpoint(job["id"], "export.remote")["metadata"]["delivered"] == 0
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)
