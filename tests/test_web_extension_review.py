"""Independent regressions for cache-validation failure and job deadlines."""
import asyncio
import time

import httpx
import pytest

from test_web import runtime
from research_crawler.web import runtime as web_runtime


@pytest.mark.asyncio
async def test_empty_validation_body_reacquires_instead_of_failing_job(tmp_path, monkeypatch):
    calls = []
    original_open_http = web_runtime.open_http

    async def respond(request):
        calls.append(request.method)
        if len(calls) == 2:
            return httpx.Response(200, content=b"")
        label = "Original evidence" if len(calls) == 1 else "Updated evidence"
        return httpx.Response(200, text=f"<html><head><title>{label}</title></head><body><p>{label}</p></body></html>")

    async def mocked_http(ctx, **kwargs):
        return await original_open_http(ctx, transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(web_runtime, "open_http", mocked_http)
    _, store, runner = runtime(tmp_path)
    params = {"urls": ["https://fixture.test/page"], "render": "http", "cache_mode": "enabled"}
    first = store.create_job("web.collect", params)
    assert (await runner.run(first["id"]))["status"] == "complete"
    second = store.create_job("web.collect", {**params, "cache_validate": True, "cache_ttl_seconds": 0})
    result = await runner.run(second["id"])
    assert result["status"] == "complete", result
    payload = store.observations(second["id"])[0]["payload"]
    assert payload["title"] == "Updated evidence"
    assert payload["cache"]["status"] == "validation_unknown"
    assert calls == ["GET", "GET", "GET"]


@pytest.mark.asyncio
async def test_real_runner_bounds_slow_cached_validation(tmp_path, monkeypatch):
    original_open_http = web_runtime.open_http
    validation_started = asyncio.Event()
    validation_cancelled = asyncio.Event()

    async def respond(request):
        if request.method == "HEAD":
            validation_started.set()
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                validation_cancelled.set()
                raise
            return httpx.Response(304)
        return httpx.Response(200, headers={"ETag": '"fixture-v1"'},
            text="<html><head><title>Cached evidence</title></head><body>Evidence</body></html>")

    async def mocked_http(ctx, **kwargs):
        return await original_open_http(ctx, transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(web_runtime, "open_http", mocked_http)
    _, store, runner = runtime(tmp_path)
    params = {"urls": ["https://fixture.test/page"], "render": "http", "cache_mode": "enabled"}
    first = store.create_job("web.collect", params)
    assert (await runner.run(first["id"]))["status"] == "complete"
    second = store.create_job("web.collect", {**params, "cache_validate": True, "max_seconds": 1})
    started = time.monotonic()
    result = await runner.run(second["id"])
    assert time.monotonic() - started < 3
    assert validation_started.is_set() and validation_cancelled.is_set()
    assert result["status"] == "partial" and result["summary"]["reason"] == "time_budget"
    checkpoint = store.checkpoint(second["id"], "web")
    assert not checkpoint["exhausted"]
    assert checkpoint["cursor"]["pending"][0]["url"] == params["urls"][0]
    assert store.counts(second["id"])["records"] == 0
