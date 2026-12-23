"""Independent concurrent-admission and managed-worker budget regressions."""
import asyncio
from contextlib import AsyncExitStack
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace

import pytest

from helpers.loopback import loopback_server
from research_crawler.core.browser_profiles import BrowserProfileStore
from research_crawler.core.paths import AppPaths
from research_crawler.core.sessions import open_browser
from research_crawler.core.collection_identity import CollectionIdentityDenied
from test_content_viewport import context


async def check():
    return None


async def test_concurrent_profile_open_is_rejected_without_acquiring_lock(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    async with AsyncExitStack() as resources:
        ctx = SimpleNamespace(paths=paths, resources=resources, params={"browser_profile": "concurrent"},
                              job_id="concurrent", check_control=check)
        results = await asyncio.gather(open_browser(ctx), open_browser(ctx), return_exceptions=True)
        assert all(isinstance(item, CollectionIdentityDenied) for item in results), repr(results)
        assert [item.reason for item in results] == ["existing_browser_identity_unverified"] * 2
    assert BrowserProfileStore(paths).list_profiles() == []
    with BrowserProfileStore(paths).acquire("concurrent"):
        pass


@pytest.mark.browser
async def test_concurrent_owned_open_reuses_one_context_and_closes(tmp_path):
    async with AsyncExitStack() as resources:
        ctx = context(tmp_path, resources)
        results = await asyncio.gather(open_browser(ctx), open_browser(ctx))
        assert results[0] is results[1]
        browser = results[0].browser
    assert not browser.is_connected()


@pytest.fixture
def worker_site():
    requests = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            requests.append(self.path)
            if self.path == "/sw.js":
                body = (b"self.addEventListener('install',e=>self.skipWaiting());"
                        b"self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));"
                        b"self.addEventListener('message',e=>e.waitUntil(fetch('/worker-transfer')"
                        b".then(()=>e.ports[0].postMessage('sent')).catch(()=>e.ports[0].postMessage('blocked'))));")
                mime = "application/javascript"
            else:
                body, mime = b"<body>worker budget fixture</body>", "text/html"
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    with loopback_server(Handler) as server:
        yield f"http://127.0.0.1:{server.server_port}", requests


@pytest.mark.browser
async def test_owned_context_cannot_spawn_unbudgeted_service_worker(tmp_path, worker_site):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    url, requests = worker_site
    async with AsyncExitStack() as resources:
        ctx = context(tmp_path, resources)
        session = await open_browser(ctx)
        await session.page.goto(url)
        # Attempt registration, rather than just asserting an implementation
        # option: an owned context must not admit an unbudgeted worker.
        registered = await session.page.evaluate("""async () => {
            return await Promise.race([
                navigator.serviceWorker.register('/sw.js').then(async()=>{
                    await navigator.serviceWorker.ready;
                    while(!navigator.serviceWorker.controller) await new Promise(r=>setTimeout(r,10));
                    return true;
                }).catch(()=>false), new Promise(r=>setTimeout(()=>r(false),3000))]);
        }""")
        # Owned contexts block service workers before they can escape route budgets.
        assert registered is False
        assert "/sw.js" not in requests
        assert "/worker-transfer" not in requests, (requests, session.budget.requests, session.budget.bytes)
