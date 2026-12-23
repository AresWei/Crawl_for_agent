"""Synthetic local identity tests; no platform/browser or real account access."""
import json
import os
from contextlib import AsyncExitStack
from types import SimpleNamespace

import pytest

from research_crawler.core.accounts import AccountStore, ProxyStore
from research_crawler.core.collection_identity import (
    CollectionIdentityDenied, bind_collection_identity, bind_media_source,
    require_collection_account, STREAM,
)
from research_crawler.core.cookiebridge import CookieBridge
from research_crawler.core.jobs import JobContext
from research_crawler.adapters.accounts import LoginManager
from research_crawler.core.account_pool import AccountPoolStore, pooled_identity
from research_crawler.core.records import Record
from test_sessions import runtime, cookie


def approved(paths, name="collector", value="synthetic-secret"):
    return AccountStore(paths).save("bili", name,
        {"cookies": [cookie(value)], "origins": []}, collection_only=True)


def context(paths, store, params=None, kind="platform.collect"):
    params = {"_collection_identity_version": 1, **(params or {})}
    job = store.create_job(kind, params)
    store.transition(job["id"], "running")
    return JobContext(job["id"], params, store, paths, AsyncExitStack())


@pytest.mark.parametrize("name", ["main", "MAIN", "Main"])
def test_reserved_target_rejected_without_state_read(tmp_path, name):
    paths, _, _ = runtime(tmp_path)
    accounts = AccountStore(paths)
    with pytest.raises(CollectionIdentityDenied, match="采集身份"):
        accounts.create("bili", name)
    with pytest.raises(CollectionIdentityDenied):
        CookieBridge(accounts).create("bili", name)
    assert not paths.profile("bili", name).exists()


@pytest.mark.skipif(os.name != "nt", reason="CookieBridge stores sessions only with Windows DPAPI")
def test_save_replace_and_bridge_never_retain_old_permission(tmp_path):
    paths, _, _ = runtime(tmp_path)
    accounts = AccountStore(paths)
    approved(paths)
    assert require_collection_account(paths, "bili", "collector")["collection_allowed"]
    bridge = CookieBridge(accounts)
    pair = bridge.create("bili", "collector")
    origin = "chrome-extension://" + "a" * 32
    token = bridge.pair(pair["code"], origin)["token"]
    bridge.accept(token, origin, {"site": "www.bilibili.com", "cookies": [cookie("bridge-secret")]})
    assert accounts.info("bili", "collector")["collection_allowed"] is False
    with pytest.raises(CollectionIdentityDenied):
        require_collection_account(paths, "bili", "collector")
    assert "bridge-secret" not in json.dumps(accounts.list())


@pytest.mark.asyncio
async def test_identity_is_safe_durable_and_changed_proxy_stops(tmp_path):
    paths, store, _ = runtime(tmp_path)
    approved(paths)
    proxies = ProxyStore(paths)
    proxies.save("route", "http://fixture-user:fixture-password@127.0.0.1:1234")
    ctx = context(paths, store, {"account": "collector", "proxy_id": "route"})
    first = await bind_collection_identity(ctx, "bili", "collector")
    again = JobContext(ctx.job_id, dict(ctx.params), store, paths, AsyncExitStack())
    assert await bind_collection_identity(again, "bili", "collector") == first
    saved = json.dumps(store.checkpoint(ctx.job_id, STREAM))
    assert all(secret not in saved for secret in ("synthetic-secret", "fixture-password", "127.0.0.1"))
    proxies.save("route", "http://127.0.0.1:4321")
    with pytest.raises(CollectionIdentityDenied) as error:
        await bind_collection_identity(again, "bili", "collector")
    assert error.value.reason == "collection_identity_changed"


@pytest.mark.asyncio
async def test_replaced_session_and_legacy_authenticated_restore_stop(tmp_path):
    paths, store, _ = runtime(tmp_path)
    approved(paths)
    ctx = context(paths, store, {"account": "collector"})
    await bind_collection_identity(ctx, "bili", "collector")
    approved(paths, value="replacement-secret")
    with pytest.raises(CollectionIdentityDenied):
        await bind_collection_identity(ctx, "bili", "collector")
    old = context(paths, store, {"account": "collector"})
    with store.connection() as db:
        db.execute("UPDATE jobs SET params_json=? WHERE id=?", (json.dumps({"account": "collector"}), old.job_id))
    with pytest.raises(CollectionIdentityDenied) as error:
        await bind_collection_identity(old, "bili", "collector")
    assert error.value.reason == "legacy_authenticated_task_unbound"
    anon = context(paths, store)
    with store.connection() as db:
        db.execute("UPDATE jobs SET params_json='{}' WHERE id=?", (anon.job_id,))
    assert (await bind_collection_identity(anon, "bili", None))["account"] is None


