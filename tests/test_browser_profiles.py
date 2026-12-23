"""Actual isolated Chromium jobs, Windows OS lock and lifecycle boundaries."""
import asyncio
from contextlib import AsyncExitStack
from http.server import BaseHTTPRequestHandler
import json
import hashlib
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from helpers.loopback import loopback_server
from research_crawler.core.browser_profiles import BrowserProfileStore, ProfileBusy, SessionPageRegistry
from research_crawler.core.collection_identity import CollectionIdentityDenied
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.sessions import open_browser
from research_crawler.core.store import Store


@pytest.fixture
def local_site():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            if self.path == "/file":
                body = b"persistent-profile-download" * 2000
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", 'attachment; filename="fixture.bin"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = b"<html><title>Profile fixture</title><body>owned local page</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    with loopback_server(Handler) as server:
        yield f"http://127.0.0.1:{server.server_port}"


def environment(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    return paths, store, JobRunner(store, paths)


@pytest.mark.browser
@pytest.mark.asyncio
async def test_real_jobs_reject_profiles_and_owned_storage_isolates_closes_and_expires(tmp_path, local_site):
    paths, jobs, runner = environment(tmp_path)
    profiles = BrowserProfileStore(paths)
    retained = []
    now = [0]
    async def handler(ctx):
        session = await open_browser(ctx, context_options={"locale": "zh-CN"})
        retained.append(session)
        assert await session.page.evaluate("navigator.language") == "zh-CN"
        await session.page.goto(local_site)
        if ctx.params.get("write"):
            await session.page.evaluate("""async () => {
                localStorage.setItem('fixture', 'saved');
                sessionStorage.setItem('transient', 'one-job');
                document.cookie='fixture=local-only; Max-Age=3600; SameSite=Lax';
                await new Promise((resolve,reject)=>{const r=indexedDB.open('fixture',1);
                    r.onupgradeneeded=()=>r.result.createObjectStore('values');
                    r.onerror=()=>reject(r.error); r.onsuccess=()=>{const db=r.result;
                        const tx=db.transaction('values','readwrite');
                        tx.objectStore('values').put('saved','key');
                        tx.oncomplete=()=>{db.close();resolve()};};});
            }""")
        else:
            expected = ctx.params.get("expected")
            assert await session.page.evaluate("localStorage.getItem('fixture')") == expected
            assert await session.page.evaluate("sessionStorage.getItem('transient')") is None
            assert await session.page.evaluate("document.cookie.includes('fixture=local-only')") == bool(expected)
            assert await session.page.evaluate("indexedDB.databases().then(items => items.map(item => item.name))") == []
        registry = SessionPageRegistry(10, clock=lambda: now[0])
        await registry.put("one", session.page)
        now[0] += 9
        assert await registry.get("one") is session.page
        now[0] += 11
        assert await registry.get("one") is None
        assert session.page.is_closed()
        another = await session.context.new_page()
        await registry.put("two", another)
        await registry.close()
        assert another.is_closed()
        return {"status": "complete"}
    runner.register("fixture.profile", handler)
    for alias in ("alpha", "beta"):
        job = jobs.create_job("fixture.profile", {"browser_profile": alias})["id"]
        result = await runner.run(job)
        assert result["status"] == "partial"
        assert result["summary"] == {"reason": "existing_browser_identity_unverified", "coverage_complete": False}
        assert retained == []
    # Without borrowed profile state, each job gets a fresh owned context.
    for params in ({"write": True}, {"expected": None}):
        job = jobs.create_job("fixture.profile", params)["id"]
        result = await runner.run(job)
        assert result["status"] == "complete", result
        assert retained[-1].page.is_closed()
        assert not retained[-1].browser.is_connected()
    metadata = profiles.list_profiles()
    assert metadata == []
    assert "local-only" not in json.dumps(metadata)


def test_cross_process_lock_owner_shrink_expiry(tmp_path, monkeypatch):
    paths, _, _ = environment(tmp_path)
    profiles = BrowserProfileStore(paths)
    child_environment = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    with profiles.acquire("alpha", platform="web", account="alice", job_id="fixture") as data:
        default = data / "Default"
        default.mkdir()
        (default / "Cookies").write_text("fixture-only")
        (default / "Cache").mkdir()
        (default / "Cache" / "entry").write_bytes(b"cache")
        script = "from research_crawler.core.browser_profiles import BrowserProfileStore, ProfileBusy; from research_crawler.core.paths import AppPaths; import sys\ns=BrowserProfileStore(AppPaths.discover(sys.argv[1]))\ntry:\n with s.acquire('alpha',account='alice'): pass\nexcept ProfileBusy: sys.exit(23)"
        result = subprocess.run([sys.executable, "-c", script, str(paths.root)], capture_output=True,
                                env=child_environment)
        assert result.returncode == 23, result.stderr.decode()
        assert profiles.list_profiles()[0]["busy"]
        with pytest.raises(ProfileBusy):
            profiles.shrink("alpha", dry_run=False)
    result = subprocess.run([sys.executable, "-c", script, str(paths.root)], capture_output=True,
                            env=child_environment)
    assert result.returncode == 0, result.stderr.decode()
    with pytest.raises(ValueError, match="different"):
        with profiles.acquire("alpha", account="bob"):
            pass
    preview = profiles.shrink("alpha")
    assert preview["bytes_freed"] == 0 and preview["bytes_removable"] == 5
    assert (default / "Cache").exists()
    assert profiles.shrink("alpha", dry_run=False)["bytes_freed"] == 5
    assert (default / "Cookies").read_text() == "fixture-only"
    import research_crawler.core.browser_profiles as module
    actual = module.time.time()
    monkeypatch.setattr(module.time, "time", lambda: actual + 100)
    assert profiles.expire(50)["removed"] == ["alpha"]
    assert not profiles.delete("alpha")


def test_profile_paths_reject_external_and_junctions(tmp_path):
    paths, _, _ = environment(tmp_path)
    profiles = BrowserProfileStore(paths)
    for name in ("../outside", "F:/Users/Chrome", "alpha/Default", "CON", "alpha."):
        with pytest.raises(ValueError):
            with profiles.acquire(name):
                pass
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "keep"
    sentinel.write_text("keep")
    link = profiles.base / "linked"
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
    try:
        with pytest.raises(ValueError, match="links or junctions"):
            profiles.delete("linked")
        assert sentinel.read_text() == "keep"
    finally:
        os.rmdir(link) if os.name == "nt" else link.unlink()


@pytest.mark.asyncio
async def test_profile_rejects_identity_and_launch_overrides(tmp_path):
    paths, store, _ = environment(tmp_path)
    async with AsyncExitStack() as resources:
        ctx = SimpleNamespace(paths=paths, store=store, resources=resources, params={"browser_profile": "alpha"}, job_id="fixture")
        for kwargs in ({"storage_state": {}}, {"require_account": True}, {"launch_args": ["--profile-directory=../../outside"]}):
            with pytest.raises(CollectionIdentityDenied) as denied:
                await open_browser(ctx, **kwargs)
            assert denied.value.reason == "existing_browser_identity_unverified"
        ctx.params["cdp_url"] = "http://127.0.0.1:9222"
        with pytest.raises(CollectionIdentityDenied) as denied:
            await open_browser(ctx)
        assert denied.value.reason == "existing_browser_identity_unverified"
    assert not (paths.root / "state/browser-profiles/alpha").exists()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_owned_download_hash_budget_and_cancel_cleanup(tmp_path, local_site):
    paths, jobs, runner = environment(tmp_path)
    retained = []
    async def handler(ctx):
        session = await open_browser(ctx, accept_downloads=True)
        retained.append(session)
        await session.page.goto(local_site)
        async with session.page.expect_download():
            await session.page.evaluate("url=>{const a=document.createElement('a');a.href=url;document.body.append(a);a.click()}", local_site + "/file")
        receipts = await session.downloads.settle(session.page)
        assert len(receipts) == 1 and receipts[0]["status"] == "complete"
        body = b"persistent-profile-download" * 2000
        assert receipts[0]["sha256"] == hashlib.sha256(body).hexdigest()
        assert Path(receipts[0]["path"]).read_bytes() == body
        assert len(body) <= session.budget.bytes < len(body) + 5000
        jobs.request_action(ctx.job_id, "cancel")
        await ctx.check_control()
    runner.register("fixture.download-profile", handler)
    job = jobs.create_job("fixture.download-profile", {})["id"]
    result = await runner.run(job)
    assert result["status"] == "cancelled", result
    session = retained[0]
    assert session.downloads.closed and session.downloads.monitor.done()
    assert not session.downloads.temporary.exists() and not session.browser.is_connected()
    with BrowserProfileStore(paths).acquire("downloads"):
        pass


@pytest.mark.browser
@pytest.mark.asyncio
async def test_web_runtime_session_ttl_expires_js_only_page(tmp_path, local_site):
    from research_crawler.web.runtime import WebSession
    paths, jobs, runner = environment(tmp_path)
    async def handler(ctx):
        web = WebSession(ctx)
        now = [0]
        web.session_pages.clock = lambda: now[0]
        await web.browse(local_site)
        original = await web.session_pages.get("one")
        assert original is not None
        ctx.params["js_only"] = True
        now[0] += 9
        await web.browse(local_site)
        assert await web.session_pages.get("one") is original
        now[0] += 11
        with pytest.raises(ValueError, match="existing session"):
            await web.browse(local_site)
        assert original.is_closed()
        ctx.params["js_only"] = False
        await web.browse(local_site)
        assert await web.session_pages.get("one") is not original
        return {"status": "complete"}
    runner.register("fixture.ttl", handler)
    job = jobs.create_job("fixture.ttl", {"session_id": "one", "session_ttl_seconds": 10})["id"]
    result = await runner.run(job)
    assert result["status"] == "complete", result
