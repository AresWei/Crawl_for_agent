"""Independent regressions for evidence preservation; no actual model work."""
import json
from pathlib import Path

import pytest

from research_crawler.adapters.media_analysis import register
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.store import Store
from research_crawler.intelligence import ocr_asr


@pytest.mark.asyncio
async def test_equal_bytes_from_distinct_sources_keep_each_committed_artifact(tmp_path, monkeypatch):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    manifest = paths.root / "runtime/media-model-manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"ocr": {"model": "fixture", "revision": "frozen"}, "files": []}))
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    register(runner)
    inputs = [tmp_path / "first.png", tmp_path / "second.png"]
    for path in inputs:
        path.write_bytes(b"identical fixture image bytes")

    async def fixture_worker(context, request):
        return {"ok": True, "result": {"text": "same recognized text", "pages": []},
                "metrics": {"device": "cpu", "model_seconds": .001}}

    monkeypatch.setattr(ocr_asr, "run_worker", fixture_worker)
    job = store.create_job("media.ocr", {"files": [str(path) for path in inputs]})
    result = await runner.run(job["id"])
    assert result["status"] == "complete"
    rows = store.observations(job["id"])
    assert len(rows) == 2
    for row in rows:
        payload = row["payload"]
        artifact = payload["artifact"]
        assert ocr_asr.sha256(artifact["path"]) == artifact["sha256"]
        serialized = json.loads(Path(artifact["path"]).read_text(encoding="utf-8"))
        assert serialized["source_artifact"] == payload["source_artifact"]
    assert len({row["payload"]["artifact"]["path"] for row in rows}) == 2
