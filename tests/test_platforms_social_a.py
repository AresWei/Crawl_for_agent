"""Synthetic endpoint fixtures, not authenticated platform availability evidence."""
import json
from contextlib import AsyncExitStack

import httpx
import pytest

from research_crawler.core.accounts import AccountStore
from research_crawler.core.jobs import JobContext, JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.records import Record
from research_crawler.core.store import Store
from research_crawler.platforms import douyin, kuaishou, xiaohongshu
from research_crawler.platforms.xiaohongshu_support import Page, PlatformError, stream

MODULES = {"xhs": xiaohongshu, "dy": douyin, "ks": kuaishou}
DETAILS = {
    "xhs": {"note_id": "post1", "type": "normal", "title": "完整标题", "desc": "正文", "time": 1700000000000,
            "user": {"user_id": "private-user", "nickname": "测试作者", "avatar": "private-avatar"},
            "interact_info": {"liked_count": "12", "comment_count": "3"},
            "image_list": [{"url_default": "https://cdn.example/image.jpg", "live_photo": True,
                            "stream": {"EF4": [{"height": 1080, "master_url": "https://cdn.example/live.mp4", "backup_urls": ["https://cdn.example/backup.mp4"]}]}}]},
    "dy": {"aweme_id": "123", "aweme_type": 0, "desc": "正文", "create_time": 1700000000,
           "author": {"uid": "private-user", "nickname": "测试作者", "avatar": "private-avatar"},
           "statistics": {"digg_count": 12, "comment_count": 3},
           "video": {"play_addr_h264": {"url_list": ["https://cdn.example/backup.mp4", "https://cdn.example/video.mp4"]},
                     "cover": {"url_list": ["https://cdn.example/cover.jpg"]}}},
    "ks": {"type": "video", "author": {"id": "private-user", "name": "测试作者", "headerUrl": "private-avatar"},
           "photo": {"id": "post1", "caption": "正文", "timestamp": 1700000000000, "realLikeCount": 12,
                     "photoUrl": "https://cdn.example/video.mp4", "coverUrl": "https://cdn.example/cover.jpg"}},
}


def comment(platform, identity, *, parent=False):
    if platform == "xhs":
        value = {"id": str(identity), "content": "评论", "create_time": 1700000000000,
                 "user_info": {"user_id": "private-user", "nickname": "测试评论者"}, "like_count": 2}
        if not parent and identity == 1:
            value.update(sub_comment_count=3, sub_comments=[comment(platform, 11, parent=True)],
                         sub_comment_has_more=True, sub_comment_cursor="reply1")
        elif not parent:
            value.update(sub_comment_count=0, sub_comment_has_more=False)
        return value
    if platform == "dy":
        return {"cid": str(identity), "aweme_id": "123", "text": "评论", "create_time": 1700000000,
                "reply_comment_total": 3 if identity == 1 else 0, "digg_count": 2,
                "user": {"uid": "private-user", "nickname": "测试评论者"}}
    return {"comment_id": identity, "content": "评论", "timestamp": 1700000000000,
            "author_id": "private-user", "author_name": "测试评论者", "hasSubComments": identity == 1,
            "commentCount": 3 if identity == 1 else 0}


@pytest.fixture
def fixture_signers(monkeypatch):
    import xhshow
    class XhsFixtureSigner:
        def sign_headers_get(self, **kwargs): return {"x-s": "fixture-signature", "x-t": "1"}
        sign_headers_post = sign_headers_get
    monkeypatch.setattr(xhshow, "Xhshow", XhsFixtureSigner)
    async def ks_sign(self, path, body): return "fixture-signature"
    monkeypatch.setattr(kuaishou.KuaishouClient, "sign", ks_sign)


def setup(tmp_path, platform, transport, params):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    if platform == "xhs":
        AccountStore(paths).save(platform, "selected", {"cookies": [
            {"name": "a1", "value": "fixture-only", "domain": ".xiaohongshu.com", "path": "/", "expires": -1}
        ], "origins": []}, collection_only=True)
        params["account"] = "selected"
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    runner.register("platform.collect", lambda ctx: MODULES[platform].collect(ctx, transport=transport, interval=0))
    job = store.create_job("platform.collect", dict(params, platform=platform))
    return runner, store, job


