"""Response shapes follow the pinned MediaCrawler client/store contracts.

These synthetic fixtures test the integration; they are not live-site evidence.
"""
import json
from contextlib import AsyncExitStack

import httpx
import pytest

from research_crawler.adapters.platforms import CAPABILITIES, collect, scoped_cookies
from research_crawler.core.jobs import JobContext, JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.store import Store
from research_crawler.platforms.bilibili import BilibiliSign, normalize_video, video_id


BVID = "BV1xx411c7mD"
DETAIL = {"View": {"aid": 170001, "bvid": BVID, "title": "Fixture video", "desc": "Recorded source text",
                   "pubdate": 1700000000, "pic": "https://i0.hdslb.com/fixture.jpg",
                   "owner": {"mid": 1234567, "name": "测试作者", "face": "private-profile"},
                   "stat": {"like": 20, "reply": 3, "view": 100}}}
WBI = {"wbi_img": {"img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                   "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png"}}


def comment(identity, message="fixture text"):
    return {"rpid": identity, "parent": 0, "ctime": 1700000001, "rcount": 1, "like": 2,
            "content": {"message": message}, "member": {"mid": 1234567, "uname": "测试评论者", "avatar": "private-profile"}}


def setup_runner(tmp_path, handler):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    runner.register("platform.collect", handler)
    return runner, store


def mock_transport(pages, *, detail=DETAIL, code=0, calls=None):
    def respond(request):
        if calls is not None:
            calls.append(request.url.path)
        if request.url.path.endswith("/nav"):
            # Anonymous keys remain usable; this is not login success.
            return httpx.Response(200, json={"code": -101, "data": WBI})
        if request.url.path.endswith("/main"):
            assert "w_rid" in request.url.params and "wts" in request.url.params
            data = pages[int(request.url.params["next"])]
            return httpx.Response(200, json={"code": 0, "data": data})
        return httpx.Response(200, json={"code": code, "data": detail})
    return httpx.MockTransport(respond)


@pytest.mark.asyncio
async def test_detail_comments_pinned_dedup_and_source_fields(tmp_path):
    transport = mock_transport({
        0: {"top": {"upper": comment(1)}, "top_replies": [comment(1)], "replies": [comment(1), comment(2)],
            "cursor": {"next": 20, "is_end": False}},
        20: {"replies": [comment(2), comment(3)], "cursor": {"next": 40, "is_end": True}},
    })
    runner, store = setup_runner(tmp_path, lambda ctx: collect(ctx, transport=transport, interval=0))
    job = store.create_job("platform.collect", {"platform": "bili", "mode": "detail", "ids": [BVID, BVID], "max_comments": 10})
    result = await runner.run(job["id"])
    assert result["status"] == "complete"
    assert store.counts(job["id"]) == {"records": 4, "versions": 4}
    records = store.observations(job["id"])
    video = next(item for item in records if item["kind"] == "video")
    assert video["payload"]["video_id"] == "170001"
    assert video["payload"]["liked_count"] == "20"
    assert video["payload"]["nickname"] == "测***者"
    assert video["source_date_field"] == "View.pubdate"
    assert video["source_date"].startswith("2023-11-14")
    assert video["observed_at"] != video["source_date"]
    assert "1234567" not in json.dumps(records) and "private-profile" not in json.dumps(records)
    cp = store.checkpoint(job["id"], "bili:comments:170001")
    assert cp["cursor"] == 40 and cp["exhausted"] is True
    assert cp["metadata"]["seen_ids"] == ["1", "2", "3"]


@pytest.mark.asyncio
async def test_repeated_cursor_is_partial_not_infinite_or_complete(tmp_path):
    transport = mock_transport({0: {"replies": [comment(1)], "cursor": {"next": 0, "is_end": False}}})
    runner, store = setup_runner(tmp_path, lambda ctx: collect(ctx, transport=transport, interval=0))
    job = store.create_job("platform.collect", {"ids": [BVID], "max_comments": 10})
    result = await runner.run(job["id"])
    assert result["status"] == "partial"
    assert result["summary"]["coverage"][0]["comments"]["reason"] == "repeated_cursor"
    assert store.counts(job["id"])["records"] == 2


@pytest.mark.asyncio
async def test_cap_mid_page_retains_cursor_and_atomic_seen_ids_on_resume(tmp_path):
    calls = []
    transport = mock_transport({0: {"replies": [comment(1), comment(2), comment(3)], "cursor": {"next": 20, "is_end": True}}}, calls=calls)
    runner, store = setup_runner(tmp_path, lambda ctx: collect(ctx, transport=transport, interval=0))
    job = store.create_job("platform.collect", {"ids": [BVID], "max_comments": 2})
    assert (await runner.run(job["id"]))["status"] == "partial"
    cp = store.checkpoint(job["id"], "bili:comments:170001")
    assert cp["cursor"] == 0 and not cp["exhausted"] and cp["metadata"]["seen_ids"] == ["1", "2"]
    store.transition(job["id"], "pending")
    assert (await runner.run(job["id"]))["status"] == "partial"
    assert calls.count("/x/web-interface/view/detail") == 1
    assert store.counts(job["id"])["records"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("code,status", [(-101, "auth_required"), (-111, "auth_required"), (-404, "failed"), (-412, "failed")])
async def test_api_errors_do_not_become_successful_empty_records(tmp_path, code, status):
    transport = mock_transport({}, code=code)
    runner, store = setup_runner(tmp_path, lambda ctx: collect(ctx, transport=transport, interval=0))
    result = await runner.run(store.create_job("platform.collect", {"ids": [BVID]})["id"])
    assert result["status"] == status
    assert store.counts(result["id"])["records"] == 0


@pytest.mark.asyncio
async def test_missing_cursor_fails_without_advancing_comment_stream(tmp_path):
    transport = mock_transport({0: {"replies": [comment(1)]}})
    runner, store = setup_runner(tmp_path, lambda ctx: collect(ctx, transport=transport, interval=0))
    job = store.create_job("platform.collect", {"ids": [BVID], "max_comments": 10})
    assert (await runner.run(job["id"]))["status"] == "failed"
    assert store.checkpoint(job["id"], "bili:comments:170001") is None
    assert store.counts(job["id"])["records"] == 1


@pytest.mark.asyncio
async def test_selected_account_only_and_cookie_domains_are_scoped(tmp_path):
    paths = AppPaths.discover(tmp_path)
    profile = paths.profile("bili", "chosen")
    profile.mkdir(parents=True)
    (profile / "storage_state.json").write_text(json.dumps({"cookies": [
        {"name": "SESSDATA", "value": "selected-secret", "domain": ".bilibili.com", "path": "/", "expires": -1},
        {"name": "foreign", "value": "must-not-leak", "domain": "evilbilibili.com", "path": "/", "expires": -1},
    ]}), encoding="utf-8")
    async with AsyncExitStack() as stack:
        ctx = JobContext("fixture", {}, Store(paths.database), paths, stack)
        cookies = scoped_cookies(ctx, "chosen")
        assert [c.name for c in cookies.jar] == ["SESSDATA"]
        assert list(scoped_cookies(ctx, None).jar) == []


def test_registry_and_normalization_do_not_claim_seven_implemented_platforms():
    assert set(CAPABILITIES) == {"xhs", "dy", "ks", "bili", "wb", "tieba", "zhihu"}
    assert all(entry["status"] != "live_verified" for entry in CAPABILITIES.values())
    assert all("live_validation" in entry and "modes" in entry for entry in CAPABILITIES.values())
    assert CAPABILITIES["bili"]["status"] == "source_migrated_unverified"
    assert "media_download" in CAPABILITIES["tieba"]["unsupported_upstream"]
    assert video_id(f"https://www.bilibili.com/video/{BVID}/?x=1") == BVID
    with pytest.raises(ValueError):
        video_id(f"https://attacker.example/video/{BVID}")
    assert normalize_video(DETAIL).content_hash == normalize_video(DETAIL).content_hash


def test_signer_is_deterministic_and_does_not_mutate_caller_params():
    params = {"foo": "a!'()*b"}
    signer = BilibiliSign("7cd084941338484aae1ad9425b84077c", "4932caff0ff746eab6f01bf08b70ac45")
    signed = signer.sign(params, timestamp=1702204169)
    assert params == {"foo": "a!'()*b"}
    assert signed["foo"] == "ab" and signed["wts"] == "1702204169"
    assert signed == signer.sign(params, timestamp=1702204169)
    assert len(signed["w_rid"]) == 32