@pytest.mark.asyncio
async def test_media_inherits_account_route_and_refuses_overrides_and_revision_changes(tmp_path):
    paths, store, _ = runtime(tmp_path)
    approved(paths)
    ProxyStore(paths).save("route", "http://127.0.0.1:1234")
    source = context(paths, store, {"account": "collector", "proxy_id": "route", "platform": "bili"})
    original = await bind_collection_identity(source, "bili", "collector")
    child = context(paths, store, {"source_job_id": source.job_id}, "media.download")
    assert (await bind_media_source(child))["bili"] == original
    assert child.params["accounts"] == {"bili": "collector"}
    assert child.params["proxy_id"] == "route"
    override = context(paths, store, {"source_job_id": source.job_id, "proxy_id": None}, "media.download")
    with pytest.raises(CollectionIdentityDenied):
        await bind_media_source(override)
    approved(paths, value="changed")
    fresh = context(paths, store, {"source_job_id": source.job_id}, "media.download")
    with pytest.raises(CollectionIdentityDenied):
        await bind_media_source(fresh)


@pytest.mark.asyncio
async def test_media_rejects_unbound_authenticated_source_preserves_legacy_anonymous(tmp_path):
    paths, store, _ = runtime(tmp_path)
    source = context(paths, store, {"account": "collector", "platform": "bili"})
    child = context(paths, store, {"source_job_id": source.job_id}, "media.download")
    with pytest.raises(CollectionIdentityDenied):
        await bind_media_source(child)
    anonymous = context(paths, store, {"platform": "bili"})
    child2 = context(paths, store, {"source_job_id": anonymous.job_id}, "media.download")
    assert (await bind_media_source(child2))["bili"]["account"] is None


@pytest.mark.asyncio
async def test_login_requires_optin_and_uses_empty_browser_then_approves_saved_revision(tmp_path, monkeypatch):
    paths, store, _ = runtime(tmp_path)
    manager = LoginManager()
    observed = []
    async def open_fixture(ctx, **kwargs):
        observed.append(kwargs)
        assert ctx._managed_collection_login is True
        async def navigate(*args, **kw): manager.confirm(ctx.job_id)
        async def state(): return {"cookies": [cookie("new-login", ".reddit.com")], "origins": []}
        return SimpleNamespace(page=SimpleNamespace(goto=navigate), context=SimpleNamespace(storage_state=state))
    monkeypatch.setattr("research_crawler.adapters.accounts.open_browser", open_fixture)
    denied = context(paths, store, {"platform": "reddit", "account": "collector"}, "account.login")
    with pytest.raises(CollectionIdentityDenied):
        await manager.login(denied)
    assert observed == []
    ctx = context(paths, store, {"platform": "reddit", "account": "collector", "collection_only": True}, "account.login")
    await manager.login(ctx)
    assert observed[0]["account"] is None
    assert observed[0]["storage_state"] == {"cookies": [], "origins": []}
    info = AccountStore(paths).info("reddit", "collector")
    assert info["collection_allowed"]
    assert info["collection_approval"]["session_revision"] == info["session_revision"]
    assert ctx._managed_collection_login is False


@pytest.mark.asyncio
async def test_pool_uses_approved_snapshot_and_revocation_stops_reuse(tmp_path):
    paths, store, _ = runtime(tmp_path)
    approved(paths)
    ProxyStore(paths).save("route", "http://127.0.0.1:1234")
    pools = AccountPoolStore(paths, store)
    pools.save("dedicated", "bili", [{"account": "collector", "proxy_id": "route"}])
    ctx = context(paths, store, {"account_pool": "dedicated"})
    async with ctx.resources:
        async with pooled_identity(ctx, "bili"):
            assert ctx._collection_identity_snapshots["bili"]["session_revision"] == ctx._pool_identity["session_revision"]
            AccountStore(paths).revoke("bili", "collector")
            with pytest.raises(CollectionIdentityDenied):
                await bind_collection_identity(ctx, "bili", "collector")


@pytest.mark.asyncio
async def test_legacy_anonymous_record_platform_and_ambiguous_source_identities(tmp_path):
    paths, store, _ = runtime(tmp_path)
    anon = context(paths, store)
    record = Record("bili", "post", "local-fixture", "https://example.invalid/post", {"media": []})
    await anon.commit_page("posts", [record], next_cursor=None, exhausted=True)
    child = context(paths, store, {"source_job_id": anon.job_id}, "media.download")
    assert set(await bind_media_source(child)) == {"bili"}
    assert child._media_bound_source_ids == {anon.job_id}
    approved(paths, name="a")
    approved(paths, name="b")
    selected_keys = []
    for name in ("a", "b"):
        parent = context(paths, store, {"account": name, "platform": "bili"})
        await bind_collection_identity(parent, "bili", name)
        item = Record("bili", "post", name, "https://example.invalid/" + name, {})
        selected_keys.append(item.key)
        await parent.commit_page("posts", [item], next_cursor=None, exhausted=True)
    ambiguous = context(paths, store, {"record_keys": selected_keys}, "media.download")
    with pytest.raises(CollectionIdentityDenied) as error:
        await bind_media_source(ambiguous)
    assert error.value.reason == "media_source_identity_ambiguous"
