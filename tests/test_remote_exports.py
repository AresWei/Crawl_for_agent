import asyncio
import json
import os
from pathlib import Path

import pytest

from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.records import Record
from research_crawler.core.store import Store
from research_crawler.exports.remote import RemoteTargetStore, validate_params
from research_crawler.exports import remote_jobs


@pytest.fixture
def setup(tmp_path):
    paths = AppPaths(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    remote_jobs.register(runner)
    source = store.create_job("fixture", {})
    store.transition(source["id"], "running")
    records = [Record("dy", "video", "v1", "https://example.test/v1", {"aweme_id": "v1", "title": "first", "liked_count": "1", "extra": {"large": 2**90}}),
               Record("dy", "video", "v1", "https://example.test/v1", {"aweme_id": "v1", "title": "second", "liked_count": "2", "extra": ["中"]}),
               Record("web", "page", "p1", "https://example.test/", {"body": "not a native platform table"})]
    store.commit_page(source["id"], "s", records, next_cursor=None, exhausted=True)
    store.transition(source["id"], "partial", summary={"coverage_complete": False})
    RemoteTargetStore(paths).save("local", "postgresql", "postgresql://u:secret@127.0.0.1/db")
    return paths, store, runner, source["id"]


def test_private_target_and_precreation_validation(setup):
    paths, _, _, source = setup
    targets = RemoteTargetStore(paths)
    assert "secret" not in json.dumps(targets.list())
    assert targets.get("local")["dsn"].startswith("postgresql+asyncpg:")
    protected = (paths.root / "state/export-targets/local.private").read_bytes()
    if os.name == "nt":
        assert protected.startswith(b"DPAPI1\n") and b"secret" not in protected
    previous = targets.list()[0]["revision"]
    assert targets.save("local", "db", "mysql://u:other@localhost/database")["revision"] != previous
    valid = {"source_job_id": source, "target_name": "local"}
    validate_params(valid)
    for extra in ({"dsn": "secret"}, {"batch_size": True}, {"target_name": "../escape"}, {"max_seconds": float("nan")}):
        with pytest.raises(ValueError):
            validate_params({**valid, **extra})
    with pytest.raises(ValueError):
        targets.save("bad", "mongodb", "mongodb://localhost", database="bad.name")
    targets.delete("local")
    assert targets.list() == []


async def sqlite_writer(path):
    sqlalchemy = pytest.importorskip("sqlalchemy")
    from sqlalchemy.ext.asyncio import create_async_engine
    from research_crawler.exports.remote_sql import SQLWriter
    writer = SQLWriter(create_async_engine("sqlite+aiosqlite:///" + str(path)))
    await writer.initialize()
    return writer


@pytest.mark.asyncio
async def test_real_relational_roundtrip_resume_and_frozen_evidence(setup, monkeypatch):
    paths, store, runner, source = setup
    target_db = paths.root / "target.sqlite"
    async def factory(_):
        return await sqlite_writer(target_db)
    monkeypatch.setattr(remote_jobs, "open_writer", factory)
    job = store.create_job("export.remote", {"source_job_id": source, "target_name": "local", "batch_size": 1})
    original = store.commit_page
    def pause_after_ack(job_id, stream, records, **kwargs):
        result = original(job_id, stream, records, **kwargs)
        if job_id == job["id"] and kwargs["metadata"].get("delivered") == 1:
            store.request_action(job_id, "pause")
        return result
    monkeypatch.setattr(store, "commit_page", pause_after_ack)
    assert (await runner.run(job["id"]))["status"] == "paused"
    frozen = (paths.run(job["id"]) / "records.snapshot.jsonl").read_bytes()
    monkeypatch.setattr(store, "commit_page", original)
    store.transition(job["id"], "pending")
    result = await runner.run(job["id"])
    assert result["status"] == "complete", result
    assert result["summary"]["coverage_complete"] is False
    assert result["summary"]["exported_versions"] == 3
    assert result["summary"]["envelope_only_versions"] == 1
    assert (paths.run(job["id"]) / "records.snapshot.jsonl").read_bytes() == frozen
    import sqlite3
    with sqlite3.connect(target_db) as db:
        received = [json.loads(row[0]) for row in db.execute("SELECT envelope_json FROM rc_export_observations")]
        expected = [json.loads(line) for line in frozen.splitlines()]
        assert sorted(received, key=lambda row: row["content_hash"]) == sorted(expected, key=lambda row: row["content_hash"])
        assert db.execute("SELECT COUNT(*) FROM douyin_aweme").fetchone()[0] == 1
        last = max((row for row in expected if row["source"] == "dy"), key=lambda row: row["observed_at"] + ":" + row["content_hash"])
        assert db.execute("SELECT title FROM douyin_aweme").fetchone()[0] == last["payload"]["title"]
        assert json.loads(db.execute("SELECT manifest_json FROM rc_export_manifests").fetchone()[0])["delivery_complete"] is True
    assert "secret" not in json.dumps(store.job(job["id"]))
    assert "secret" not in (paths.run(job["id"]) / "remote-export-receipt.json").read_text()


@pytest.mark.asyncio
async def test_remote_ack_without_local_checkpoint_replays_idempotently(setup, monkeypatch):
    paths, store, runner, source = setup
    calls = []
    async def factory(_):
        writer = await sqlite_writer(paths.root / "target.sqlite")
        original = writer.write_batch
        async def uncertain(*args, **kwargs):
            value = await original(*args, **kwargs)
            calls.append(len(args[0]))
            if len(calls) == 1:
                raise ConnectionError("private DSN must never appear in job error")
            return value
        writer.write_batch = uncertain
        return writer
    monkeypatch.setattr(remote_jobs, "open_writer", factory)
    job = store.create_job("export.remote", {"source_job_id": source, "target_name": "local"})
    failed = await runner.run(job["id"])
    assert failed["status"] == "failed" and failed["error"]["type"] == "ConnectionError"
    assert "private DSN" not in json.dumps(failed)
    assert store.checkpoint(job["id"], "export.remote")["metadata"]["delivered"] == 0
    store.transition(job["id"], "pending")
    assert (await runner.run(job["id"]))["status"] == "complete"
    import sqlite3
    with sqlite3.connect(paths.root / "target.sqlite") as db:
        assert db.execute("SELECT COUNT(*) FROM rc_export_observations").fetchone()[0] == 3
        assert db.execute("SELECT COUNT(*) FROM douyin_aweme").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_changed_target_and_corrupt_snapshot_rejected_before_connect(setup, monkeypatch):
    paths, store, runner, source = setup
    async def unavailable(_):
        raise ConnectionError("unavailable")
    monkeypatch.setattr(remote_jobs, "open_writer", unavailable)
    job = store.create_job("export.remote", {"source_job_id": source, "target_name": "local"})
    assert (await runner.run(job["id"]))["status"] == "failed"
    RemoteTargetStore(paths).save("local", "postgresql", "postgresql://u:secret@127.0.0.1/db")
    store.transition(job["id"], "pending")
    assert (await runner.run(job["id"]))["error"]["type"] == "ValueError"
    other = store.create_job("export.remote", {"source_job_id": source, "target_name": "local"})
    assert (await runner.run(other["id"]))["status"] == "failed"
    (paths.run(other["id"]) / "records.snapshot.jsonl").write_text("corrupt")
    store.transition(other["id"], "pending")
    assert (await runner.run(other["id"]))["error"]["type"] == "ValueError"


@pytest.mark.asyncio
async def test_sql_batch_failure_rolls_back_evidence_and_native_data(tmp_path):
    writer = await sqlite_writer(tmp_path / "target.sqlite")
    base = {"job_id": "job", "record_key": "a", "content_hash": "h1", "source": "bili", "kind": "video", "native_id": "1", "observed_at": "2026", "payload": {"video_id": "1", "video_url": "https://example.test", "liked_count": 1}}
    bad = {**base, "record_key": "b", "content_hash": "h2", "native_id": "2", "payload": {"video_id": "2", "video_url": "https://example.test", "liked_count": "not-integer"}}
    try:
        with pytest.raises(ValueError):
            await writer.write_batch([base, bad], {}, "export")
        from sqlalchemy import text
        async with writer.engine.connect() as connection:
            assert (await connection.execute(text("SELECT COUNT(*) FROM rc_export_observations"))).scalar_one() == 0
            assert (await connection.execute(text("SELECT COUNT(*) FROM bilibili_video"))).scalar_one() == 0
    finally:
        await writer.close()


def test_original_models_and_real_mysql_postgres_sql_compilation():
    pytest.importorskip("sqlalchemy")
    from sqlalchemy.dialects import mysql, postgresql
    from sqlalchemy.schema import CreateTable
    from research_crawler.exports.remote_sql import metadata, remote_models, upsert, envelopes
    assert len(remote_models.Base.metadata.tables) == 15
    assert not any("creator" in name or "contact" in name for name in remote_models.Base.metadata.tables)
    for dialect in (mysql.dialect(), postgresql.dialect()):
        connection = type("Connection", (), {"dialect": dialect})()
        for table in [*metadata.tables.values(), *remote_models.Base.metadata.tables.values()]:
            assert "CREATE TABLE" in str(CreateTable(table).compile(dialect=dialect))
        sql = str(upsert(connection, envelopes, {"observation_id": "id", "envelope_json": "{}"}, immutable=True).compile(dialect=dialect))
        assert "ON DUPLICATE KEY" in sql if dialect.name == "mysql" else "ON CONFLICT" in sql


@pytest.mark.asyncio
async def test_mongo_native_projection_keeps_arbitrary_evidence_and_zhihu_id():
    from research_crawler.exports.remote_mongo import MongoWriter
    class Collection:
        def __init__(self):
            self.writes = []
        async def update_one(self, *args, **kwargs):
            self.writes.append((args, kwargs))
        async def create_index(self, *args, **kwargs):
            assert kwargs["unique"] is True
    class Database(dict):
        def __getitem__(self, name):
            return self.setdefault(name, Collection())
        def __getattr__(self, name):
            return self[name]
    database = Database()
    writer = MongoWriter(None, database)
    row = {"job_id": "job", "record_key": "answer", "content_hash": "h", "source": "zhihu", "kind": "answer", "native_id": "a1", "observed_at": "2026", "payload": {"content_id": "a1", "huge": 2**90, "nested": {"$key": "中"}}}
    result = await writer.write_batch([row], {}, "export", complete=True)
    assert result == {"projected": 1, "envelope_only": 0}
    raw = database.rc_export_observations.writes[0][0][1]["$setOnInsert"]["envelope_json"]
    assert json.loads(raw) == row
    args, kwargs = database["zhihu_contents"].writes[0]
    assert args[0] == {"content_id": "a1"} and kwargs["upsert"] is True
    assert "$literal" in canonical(args[1])


def canonical(value):
    return json.dumps(value, ensure_ascii=False)


@pytest.mark.asyncio
async def test_concurrent_jobs_do_not_regress_latest_projection(tmp_path):
    from sqlalchemy import text
    first = await sqlite_writer(tmp_path / "target.sqlite")
    second = await sqlite_writer(tmp_path / "target.sqlite")
    base = {"job_id": "job", "record_key": "key", "source": "dy", "kind": "video", "native_id": "v1"}
    older = {**base, "content_hash": "old", "observed_at": "2026-01-01", "payload": {"aweme_id": "v1", "title": "old"}}
    newer = {**base, "job_id": "second-job", "content_hash": "new", "observed_at": "2026-01-02", "payload": {"aweme_id": "v1", "title": "new"}}
    try:
        await asyncio.gather(first.write_batch([newer], {}, "export-new"), second.write_batch([older], {}, "export-old"))
        await second.write_batch([older], {}, "export-old-replay")
        async with first.engine.connect() as connection:
            assert (await connection.execute(text("SELECT title FROM douyin_aweme"))).scalar_one() == "new"
            assert (await connection.execute(text("SELECT COUNT(*) FROM rc_export_observations"))).scalar_one() == 2
    finally:
        await first.close()
        await second.close()


@pytest.mark.asyncio
async def test_cancellation_rolls_back_batch_and_closes_owned_writer(setup, monkeypatch):
    paths, store, runner, source = setup
    from sqlalchemy import text
    entered, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async def factory(_):
        writer = await sqlite_writer(paths.root / "target.sqlite")
        original_close = writer.close
        async def close():
            await original_close()
            closed.set()
        async def waiting(*args, **kwargs):
            async with writer.engine.begin() as connection:
                await connection.execute(text("INSERT INTO rc_export_observations VALUES ('pending','{}')"))
                entered.set()
                await release.wait()
        writer.close, writer.write_batch = close, waiting
        return writer
    monkeypatch.setattr(remote_jobs, "open_writer", factory)
    job = store.create_job("export.remote", {"source_job_id": source, "target_name": "local"})
    running = asyncio.create_task(runner.run(job["id"]))
    await asyncio.wait_for(entered.wait(), 10)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert closed.is_set() and store.job(job["id"])["status"] == "interrupted"
    assert store.checkpoint(job["id"], "export.remote")["metadata"]["delivered"] == 0
    import sqlite3
    with sqlite3.connect(paths.root / "target.sqlite") as db:
        assert db.execute("SELECT COUNT(*) FROM rc_export_observations").fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("backend,scheme", [("mysql", "mysql+asyncmy"), ("postgresql", "postgresql+asyncpg")])
async def test_real_driver_refuses_missing_local_server_and_disposes(backend, scheme, monkeypatch):
    import socket
    from research_crawler.exports import remote_sql
    from research_crawler.exports.remote import RemoteSettings
    created = []
    real_create = remote_sql.create_async_engine
    def track(*args, **kwargs):
        engine = real_create(*args, **kwargs)
        created.append(engine)
        return engine
    monkeypatch.setattr(remote_sql, "create_async_engine", track)
    # Bound but deliberately not listening: a real driver attempts a local
    # connection, without touching a user DB or relying on a chosen fixed port.
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
        with pytest.raises(Exception):
            await remote_sql.SQLWriter.open(RemoteSettings(backend,
                f"{scheme}://fixture:never-log-this@127.0.0.1:{port}/fixture"))
    assert created and created[0].pool.checkedout() == 0


def test_mongo_projection_encodes_real_bson_without_truncating_envelope():
    from bson import BSON
    from research_crawler.exports.remote_mongo import bson_value
    payload = {"large": 2**90, "nested": [{"small": 4, "negative": -(2**90)}]}
    restored = BSON(BSON.encode(bson_value(payload))).decode()
    assert restored == {"large": str(2**90), "nested": [{"small": 4, "negative": str(-(2**90))}]}
    assert payload["large"] == 2**90


@pytest.mark.asyncio
async def test_same_content_with_new_observation_metadata_retains_both(tmp_path):
    from sqlalchemy import text
    writer = await sqlite_writer(tmp_path / "target.sqlite")
    row = {"job_id": "job", "record_key": "key", "content_hash": "same", "source": "web", "kind": "page", "native_id": "p1", "observed_at": "2026-01-01", "coverage": {"complete": False}, "payload": {"body": "same"}}
    updated = {**row, "observed_at": "2026-01-02", "coverage": {"complete": True}}
    try:
        await writer.write_batch([row], {}, "first")
        await writer.write_batch([updated], {}, "second")
        await writer.write_batch([updated], {}, "second")
        async with writer.engine.connect() as connection:
            assert (await connection.execute(text("SELECT COUNT(*) FROM rc_export_observations"))).scalar_one() == 2
    finally:
        await writer.close()
