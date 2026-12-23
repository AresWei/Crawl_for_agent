import csv
import io
import json
from pathlib import Path
import sqlite3
import zipfile

import pytest
from openpyxl import load_workbook

from research_crawler.adapters.exports import register
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.records import Record
from research_crawler.core.store import Store
from research_crawler.exports.writers import artifact, atomic


@pytest.fixture
def setup(tmp_path):
    paths = AppPaths(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    register(runner)
    job = store.create_job("platform.collect", {"platform": "xhs"})
    store.transition(job["id"], "running")
    records = [Record("xhs", "note", "n1", "https://example.com/n1", {"title": "=1+1", "desc": "初版", "nested": ["中", 2], "_rc_url": "original"},
        source_date="2024-01-01", source_date_field="create_time", coverage={"complete": False}),
        Record("xhs", "note", "n1", "https://example.com/n1?v=2", {"desc": "二版", "title": "=1+1", "later_field": "new"},
            source_date="2024-01-02", source_date_field="updated_time"),
        Record("xhs", "comment", "c1", "https://example.com/n1#c1", {"comment_id": "c1", "content": "回复", "parent_comment_id": "0"})]
    store.commit_page(job["id"], "source", records, next_cursor="more", exhausted=False)
    store.transition(job["id"], "partial", summary={"coverage_complete": False})
    return paths, store, runner, job["id"], records


@pytest.mark.asyncio
async def test_all_formats_roundtrip_versions_columns_provenance(setup):
    paths, store, runner, source_id, records = setup
    job = store.create_job("export.records", {"source_job_id": source_id, "formats": ["json", "jsonl", "csv", "excel", "sqlite"]})
    result = await runner.run(job["id"])
    assert result["status"] == "complete", result
    assert result["summary"]["coverage_complete"] is False
    assert result["summary"]["exported_versions"] == 3
    folder = paths.run(job["id"])
    data = json.loads((folder / "records.json").read_text(encoding="utf-8"))
    by_hash = {row["content_hash"]: row for row in data["records"]}
    for record in records:
        row = by_hash[record.content_hash]
        assert (row["payload"], row["source_date"], row["source_date_field"], row["coverage"], row["url"]) == (
            record.payload, record.source_date, record.source_date_field, record.coverage, record.url)
    assert len([row for row in data["records"] if row["native_id"] == "n1"]) == 2
    table_name, table = next((n, t) for n, t in data["manifest"]["tables"].items() if t["kind"] == "note")
    assert table["metadata_prefix"] == "__rc_"
    with sqlite3.connect(folder / "records.sqlite3") as db:
        restored = [json.loads(row[0]) for row in db.execute("SELECT envelope_json FROM record_envelopes")]
        assert sorted(restored, key=lambda r: r["content_hash"]) == sorted(data["records"], key=lambda r: r["content_hash"])
        assert db.execute(f'SELECT later_field FROM "{table_name}" WHERE later_field IS NOT NULL').fetchone()[0] == "new"
    with zipfile.ZipFile(folder / "tables.csv.zip") as archive:
        raw = list(csv.DictReader(io.StringIO(archive.read(table_name + ".csv").decode("utf-8-sig"))))
        assert {r["title"] for r in raw} == {"'=1+1"}
        assert len(raw) == 2 and any(r["later_field"] == "new" for r in raw)
    workbook = load_workbook(folder / "records.xlsx")
    sheet = next(s for s in workbook if s.title.endswith("Contents"))
    title_column = [c.value for c in sheet[1]].index("title") + 1
    assert all(sheet.cell(i, title_column).data_type == "s" for i in (2, 3))
    assert sheet.cell(2, title_column).value == "=1+1"
    assert sheet.cell(1, title_column).fill.fgColor.rgb == "00366092"
    workbook.close()
    exported = store.observations(job["id"])[0]
    assert exported["source"] == "derived_exports"
    for item in result["summary"]["files"]:
        assert artifact(Path(item["path"]), item["content_type"]) == item


@pytest.mark.asyncio
async def test_resume_freezes_selection_and_repairs_changed_output(setup, monkeypatch):
    paths, store, runner, source_id, records = setup
    job = store.create_job("export.records", {"source_job_id": source_id, "formats": ["json", "sqlite"]})
    original = store.commit_page
    def pause_after_json(job_id, stream, records, **kwargs):
        result = original(job_id, stream, records, **kwargs)
        if job_id == job["id"] and kwargs["next_cursor"] == "json":
            store.request_action(job_id, "pause")
        return result
    monkeypatch.setattr(store, "commit_page", pause_after_json)
    assert (await runner.run(job["id"]))["status"] == "paused"
    folder = paths.run(job["id"])
    snapshot = (folder / "records.snapshot.jsonl").read_bytes()
    (folder / "records.json").write_text("corrupt", encoding="utf-8")
    monkeypatch.setattr(store, "commit_page", original)
    store.transition(source_id, "pending")
    store.transition(source_id, "running")
    store.commit_page(source_id, "source", [Record("xhs", "note", "new", "", {"title": "later"})], next_cursor=None, exhausted=True, expected_revision=1)
    store.transition(source_id, "complete")
    store.transition(job["id"], "pending")
    result = await runner.run(job["id"])
    assert result["status"] == "complete"
    assert result["summary"]["exported_versions"] == 3
    assert (folder / "records.snapshot.jsonl").read_bytes() == snapshot
    assert len(json.loads((folder / "records.json").read_text(encoding="utf-8"))["records"]) == 3


@pytest.mark.asyncio
async def test_snapshot_limits_and_corruption_are_explicit(setup):
    paths, store, runner, source_id, records = setup
    job = store.create_job("export.records", {"source_job_id": source_id, "max_records": 1})
    result = await runner.run(job["id"])
    assert result["status"] == "partial"
    assert result["summary"]["selection_limited"] is True
    (paths.run(job["id"]) / "records.snapshot.jsonl").write_text("corrupt")
    store.transition(job["id"], "pending")
    assert (await runner.run(job["id"]))["status"] == "failed"


@pytest.mark.asyncio
async def test_excel_overflow_is_reconstructable_and_empty_export_valid(setup):
    paths, store, runner, source_id, records = setup
    source = store.create_job("fixture", {})
    store.transition(source["id"], "running")
    content = "A" * 33000 + "\x00中"
    store.commit_page(source["id"], "s", [Record("web", "page", "long", "", {"content": content})], next_cursor=None, exhausted=True)
    store.transition(source["id"], "complete")
    job = store.create_job("export.records", {"source_job_id": source["id"], "formats": ["excel"]})
    result = await runner.run(job["id"])
    assert result["status"] == "complete", result
    workbook = load_workbook(paths.run(job["id"]) / "records.xlsx")
    encoded = "".join(row[-1] for row in list(workbook["Overflow"].values)[1:])
    assert json.loads(encoded) == content
    workbook.close()
    empty = store.create_job("fixture", {})
    store.transition(empty["id"], "running")
    store.transition(empty["id"], "complete")
    job = store.create_job("export.records", {"source_job_id": empty["id"], "formats": ["json", "excel", "sqlite", "csv"]})
    assert (await runner.run(job["id"]))["status"] == "complete"


def test_failed_atomic_write_retains_last_verified_artifact(tmp_path):
    target = tmp_path / "records.json"
    target.write_text("previous")
    def fail(temporary):
        temporary.write_text("incomplete")
        raise OSError("fixture disk failure")
    with pytest.raises(OSError):
        atomic(target, fail)
    assert target.read_text() == "previous"
    assert not target.with_name("records.json.tmp").exists()
