import asyncio

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.records import Record
from research_crawler.core.store import ResultsChanged, Store
from research_crawler.service import create_app


def test_api_auth_real_job_persistence_and_export(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)

    async def collect(context):
        await context.commit_page("fixture", [Record("fixture", "page", "1", "https://example.org", {"title": "Title", "text": "Evidence"})], next_cursor=None, exhausted=True)
        return {"status": "complete"}

    runner.register("fixture", collect)
    app = create_app(tmp_path, runner_override=runner)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/api/jobs").status_code == 401
        token = (tmp_path / "state" / "api-token").read_text()
        headers = {"x-research-token": token}
        assert client.post("/api/jobs", headers={**headers, "origin": "https://unrelated.invalid"}, json={"kind": "fixture"}).status_code == 403
        assert client.post("/api/jobs", headers=headers, json={"kind": "not-implemented"}).status_code == 422
        submitted = client.post("/api/jobs", headers=headers, json={"kind": "fixture", "params": {}})
        assert submitted.status_code == 202
        job_id = submitted.json()["id"]
        # TestClient runs its loop concurrently; bounded polling checks actual persisted output.
        import time
        for _ in range(100):
            response = client.get(f"/api/jobs/{job_id}", headers=headers).json()
            if response["job"]["status"] != "running" and response["job"]["status"] != "pending":
                break
            time.sleep(.01)
        assert response["job"]["status"] == "complete"
        assert response["records"][0]["payload"]["text"] == "Evidence"
        exported = client.get(f"/api/jobs/{job_id}/export/json", headers=headers)
        assert exported.status_code == 200
        assert exported.json()["records"][0]["native_id"] == "1"
        assert client.get("/").status_code == 200


