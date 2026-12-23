"""Protocol/DPAPI fixtures only. These tests never read actual browser cookies."""
import json
import os
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from research_crawler.adapters.cookiebridge import register_routes
from research_crawler.core.accounts import AccountStore
from research_crawler.core.cookiebridge import BridgeError, CookieBridge
from research_crawler.core.paths import AppPaths

ORIGIN = "chrome-extension://" + "a" * 32
OTHER = "chrome-extension://" + "b" * 32
SITE = "www.bilibili.com"


@pytest.fixture
def setup(tmp_path):
    if os.name != "nt":
        pytest.skip("Real DPAPI integration requires Windows")
    paths = AppPaths(tmp_path)
    paths.initialize()
    accounts = AccountStore(paths)
    accounts.create("bili", "fixture")
    return paths, accounts, CookieBridge(accounts)


def cookie(**changes):
    return {"name": "fixture_session", "value": "synthetic-cookie-secret-only", "domain": ".bilibili.com",
            "path": "/", "expires": -1, "secure": True, "httpOnly": True, "sameSite": "Lax", **changes}


def paired(bridge):
    pending = bridge.create("bili", "fixture")
    return bridge.pair(pending["code"], ORIGIN), pending


def test_one_shot_origin_bound_dpapi_no_secret_metadata(setup):
    paths, accounts, bridge = setup
    grant, pending = paired(bridge)
    with pytest.raises(BridgeError):
        bridge.pair(pending["code"], ORIGIN)
    with pytest.raises(BridgeError):
        bridge.accept(grant["token"], OTHER, {"site": SITE, "cookies": [cookie()]})
    result = bridge.accept(grant["token"], ORIGIN, {"site": SITE, "cookies": [cookie()]})
    assert result["session_validity"] == "saved_unverified"
    assert accounts.state("bili", "fixture")["cookies"][0]["value"] == cookie()["value"]
    private = paths.profile("bili", "fixture") / "storage_state.private"
    assert private.read_bytes().startswith(b"DPAPI1\n")
    assert cookie()["value"].encode() not in private.read_bytes()
    assert cookie()["value"] not in json.dumps(result)
    assert grant["token"] not in json.dumps(bridge.status())
    assert pending["code"] not in json.dumps(bridge.status())
    with pytest.raises(BridgeError):
        bridge.accept(grant["token"], ORIGIN, {"site": SITE, "cookies": [cookie()]})


@pytest.mark.parametrize("changes", [
    {"domain": ".evilbilibili.com"}, {"domain": ".com"}, {"domain": "api.bilibili.com"},
    {"domain": "bilibili.com"}, {"domain": ".bilibili.com.evil.test"}, {"path": "/private"},
    {"partitionKey": "https://example.com"}, {"expires": 100}, {"expires": float("nan")},
    {"name": "__Host-session"}, {"value": "unsafe\r\ntext"}, {"sameSite": "None", "secure": False},
])
def test_whole_batch_rejected_without_partial_save(setup, changes):
    paths, accounts, bridge = setup
    grant, _ = paired(bridge)
    with pytest.raises(BridgeError):
        bridge.accept(grant["token"], ORIGIN, {"site": SITE, "cookies": [cookie(), cookie(**changes)]})
    assert not (paths.profile("bili", "fixture") / "storage_state.private").exists()
    assert bridge.authorize(grant["token"], ORIGIN)["status"] == "paired"


def test_expiry_revocation_and_restart_drop_capabilities(setup):
    paths, accounts, bridge = setup
    now = [1000]
    bridge.clock = lambda: now[0]
    pending = bridge.create("bili", "fixture")
    now[0] += 121
    with pytest.raises(BridgeError):
        bridge.pair(pending["code"], ORIGIN)
    grant, _ = paired(bridge)
    bridge.revoke(grant["id"])
    with pytest.raises(BridgeError):
        bridge.authorize(grant["token"], ORIGIN)
    grant, _ = paired(bridge)
    bridge.revoke_account("bili", "fixture")
    with pytest.raises(BridgeError):
        bridge.authorize(grant["token"], ORIGIN)
    grant, _ = paired(bridge)
    with pytest.raises(BridgeError):
        CookieBridge(accounts).authorize(grant["token"], ORIGIN)
    now[0] += 601
    with pytest.raises(BridgeError):
        bridge.authorize(grant["token"], ORIGIN)


@pytest.mark.asyncio
async def test_http_boundary_scoped_fixture(setup):
    paths, accounts, bridge = setup
    app = FastAPI()
    register_routes(app, paths)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8946") as client:
        created = await client.post("/api/bridge/pairings", json={"platform": "bili", "account": "fixture"})
        assert created.status_code == 201
        code = created.json()["code"]
        for origin in ["https://evil.test", "null", "chrome-extension://invalid", ""]:
            denied = await client.post("/bridge/v1/pair", json={"code": code}, headers={"Origin": origin})
            assert denied.status_code == 403
        preflight = await client.options("/bridge/v1/pair", headers={"Origin": ORIGIN})
        assert preflight.status_code == 204
        assert preflight.headers["access-control-allow-origin"] == ORIGIN
        grant = (await client.post("/bridge/v1/pair", json={"code": code}, headers={"Origin": ORIGIN})).json()
        headers = {"Origin": ORIGIN, "X-Bridge-Token": grant["token"]}
        oversized = await client.post("/bridge/v1/import", content=b"x" * 1048577, headers={**headers, "Content-Type": "application/json"})
        assert oversized.status_code == 413
        malformed = await client.post("/bridge/v1/import", json={"site": SITE, "cookies": [cookie(value="SENSITIVE", name=None)]}, headers=headers)
        assert malformed.status_code == 422
        assert "SENSITIVE" not in malformed.text
        imported = await client.post("/bridge/v1/import", json={"site": SITE, "cookies": [cookie()]}, headers=headers)
        assert imported.status_code == 200
        assert cookie()["value"] not in imported.text
    remote = httpx.ASGITransport(app=app, client=("192.0.2.1", 12345))
    async with httpx.AsyncClient(transport=remote, base_url="http://127.0.0.1:8946") as client:
        response = await client.options("/bridge/v1/pair", headers={"Origin": ORIGIN})
        assert response.status_code == 403


def test_extension_has_no_background_scraping_or_global_host_access():
    root = Path(__file__).resolve().parents[1] / "bridge-extension"
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 3
    assert not any(key in manifest for key in ("background", "content_scripts", "externally_connectable"))
    assert manifest["host_permissions"] == ["http://127.0.0.1/*"]
    assert "<all_urls>" not in manifest["optional_host_permissions"]
    assert "https://*/*" not in manifest["optional_host_permissions"]
