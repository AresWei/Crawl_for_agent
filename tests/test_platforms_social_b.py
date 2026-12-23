"""Source-shape fixture integration, not authenticated platform evidence."""
import json
from urllib.parse import parse_qs

import httpx
import pytest

from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.store import Store
from research_crawler.platforms import bilibili, weibo, tieba, zhihu


def setup(tmp_path, module, responder, params):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    transport = httpx.MockTransport(responder)
    runner.register("fixture", lambda ctx: module.collect(ctx, transport=transport, interval=0))
    job = store.create_job("fixture", params)
    return runner, store, job, paths


WBI = {"wbi_img": {"img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                   "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png"}}


def bili_comment(identity, parent=0):
    return {"rpid": identity, "parent": parent, "rcount": 2 if parent == 0 else 0,
            "ctime": 1700000000, "content": {"message": f"comment {identity}"},
            "member": {"mid": 991188, "uname": "评论作者", "avatar": "removed-personal-field"}}


@pytest.mark.asyncio
async def test_bili_search_details_reply_pages_and_media_quality(tmp_path):
    calls = []
    def responder(request):
        path, params = request.url.path, request.url.params
        calls.append(path)
        if path.endswith("/nav"):
            data = WBI
        elif path.endswith("/search/type"):
            assert params["keyword"] == "fixture" and "w_rid" in params
            data = {"result": [{"aid": 170001, "bvid": "BV1xx411c7mD"}], "numPages": 1}
        elif path.endswith("/view/detail"):
            data = {"View": {"aid": 170001, "bvid": "BV1xx411c7mD", "cid": 123, "title": "fixture", "pubdate": 1700000000,
                    "owner": {"mid": 991188, "name": "创作者名"}, "stat": {}, "pic": "https://i0.hdslb.com/cover.jpg"}}
        elif path.endswith("/playurl"):
            data = {"dash": {"video": [{"id": 80, "codecid": 12, "baseUrl": "https://cdn.example/hevc"},
                    {"id": 80, "codecid": 7, "baseUrl": "https://cdn.example/avc"},
                    {"id": 120, "codecid": 7, "baseUrl": "https://cdn.example/4k"}],
                    "audio": [{"id": 30280, "base_url": "https://cdn.example/audio"}]}}
        elif path.endswith("/main"):
            data = {"replies": [bili_comment(1)], "cursor": {"next": 1, "is_end": True}}
        elif path.endswith("/reply"):
            page = int(params["pn"])
            data = {"replies": [bili_comment(10 + page, 1)], "page": {"count": 2, "size": 1}}
        else:
            raise AssertionError(path)
        return httpx.Response(200, json={"code": 0, "data": data})
    runner, store, job, _ = setup(tmp_path, bilibili, responder, {"mode": "search", "query": "fixture", "max_comments": 5, "include_replies": True, "include_media": True})
    result = await runner.run(job["id"])
    assert result["status"] == "complete", result
    rows = store.observations(job["id"])
    assert len(rows) == 4
    video = next(r for r in rows if r["kind"] == "video")
    stream = next(m for m in video["payload"]["media"] if m["kind"] == "video")
    assert stream["url"].endswith("/avc") and stream["requires_mux"] is True
    assert calls.count("/x/v2/reply/reply") == 2
    assert "991188" not in json.dumps(rows) and "removed-personal-field" not in json.dumps(rows)


@pytest.mark.asyncio
async def test_bili_dynamic_creator_has_masked_identity_and_repeated_cursor(tmp_path):
    def responder(request):
        if request.url.path.endswith("/nav"):
            data = WBI
        else:
            data = {"items": [{"id_str": "d1", "type": "DYNAMIC_TYPE_WORD", "modules": {
                "module_author": {"mid": 991188, "name": "测试作者", "pub_ts": 1700000000},
                "module_dynamic": {"desc": {"text": "dynamic text"}}, "module_stat": {"like": {"count": 9}}}}], "offset": "", "has_more": True}
        return httpx.Response(200, json={"code": 0, "data": data})
    runner, store, job, _ = setup(tmp_path, bilibili, responder, {"mode": "dynamics", "creators": ["991188"]})
    assert (await runner.run(job["id"]))["status"] == "partial"
    row = store.observations(job["id"])[0]
    assert row["payload"]["type"] == "WORD" and row["payload"]["total_liked"] == 9
    assert row["source_date_field"] == "modules.module_author.pub_ts"
    assert "991188" not in json.dumps(row)


def test_bili_date_windows_and_segment_completeness():
    windows = bilibili.search_windows({"search_mode": "daily_limit", "start_day": "2024-01-01", "end_day": "2024-01-02"})
    assert len(windows) == 2 and windows[1][1] - windows[0][1] == 86400
    media = bilibili.media_candidates({}, {"durl": [{"url": "https://a/1"}, {"url": "https://a/2"}]})
    assert len(media) == 2 and all(not m["complete"] and m["requires_concat"] for m in media)


@pytest.mark.asyncio
async def test_bili_hydration_honors_budget_and_resume_skips_seen_details(tmp_path):
    hydrated, cap = [], {"value": 1}
    def responder(request):
        if request.url.path.endswith("/nav"):
            data = WBI
        elif request.url.path.endswith("/search/type"):
            data = {"result": [{"aid": i} for i in (101, 102, 103)], "numPages": 1}
        else:
            aid = request.url.params["aid"]
            hydrated.append(aid)
            data = {"View": {"aid": int(aid), "pubdate": 1700000000, "owner": {}, "stat": {}}}
        return httpx.Response(200, json={"code": 0, "data": data})
    runner, store, job, _ = setup(tmp_path, bilibili, responder, {"mode": "search", "query": "budget"})
    async def handler(ctx):
        ctx.params["max_items"] = cap["value"]
        return await bilibili.collect(ctx, transport=httpx.MockTransport(responder), interval=0)
    runner.handlers["fixture"] = handler
    assert (await runner.run(job["id"]))["status"] == "partial"
    assert hydrated == ["101"]
    assert store.checkpoint(job["id"], "bili:search:budget:all")["cursor"] == 1
    cap["value"] = 3
    store.transition(job["id"], "pending")
    assert (await runner.run(job["id"]))["status"] == "complete"
    assert hydrated == ["101", "102", "103"]
    assert store.counts(job["id"])["records"] == 3


def wb_note(identity, **extra):
    return {"id": identity, "text": "<b>源正文</b>", "created_at": "Tue Nov 14 22:13:20 +0000 2023",
        "user": {"id": 991188, "screen_name": "测试作者", "avatar": "removed-personal-field"}, **extra}


@pytest.mark.asyncio
async def test_weibo_search_nested_cards_long_text_failure_and_repost_media(tmp_path):
    def responder(request):
        if request.url.path.startswith("/detail"):
            return httpx.Response(200, text="unexpected response")
        items = [{"card_type": 11, "card_group": [{"card_type": 9, "mblog": wb_note("101", isLongText=True,
            retweeted_status={"pics": [{"url": "https://wx1.sinaimg.cn/orj360/abc.jpg"}]})}]}] if request.url.params["page"] == "1" else []
        return httpx.Response(200, json={"ok": 1, "data": {"cards": items}})
    runner, store, job, _ = setup(tmp_path, weibo, responder, {"mode": "search", "query": "fixture"})
    result = await runner.run(job["id"])
    assert result["status"] == "partial"
    row = store.observations(job["id"])[0]
    assert row["payload"]["content"] == "源正文"
    assert row["coverage"]["full_text"] == "expansion_failed"
    assert row["payload"]["media"][0]["url"] == "https://wx1.sinaimg.cn/large/abc.jpg"
    assert row["source_date"].startswith("2023-11-14T22:13:20")
    assert "991188" not in json.dumps(row)


@pytest.mark.asyncio
async def test_weibo_creator_since_cursor_and_embedded_reply_is_partial(tmp_path):
    def responder(request):
        if request.url.path.startswith("/u/"):
            return httpx.Response(200, text="profile", headers={"set-cookie": "M_WEIBOCN_PARAMS=lfid%3Dcontainer101; Path=/"})
        if request.url.path.endswith("hotflow"):
            return httpx.Response(200, json={"ok": 1, "data": {"max_id": 0, "max_id_type": 0, "data": [
                {**wb_note("1"), "total_number": 5, "comments": [{**wb_note("2"), "rootid": "1"}]}]}})
        assert request.url.params["containerid"] == "container101"
        cursor = request.url.params["since_id"]
        return httpx.Response(200, json={"ok": 1, "data": {"cards": [{"card_type": 9, "mblog": wb_note("101")}] if not cursor else [],
            "cardlistInfo": {"since_id": "next1" if not cursor else "0"}}})
    runner, store, job, _ = setup(tmp_path, weibo, responder, {"mode": "creator", "creators": ["991188"], "max_comments": 10, "include_replies": True})
    result = await runner.run(job["id"])
    assert result["status"] == "partial"
    rows = store.observations(job["id"])
    assert {r["kind"] for r in rows} == {"note", "comment"}
    assert next(r for r in rows if r["native_id"] == "2")["payload"]["parent_comment_id"] == "1"
    assert any(c.get("reply_coverage") == "embedded_only" for c in result["summary"]["coverage"])


def tb_page(page=1):
    return {"thread": {"id": "123", "title": "源帖子", "reply_num": 2}, "first_floor": {"tid": "123", "time": 1700000000,
        "author_id": 991188, "content": [{"text": "线程内容"}]}, "forum": {"id": "45", "name": "测试"},
        "page": {"total_page": 2}, "user_list": [{"id": 991188, "portrait": "private-portrait", "name_show": "测试作者"}],
        "post_list": [{"id": str(page), "author_id": 991188, "time": 1700000000, "content": [{"text": f"楼层 {page}"}], "sub_post_number": 1 if page == 1 else 0}]}


@pytest.mark.asyncio
async def test_tieba_api_pages_and_html_replies_preserve_source_mapping(tmp_path):
    def responder(request):
        if request.url.path.endswith("/sync"):
            return httpx.Response(200, json={"data": {"anti": {"tbs": "fixture-state"}}})
        if request.url.path.endswith("page_pc"):
            params = parse_qs(request.content.decode())
            assert "sign" in params and params["kz"] == ["123"]
            return httpx.Response(200, json=tb_page(int(params["pn"][0])))
        if request.url.path == "/p/comment":
            return httpx.Response(200, text='''<li class="lzl_single_post j_lzl_s_p" data-field='{"spid":3,"showname":"回复作者"}'><a class="j_user_card lzl_p_p" href="/home/main?id=private-portrait"></a><span class="lzl_content_main">回复文本</span><span class="lzl_time">2023-11-15 06:14:00</span></li>''')
        raise AssertionError(request.url)
    runner, store, job, _ = setup(tmp_path, tieba, responder, {"ids": ["123"], "max_comments": 10, "include_replies": True})
    result = await runner.run(job["id"])
    assert result["status"] == "complete", result
    rows = store.observations(job["id"])
    assert len(rows) == 4
    note = next(r for r in rows if r["kind"] == "note")
    assert note["payload"]["total_replay_page"] == 2
    assert note["source_date"].startswith("2023-11-14T22:13:20")
    reply = next(r for r in rows if r["native_id"] == "3")
    assert reply["payload"]["parent_comment_id"] == "1" and reply["payload"]["tieba_id"] == "45"
    assert "private-portrait" not in json.dumps(rows) and "991188" not in json.dumps(rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["search", "creator", "forum"])
async def test_tieba_listing_modes_hydrate_details(tmp_path, mode):
    def responder(request):
        path = request.url.path
        if path.endswith("/sync"):
            body = {"data": {"anti": {"tbs": "fixture"}}}
        elif path.endswith("/multsearch"):
            body = {"data": {"card_list": [{"cardInfo": "thread", "data": {"tid": "123", "title": "listing"}}] if request.url.params["pn"] == "1" else []}}
        elif path.endswith("/myThread"):
            body = {"data": {"list": [{"thread_info": {"tid": "123"}}], "has_more": 0}}
        elif path.endswith("/frs/page_pc"):
            body = {"forum": {"name": "测试", "tids": "123"}, "page": {"has_more": 0}}
        else:
            body = tb_page()
        return httpx.Response(200, json=body)
    runner, store, job, _ = setup(tmp_path, tieba, responder, {"mode": mode, "query": "test", "creators": ["portrait"], "forums": ["测试"]})
    assert (await runner.run(job["id"]))["status"] == "complete"
    assert store.observations(job["id"])[0]["payload"]["title"] == "源帖子"


def zh_answer(identity="321"):
    return {"id": identity, "type": "answer", "content": "<p>答案正文</p>", "question": {"id": 123},
        "created_time": 1700000000, "updated_time": 1700000100, "voteup_count": 5, "comment_count": 1,
        "author": {"id": "private-author", "name": "知乎作者", "avatar_url": "removed-personal-field"}}


@pytest.mark.asyncio
async def test_zhihu_html_detail_signed_root_and_child_cursor_pages(tmp_path):
    def responder(request):
        if request.url.path == "/":
            return httpx.Response(200, text="home", headers={"set-cookie": "d_c0=fixture-signing-state; Domain=.zhihu.com; Path=/"})
        assert request.headers["x-zse-96"].startswith("2.0_")
        if "/answer/" in request.url.path:
            return httpx.Response(200, text='<script id="js-initialData">' + json.dumps({"initialState": {"entities": {"answers": {"321": zh_answer()}}}}) + '</script>')
        root = request.url.path.endswith("root_comment")
        cursor = request.url.params["offset"]
        item = {"type": "comment", "id": "c1" if root else "c2" if not cursor else "c3", "reply_comment_id": "0" if root else "c1",
            "content": "<p>评论</p>", "created_time": 1700000001, "child_comment_count": 2 if root else 0,
            "author": {"member": {"id": "private-author", "name": "知乎作者"}}}
        return httpx.Response(200, json={"data": [item], "paging": {"is_end": root or bool(cursor),
            "next": "https://www.zhihu.com/irrelevant?offset=opaque-next"}})
    runner, store, job, _ = setup(tmp_path, zhihu, responder, {"urls": ["https://www.zhihu.com/question/123/answer/321"], "max_comments": 5, "include_replies": True})
    result = await runner.run(job["id"])
    assert result["status"] == "complete", result
    rows = store.observations(job["id"])
    assert len(rows) == 4 and next(r for r in rows if r["kind"] == "answer")["payload"]["content_text"] == "答案正文"
    assert "private-author" not in json.dumps(rows) and "fixture-signing-state" not in json.dumps(rows)
    assert store.checkpoint(job["id"], "zhihu:replies:c1")["exhausted"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["search", "creator"])
async def test_zhihu_search_and_creator_resume_mid_page(tmp_path, mode):
    requests = []
    def responder(request):
        if request.url.path == "/":
            return httpx.Response(200, text="home", headers={"set-cookie": "d_c0=fixture; Domain=.zhihu.com; Path=/"})
        requests.append(request.url.params["offset"])
        data = [zh_answer("321"), zh_answer("322"), zh_answer("323")]
        if mode == "search":
            data = [{"type": "search_result", "object": item} for item in data]
        return httpx.Response(200, json={"data": data, "paging": {"is_end": True}})
    runner, store, job, _ = setup(tmp_path, zhihu, responder, {"mode": mode, "query": "fixture", "creators": ["test-user"], "content_types": ["answer"], "max_items": 2})
    assert (await runner.run(job["id"]))["status"] == "partial"
    stream = "zhihu:search:fixture" if mode == "search" else "zhihu:creator:" + zhihu.anonymize_user_id("test-user") + ":answer"
    cp = store.checkpoint(job["id"], stream)
    assert cp["cursor"] == 0 and not cp["exhausted"]
    store.transition(job["id"], "pending")
    assert (await runner.run(job["id"]))["status"] == "partial"
    assert requests == ["0"] and store.counts(job["id"])["records"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("module,params", [(weibo, {"ids": ["123"]}), (tieba, {"ids": ["123"]}), (zhihu, {"urls": ["https://www.zhihu.com/p/123"]})])
async def test_auth_failures_are_never_successful_empty_pages(tmp_path, module, params):
    calls = []
    def denied(request):
        calls.append(request)
        return httpx.Response(401)
    runner, store, job, _ = setup(tmp_path, module, denied, params)
    result = await runner.run(job['id'])
    assert result['status'] == 'partial'
    assert result['summary']['reason'] == 'login_required'
    assert result['summary']['access_pause']['http_status'] == 401
    assert result['summary']['coverage_complete'] is False and len(calls) == 1
    assert store.counts(job["id"])["records"] == 0


def test_zhihu_missing_paging_does_not_become_end():
    with pytest.raises(zhihu.APIError):
        zhihu.page_cursor({"data": []})
    assert zhihu.page_cursor({"paging": {"is_end": False, "next": "https://www.zhihu.com/?offset=opaque_2"}}) == ("opaque_2", False)
