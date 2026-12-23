import asyncio
import hashlib
import io
import json
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.records import Record
from research_crawler.core.store import Store
from research_crawler.media.manager import download


BODY = bytes(range(256)) * 1024


@pytest.fixture
def media_server():
    servers = []

    def start(respond):
        calls = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def handle(self):
                try:
                    super().handle()
                except (ConnectionResetError, BrokenPipeError):
                    pass  # A deliberately cancelled client can reset keep-alive.

            def do_GET(self):
                calls.append({"path": self.path, "range": self.headers.get("Range"), "if_range": self.headers.get("If-Range")})
                respond(self, calls)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=.02), daemon=True)
        thread.start()
        servers.append((server, thread))
        return f"http://127.0.0.1:{server.server_port}", calls

    yield start
    for server, thread in servers:
        server.shutdown()
        server.server_close()
        thread.join(timeout=1)


def respond(handler, body=BODY, *, status=200, headers=None, cut=None):
    handler.send_response(status)
    for key, value in {"Content-Type": "application/octet-stream", "Content-Length": str(len(body)), **(headers or {})}.items():
        handler.send_header(key, value)
    handler.end_headers()
    try:
        handler.wfile.write(body if cut is None else body[:cut])
        handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError):
        return
    if cut is not None:
        handler.connection.shutdown(socket.SHUT_RDWR)
        handler.connection.close()


