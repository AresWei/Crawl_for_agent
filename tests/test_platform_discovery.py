"""Deterministic protocol fixtures; real endpoint evidence is recorded separately."""
import json

import httpx
import pytest

from research_crawler.adapters import platform_discovery
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.store import Store
from research_crawler.platforms.discovery_reddit import post_id


def setup(tmp_path, responder, params):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    runner.register("fixture", lambda ctx: platform_discovery.collect(ctx, transport=httpx.MockTransport(responder), interval=0))
    job = store.create_job("fixture", params)
    return runner, store, job


def listing(items, after=None):
    return {"kind": "Listing", "data": {"children": items, "after": after}}


def post(identity="abc"):
    return {"kind": "t3", "data": {"id": identity, "name": f"t3_{identity}", "author": "privatefixtureauthor",
        "title": "Question", "selftext": "Question context", "created_utc": 1700000000, "num_comments": 9}}


def comment(identity="c1", parent="t3_abc", replies=""):
    return {"kind": "t1", "data": {"id": identity, "name": f"t1_{identity}", "link_id": "t3_abc",
        "parent_id": parent, "body": "Reply content", "created_utc": 1700000001,
        "author": "privatefixtureauthor", "replies": replies}}


@pytest.mark.asyncio
async def test_popular_replays_capped_page_and_retains_provenance(tmp_path):
    calls = []
    def respond(request):
        page = int(request.url.params["pn"])
        calls.append(page)
        rows = [{"aid": i, "bvid": f"BV{i}", "title": "标题", "desc": "a" * 700,
                 "pubdate": 1700000000, "owner": {}, "stat": {}} for i in ([1, 2] if page == 1 else [3])]
        return httpx.Response(200, json={"code": 0, "data": {"list": rows, "no_more": page == 2}})
    runner, store, job = setup(tmp_path, respond, {"platform": "bili", "mode": "hot", "max_items": 1, "page_size": 2})
    assert (await runner.run(job["id"]))["status"] == "partial"
    assert store.checkpoint(job["id"], "discovery:bili:popular:2")["cursor"] == 1
    original = runner.handlers["fixture"]
    async def expanded(ctx):
        ctx.params["max_items"] = 4
        return await original(ctx)
    runner.handlers["fixture"] = expanded
    store.transition(job["id"], "pending")
    assert (await runner.run(job["id"]))["status"] == "complete"
    rows = store.observations(job["id"])
    assert calls == [1, 1, 2] and len(rows) == 3
    assert rows[0]["source_date_field"] == "data.list[].pubdate"
    assert len(rows[0]["payload"]["desc"]) == 700
    assert len(rows[0]["coverage"]["evidence"]["response_sha256"]) == 64


@pytest.mark.asyncio
async def test_reddit_listing_fullname_pagination_and_repeated_cursor(tmp_path):
    cursors = []
    def respond(request):
        after = request.url.params.get("after")
        cursors.append(after)
        return httpx.Response(200, json=listing([post("abc" if after is None else "def")], "t3_abc"))
    runner, store, job = setup(tmp_path, respond, {"platform": "reddit", "mode": "hot", "subreddit": "AskScience"})
    result = await runner.run(job["id"])
    assert result["status"] == "partial"
    assert result["summary"]["coverage"][0]["reason"] == "repeated_cursor"
    assert cursors == [None, "t3_abc"] and len(store.observations(job["id"])) == 2


@pytest.mark.asyncio
async def test_qa_tree_retains_parent_stubs_source_dates_and_masks_author(tmp_path):
    def respond(request):
        assert request.url.params["sort"] == "qa"
        tree = [comment(replies=listing([comment("c2", "t1_c1")])),
                {"kind": "more", "data": {"id": "c3", "parent_id": "t3_abc", "count": 1, "children": ["c3"]}}]
        return httpx.Response(200, json=[listing([post()]), listing(tree)])
    runner, store, job = setup(tmp_path, respond, {"platform": "reddit", "mode": "qa", "ids": ["abc"]})
    result = await runner.run(job["id"])
    assert result["status"] == "partial"
    coverage = result["summary"]["coverage"][0]
    assert coverage["reason"] == "morechildren_unexpanded" and coverage["omitted_branches"][0]["children"] == ["c3"]
    rows = store.observations(job["id"])
    child = next(row for row in rows if row["native_id"] == "c2")
    assert child["payload"]["parent_comment_id"] == "t1_c1" and child["payload"]["depth"] == 1
    assert child["source_date_field"] == "created_utc"
    assert "privatefixtureauthor" not in json.dumps(rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("status,reason", [(403, "access_denied"), (429, "rate_limited"), (401, "login_required")])
async def test_denial_is_not_empty_success_and_never_retried(tmp_path, status, reason):
    calls = []
    def respond(request):
        calls.append(str(request.url))
        return httpx.Response(status, text="denied")
    runner, store, job = setup(tmp_path, respond, {"platform": "reddit", "mode": "hot"})
    result = await runner.run(job["id"])
    assert result["status"] == "partial" and len(calls) == 1
    assert not store.observations(job["id"])
    assert result['summary']['reason'] == reason
    assert result['summary']['access_pause']['http_status'] == status
    assert result['summary']['coverage_complete'] is False
    assert store.checkpoint(job['id'], 'discovery:reddit:access') is None


@pytest.mark.asyncio
async def test_shared_request_budget_stops_before_second_page(tmp_path):
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(200, json=listing([post()], "t3_abc"))
    runner, store, job = setup(tmp_path, respond, {"platform": "reddit", "mode": "new", "max_requests": 1})
    result = await runner.run(job["id"])
    assert result["status"] == "partial" and result["summary"]["reason"] == "request_budget"
    assert len(calls) == 1 and len(store.observations(job["id"])) == 1


@pytest.mark.asyncio
async def test_missing_source_end_marker_cannot_claim_complete(tmp_path):
    runner, store, job = setup(tmp_path, lambda r: httpx.Response(200, json={"code": 0, "data": {"list": []}}),
                               {"platform": "bili", "mode": "feed"})
    result = await runner.run(job["id"])
    assert result["status"] == "partial" and result["summary"]["reason"] == "invalid_source_schema"


@pytest.mark.asyncio
async def test_cancel_before_network(tmp_path):
    runner, store, job = setup(tmp_path, lambda r: pytest.fail("request after cancel"), {"platform": "reddit"})
    original = runner.handlers["fixture"]
    async def cancelled(ctx):
        store.request_action(job["id"], "cancel")
        return await original(ctx)
    runner.handlers["fixture"] = cancelled
    assert (await runner.run(job["id"]))["status"] == "cancelled"


def test_only_selected_reddit_host_and_post_ids():
    assert post_id("https://www.reddit.com/r/science/comments/abc/title/") == "abc"
    with pytest.raises(ValueError):
        post_id("https://example.com/comments/abc/")
