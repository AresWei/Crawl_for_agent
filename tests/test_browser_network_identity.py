"""Real Chromium against two loopback-only, non-forwarding proxy fixtures."""
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from urllib.parse import urlsplit

import pytest

from research_crawler.core.accounts import ProxyStore
from research_crawler.core.sessions import controlled, open_browser
from research_crawler.web.url_configs import ParamsContext
from test_web import runtime


@pytest.fixture
def local_proxies():
    """Answer the test origin locally; never resolve/forward a remote request."""
    routes = []
    with ExitStack() as cleanup:
        for name in ("fixture_one", "fixture_two"):
            observed = []

            def handler_for(alias, records):
                class Handler(BaseHTTPRequestHandler):
                    def log_message(self, *args):
                        pass

                    def do_CONNECT(self):
                        self.send_error(403, "Fixture does not forward connections")

                    def do_GET(self):
                        parsed = urlsplit(self.path)
                        if parsed.hostname != "proxy-identity.test":
                            self.send_error(403, "Fixture origin only")
                            return
                        records.append({"url": self.path, "user_agent": self.headers.get("User-Agent"),
                                        "cookie": self.headers.get("Cookie"), "proxy": alias})
                        body = ("<html><head><link rel='icon' href='data:,'></head><body>"
                                f"<article><h1>{alias}</h1><p id='ua'></p></article>"
                                "<script>document.querySelector('#ua').textContent=navigator.userAgent;</script>"
                                "</body></html>").encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                return Handler

            server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(name, observed))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            # ExitStack runs these in reverse order.
            cleanup.callback(thread.join)
            cleanup.callback(server.server_close)
            cleanup.callback(server.shutdown)
            routes.append((name, f"http://127.0.0.1:{server.server_port}", observed))
        yield routes


def register_proxies(paths, routes):
    registry = ProxyStore(paths)
    for alias, address, _ in routes:
        registry.save(alias, address)


@pytest.mark.browser
@pytest.mark.asyncio
async def test_shared_job_browser_cache_keeps_proxy_routes_and_ua(tmp_path, local_proxies):
    paths, store, runner = runtime(tmp_path)
    register_proxies(paths, local_proxies)
    sessions = []
    ua = "ResearchCrawlerLocalFixture/1.0"

    async def handler(ctx):
        for index, (alias, _, records) in enumerate(local_proxies):
            scoped = ParamsContext(ctx, {**ctx.params, "proxy_id": alias})
            session = await open_browser(scoped, headers={"User-Agent": ua})
            assert await open_browser(scoped, headers={"User-Agent": ua}) is session
            sessions.append(session)
            url = f"http://proxy-identity.test/direct-{index}"
            await controlled(ctx, session.page.goto(url))
            actual_ua = await session.page.evaluate("navigator.userAgent")
            assert actual_ua == ua
            assert [row for row in records if row["url"] == url] == [
                {"url": url, "user_agent": actual_ua, "cookie": None, "proxy": alias}]
        assert sessions[0].browser is not sessions[1].browser
        assert sessions[0].budget is sessions[1].budget
        return {"status": "complete"}

    runner.register("browser.identity.fixture", handler)
    job = store.create_job("browser.identity.fixture", {"browser_type": "chromium"})
    result = await runner.run(job["id"])
    assert result["status"] == "complete", result
    assert len(sessions) == 2
    assert all(not session.browser.is_connected() for session in sessions)


@pytest.mark.browser
@pytest.mark.asyncio
async def test_web_collect_round_robin_routes_with_per_url_ua(tmp_path, local_proxies):
    paths, store, runner = runtime(tmp_path)
    register_proxies(paths, local_proxies)
    urls = [f"http://proxy-identity.test/page-{index}" for index in range(2)]
    agents = ["ResearchCrawlerLocalFixture/Base", "ResearchCrawlerLocalFixture/Override"]
    job = store.create_job("web.collect", {
        "urls": urls, "max_pages": 2, "browser_type": "chromium", "user_agent": agents[0],
        "proxy_policy": {"names": [route[0] for route in local_proxies], "strategy": "round_robin"},
        "run_configs": [{"url_matcher": "*page-1", "user_agent": agents[1]},
                        {"url_matcher": "*page-0"}],
    })
    result = await runner.run(job["id"])
    assert result["status"] == "complete", result
    rows = store.observations(job["id"])
    assert len(rows) == 2
    by_url = {row["payload"]["final_url"]: row["payload"] for row in rows}
    for index, (alias, _, records) in enumerate(local_proxies):
        matching = [row for row in records if row["url"] == urls[index]]
        assert matching and all(row["user_agent"] == agents[index] for row in matching)
        assert all(row["cookie"] is None for row in records)
        assert not any(row["url"] == urls[1-index] for row in records)
        # The page writes navigator.userAgent; this is independently captured
        # as visible content, rather than inferred from configuration metadata.
        assert agents[index] in by_url[urls[index]]["markdown"]
        assert alias in by_url[urls[index]]["markdown"]
