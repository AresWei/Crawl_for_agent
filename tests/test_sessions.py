from account_fixtures import save_collection_account, managed_login_params
import asyncio
import json
import os
import time

import httpx
import pytest

from research_crawler.core.accounts import AccountStore, ProxyStore
from research_crawler.core.jobs import JobRunner, NeedsLogin
from research_crawler.core.paths import AppPaths
from research_crawler.core.records import Record
from research_crawler.core.sessions import open_http
from research_crawler.core.store import Store


def runtime(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    return paths, store, JobRunner(store, paths)


def cookie(value, domain=".bilibili.com", expires=-1):
    return {"name": "SESSDATA", "value": value, "domain": domain, "path": "/", "expires": expires,
            "httpOnly": True, "secure": True, "sameSite": "Lax"}


def test_selected_domains_expiry_dpapi_and_revoke(tmp_path):
    paths, _, _ = runtime(tmp_path)
    accounts = AccountStore(paths)
    meta = accounts.save("bili", "collector", {"cookies": [cookie("real-secret"), cookie("foreign", ".bilibili.com.evil.test"),
        cookie("expired", ".bilibili.com", time.time()-1)], "origins": [
            {"origin": "https://www.bilibili.com", "localStorage": [{"name": "token", "value": "local-secret"}]},
            {"origin": "https://evil.test", "localStorage": []}]})
    assert meta["cookie_count"] == 1 and meta["status"] == "saved_unverified"
    state = accounts.state("bili", "collector")
    assert len(state["cookies"]) == len(state["origins"]) == 1
    assert state["cookies"][0]["value"] == "real-secret"
    private = (paths.profile("bili", "collector") / "storage_state.private").read_bytes()
    if os.name == "nt":
        assert private.startswith(b"DPAPI1") and b"real-secret" not in private and b"local-secret" not in private
    assert "real-secret" not in json.dumps(accounts.list())
    accounts.revoke("bili", "collector")
    with pytest.raises(NeedsLogin):
        accounts.state("bili", "collector")


@pytest.mark.asyncio
async def test_reused_http_sessions_isolate_named_accounts(tmp_path):
    paths, store, runner = runtime(tmp_path)
    accounts = AccountStore(paths)
    for name in ("alice", "bob"):
        save_collection_account(paths, "bili", name, {"cookies": [cookie(name)], "origins": []})
    received, clients = [], []
    async def respond(request):
        received.append((request.url.host, request.headers.get("cookie", "")))
        return httpx.Response(200, json={"ok": True})
    transport = httpx.MockTransport(respond)
    async def handler(ctx):
        client = await open_http(ctx, platform="bili", account=ctx.params["account"], transport=transport)
        assert await open_http(ctx, platform="bili", account=ctx.params["account"], transport=transport) is client
        clients.append(client)
        await client.get("https://api.bilibili.com/test")
        await client.get("https://unrelated.test/test")
        return {"status": "complete"}
    runner.register("platform.collect", handler)
    for name in ("alice", "bob"):
        result = await runner.run(store.create_job("platform.collect", {"account": name})["id"])
        assert result["status"] == "complete"
    assert received == [("api.bilibili.com", "SESSDATA=alice"), ("unrelated.test", ""),
                        ("api.bilibili.com", "SESSDATA=bob"), ("unrelated.test", "")]
    assert all(client.is_closed for client in clients)


@pytest.mark.asyncio
async def test_shared_budget_preserves_committed_page(tmp_path):
    _, store, runner = runtime(tmp_path)
    async def handler(ctx):
        client = await open_http(ctx, transport=httpx.MockTransport(lambda request: httpx.Response(200, text="data")))
        await client.get("https://example.test/1")
        await ctx.commit_page("items", [Record("fixture", "item", "1", "", {"text": "first"})], next_cursor="2", exhausted=False)
        await client.get("https://example.test/2")
        raise AssertionError("The second request must not run")
    runner.register("test", handler)
    job = store.create_job("test", {"max_requests": 1})
    result = await runner.run(job["id"])
    assert result["status"] == "partial" and result["summary"]["reason"] == "request_budget"
    assert store.checkpoint(job["id"], "items")["cursor"] == "2"
    assert store.counts(job["id"])["records"] == 1


@pytest.mark.asyncio
async def test_cancel_inflight_shared_http_closes_client(tmp_path):
    _, store, runner = runtime(tmp_path)
    entered, clients = asyncio.Event(), []
    async def respond(request):
        entered.set()
        await asyncio.Event().wait()
    async def handler(ctx):
        client = await open_http(ctx, transport=httpx.MockTransport(respond))
        clients.append(client)
        await client.get("https://example.test/slow")
        return {"status": "complete"}
    runner.register("test", handler)
    job = store.create_job("test", {})
    task = asyncio.create_task(runner.run(job["id"]))
    # Setup includes SQLite/filesystem work; only the in-flight cancellation below
    # carries the short response bound (model installation can saturate this disk).
    await asyncio.wait_for(entered.wait(), 30)
    store.request_action(job["id"], "cancel")
    assert (await asyncio.wait_for(task, 2))["status"] == "cancelled"
    assert clients[0].is_closed


def test_proxy_secrets_are_never_listed(tmp_path):
    paths, _, _ = runtime(tmp_path)
    proxy = ProxyStore(paths)
    info = proxy.save("local", "http://user:private-password@127.0.0.1:8080")
    assert info["host"] == "127.0.0.1"
    assert "private-password" not in json.dumps(proxy.list())
    assert proxy.get("local").endswith("@127.0.0.1:8080")