def test_artifact_export_requires_auth_and_task_owned_path(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    outside = tmp_path / "private.txt"
    outside.write_text("not an artifact")
    async def collect(context):
        saved = paths.run(context.job_id) / "result.bin"
        saved.write_bytes(b"verified artifact")
        await context.commit_page("artifacts", [
            Record("fixture", "media_asset", "inside", "", {"files": [{"path": str(saved)}]}),
            Record("fixture", "media_asset", "outside", "", {"files": [{"path": str(outside)}]})], next_cursor=None, exhausted=True)
        return {"status": "complete"}
    runner.register("fixture", collect)
    job = store.create_job("fixture", {})
    asyncio.run(runner.run(job["id"]))
    with TestClient(create_app(tmp_path, runner_override=runner), base_url="http://127.0.0.1") as client:
        headers = {"x-research-token": (tmp_path / "state/api-token").read_text()}
        rows = {row["native_id"]: row for row in store.observations(job["id"])}
        url = f"/api/jobs/{job['id']}/files/{rows['inside']['record_key']}/0"
        assert client.get(url).status_code == 401
        assert client.get(url, headers=headers).content == b"verified artifact"
        outside_url = f"/api/jobs/{job['id']}/files/{rows['outside']['record_key']}/0"
        assert client.get(outside_url, headers=headers).status_code == 404


def test_workbench_reads_are_bounded_and_actions_use_observed_versions(tmp_path):
    paths = AppPaths.discover(tmp_path)
    store = Store(paths.database)
    runner = JobRunner(store, paths)

    async def should_not_start(context):
        pytest.fail("A stale source must be rejected before launching a job")

    runner.register("export.records", should_not_start)
    source = store.create_job("platform.discover", {"platform": "tieba", "max_items": 60})["id"]
    store.transition(source, "running")
    directory = paths.run(source)
    directory.mkdir(parents=True)
    original, updated = directory / "first.png", directory / "second.png"
    original.write_bytes(b"first")
    updated.write_bytes(b"second")
    topics = [Record("tieba", "topic", str(rank), "https://example.test/topic", {"text": "x" * 16384},
                     coverage={"rank_at_observation": rank}) for rank in range(55, 0, -1)]
    first = Record("fixture", "media_asset", "image", "", {"files": [{"path": str(original)}]},
                   observed_at="2026-11-01T10:00:00+00:00")
    checkpoint = store.commit_page(source, "results", [*topics, first], next_cursor=1, exhausted=False)

    with TestClient(create_app(tmp_path, runner_override=runner), base_url="http://127.0.0.1") as client:
        base = f"/api/jobs/{source}"
        headers = {"x-research-token": (tmp_path / "state/api-token").read_text()}
        summary = client.get("/api/jobs?view=summary", headers=headers).json()["jobs"][0]
        assert summary["id"] == source
        assert not {"params", "summary", "error"} & summary.keys()
        progress = client.get(base + "?view=progress", headers=headers)
        assert len(progress.content) < 2000
        data = progress.json()
        assert "records" not in data and "events" not in data
        assert data["counts"] == {"records": 56, "versions": 56}
        assert data["resume_limits"]["max_items"]["current"] == 60
        revision = data["records_revision"]
        page = client.get(base + "/records", headers=headers).json()
        assert page["total"] == 56
        assert [row["coverage"]["rank_at_observation"] for row in page["records"]] == list(range(1, 21))
        assert "media.ocr" in page["available_actions"]
        page_two = client.get(base + "/records?offset=20", headers=headers).json()
        assert [row["coverage"]["rank_at_observation"] for row in page_two["records"]] == list(range(21, 41))
        assert client.get(base + "/records?limit=51", headers=headers).status_code == 422

        store.request_action(source, "pause")
        checkpoint = store.commit_page(source, "results", [], next_cursor=2, exhausted=False,
                                       expected_revision=checkpoint["revision"])
        assert store.requested_action(source) == "pause"
        assert client.get(base + "?view=progress", headers=headers).json()["records_revision"] == revision
        second = Record("fixture", "media_asset", "image", "", {"files": [{"path": str(updated)}]},
                        observed_at="2026-11-02T10:00:00+00:00")
        store.commit_page(source, "results", [second], next_cursor=None, exhausted=True,
                          expected_revision=checkpoint["revision"])
        assert client.get(base + "/export/json", headers=headers, params={"records_revision": revision}).status_code == 409
        stale = client.post("/api/jobs", headers=headers, json={
            "kind": "export.records", "params": {"source_job_id": source, "source_records_revision": revision}})
        assert stale.status_code == 409
        assert [job["id"] for job in store.jobs()] == [source]
        current = client.get(base + "?view=progress", headers=headers).json()["records_revision"]
        result = client.get(base + "/export/json", headers=headers, params={"records_revision": current}).json()
        assert len(result["records"]) == 57
        file_url = base + f"/files/{first.key}/0"
        assert client.get(file_url, headers=headers).content == b"second"
        assert client.get(file_url, headers=headers, params={"content_hash": first.content_hash}).content == b"first"
        with pytest.raises(ResultsChanged):
            store.observations(source, revision=revision)


@pytest.mark.asyncio
async def test_submit_and_resume_share_two_worker_limit(tmp_path):
    paths = AppPaths.discover(tmp_path)
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    release = asyncio.Event()

    async def occupy(context):
        await release.wait()
        return {"status": "complete"}

    runner.register("fixture", occupy)
    resumable = store.create_job("fixture", {})["id"]
    store.transition(resumable, "running")
    store.transition(resumable, "paused")
    app = create_app(tmp_path, runner_override=runner)
    headers = {"x-research-token": (tmp_path / "state/api-token").read_text()}
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1", headers=headers) as client:
            replies = await asyncio.gather(
                client.post("/api/jobs", json={"kind": "fixture"}),
                client.post("/api/jobs", json={"kind": "fixture"}),
                client.post(f"/api/jobs/{resumable}/resume"),
            )
            codes = [reply.status_code for reply in replies]
            assert codes.count(429) == 1
            assert all(code in {200, 202, 429} for code in codes)
            assert sum(job["status"] in {"pending", "running"} for job in store.jobs()) == 2
            release.set()


def test_web_api_accepts_raw_and_local_sources(tmp_path):
    import time
    source = tmp_path / 'source.html'
    source.write_text('<h1>Local evidence</h1><p>Persist this source.</p>', encoding='utf-8')
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        headers = {'x-research-token': (tmp_path / 'state/api-token').read_text()}
        for params in ({'raw_html':'<h1>Raw evidence</h1><p>Preserve this text.</p>','mode':'http'},
                       {'local_files':[str(source)],'mode':'http'}):
            response = client.post('/api/jobs', headers=headers, json={'kind':'web.collect','params':params})
            assert response.status_code == 202, response.text
            job_id = response.json()['id']
            for _ in range(200):
                result = client.get('/api/jobs/'+job_id, headers=headers).json()
                if result['job']['status'] not in {'running','pending'}:
                    break
                time.sleep(.02)
            assert result['job']['status'] == 'complete', result['job']
            assert result['counts']['records'] == 1
        for params in ({'local_files':['relative.html']}, {'urls':['ftp://example.test/x']}, {'raw_html':17}):
            assert client.post('/api/jobs', headers=headers, json={'kind':'web.collect','params':params}).status_code == 422

def test_root_cookiebridge_keeps_admin_auth_and_extension_boundary(tmp_path):
    with TestClient(create_app(tmp_path),base_url='http://127.0.0.1',client=('127.0.0.1',54321)) as client:
        assert client.get('/api/bridge/status').status_code==401
        headers={'x-research-token':(tmp_path/'state/api-token').read_text()}
        assert client.get('/api/bridge/status',headers=headers).status_code==200
        origin='chrome-extension://'+'a'*32
        response=client.post('/bridge/v1/pair',headers={'origin':origin},json={'code':'invalid'})
        assert response.status_code in {400,401,404}
        assert response.headers.get('access-control-allow-origin')==origin
        assert client.post('/bridge/v1/pair',headers={'origin':'https://example.test'},json={'code':'invalid'}).status_code==403
