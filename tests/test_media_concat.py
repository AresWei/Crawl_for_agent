import hashlib
from pathlib import Path
import shutil
import subprocess

import pytest

from research_crawler.core.jobs import JobControl
from research_crawler.core.records import Record
from research_crawler.media import concat
from research_crawler.media.manager import MediaError, download, group_segments
from research_crawler.platforms.bilibili import media_candidates
from test_media import asset, media_server, respond, runtime


@pytest.fixture
def clips(tmp_path):
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("Requires existing ffmpeg/ffprobe; never installs tools")
    paths, _, _ = runtime(tmp_path)
    result = []
    for index, color in enumerate(("red", "green", "blue"), 1):
        path = paths.root / "temp" / f"clip-{index}.mp4"
        subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i",
            f"color=c={color}:s=64x64:r=10:d={index / 2}", "-f", "lavfi", "-i",
            f"sine=frequency={index * 300}:duration={index / 2}", "-c:v", "mpeg4", "-c:a", "aac",
            str(path)], check=True, capture_output=True, env=paths.child_environment())
        result.append(path.read_bytes())
    return result


def candidates(url, count=3):
    return media_candidates({}, {"durl": [{"url": f"{url}/{index}"} for index in range(count)]})


@pytest.mark.asyncio
async def test_real_ordered_concat_one_video_source_hashes_packets_duration(tmp_path, media_server, clips):
    url, calls = media_server(lambda handler, calls: respond(handler, clips[int(handler.path[1:])]))
    _, store, runner = runtime(tmp_path)
    source = store.create_job("source", {})
    store.transition(source["id"], "running")
    media = candidates(url)
    record = Record("bili", "video", "fixture", "https://example.com/fixture",
        {"media": [media[2], media[0], media[1]]})
    store.commit_page(source["id"], "items", [record], next_cursor=None, exhausted=True)
    store.transition(source["id"], "complete")
    job = store.create_job("media.download", {"source_job_id": source["id"], "max_files": 4, "network_scope": "any"})
    result = await runner.run(job["id"])
    assert result["status"] == "complete", result
    assert result["summary"]["assets_complete"] == result["summary"]["candidates"] == 1
    assert [call["path"] for call in calls] == ["/0", "/1", "/2"]
    payload = asset(store, job["id"])
    assert payload["provenance"]["content_hash"] == record.content_hash
    assert len(payload["segments"]) == 3
    merged = next(item for item in payload["files"] if item["role"] == "concatenated_video")
    assert [item["sha256"] for item in merged["inputs"]] == [hashlib.sha256(data).hexdigest() for data in clips]
    assert [item["segment_index"] for item in merged["inputs"]] == [1, 2, 3]
    assert hashlib.sha256(Path(merged["path"]).read_bytes()).hexdigest() == merged["sha256"]
    verification = merged["verification"]
    assert {stream["codec_type"] for stream in verification["streams"]} == {"audio", "video"}
    assert verification["duration_seconds"] == pytest.approx(3, abs=.15)
    assert [int(stream["nb_read_packets"]) for stream in verification["streams"]] == verification["expected_packet_counts"]
    assert store.checkpoint(job["id"], "media")["exhausted"]


@pytest.mark.asyncio
async def test_missing_url_preserves_original_sequence_and_never_completes(tmp_path, media_server, clips):
    url, _ = media_server(lambda handler, calls: respond(handler, clips[0]))
    media = media_candidates({}, {"durl": [{"url": url + "/0"}, {}, {"url": url + "/2"}]})
    assert [item["segment_index"] for item in media] == [1, 3]
    assert [item["segment_count"] for item in media] == [3, 3]
    _, store, runner = runtime(tmp_path)
    job = store.create_job("media.download", {"urls": media})
    result = await runner.run(job["id"])
    assert result["status"] == "partial"
    assert result["summary"]["assets_complete"] == 0
    payload = asset(store, job["id"])
    assert payload["reason"] == "segments_incomplete"
    assert all(item["role"] == "video_segment" for item in payload["files"])


