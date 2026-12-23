"""Real on-disk SQLite export checks; platform records here are fixtures."""
import asyncio
from contextlib import closing
import importlib.util
import json
from pathlib import Path
import sqlite3

import pytest
from sqlalchemy import create_engine, Integer

from research_crawler.adapters.exports import register
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.records import Record
from research_crawler.core.store import Store
from research_crawler.exports import remote_models, sqlite_native
from research_crawler.exports.remote import ROUTES
from research_crawler.exports.remote_sql import SQLWriter


ROOT = Path(__file__).resolve().parents[1]


def fixture_records():
    records, seen = [], set()
    for (platform, kind), (model, key, _) in ROUTES.items():
        if model in seen:
            continue
        seen.add(model)
        payload = {column.name: (123 if isinstance(column.type, Integer) else "fixture_" + column.name)
                   for column in getattr(remote_models, model).__table__.columns
                   if column.name not in {"id", "add_ts", "last_modify_ts"}}
        payload[key] = model
        payload["extra_evidence"] = {"nested": ["中文", 2**90]}
        records.append(Record(platform, kind, model, "https://example.test/" + model, payload,
                              source_date="2026-01-02", source_date_field="fixture_date", coverage={"complete": False}))
    return records


def environment(tmp_path, records=None):
    paths = AppPaths(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    register(runner)
    source = store.create_job("fixture", {})["id"]
    store.transition(source, "running")
    store.commit_page(source, "fixture", fixture_records() if records is None else records, next_cursor=None, exhausted=True)
    store.transition(source, "partial", summary={"coverage_complete": False})
    return paths, store, runner, source


def make_job(store, source, **params):
    return store.create_job("export.records", {"source_job_id": source, "formats": ["sqlite_native"], **params})["id"]


@pytest.mark.upstream_source
@pytest.mark.asyncio
async def test_original_schema_all_tables_fields_and_exact_envelopes(tmp_path):
    paths, store, runner, source = environment(tmp_path)
    job = make_job(store, source)
    result = await runner.run(job)
    assert result["status"] == "complete", result
    assert result["summary"]["coverage_complete"] is False
    snapshot = [json.loads(line) for line in (paths.run(job) / "records.snapshot.jsonl").read_text(encoding="utf-8").splitlines()]
    spec = importlib.util.spec_from_file_location("original_models_reference", ROOT / "upstream/mediacrawler/database/models.py")
    original = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(original)
    reference_path = tmp_path / "original-empty.sqlite3"
    engine = create_engine("sqlite:///" + str(reference_path))
    original.Base.metadata.create_all(engine)
    engine.dispose()
    with sqlite3.connect(paths.run(job) / sqlite_native.FILENAME) as db, sqlite3.connect(reference_path) as reference:
        assert len(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()) == 18
        for name in original.Base.metadata.tables:
            assert db.execute(f'PRAGMA table_info("{name}")').fetchall() == reference.execute(f'PRAGMA table_info("{name}")').fetchall()
            assert db.execute("SELECT name,sql FROM sqlite_master WHERE type='index' AND tbl_name=? ORDER BY name", (name,)).fetchall() == reference.execute("SELECT name,sql FROM sqlite_master WHERE type='index' AND tbl_name=? ORDER BY name", (name,)).fetchall()
            assert db.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0] == 1
        saved = [json.loads(row[0]) for row in db.execute("SELECT envelope_json FROM rc_export_observations")]
        assert sorted(saved, key=lambda r: r["record_key"]) == sorted(snapshot, key=lambda r: r["record_key"])
        assert db.execute("SELECT liked_count,video_url FROM bilibili_video").fetchone() == (123, "fixture_video_url")
        assert db.execute("SELECT image_list,tag_list FROM xhs_note").fetchone() == ('"fixture_image_list"', '"fixture_tag_list"')
        assert db.execute("SELECT pictures FROM xhs_note_comment").fetchone()[0] == '"fixture_pictures"'
        receipt = json.loads(db.execute("SELECT manifest_json FROM rc_export_manifests").fetchone()[0])
        assert receipt["delivery_complete"] and receipt["delivered_versions"] == 15