def fixture_transport(platform, *, calls=None, stuck=False, error=None):
    def respond(request):
        path = request.url.path
        body = json.loads(request.content) if request.method == "POST" else dict(request.url.params)
        if calls is not None: calls.append((path, body))
        if error is not None:
            return httpx.Response(200, json={"xhs": {"success": False, "code": error}, "dy": {"status_code": error}, "ks": {"result": error}}[platform])
        if platform == "xhs":
            if path.endswith("/feed"): data = {"items": [{"note_card": DETAILS[platform]}]}
            elif path.endswith("search/notes"):
                first = body["page"] == 1
                data = {"items": [{"id": "post1", "xsec_token": "content-token"}], "has_more": first}
            elif path.endswith("user_posted"):
                first = body["cursor"] == ""
                data = {"notes": [{"note_id": "post1", "xsec_token": "content-token"}], "has_more": first, "cursor": "creator2"}
            elif path.endswith("comment/sub/page"):
                first = body["cursor"] == "reply1"
                data = {"comments": [comment(platform, 11, parent=True), comment(platform, 12, parent=True)] if first else [comment(platform, 13, parent=True)],
                        "cursor": "reply2" if first else "done", "has_more": first}
            else:
                first = body["cursor"] == ""
                data = {"comments": [comment(platform, 1), comment(platform, 2)] if first else [comment(platform, 2), comment(platform, 3)],
                        "cursor": "" if stuck else "root2" if first else "done", "has_more": first}
            return httpx.Response(200, json={"success": True, "data": data})
        if platform == "dy":
            if "general/search" not in path:
                assert request.url.params["a_bogus"] and request.url.params["a_bogus"] != "fixture-signature"
            if path.endswith("aweme/detail/"): data = {"aweme_detail": DETAILS[platform]}
            elif "general/search" in path:
                first = body["offset"] == "0"
                if not first: assert body["search_id"] == "fixture-session"
                data = {"data": [{"aweme_info": DETAILS[platform]}], "cursor": 15, "has_more": int(first), "log_pb": {"impr_id": "fixture-session"}}
            elif path.endswith("aweme/post/"):
                first = body["max_cursor"] == ""
                data = {"aweme_list": [DETAILS[platform]], "max_cursor": "next", "has_more": int(first)}
            else:
                reply = "/reply/" in path
                first = body["cursor"] == "0"
                ids = ([11, 12] if first else [12, 13]) if reply else ([1, 2] if first else [2, 3])
                data = {"comments": [comment(platform, identity, parent=reply) for identity in ids],
                        "cursor": 0 if stuck else 20 if first else 40, "has_more": int(first)}
            return httpx.Response(200, json=dict(data, status_code=0))
        if path == "/graphql": return httpx.Response(200, json={"data": {"visionVideoDetail": DETAILS[platform]}})
        if path.endswith("/feed"):
            assert request.url.params["__NS_hxfalcon"] == "fixture-signature"
            first = body["pcursor"] in {"", "1"}
            if not first and "searchSessionId" in body: assert body["searchSessionId"] == "fixture-session"
            data = {"feeds": [DETAILS[platform]], "pcursor": "2" if first else "no_more", "searchSessionId": "fixture-session"}
        else:
            reply = path.endswith("sublist")
            if reply: assert type(body["rootCommentId"]) is int
            first = body["pcursor"] == ""
            ids = ([11, 12] if first else [12, 13]) if reply else ([1, 2] if first else [2, 3])
            data = {"subCommentsV2" if reply else "rootCommentsV2": [comment(platform, identity, parent=reply) for identity in ids],
                    "pcursorV2": "" if stuck else "next" if first else "no_more"}
        return httpx.Response(200, json=dict(data, result=1))
    return httpx.MockTransport(respond)


