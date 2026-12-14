"""No-network proof of platform JSON options reaching the shared transport."""
from types import SimpleNamespace

import httpx
import pytest

from research_crawler.adapters import platforms
from research_crawler.core import sessions
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.store import Store
from research_crawler.platforms.weibo._shared import Client


@pytest.mark.asyncio
async def test_interval_and_tls_are_job_scoped_and_reach_runtime(tmp_path, monkeypatch):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    transports, observed = [], []
    def transport_factory(**options):
        transports.append(options["verify"])
        return httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True}))
    monkeypatch.setattr(sessions.httpx, "AsyncHTTPTransport", transport_factory)
    async def collect(context, *, transport, interval):
        http = await sessions.open_http(context, platform="bili")
        client = Client(http, context, "bili", interval=interval)
        response = await client.request("GET", "https://api.bilibili.com/fixture-only")
        assert response.json() == {"ok": True}
        observed.append(client.interval)
        if "verify_ssl" in context.params:
            # An explicitly verified client remains distinct from the task's
            # explicitly unverified one, rather than mutating global TLS state.
            verified = await sessions.open_http(context, platform="bili", verify=True)
            assert verified is not http
        return {"status": "complete"}
    monkeypatch.setattr(platforms, "module_for", lambda _: SimpleNamespace(CAPABILITIES={"modes": ["detail"]}, collect=collect))
    runner.register("platform.collect", platforms.collect)
    for params in ({"platform": "bili", "interval": 2.5, "verify_ssl": False}, {"platform": "bili"}):
        job = store.create_job("platform.collect", params)
        assert (await runner.run(job["id"]))["status"] == "complete"
    assert observed == [2.5, 1.0]
    assert transports == [False, True, True]


@pytest.mark.asyncio
async def test_invalid_platform_options_fail_before_factory_or_network(tmp_path, monkeypatch):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    monkeypatch.setattr(platforms, "module_for", lambda _: pytest.fail("factory called with invalid parameters"))
    runner.register("platform.collect", platforms.collect)
    for options in ({"interval": True}, {"interval": "2"}, {"interval": -1}, {"interval": 61}, {"verify_ssl": "false"}):
        job = store.create_job("platform.collect", {"platform": "bili", **options})
        result = await runner.run(job["id"])
        assert result["status"] == "failed" and result["error"]["type"] == "ValueError"
