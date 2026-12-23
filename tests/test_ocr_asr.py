import asyncio
import hashlib
import json
from pathlib import Path
import sys
import time

import pytest

from research_crawler.adapters.media_analysis import register
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.records import Record
from research_crawler.core.store import Store
from research_crawler.intelligence import ocr_asr


def runtime(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    manifest = paths.root / "runtime/media-model-manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"ocr": {"model": "fixture", "revision": "frozen"}, "asr": {"model": "fixture", "revision": "frozen"}, "files": []}))
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    register(runner)
    return paths, store, runner


async def fixture_worker(context, request):
    assert ocr_asr.sha256(request["path"]) == request["sha256"]
    return {"ok": True, "result": {"text": "fixture text", "pages": [{"page": 1, "width": 10, "height": 10,
            "lines": [{"text": "fixture text", "box": [[0, 0], [10, 0], [10, 10], [0, 10]], "confidence": .9}]}]},
            "metrics": {"device": "cpu", "model_seconds": .001}}


@pytest.mark.asyncio
async def test_stored_source_version_hash_snapshot_and_artifact_are_linked(tmp_path, monkeypatch):
    paths, store, runner = runtime(tmp_path)
    source = store.create_job("media.download", {})
    store.transition(source["id"], "running")
    file = paths.run(source["id"]) / "media/source.png"
    file.parent.mkdir(parents=True)
    file.write_bytes(b"controlled image bytes")
    record = Record("web", "media_asset", "asset", "https://example.org/image.png", {"files": [
        {"path": str(file), "sha256": ocr_asr.sha256(file)}], "provenance": {"record_key": "upstream-source"}})
    store.commit_page(source["id"], "media", [record], next_cursor=None, exhausted=True)
    store.transition(source["id"], "complete")
    monkeypatch.setattr(ocr_asr, "run_worker", fixture_worker)
    job = store.create_job("media.ocr", {"source_job_id": source["id"], "record_keys": [record.key]})
    assert (await runner.run(job["id"]))["status"] == "complete"
    result = store.observations(job["id"])[0]["payload"]
    provenance = result["source_artifact"]
    assert provenance["record_key"] == record.key and provenance["record_content_hash"] == record.content_hash
    assert provenance["source_job_id"] == source["id"] and provenance["source_url"] == record.url
    assert Path(provenance["snapshot_path"]).read_bytes() == file.read_bytes()
    assert ocr_asr.sha256(provenance["snapshot_path"]) == provenance["sha256"]
    assert ocr_asr.sha256(result["artifact"]["path"]) == result["artifact"]["sha256"]
    file.write_bytes(b"altered after stored source commit")
    bad = store.create_job("media.ocr", {"source_job_id": source["id"]})
    assert (await runner.run(bad["id"]))["status"] == "failed"
    assert store.counts(bad["id"])["records"] == 0


@pytest.mark.asyncio
async def test_limits_and_invalid_selection_stop_before_model_launch(tmp_path, monkeypatch):
    paths, store, runner = runtime(tmp_path)
    file = tmp_path / "input.png"
    file.write_bytes(b"image bytes")
    launched = False

    async def forbidden(*args):
        nonlocal launched
        launched = True
        raise AssertionError("Model should not launch")

    monkeypatch.setattr(ocr_asr, "run_worker", forbidden)
    for params in ({"files": [str(file)], "max_bytes": 1}, {"files": [str(file)] * 2, "max_files": 1},
                   {"files": [str(file)], "max_duration_seconds": float("inf")},
                   {"files": [{"path": str(file), "sha256": "0" * 64}]},
                   {"files": ["https://example.org/image.png"]}):
        if params.get("max_duration_seconds") == float("inf"):
            with pytest.raises(ValueError):
                ocr_asr.limits(params)
            continue
        job = store.create_job("media.ocr", params)
        assert (await runner.run(job["id"]))["status"] == "failed"
        assert store.counts(job["id"])["records"] == 0
    assert not launched


@pytest.mark.asyncio
@pytest.mark.parametrize("control", ["cancel", "deadline"])
async def test_owned_worker_terminates_on_cancel_or_whole_job_deadline(tmp_path, monkeypatch, control):
    paths, store, runner = runtime(tmp_path)
    interpreter = paths.root / "runtime/media-model-venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    interpreter.parent.mkdir(parents=True)
    interpreter.touch()
    file = tmp_path / "input.wav"
    file.write_bytes(b"controlled input")
    original_spawn = asyncio.create_subprocess_exec
    workers = []
    started = asyncio.Event()
    monkeypatch.setenv("EXAMPLE_PRIVATE_API_KEY", "should-not-reach-worker")

    async def spawn(*args, **kwargs):
        assert "EXAMPLE_PRIVATE_API_KEY" not in kwargs["env"]
        assert kwargs["env"]["CUDA_VISIBLE_DEVICES"] == "" and kwargs["env"]["HF_HUB_OFFLINE"] == "1"
        process = await original_spawn(sys.executable, "-c", "import sys,time; sys.stdin.buffer.read(); time.sleep(60)", **kwargs)
        workers.append(process)
        started.set()
        return process

    monkeypatch.setattr(ocr_asr.asyncio, "create_subprocess_exec", spawn)
    job = store.create_job("media.transcribe", {"files": [str(file)], "max_seconds": 1 if control == "deadline" else 30})
    task = asyncio.create_task(runner.run(job["id"]))
    await asyncio.wait_for(started.wait(), 20)
    if control == "cancel":
        store.request_action(job["id"], "cancel")
    result = await asyncio.wait_for(task, 4)
    assert result["status"] == ("cancelled" if control == "cancel" else "partial")
    if control == "deadline":
        assert result["summary"]["reason"] == "time_budget"
    assert workers[0].returncode is not None and store.counts(job["id"])["records"] == 0
    assert not store.checkpoint(job["id"], "media.transcribe")["exhausted"]
