"""Explicit platform budget extension through the actual API/store/CLI stack."""
from account_fixtures import save_collection_account, managed_login_params
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
import sys
import threading
import time

from fastapi.testclient import TestClient
import httpx
import pytest

from research_crawler import cli, service
from research_crawler.core.accounts import AccountStore
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.store import StateConflict, Store, platform_resume_limits
from research_crawler.platforms import discovery_tieba


def fixture_runtime(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    calls = []
    def response(request):
        calls.append(request)
        return httpx.Response(200, json={"errno": 0, "data": {"timestamp": 1700000000000,
            "bang_topic": {"topic_list": [{"topic_id": n, "topic_name": f"Topic {n}",
                "create_time": 1600000000} for n in (1, 2, 3)]}}})
    runner.register("platform.discover", lambda ctx: discovery_tieba.collect(ctx,
        transport=httpx.MockTransport(response), interval=0))
    return paths, store, runner, calls


def wait_job(store, identity):
    for _ in range(200):
        job = store.job(identity)
        if job["status"] not in {"pending", "running"}:
            return job
        time.sleep(.01)
    pytest.fail("Local fixture did not settle")


def stopped(store, kind="platform.discover", params=None, status="partial"):
    job = store.create_job(kind, params or {"platform": "tieba", "max_items": 1})
    store.transition(job["id"], "running")
    store.transition(job["id"], status)
    return job["id"]


def test_api_extension_resumes_original_snapshot_without_refetch(tmp_path):
    paths, store, runner, calls = fixture_runtime(tmp_path)
    save_collection_account(paths, "tieba", "selected", {"cookies": [{"name": "fixture_session",
        "value": "synthetic-only", "domain": "tieba.baidu.com", "path": "/"}]}, domains=["tieba.baidu.com"])
    params = {"platform": "tieba", "mode": "hot", "max_records": 1,
              "account": "selected", "proxy_id": None, "max_requests": 1}
    job = store.create_job("platform.discover", params)["id"]
    assert asyncio.run(runner.run(job))["status"] == "partial"
    first = store.observations(job)[0]
    snapshot = store.checkpoint(job, discovery_tieba.STREAM)["cursor"]["snapshot"]
    with TestClient(service.create_app(tmp_path, runner_override=runner), base_url="http://127.0.0.1") as client:
        headers = {"x-research-token": (paths.root / "state/api-token").read_text()}
        details = client.get(f"/api/jobs/{job}", headers=headers).json()
        assert details["resume_limits"]["max_items"] == {"current": 1, "minimum": 2, "maximum": 1000, "can_increase": True}
        assert client.post(f"/api/jobs/{job}/resume", headers=headers).status_code == 200
        assert wait_job(store, job)["status"] == "partial" and len(calls) == 1
        response = client.post(f"/api/jobs/{job}/resume", headers=headers, json={"max_items": 3})
        assert response.status_code == 200, response.text
        result = wait_job(store, job)
        assert result["status"] == "complete" and len(calls) == 1
        assert result["params"] == dict(params, _collection_identity_version=1, max_items=3, max_records=3)
        assert store.checkpoint(job, discovery_tieba.STREAM)["cursor"]["snapshot"] == snapshot
        records = store.observations(job)
        assert len(records) == 3 and first in records
        assert all(row["coverage"]["evidence"] == first["coverage"]["evidence"] for row in records)
        assert client.get(f"/api/jobs/{job}", headers=headers).json()["resume_limits"]["max_items"]["can_increase"] is False
        events = [event for event in store.events(job) if event["type"] == "budget_extended"]
        assert len(events) == 1


def test_api_rejects_invalid_changes_and_active_terminal_states(tmp_path):
    paths, store, runner, calls = fixture_runtime(tmp_path)
    job = stopped(store, params={"platform": "tieba", "max_items": 20})
    initial = store.job(job)
    with TestClient(service.create_app(tmp_path, runner_override=runner), base_url="http://127.0.0.1") as client:
        headers = {"x-research-token": (paths.root / "state/api-token").read_text()}
        for body in ({"max_items": True}, {"max_items": "30"}, {"max_items": 30.0}, {"max_items": None},
                     {"max_items": 0}, {"max_items": 1001}, {"max_items": 20}, {"max_items": 19},
                     {"max_items": 30, "account": "changed"}, {"params": {"max_items": 30}}):
            assert client.post(f"/api/jobs/{job}/resume", headers=headers, json=body).status_code == 422
            assert store.job(job) == initial
        for state in ("running", "pending", "complete", "cancelled"):
            identity = store.create_job("platform.discover", {"platform": "tieba", "max_items": 1})["id"]
            if state != "pending":
                store.transition(identity, "running")
                if state != "running":
                    store.transition(identity, state)
            assert client.post(f"/api/jobs/{identity}/resume", headers=headers, json={"max_items": 3}).status_code == 409
        assert calls == []


def test_legacy_pending_and_nonplatform_resume_remain_supported(tmp_path):
    paths, store, runner, calls = fixture_runtime(tmp_path)
    async def ordinary(ctx):
        return {"status": "complete"}
    runner.register("ordinary", ordinary)
    job = stopped(store, kind="ordinary")
    with TestClient(service.create_app(tmp_path, runner_override=runner), base_url="http://127.0.0.1") as client:
        headers = {"x-research-token": (paths.root / "state/api-token").read_text()}
        assert client.get(f"/api/jobs/{job}", headers=headers).json()["resume_limits"] is None
        assert client.post(f"/api/jobs/{job}/resume", headers=headers, json={"max_items": 4}).status_code == 422
        assert client.post(f"/api/jobs/{job}/resume", headers=headers).status_code == 200
        assert wait_job(store, job)["status"] == "complete"
        pending = store.create_job("ordinary", {})["id"]
        assert client.post(f"/api/jobs/{pending}/resume", headers=headers, json={}).status_code == 200
        assert wait_job(store, pending)["status"] == "complete"


def test_alias_defaults_and_stopped_states_share_one_limit_contract(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    cases = [("platform.collect", {"platform": "xhs", "max_posts": 5, "max_records": 5}, 5, 6),
             ("platform.collect", {"platform": "bili"}, 20, 21),
             ("platform.discover", {"platform": "stackexchange"}, 100, 101),
             ("platform.discover", {"platform": "tieba", "max_records": 2}, 2, 3),
             ("platform.collect", {"platform": "dy", "max_items": 3, "max_posts": 5}, 5, 6)]
    for state, (kind, params, old, new) in zip(("partial", "failed", "paused", "interrupted", "auth_required"), cases):
        job = stopped(store, kind, params, state)
        assert platform_resume_limits(store.job(job))["max_items"]["current"] == old
        result = store.resume_job(job, max_items=new)
        assert result["status"] == "pending" and result["params"]["max_items"] == new
        if kind == "platform.collect":
            assert result["params"]["max_posts"] == new
        if "max_records" in params:
            assert result["params"]["max_records"] == new


def test_atomic_rollback_and_competing_resume_claims(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    job = stopped(store)
    before = store.job(job)
    with store.connection() as db:
        db.executescript("CREATE TRIGGER reject_resume BEFORE INSERT ON events WHEN NEW.type='state' BEGIN SELECT RAISE(ABORT,'fixture'); END;")
    with pytest.raises(sqlite3.IntegrityError):
        store.resume_job(job, max_items=3)
    assert store.job(job) == before
    assert not any(event["type"] == "budget_extended" for event in store.events(job))
    with store.connection() as db:
        db.execute("DROP TRIGGER reject_resume")
    gate = threading.Barrier(2)
    def resume():
        gate.wait()
        try:
            return store.resume_job(job, max_items=3, expected_status="partial")["status"]
        except StateConflict:
            return "conflict"
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: resume(), range(2)))
    assert sorted(results) == ["conflict", "pending"]
    assert store.job(job)["params"]["max_items"] == 3


def test_cli_resume_explicit_limit_runs_same_snapshot(tmp_path, monkeypatch, capsys):
    paths, store, runner, calls = fixture_runtime(tmp_path)
    job = store.create_job("platform.discover", {"platform": "tieba", "max_items": 1})["id"]
    assert asyncio.run(runner.run(job))["status"] == "partial"
    monkeypatch.setattr(service, "build_runner", lambda *_: (runner, {}))
    monkeypatch.setattr(sys, "argv", ["research-crawler", "--home", str(tmp_path), "resume", job, "--max-items", "3"])
    cli.main()
    result = json.loads(capsys.readouterr().out)
    assert result["job"]["status"] == "complete" and result["counts"]["records"] == 3
    assert len(calls) == 1