def runtime(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    runner.register("media.download", download)
    return paths, store, runner


def asset(store, job_id):
    return store.observations(job_id)[-1]["payload"]


@pytest.mark.asyncio
async def test_interrupted_http_response_resumes_only_confirmed_range(tmp_path, media_server):
    def route(handler, calls):
        if len(calls) == 1:
            respond(handler, headers={"ETag": '"first"', "Accept-Ranges": "bytes"}, cut=131072)
        else:
            offset = int(handler.headers["Range"].split("=")[1].split("-")[0])
            respond(handler, BODY[offset:], status=206, headers={"ETag": '"first"', "Content-Range": f"bytes {offset}-{len(BODY)-1}/{len(BODY)}"})
    url, calls = media_server(route)
    paths, store, runner = runtime(tmp_path)
    job = store.create_job("media.download", {"urls": [url + "/video"], "max_bytes": len(BODY), "retries": 1})
    result = await runner.run(job["id"])
    assert result["status"] == "complete"
    assert calls[1]["range"] == "bytes=131072-" and calls[1]["if_range"] == '"first"'
    file = asset(store, job["id"])["files"][0]
    assert file["sha256"] == hashlib.sha256(BODY).hexdigest() and file["size"] == len(BODY)
    assert (paths.run(job["id"]) / "media" / file["filename"]).read_bytes() == BODY
    assert store.checkpoint(job["id"], "media")["exhausted"]


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_range_ignored_or_changed_validator_never_appends_old_representation(tmp_path, media_server, changed):
    replacement = b"replacement" * 30000
    def route(handler, calls):
        if len(calls) == 1:
            respond(handler, headers={"ETag": '"old"', "Accept-Ranges": "bytes"}, cut=131072)
        elif changed and len(calls) == 2:
            offset = int(handler.headers["Range"].split("=")[1].split("-")[0])
            respond(handler, replacement[offset:], status=206,
                headers={"ETag": '"new"', "Content-Range": f"bytes {offset}-{len(replacement)-1}/{len(replacement)}"})
        else:
            respond(handler, replacement, headers={"ETag": '"new"'})
    url, calls = media_server(route)
    paths, store, runner = runtime(tmp_path)
    job = store.create_job("media.download", {"urls": [url], "retries": 2})
    assert (await runner.run(job["id"]))["status"] == "complete"
    file = asset(store, job["id"])["files"][0]
    assert (paths.run(job["id"]) / "media" / file["filename"]).read_bytes() == replacement
    assert calls[1]["range"] == "bytes=131072-"
    if changed:
        assert calls[2]["range"] is None


@pytest.mark.asyncio
async def test_invalid_content_range_preserves_partial_and_retry_uses_shared_checkpoint(tmp_path, media_server):
    valid = False
    def route(handler, calls):
        if len(calls) == 1:
            respond(handler, headers={"ETag": '"same"', "Accept-Ranges": "bytes"}, cut=131072)
        else:
            offset = int(handler.headers["Range"].split("=")[1].split("-")[0])
            start = offset if valid else offset + 1
            respond(handler, BODY[offset:], status=206,
                headers={"ETag": '"same"', "Content-Range": f"bytes {start}-{len(BODY)-1}/{len(BODY)}"})
    url, calls = media_server(route)
    paths, store, runner = runtime(tmp_path)
    job = store.create_job("media.download", {"urls": [url], "retries": 1})
    result = await runner.run(job["id"])
    assert result["status"] == "partial" and not store.checkpoint(job["id"], "media")["exhausted"]
    assert asset(store, job["id"])["media_complete"] is False
    parts = list((paths.run(job["id"]) / "media").glob("*.part"))
    assert len(parts) == 1 and parts[0].read_bytes() == BODY[:131072]
    valid = True
    store.transition(job["id"], "pending", expected="partial")
    assert (await runner.run(job["id"]))["status"] == "complete"
    assert calls[-1]["range"] == "bytes=131072-"
    assert any(row["payload"]["media_complete"] for row in store.observations(job["id"]))


@pytest.mark.asyncio
async def test_no_validator_restarts_instead_of_guessing_resume(tmp_path, media_server):
    def route(handler, calls):
        respond(handler, headers={"Accept-Ranges": "bytes"}, cut=131072 if len(calls) == 1 else None)
    url, calls = media_server(route)
    _, store, runner = runtime(tmp_path)
    job = store.create_job("media.download", {"urls": [url], "retries": 1})
    assert (await runner.run(job["id"]))["status"] == "complete"
    assert calls[1]["range"] is None


@pytest.mark.asyncio
async def test_byte_budget_hash_failure_and_http_failure_never_publish_complete(tmp_path, media_server):
    url, _ = media_server(lambda handler, calls: respond(handler))
    paths, store, runner = runtime(tmp_path)
    limited = store.create_job("media.download", {"urls": [url], "max_bytes": 65536, "retries": 0})
    result = await runner.run(limited["id"])
    assert result["status"] == "partial" and result["summary"]["reason"] == "media_byte_budget"
    assert sum(path.stat().st_size for path in (paths.run(limited["id"]) / "media").glob("*.part")) <= 65536
    assert store.counts(limited["id"])["records"] == 0
    bad_hash = store.create_job("media.download", {"urls": [{"url": url, "sha256": "0" * 64}], "retries": 0})
    assert (await runner.run(bad_hash["id"]))["status"] == "partial"
    assert asset(store, bad_hash["id"])["reason"] == "source_hash_mismatch"
    assert not list((paths.run(bad_hash["id"]) / "media").glob("*.mp4"))
    denied, _ = media_server(lambda handler, calls: respond(handler, b"Denied", status=403))
    failed = store.create_job("media.download", {"urls": [denied], "retries": 0})
    assert (await runner.run(failed["id"]))["status"] == "partial"
    assert store.job(failed["id"])["summary"]["reason"] == "access_denied"
    assert store.counts(failed["id"])["records"] == 0


@pytest.mark.asyncio
async def test_cancellation_keeps_partial_without_complete_record(tmp_path, media_server):
    started = threading.Event()
    def route(handler, calls):
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(BODY)))
        handler.send_header("Content-Type", "video/mp4")
        handler.send_header("ETag", '"slow"')
        handler.send_header("Accept-Ranges", "bytes")
        handler.end_headers()
        try:
            handler.wfile.write(BODY[:65536])
            handler.wfile.flush()
            started.set()
            for offset in range(65536, len(BODY), 8192):
                time.sleep(.05)
                handler.wfile.write(BODY[offset:offset+8192])
                handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
    url, _ = media_server(route)
    paths, store, runner = runtime(tmp_path)
    job = store.create_job("media.download", {"urls": [url]})
    task = asyncio.create_task(runner.run(job["id"]))
    assert await asyncio.to_thread(started.wait, 3)
    await asyncio.sleep(.03)
    store.request_action(job["id"], "cancel")
    result = await task
    assert result["status"] == "cancelled" and store.counts(job["id"])["records"] == 0
    assert not store.checkpoint(job["id"], "media")["exhausted"]
    folder = paths.run(job["id"]) / "media"
    assert list(folder.glob("*.part")) and not list(folder.glob("*.mp4"))


@pytest.mark.asyncio
async def test_cancellation_during_quiet_response_body_is_prompt(tmp_path, media_server):
    started, release = threading.Event(), threading.Event()
    def route(handler, calls):
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(BODY)))
        handler.end_headers()
        started.set()
        release.wait(3)
        try:
            handler.wfile.write(BODY)
        except (BrokenPipeError, ConnectionResetError):
            pass
    url, _ = media_server(route)
    _, store, runner = runtime(tmp_path)
    job = store.create_job("media.download", {"urls": [url], "timeout_seconds": 20})
    task = asyncio.create_task(runner.run(job["id"]))
    assert await asyncio.to_thread(started.wait, 3)
    try:
        store.request_action(job["id"], "cancel")
        result = await asyncio.wait_for(task, 1.5)
        assert result["status"] == "cancelled" and store.counts(job["id"])["records"] == 0
    finally:
        release.set()