@pytest.mark.parametrize("platform", MODULES)
async def test_detail_root_and_reply_pagination_dedup_anonymity(tmp_path, fixture_signers, platform):
    identity = "123" if platform == "dy" else "post1"
    runner, store, job = setup(tmp_path, platform, fixture_transport(platform),
        {"mode": "detail", "ids": [identity, identity], "replies": True, "max_comments": 10})
    result = await runner.run(job["id"])
    assert result["status"] == "complete", result
    records = store.observations(job["id"])
    assert len(records) == 7
    assert len({(r["kind"], r["native_id"]) for r in records}) == 7
    assert "private-user" not in json.dumps(records) and "private-avatar" not in json.dumps(records)
    child = next(r for r in records if r["native_id"] == "13")
    assert child["payload"]["root_comment_id"] == "1"
    assert child["source_date"].startswith("2023-11-14")
    post = next(r for r in records if r["kind"] != "comment")
    assert post["payload"]["nickname"] == "测***者"
    if platform == "xhs":
        root = next(r for r in records if r["native_id"] == "1")
        assert root["payload"]["reply_coverage"]["actual_count"] == 3
        assert root["coverage"]["replies"]["complete"] is True
        assert post["payload"]["live_photos"][0]["video_candidates"][1] == "https://cdn.example/backup.mp4"
    else: assert post["payload"]["video_candidates"][0] == "https://cdn.example/video.mp4"
    assert post["payload"]["media"]
    assert result["summary"]["evidence"] == "injected_transport"


@pytest.mark.parametrize("platform", MODULES)
@pytest.mark.parametrize("mode", ["search", "creator"])
async def test_search_creator_cursors_and_duplicate_posts(tmp_path, fixture_signers, platform, mode):
    calls = []
    runner, store, job = setup(tmp_path, platform, fixture_transport(platform, calls=calls),
        {"mode": mode, "keyword": "测试", "creators": ["creator1"], "max_comments": 0})
    result = await runner.run(job["id"])
    assert result["status"] == "complete", result
    assert store.counts(job["id"])["records"] == 1
    assert len([path for path, _ in calls if "search" in path or "user_posted" in path or "aweme/post" in path or "/profile/feed" in path]) == 2


@pytest.mark.parametrize("platform", MODULES)
async def test_repeated_cursor_reports_partial(tmp_path, fixture_signers, platform):
    runner, store, job = setup(tmp_path, platform, fixture_transport(platform, stuck=True),
        {"ids": ["123" if platform == "dy" else "post1"], "max_comments": 10})
    result = await runner.run(job["id"])
    assert result["status"] == "partial", result
    identity = "123" if platform == "dy" else "post1"
    assert store.checkpoint(job["id"], f"{platform}:comments:{identity}")["metadata"]["reason"] == "repeated_cursor"


@pytest.mark.parametrize("platform,error,status", [("xhs", 300011, "auth_required"), ("xhs", -510000, "failed"),
    ("dy", 8, "auth_required"), ("dy", 999, "failed"), ("ks", 50, "auth_required"), ("ks", 2, "failed")])
async def test_business_failure_is_not_empty_success(tmp_path, fixture_signers, platform, error, status):
    # KS REST search is the source endpoint that exposes numeric business errors.
    mode = "search" if platform == "ks" else "detail"
    runner, store, job = setup(tmp_path, platform, fixture_transport(platform, error=error),
        {"mode": mode, "keyword": "test", "ids": ["123" if platform == "dy" else "post1"]})
    assert (await runner.run(job["id"]))["status"] == status
    assert store.counts(job["id"])["records"] == 0