def test_versions_and_records_never_mix_and_duplicate_indices_fail():
    media = candidates("https://example.com")
    assets = [{"id": str(index), "candidate": candidate, "provenance": {"record_key": "a", "content_hash": version}}
        for index, (candidate, version) in enumerate(zip(media, ["old", "new", "new"]))]
    grouped = group_segments(assets)
    assert len(grouped) == 2 and all(item["segment_error"] == "segments_incomplete" for item in grouped)
    assets[0]["provenance"]["content_hash"] = "new"
    assets[2]["candidate"]["segment_index"] = 2
    assert group_segments(assets)[0]["segment_error"] == "segments_incomplete"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["cancel", "pause", "process", "file_budget", "byte_budget"])
async def test_assembly_failure_budget_cancel_resume_preserve_originals(tmp_path, media_server, clips, monkeypatch, failure):
    url, calls = media_server(lambda handler, calls: respond(handler, clips[int(handler.path[1:])]))
    paths, store, runner = runtime(tmp_path)
    job = store.create_job("media.download", {"urls": candidates(url), "max_files": 4})
    real_process = concat.process
    stopped = False
    async def interrupt(context, arguments):
        nonlocal stopped
        if not stopped and "-f" in arguments and "concat" in arguments:
            stopped = True
            Path(arguments[-1]).write_bytes(b"unfinished")
            if failure in {"cancel", "pause"}:
                raise JobControl(failure)
            raise MediaError("media_process_failed")
        return await real_process(context, arguments)
    async def limited(context):
        if failure == "file_budget":
            context.params["max_files"] = 3
        if failure == "byte_budget":
            context.params["max_bytes"] = sum(map(len, clips))
        return await download(context)
    if failure in {"cancel", "pause", "process"}:
        monkeypatch.setattr(concat, "process", interrupt)
    else:
        runner.handlers["media.download"] = limited
    result = await runner.run(job["id"])
    assert result["status"] == ({"cancel": "cancelled", "pause": "paused"}.get(failure, "partial")), result
    folder = paths.run(job["id"]) / "media"
    assert len(list(folder.glob("*.mp4"))) == 3
    assert not list(folder.glob("*.concat*mp4")) and not list(folder.glob("*.tmp"))
    assert not store.checkpoint(job["id"], "media")["exhausted"]
    if failure == "cancel":
        return  # Cancellation is terminal under the shared job lifecycle.
    store.transition(job["id"], "pending", expected=result["status"])
    runner.handlers["media.download"] = download
    assert (await runner.run(job["id"]))["status"] == "complete"
    assert len(calls) == 3  # Verified originals reused without network requests.


@pytest.mark.asyncio
async def test_truncated_assembly_and_missing_segment_download_cannot_complete(tmp_path, media_server, clips, monkeypatch):
    missing = True
    def route(handler, calls):
        if missing and handler.path == "/1":
            respond(handler, b"missing", status=404)
        else:
            respond(handler, clips[int(handler.path[1:])])
    url, _ = media_server(route)
    paths, store, runner = runtime(tmp_path)
    job = store.create_job("media.download", {"urls": candidates(url), "retries": 0})
    assert (await runner.run(job["id"]))["status"] == "partial"
    assert asset(store, job["id"])["reason"] == "http_404"
    missing = False
    original = concat.process
    async def truncate(context, arguments):
        if "-f" in arguments and "concat" in arguments:
            Path(arguments[-1]).write_bytes(clips[0])
            return b""
        return await original(context, arguments)
    monkeypatch.setattr(concat, "process", truncate)
    store.transition(job["id"], "pending", expected="partial")
    assert (await runner.run(job["id"]))["status"] == "partial"
    latest = store.observations(job["id"])
    assert any(row["payload"]["reason"] == "concat_packet_count_mismatch" for row in latest)
    assert not list((paths.run(job["id"]) / "media").glob("*.concat*mp4"))
    monkeypatch.setattr(concat, "process", original)
    store.transition(job["id"], "pending", expected="partial")
    assert (await runner.run(job["id"]))["status"] == "complete"