@pytest.mark.asyncio
async def test_source_provenance_live_pair_dedup_segments_and_file_budget(tmp_path, media_server):
    from PIL import Image
    image=io.BytesIO(); Image.new('RGB',(16,16),'blue').save(image,format='PNG')
    ffmpeg=shutil.which('ffmpeg')
    if not ffmpeg or not shutil.which('ffprobe'): pytest.skip('Existing local ffmpeg/ffprobe required')
    motion=tmp_path/'motion.mp4'
    subprocess.run([ffmpeg,'-v','error','-y','-f','lavfi','-i','color=c=blue:s=16x16:r=5:d=1',
        '-an','-c:v','mpeg4',str(motion)],check=True,capture_output=True)
    url, calls = media_server(lambda handler, calls: respond(handler,
        image.getvalue() if handler.path == '/still' else motion.read_bytes(),
        headers={'Content-Type':'image/png' if handler.path == '/still' else 'video/mp4'}))
    paths, store, runner = runtime(tmp_path)
    source = store.create_job("source", {})
    store.transition(source["id"], "running")
    record = Record("web", "post", "source", "https://example.com/source", {"media": [
        {"kind": "image", "url": url + "/still"},
        {"kind": "live_photo", "url": url + "/motion", "image_url": url + "/still"}]},
        source_date="2024-01-01", source_date_field="created_at")
    store.commit_page(source["id"], "items", [record], next_cursor=None, exhausted=True)
    store.transition(source["id"], "complete")
    job = store.create_job("media.download", {"source_job_id": source["id"], "record_keys": [record.key], "max_files": 2, "network_scope": "any"})
    result = await runner.run(job["id"])
    assert result["status"] == "complete" and result["summary"]["files"] == 2 and len(calls) == 2
    rows = store.observations(job["id"])
    assert all(row["payload"]["provenance"]["content_hash"] == record.content_hash for row in rows)
    live = next(row["payload"] for row in rows if row["payload"]["media_kind"] == "live_photo")
    assert {file["role"] for file in live["files"]} == {"live_photo", "live_photo_image"}
    selected = store.create_job("media.download", {"record_keys": [record.key], "max_files": 1, "network_scope": "any"})
    assert (await runner.run(selected["id"]))["summary"]["reason"] == "media_file_budget"
    segmented = store.create_job("media.download", {"urls": [{"url": url + "/segment", "kind": "video", "format": "durl", "segment_count": 2}]})
    assert (await runner.run(segmented["id"]))["status"] == "partial"
    assert asset(store, segmented["id"])["reason"] == "segments_incomplete"


@pytest.mark.asyncio
async def test_existing_ffmpeg_mux_real_audio_video_and_packet_integrity(tmp_path, media_server):
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("Existing ffmpeg and ffprobe required; this test never installs them")
    paths, store, runner = runtime(tmp_path)
    video, audio = paths.root / "temp/video.mp4", paths.root / "temp/audio.m4a"
    subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=blue:s=64x64:r=10:d=1",
        "-an", "-c:v", "mpeg4", str(video)], check=True, env=paths.child_environment(), capture_output=True)
    subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
        "-vn", "-c:a", "aac", str(audio)], check=True, env=paths.child_environment(), capture_output=True)
    def route(handler, calls):
        respond(handler, video.read_bytes() if handler.path == "/video" else audio.read_bytes(),
            headers={"Content-Type": "video/mp4" if handler.path == "/video" else "audio/mp4"})
    url, _ = media_server(route)
    job = store.create_job("media.download", {"urls": [{"kind": "video", "url": url + "/video",
        "audio_url": url + "/audio", "format": "dash", "requires_mux": True}], "max_files": 3})
    result = await runner.run(job["id"])
    assert result["status"] == "complete", result
    files = asset(store, job["id"])["files"]
    assert {file["role"] for file in files} == {"video", "audio", "muxed_video"}
    merged = next(file for file in files if file["role"] == "muxed_video")
    assert merged["size"] > 0
    probe = subprocess.run([ffprobe, "-v", "error", "-show_entries", "stream=codec_type", "-of", "json", merged["path"]],
        check=True, capture_output=True, env=paths.child_environment())
    assert {stream["codec_type"] for stream in json.loads(probe.stdout)["streams"]} == {"audio", "video"}


@pytest.mark.asyncio
async def test_backup_fallback_and_corrupt_completed_cache_refetch(tmp_path, media_server):
    def route(handler, calls):
        respond(handler, b"denied" if handler.path == "/bad" else BODY, status=404 if handler.path == "/bad" else 200)
    url, calls = media_server(route)
    paths, store, runner = runtime(tmp_path)
    job = store.create_job("media.download", {"urls": [{"url": url + "/bad", "backups": [url + "/good"],
        "kind": "video", "requires_concat": True}], "retries": 0})
    assert (await runner.run(job["id"]))["status"] == "partial"
    file = asset(store, job["id"])["files"][0]
    (paths.run(job["id"]) / "media" / file["filename"]).write_bytes(b"corrupted")
    store.transition(job["id"], "pending", expected="partial")
    assert (await runner.run(job["id"]))["status"] == "partial"
    assert (paths.run(job["id"]) / "media" / file["filename"]).read_bytes() == BODY
    assert len(calls) == 4