async def test_mid_page_and_child_limit_resume_with_atomic_records(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    job = store.create_job("fixture", {})
    store.transition(job["id"], "running", expected="pending")
    async with AsyncExitStack() as resources:
        ctx = JobContext(job["id"], {}, store, paths, resources)
        async def fetch(_): return Page([{"id": "1"}, {"id": "2"}, {"id": "3"}], "end", False)
        def normal(item): return Record("fixture", "comment", item["id"], "", {"text": "fixture"})
        result = await stream(ctx, "root", fetch, normal, maximum=2)
        assert not result["complete"] and store.checkpoint(job["id"], "root")["cursor"] == ""
        result = await stream(ctx, "root", fetch, normal, maximum=5)
        assert result["complete"] and store.counts(job["id"])["records"] == 3
        cap = 1
        async def child(item, record): return await stream(ctx, "child", fetch, normal, maximum=cap)
        async def post(_): return Page([{"id": "post"}], None, False)
        assert not (await stream(ctx, "parent", post, normal, maximum=1, child=child))["complete"]
        assert store.checkpoint(job["id"], "parent")["metadata"]["child_pending"]
        cap = 5
        assert (await stream(ctx, "parent", post, normal, maximum=1, child=child))["complete"]
        assert store.counts(job["id"])["records"] == 4


def test_url_and_html_parsers_preserve_tokens_text_and_platform_boundaries():
    info = xiaohongshu.parse_url("https://www.xiaohongshu.com/explore/abc?xsec_token=a%2Bb&xsec_source=pc_feed")
    assert info == {"id": "abc", "token": "a+b", "source": "pc_feed"}
    html = '<script>window.__INITIAL_STATE__={"note":{"noteDetailMap":{"abc":{"note":{"noteId":"abc","desc":"undefined text","extra":undefined}}}}}</script>'
    assert xiaohongshu.extract_html("abc", html)["desc"] == "undefined text"
    assert douyin.parse_url("https://www.douyin.com/user/x?modal_id=123") == "123"
    for module in MODULES.values():
        with pytest.raises(ValueError): module.parse_url("https://attacker.example/video/123")


async def test_missing_pagination_field_fails_without_checkpoint(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    job = store.create_job("fixture", {})
    store.transition(job["id"], "running", expected="pending")
    async with AsyncExitStack() as resources:
        ctx = JobContext(job["id"], {}, store, paths, resources)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"result": 1, "rootCommentsV2": []}))) as http:
            client = kuaishou.KuaishouClient(http, ctx, interval=0)
            with pytest.raises(PlatformError):
                await kuaishou.comments(ctx, client, "post1", {"max_comments": 10, "max_replies": 10, "max_pages": 5})
        assert store.checkpoint(job["id"], "ks:comments:post1") is None


@pytest.mark.parametrize("platform", MODULES)
async def test_multiple_keywords_are_each_searched_and_budget_is_explicit(tmp_path, fixture_signers, platform):
    calls = []
    runner, store, job = setup(tmp_path, platform, fixture_transport(platform, calls=calls),
        {"mode": "search", "keywords": ["query one", "query two"], "max_comments": 0, "max_posts": 10})
    result = await runner.run(job["id"])
    assert result["status"] == "complete", result
    assert {body["keyword"] for _, body in calls if "keyword" in body} == {"query one", "query two"}
    assert len(result["summary"]["keywords"]) == 2


async def test_real_local_signers_compute_and_worker_is_closed(tmp_path):
    from xhshow import Xhshow
    signatures = Xhshow().sign_headers_get(uri="/api/sns/web/v2/comment/page", cookies="a1=" + "a" * 52,
        params={"note_id": "fixture", "cursor": "", "image_formats": "jpg,webp,avif"})
    assert signatures.get("x-s") and signatures.get("x-t") and signatures.get("x-s-common")
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    async with AsyncExitStack() as resources:
        ctx = JobContext("fixture", {}, Store(paths.database), paths, resources)
        signer = douyin.DouyinSigner(ctx)
        signature = await signer.sign("/aweme/v1/web/aweme/detail/", "aweme_id=123", "fixture-agent")
        assert len(signature) > 50
    assert signer.process.returncode is not None


def test_media_pair_indices_do_not_shift_when_static_image_is_missing():
    xhs = dict(DETAILS["xhs"], image_list=[{}, DETAILS["xhs"]["image_list"][0]])
    result = xiaohongshu.normalize_note(xhs)
    assert [item["index"] for item in result.payload["media"]] == [2, 2]
    dy = dict(DETAILS["dy"], images=[{}, {"url_list": ["https://cdn.example/image.jpg"],
        "video": {"play_addr": {"url_list": ["https://cdn.example/live.mp4"]}}}])
    assert [item["index"] for item in douyin.normalize_video(dy).payload["media"]] == [2, 2]
