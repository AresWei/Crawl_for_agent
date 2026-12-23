"""Schema-based synthetic fixtures, NOT replay of the original live response."""
import json

import httpx
import pytest

from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.store import Store
from research_crawler.platforms import discovery_tieba as tieba


def body():
    return {"errno": 0, "errmsg": "success", "data": {"timestamp": 1793999150835,
        "bang_topic": {"topic_list": [{"topic_id": number, "topic_name": f"Topic {number}",
            "create_time": 1793941623, "idx_num": number + 9, "discuss_num": 2285070,
            "content_num": 0, "tag": 2, "abstract": "Original topic abstract",
            "topic_url": f"https://tieba.baidu.com/hottopic/browse/hottopic?topic_id={number}&amp;topic_name=example",
            "topic_pic": "https://tiebapic.baidu.com/example.jpg"} for number in (1, 2, 3)]}}}


def setup(tmp_path, responder, **params):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    runner.register("fixture", lambda ctx: tieba.collect(ctx, transport=httpx.MockTransport(responder), interval=0))
    job = store.create_job("fixture", {"platform": "tieba", **params})
    return runner, store, job["id"]


@pytest.mark.asyncio
async def test_cap_resume_fixed_snapshot_and_new_job_refresh(tmp_path):
    requests = []
    def respond(request):
        requests.append(str(request.url))
        data = body()
        data["data"]["bang_topic"]["topic_list"][0]["topic_name"] = f"Acquisition {len(requests)}"
        return httpx.Response(200, json=data, headers={"Set-Cookie": "secret=do-not-store"})
    runner, store, job = setup(tmp_path, respond, max_items=1, max_requests=1, mode="feed")
    first = await runner.run(job)
    assert first["status"] == "partial" and first["summary"]["feed_alias_of"] == "hot"
    original = store.observations(job)[0]
    assert original["kind"] == "topic" and original["source_date"] is None
    assert original["source_date_field"] is None
    assert original["payload"]["raw_topic"]["create_time"] == 1793941623
    assert original["coverage"]["rank_at_observation"] == 1
    assert original["coverage"]["provider_rank_raw"] == 10
    assert "secret" not in json.dumps(store.checkpoint(job, tieba.STREAM))
    # Unchanged cap makes no progress and no network request.
    store.transition(job, "pending")
    assert (await runner.run(job))["status"] == "partial"
    original_handler = runner.handlers["fixture"]
    async def expanded(ctx):
        ctx.params["max_items"] = 3
        return await original_handler(ctx)
    runner.handlers["fixture"] = expanded
    store.transition(job, "pending")
    resumed = await runner.run(job)
    assert resumed["status"] == "complete" and len(requests) == 1
    assert resumed["summary"]["snapshot_reused"] and not resumed["summary"]["network_acquired_this_run"]
    rows = store.observations(job)
    assert len(rows) == 3
    assert all(row["observed_at"] == original["observed_at"] for row in rows)
    assert all(row["coverage"]["evidence"] == original["coverage"]["evidence"] for row in rows)
    newer = store.create_job("fixture", {"platform": "tieba"})
    assert (await runner.run(newer["id"]))["status"] == "complete"
    assert len(requests) == 2
    refreshed = next(row for row in store.observations(newer["id"]) if row["native_id"] == "1")
    assert refreshed["payload"]["title"] == "Acquisition 2"


@pytest.mark.asyncio
@pytest.mark.parametrize("status,expected,reason", [(403, "partial", "access_denied"), (429, "partial", "rate_limited"), (401, "partial", "login_required")])
async def test_access_denial_never_retries_or_becomes_empty_success(tmp_path, status, expected, reason):
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(status, text="denied")
    runner, store, job = setup(tmp_path, respond)
    result = await runner.run(job)
    assert result["status"] == expected and len(calls) == 1
    assert not store.observations(job)
    assert result["summary"]["reason"] == reason
    assert result['summary']['access_pause']['http_status'] == status
    assert result['summary']['coverage_complete'] is False


@pytest.mark.asyncio
async def test_snapshot_and_network_byte_limits_preserve_no_partial_schema(tmp_path):
    data = body()
    data["data"]["bang_topic"]["topic_list"][0]["abstract"] = "x" * 5000
    class BodyStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield json.dumps(data).encode()
    for name, params, reason in [("snapshot", {"max_snapshot_bytes": 1024}, "snapshot_byte_limit"),
                                 ("network", {"max_network_bytes": 1024}, "network_byte_budget")]:
        runner, store, job = setup(tmp_path / name, lambda r: httpx.Response(200, stream=BodyStream(),
            headers={"Content-Type": "application/json"}), **params)
        result = await runner.run(job)
        assert result["status"] == "partial" and result["summary"]["reason"] == reason
        assert not store.observations(job) and not store.checkpoint(job, tieba.STREAM)


@pytest.mark.asyncio
async def test_invalid_schema_does_not_commit_and_empty_list_is_snapshot_complete(tmp_path):
    for name, data, expected in [("missing", {"errno": 0, "data": {}}, "partial"),
                                 ("empty", {"errno": 0, "data": {"bang_topic": {"topic_list": []}}}, "complete")]:
        runner, store, job = setup(tmp_path / name, lambda r: httpx.Response(200, json=data))
        result = await runner.run(job)
        assert result["status"] == expected and not store.observations(job)
        if expected == "partial":
            assert result["summary"]["reason"] == "invalid_source_schema"


@pytest.mark.asyncio
async def test_pause_after_atomic_snapshot_commit_then_resume_without_network(tmp_path):
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(200, json=body())
    runner, store, job = setup(tmp_path, respond, max_items=1)
    commit = store.commit_page
    def pause_commit(*args, **kwargs):
        result = commit(*args, **kwargs)
        if args[1] == tieba.STREAM:
            store.request_action(job, "pause")
        return result
    store.commit_page = pause_commit
    assert (await runner.run(job))["status"] == "paused"
    assert store.checkpoint(job, tieba.STREAM)["cursor"]["offset"] == 1
    store.commit_page = commit
    original_handler = runner.handlers["fixture"]
    async def expanded(ctx):
        ctx.params["max_items"] = 3
        return await original_handler(ctx)
    runner.handlers["fixture"] = expanded
    store.transition(job, "pending")
    assert (await runner.run(job))["status"] == "complete" and len(calls) == 1


@pytest.mark.asyncio
async def test_cancel_before_network(tmp_path):
    runner, store, job = setup(tmp_path, lambda r: pytest.fail("network after cancellation"))
    original = runner.handlers["fixture"]
    async def cancelled(ctx):
        store.request_action(job, "cancel")
        return await original(ctx)
    runner.handlers["fixture"] = cancelled
    assert (await runner.run(job))["status"] == "cancelled"
    assert not store.checkpoint(job, tieba.STREAM)


def test_detail_url_uses_validated_source_link_without_guessing():
    topic = body()["data"]["bang_topic"]["topic_list"][0]
    snapshot = {"provider_timestamp_raw": None, "evidence": {"observed_at": "2026-11-06T21:05:50Z"}}
    record = tieba._record(topic, 1, snapshot)
    assert record.url.endswith("?topic_id=1&topic_name=example")
    assert not record.coverage["detail_url_unverified"]
    for invalid in ("", "https://example.com/hottopic/browse/hottopic?topic_id=1",
                    "https://tieba.baidu.com/hottopic/browse/hottopic?topic_id=2"):
        record = tieba._record(dict(topic, topic_url=invalid), 1, snapshot)
        assert record.url == tieba.ENDPOINT and record.coverage["detail_url_unverified"]
