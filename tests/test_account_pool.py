"""Bounded real-loopback and lifecycle fixtures; no platform accounts/network."""
from account_fixtures import save_collection_account, managed_login_params
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from research_crawler.adapters import platforms
from research_crawler.core.account_pool import AccountPoolStore, PoolIdentityChanged, pooled_identity
from research_crawler.core.accounts import AccountStore, ProxyStore
from research_crawler.core.jobs import JobRunner, NeedsLogin
from research_crawler.core.paths import AppPaths
from research_crawler.core.records import Record
from research_crawler.core.sessions import open_http
from research_crawler.core.store import Store, StateConflict


@pytest.fixture
def proxies():
    seen = []
    servers = []
    for alias in ("proxy_a", "proxy_b"):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append({"proxy": self.server.alias, "url": self.path, "cookie": self.headers.get("Cookie", "")})
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.alias = alias
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        servers.append((server, thread))
    yield seen, {server.alias: f"http://127.0.0.1:{server.server_port}" for server, _ in servers}
    for server, thread in servers:
        server.shutdown()
        server.server_close()
        thread.join(2)


def setup(tmp_path, endpoints=None):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    accounts = AccountStore(paths)
    for alias in ("a", "b"):
        save_collection_account(paths, "bili", alias, {"cookies": [{"name": "fixture_session", "value": "secret_" + alias,
            "domain": ".bilibili.com", "path": "/", "expires": -1}], "origins": []})
        ProxyStore(paths).save("proxy_" + alias, (endpoints or {}).get("proxy_" + alias, "http://127.0.0.1:" + ("7001" if alias == "a" else "7002")))
    pool = AccountPoolStore(paths, store)
    pool.save("research", "bili", [{"account": "a", "proxy_id": "proxy_a"}, {"account": "b", "proxy_id": "proxy_b"}])
    return paths, store, pool


def test_management_binding_cas_and_scope(tmp_path):
    paths, store, pool = setup(tmp_path)
    current = pool.get("research")
    assert len(current["members"]) == 2 and current["strategy"] == "round_robin_idle_pairs"
    paused = pool.set_member_state("research", "a", "paused", expected_revision=current["revision"])
    assert paused["members"][0]["state"] == "paused"
    with pytest.raises(StateConflict):
        pool.set_member_state("research", "a", "enabled", expected_revision=current["revision"])
    with pytest.raises(ValueError):
        pool.save("conflicting", "bili", [{"account": "a", "proxy_id": "proxy_b"}])
    with pytest.raises(ValueError):
        pool.save("bad", "bili", [{"account": "a", "proxy_id": "proxy_a", "password": "secret"}])
    changed = pool.save("research", "bili", [{"account": "a", "proxy_id": "proxy_a"}], expected_revision=paused["revision"])
    assert len(changed["members"]) == 1
    assert "secret" not in json.dumps(pool.list())


@pytest.mark.asyncio
async def test_real_platform_dispatch_routes_pairs_and_resume_without_repeating_page(tmp_path, proxies, monkeypatch):
    seen, endpoints = proxies
    paths, store, pool = setup(tmp_path, endpoints)
    async def collect(context, **_):
        checkpoint = await context.checkpoint("fixture_pages")
        cursor = checkpoint["cursor"] if checkpoint else 0
        http = await open_http(context, platform="bili", account=context.params["account"])
        response = await http.get(f"http://www.bilibili.com/fixture/{cursor}")
        assert response.json()["ok"]
        cursor += 1
        done = context.params.get("max_items", 1) >= 2
        summary = {"status": "complete" if done else "partial", "coverage_complete": done}
        await context.commit_page("fixture_pages", [Record("bili", "fixture", str(cursor), str(response.url), {"page": cursor})],
            next_cursor=cursor, exhausted=done, expected_revision=checkpoint["revision"] if checkpoint else 0,
            metadata={"summary": summary})
        return summary
    monkeypatch.setattr(platforms, "module_for", lambda _: SimpleNamespace(CAPABILITIES={"modes": ["detail"]}, collect=collect))
    runner = JobRunner(store, paths)
    platforms.register(runner)
    first = store.create_job("platform.collect", {"platform": "bili", "account_pool": "research", "max_items": 1})
    initial = await runner.run(first["id"])
    assert initial["status"] == "partial" and initial["summary"]["account_pool"]["account"] == "a"
    assert pool.get("research")["members"][0]["health"] == "partial"
    other = store.create_job("platform.collect", {"platform": "bili", "account_pool": "research", "max_items": 2})
    assert (await runner.run(other["id"]))["summary"]["account_pool"]["account"] == "b"
    store.resume_job(first["id"], max_items=2)
    resumed = await runner.run(first["id"])
    assert resumed["status"] == "complete" and resumed["summary"]["account_pool"]["account"] == "a"
    assert [(x["proxy"], x["cookie"], x["url"].rsplit("/", 1)[-1]) for x in seen] == [
        ("proxy_a", "fixture_session=secret_a", "0"), ("proxy_b", "fixture_session=secret_b", "0"),
        ("proxy_a", "fixture_session=secret_a", "1")]
    assert len(store.observations(first["id"])) == 2
    assert store.job(first["id"])["params"]["account_pool"] == "research"
    assert "account" not in store.job(first["id"])["params"]
    with store.connection() as db:
        public = " ".join(row[0] for row in db.execute("SELECT data_json FROM events"))
        public += " ".join(row[0] for row in db.execute("SELECT metadata_json FROM checkpoints"))
    assert "secret_a" not in public and "secret_b" not in public