@pytest.mark.asyncio
async def test_pause_after_commit_resume_and_verified_replay(tmp_path, monkeypatch):
    paths, store, runner, source = environment(tmp_path)
    job = make_job(store, source)
    monkeypatch.setattr(sqlite_native, "BATCH_SIZE", 3)
    original = SQLWriter.write_batch
    async def pause(self, batch, manifest, export_job_id, **kwargs):
        result = await original(self, batch, manifest, export_job_id, **kwargs)
        if batch:
            store.request_action(job, "pause")
        return result
    monkeypatch.setattr(SQLWriter, "write_batch", pause)
    assert (await runner.run(job))["status"] == "paused"
    partial = paths.run(job) / (sqlite_native.FILENAME + ".partial")
    assert not (paths.run(job) / sqlite_native.FILENAME).exists()
    with closing(sqlite3.connect(partial)) as db:
        assert db.execute("SELECT COUNT(*) FROM rc_export_observations").fetchone()[0] == 3
    monkeypatch.setattr(SQLWriter, "write_batch", original)
    commit = store.commit_page
    def pause_after_artifact(job_id, stream, records, **kwargs):
        result = commit(job_id, stream, records, **kwargs)
        if job_id == job and kwargs["next_cursor"] == "sqlite_native":
            store.request_action(job, "pause")
        return result
    monkeypatch.setattr(store, "commit_page", pause_after_artifact)
    store.transition(job, "pending")
    result = await runner.run(job)
    assert result["status"] == "paused", result
    assert not partial.exists()
    before = (paths.run(job) / sqlite_native.FILENAME).read_bytes()
    monkeypatch.setattr(store, "commit_page", commit)
    store.transition(job, "pending")
    assert (await runner.run(job))["status"] == "complete"
    assert before == (paths.run(job) / sqlite_native.FILENAME).read_bytes()


@pytest.mark.asyncio
async def test_versions_unsupported_records_limits_and_foreign_file(tmp_path):
    records = [Record("dy", "video", "v1", "", {"aweme_id": "v1", "title": title}) for title in ("old", "new")]
    records.append(Record("web", "page", "p1", "", {"text": "envelope only"}))
    paths, store, runner, source = environment(tmp_path, records)
    job = make_job(store, source)
    assert (await runner.run(job))["status"] == "complete"
    with sqlite3.connect(paths.run(job) / sqlite_native.FILENAME) as db:
        assert db.execute("SELECT COUNT(*) FROM rc_export_observations").fetchone()[0] == 3
        assert db.execute("SELECT COUNT(*) FROM douyin_aweme").fetchone()[0] == 1
        saved = [json.loads(row[0]) for row in db.execute("SELECT envelope_json FROM rc_export_observations")]
        latest = max((row for row in saved if row["source"] == "dy"), key=lambda r: (r["observed_at"], r["content_hash"]))
        assert db.execute("SELECT title FROM douyin_aweme").fetchone()[0] == latest["payload"]["title"]
    limited = make_job(store, source, max_records=1)
    result = await runner.run(limited)
    assert result["status"] == "partial" and result["summary"]["selection_limited"]
    foreign_job = make_job(store, source)
    paths.run(foreign_job).mkdir(parents=True)
    foreign = paths.run(foreign_job) / (sqlite_native.FILENAME + ".partial")
    with sqlite3.connect(foreign) as db:
        db.execute("CREATE TABLE my_data(value TEXT)")
        db.execute("INSERT INTO my_data VALUES ('untouched')")
    before = foreign.read_bytes()
    result = await runner.run(foreign_job)
    assert result["status"] == "partial" and result["summary"]["format_failures"]
    assert foreign.read_bytes() == before


@pytest.mark.asyncio
async def test_quiet_write_cancel_closes_connection_and_recoverable_initial_pause(tmp_path, monkeypatch):
    paths, store, runner, source = environment(tmp_path)
    job = make_job(store, source)
    original = SQLWriter.write_batch
    entered = asyncio.Event()
    async def quiet(self, *args, **kwargs):
        entered.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(SQLWriter, "write_batch", quiet)
    task = asyncio.create_task(runner.run(job))
    await asyncio.wait_for(entered.wait(), 20)
    store.request_action(job, "pause")
    assert (await asyncio.wait_for(task, 2))["status"] == "paused"
    assert not (paths.run(job) / (sqlite_native.FILENAME + ".partial")).exists()
    monkeypatch.setattr(SQLWriter, "write_batch", original)
    store.transition(job, "pending")
    assert (await runner.run(job))["status"] == "complete"