@pytest.mark.asyncio
async def test_idle_selection_is_exclusive_and_waiter_can_cancel(tmp_path):
    paths, store, pool = setup(tmp_path)
    runner = JobRunner(store, paths)
    entered = asyncio.Queue()
    release = asyncio.Event()
    async def collect(context):
        async with pooled_identity(context, "bili") as receipt:
            await entered.put(receipt["account"])
            await release.wait()
            return {"account": receipt["account"]}
    runner.register("platform.collect", collect)
    jobs = [store.create_job("platform.collect", {"account_pool": "research"}) for _ in range(3)]
    active = [asyncio.create_task(runner.run(job["id"])) for job in jobs[:2]]
    assert {await asyncio.wait_for(entered.get(), 3), await asyncio.wait_for(entered.get(), 3)} == {"a", "b"}
    waiting = asyncio.create_task(runner.run(jobs[2]["id"]))
    await asyncio.sleep(.15)
    assert entered.empty()
    store.request_action(jobs[2]["id"], "cancel")
    assert (await asyncio.wait_for(waiting, 3))["status"] == "cancelled"
    release.set()
    assert all(result["status"] == "complete" for result in await asyncio.gather(*active))
    final = store.create_job("platform.collect", {"account_pool": "research"})
    assert (await runner.run(final["id"]))["summary"]["account"] == "a"
    assert all(not row["active_jobs"] for row in pool.get("research")["members"])


@pytest.mark.asyncio
async def test_mutable_registry_cannot_switch_running_http_identity_and_resume_fails_closed(tmp_path, proxies):
    seen, endpoints = proxies
    paths, store, pool = setup(tmp_path, endpoints)
    async def collect(context):
        async with pooled_identity(context, "bili"):
            first = await open_http(context, platform="bili", account=context.params["account"])
            await first.get("http://www.bilibili.com/before")
            AccountStore(paths).save("bili", "a", {"cookies": [{"name": "fixture_session", "value": "changed_secret",
                "domain": ".bilibili.com", "path": "/", "expires": -1}], "origins": []})
            ProxyStore(paths).save("proxy_a", endpoints["proxy_b"])
            second = await open_http(context, platform="bili", account=context.params["account"], headers={"X-Second": "yes"})
            assert second is not first
            await second.get("http://www.bilibili.com/after")
            context._pool_outcome = "partial"
            return {"status": "partial"}
    runner = JobRunner(store, paths)
    runner.register("platform.collect", collect)
    job = store.create_job("platform.collect", {"account_pool": "research"})
    initial = await runner.run(job["id"])
    assert initial["status"] == "partial" and initial["summary"]["reason"] == "collection_session_not_approved"
    assert [(x["proxy"], x["cookie"]) for x in seen] == [("proxy_a", "fixture_session=secret_a")]
    store.resume_job(job["id"])
    rejected = await runner.run(job["id"])
    assert rejected["status"] == "partial" and rejected["summary"]["reason"] == "collection_session_not_approved"
    assert len(seen) == 1
    assert store.checkpoint(job["id"], "account_pool_identity")["cursor"]["account"] == "a"


@pytest.mark.asyncio
async def test_login_failure_keeps_pinned_pair_and_requires_user_attention(tmp_path, monkeypatch):
    paths, store, pool = setup(tmp_path)
    calls = []
    async def collect(context, **_):
        calls.append(context.params["account"])
        raise NeedsLogin("bili", context.params["account"])
    monkeypatch.setattr(platforms, "module_for", lambda _: SimpleNamespace(CAPABILITIES={"modes": ["detail"]}, collect=collect))
    runner = JobRunner(store, paths)
    platforms.register(runner)
    job = store.create_job("platform.collect", {"platform": "bili", "account_pool": "research"})
    result = await runner.run(job["id"])
    assert result["status"] == "auth_required" and calls == ["a"]
    member = pool.get("research")["members"][0]
    assert member["state"] == "attention" and member["health"] == "auth_required"
    store.resume_job(job["id"])
    assert (await runner.run(job["id"]))["status"] == "auth_required"
    assert calls == ["a"]
    assert store.checkpoint(job["id"], "account_pool_identity")["cursor"]["account"] == "a"


@pytest.mark.asyncio
async def test_expired_saved_state_stops_before_assignment_until_explicit_member_pause(tmp_path, monkeypatch):
    paths, store, pool = setup(tmp_path)
    AccountStore(paths).record_validation("bili", "a", {"state": "auth_required", "reason_code": "expired_fixture"},
        expected_revision=AccountStore(paths).validation_revision("bili", "a"))
    calls = []
    async def collect(context, **_):
        calls.append(context.params["account"])
        return {"status": "complete"}
    monkeypatch.setattr(platforms, "module_for", lambda _: SimpleNamespace(CAPABILITIES={"modes": ["detail"]}, collect=collect))
    runner = JobRunner(store, paths)
    platforms.register(runner)
    job = store.create_job("platform.collect", {"platform": "bili", "account_pool": "research"})
    first = await runner.run(job["id"])
    assert first["status"] == "partial" and first["summary"]["reason"] == "collection_session_not_approved"
    assert calls == []
    assert pool.get("research")["members"][0]["state"] == "enabled"
    store.resume_job(job["id"])
    resumed = await runner.run(job["id"])
    assert resumed["status"] == "partial" and resumed["summary"]["reason"] == "collection_session_not_approved"
    assert calls == []
    assert store.checkpoint(job["id"], "account_pool_identity") is None
    # Only an explicit operator edit excludes the unusable candidate. No
    # credentials or selected identity are tried as an automatic fallback.
    current = pool.get("research")
    pool.set_member_state("research", "a", "paused", expected_revision=current["revision"])
    next_job = store.create_job("platform.collect", {"platform": "bili", "account_pool": "research"})
    assert (await runner.run(next_job["id"]))["status"] == "complete"
    assert calls == ["b"]
    assert store.checkpoint(job["id"], "account_pool_identity") is None
