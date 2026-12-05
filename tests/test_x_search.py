"""Grok X Search: MockTransport and injected fetchers only; no billed requests."""
import json
from pathlib import Path

import httpx
import pytest

from research_crawler.core.jobs import JobRunner
from research_crawler.core.model_profiles import ModelProfileStore
from research_crawler.core.paths import AppPaths
from research_crawler.core.store import Store
from research_crawler.search import x_search as xs

KEY = "fixture-xai-key-not-real"

RESPONSE = {
    "id": "resp_fixture", "status": "completed",
    "output": [
        {"type": "custom_tool_call", "name": "x_keyword_search"},
        {"type": "message", "content": [{"type": "output_text",
            "text": "Builders like the CLI [[1]](https://x.com/xai/status/111) but some report limits [[2]](https://x.com/i/status/222).",
            "annotations": [
                {"type": "url_citation", "url": "https://x.com/xai/status/111", "start_index": 25, "end_index": 57, "title": "1"},
                {"type": "url_citation", "url": "https://x.com/i/status/222", "start_index": 80, "end_index": 110, "title": "2"},
                {"type": "url_citation", "url": "https://docs.x.ai/overview", "start_index": 0, "end_index": 1, "title": "3"},
            ]}]}],
    "citations": ["https://x.com/xai/status/111", "https://twitter.com/dev_b/status/333?s=20", "https://x.com/i/user/9"],
    "usage": {"input_tokens": 1200, "output_tokens": 300, "secret": "x",
              "server_side_tool_usage_details": {"x_search_calls": 2, "x_posts_fetched": 44, "mcp_calls": 0}},
}


def oembed(handle, text):
    return {"author_name": handle.title(), "author_url": f"https://twitter.com/{handle}",
            "html": f'<blockquote class="twitter-tweet"><p lang="en" dir="ltr">{text}<br>second line</p>&mdash; '
                    f'{handle} (@{handle}) <a href="https://twitter.com/{handle}/status/1">December 4, 2026</a></blockquote>'}


def runtime(tmp_path, handler):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    runner.register("x.search", handler)
    return store, runner


def test_parse_response_keeps_cited_posts_in_order_and_only_numeric_usage():
    parsed = xs.parse_response(RESPONSE)
    assert [p["id"] for p in parsed["posts"]] == ["111", "222", "333"]
    assert parsed["posts"][1] == {"id": "222", "handle": None, "url": "https://x.com/i/status/222"}
    assert parsed["posts"][2]["url"] == "https://x.com/dev_b/status/333"
    assert parsed["usage"] == {"input_tokens": 1200, "output_tokens": 300, "x_search_calls": 2, "x_posts_fetched": 44}
    assert "limits" in parsed["overview"]


@pytest.mark.parametrize("params,message", [
    ({"query": "q"}, "xai_profile"),
    ({"query": "", "xai_profile": "g"}, "query"),
    ({"query": "q", "xai_profile": "g", "allowed_handles": ["a"], "excluded_handles": ["b"]}, "combined"),
    ({"query": "q", "xai_profile": "g", "allowed_handles": ["bad handle"]}, "invalid"),
    ({"query": "q", "xai_profile": "g", "from_date": "2026-12-01T00:00"}, "YYYY-MM-DD"),
    ({"query": "q", "xai_profile": "g", "from_date": "2026-12-02", "to_date": "2026-12-01"}, "earlier"),
    ({"query": "q", "xai_profile": "g", "limit": 21}, "limit"),
])
def test_parameters_reject_invalid_input(params, message):
    with pytest.raises(ValueError, match=message):
        xs.parameters(params)


def test_tool_config_maps_filters_to_x_search_fields():
    options = xs.parameters({"query": "q", "xai_profile": "g", "allowed_handles": ["@xai", "xai"],
                             "from_date": "2026-11-01", "to_date": "2026-12-01"})
    assert xs.tool_config(options) == {"type": "x_search", "allowed_x_handles": ["xai"],
                                       "from_date": "2026-11-01", "to_date": "2026-12-01"}


def test_parse_oembed_reads_text_author_and_label():
    post = xs.parse_oembed(oembed("dev_a", "Grok &amp; X search"))
    assert post["text"] == "Grok & X search\nsecond line"
    assert post["author_handle"] == "dev_a" and post["posted_label"] == "December 4, 2026"
    with pytest.raises(xs.XSearchError):
        xs.parse_oembed({"html": "<div>no quote</div>"})


async def test_request_grok_sends_responses_call_with_profile_and_never_leaks_body(tmp_path):
    ModelProfileStore(tmp_path).save("grok", provider="xai", base_url="https://api.x.ai/v1", model="grok-4.7", api_key=KEY)
    seen = {}

    def handler(request):
        seen["url"], seen["auth"], seen["body"] = str(request.url), request.headers["authorization"], json.loads(request.content)
        return httpx.Response(200, json=RESPONSE)

    class Ctx:
        paths = AppPaths.discover(tmp_path)
        params = {}
    options = xs.parameters({"query": "grok build", "xai_profile": "grok", "excluded_handles": ["spam"]})
    found = await xs.request_grok(Ctx(), options, transport=httpx.MockTransport(handler))
    assert seen["url"] == "https://api.x.ai/v1/responses" and seen["auth"] == "Bearer " + KEY
    assert seen["body"]["model"] == "grok-4.7" and seen["body"]["store"] is False
    assert seen["body"]["tools"] == [{"type": "x_search", "excluded_x_handles": ["spam"]}]
    assert found["posts"][0]["id"] == "111" and KEY not in json.dumps(found)

    async def failing(request):
        return httpx.Response(401, text=f"bad key {KEY}")
    with pytest.raises(xs.XSearchError) as error:
        await xs.request_grok(Ctx(), options, transport=httpx.MockTransport(failing))
    assert error.value.code == "grok_http_401" and KEY not in str(error.value)


async def test_request_grok_requires_an_xai_profile(tmp_path):
    ModelProfileStore(tmp_path).save("oa", provider="openai", base_url="https://api.openai.com/v1", model="m", api_key=KEY)

    class Ctx:
        paths = AppPaths.discover(tmp_path)
        params = {}
    with pytest.raises(xs.XSearchError, match="xai_profile_required"):
        await xs.request_grok(Ctx(), xs.parameters({"query": "q", "xai_profile": "oa"}))
    with pytest.raises(xs.XSearchError, match="xai_profile_unavailable"):
        await xs.request_grok(Ctx(), xs.parameters({"query": "q", "xai_profile": "missing"}))


async def test_job_saves_post_text_as_evidence_and_resume_does_not_rebill(tmp_path):
    calls = {"grok": 0, "posts": []}
    flaky = {"222": 1}

    async def grok(context, options):
        calls["grok"] += 1
        return {**xs.parse_response(RESPONSE), "model": "grok-4.7", "profile_revision": "r"}

    async def post(context, ref):
        calls["posts"].append(ref["id"])
        if ref["id"] == "333":
            raise xs.XSearchError("post_unavailable")
        if flaky.get(ref["id"]):
            flaky[ref["id"]] -= 1
            raise httpx.ConnectError("offline")
        return xs.parse_oembed(oembed({"111": "xai", "222": "dev_c"}[ref["id"]], f"post {ref['id']}"))

    async def handler(context):
        return await xs.x_search(context, grok_fetch=grok, post_fetch=post)

    store, runner = runtime(tmp_path, handler)
    job = store.create_job("x.search", {"query": "grok build", "xai_profile": "grok", "limit": 5})
    first = await runner.run(job["id"])
    assert first["status"] == "partial" and first["summary"]["returned"] == 1
    failures = {p["id"]: p.get("failure") for p in first["summary"]["posts"]}
    assert failures == {"111": None, "222": "ConnectError", "333": "post_unavailable"}

    store.transition(job["id"], "pending")
    second = await runner.run(job["id"])
    assert second["status"] == "complete" and second["summary"]["returned"] == 2
    assert calls["grok"] == 1, "a resumed job must not repeat the billed Grok call"
    assert calls["posts"].count("111") == 1 and calls["posts"].count("333") == 1

    records = {(r["source"], r["kind"]): r for r in store.observations(job["id"])}
    overview = records[("grok", "x_search_overview")]
    assert overview["payload"]["source_usable"] is False and overview["coverage"]["evidence"] is False
    posts = [r for r in store.observations(job["id"]) if r["source"] == "x"]
    assert {p["payload"]["url"] for p in posts} == {"https://x.com/xai/status/111", "https://x.com/dev_c/status/222"}
    assert all(p["coverage"]["source_page_fetched"] for p in posts)


async def test_pause_during_post_retrieval_keeps_search_and_read_posts(tmp_path):
    from research_crawler.core.jobs import JobControl
    calls = {"grok": 0, "pause": True}

    async def grok(context, options):
        calls["grok"] += 1
        return {**xs.parse_response(RESPONSE), "model": "grok-4.7", "profile_revision": "r"}

    async def post(context, ref):
        if ref["id"] == "222" and calls.pop("pause", False):
            raise JobControl("pause")
        return xs.parse_oembed(oembed({"111": "xai", "222": "dev_c", "333": "dev_b"}[ref["id"]], f"post {ref['id']}"))

    async def handler(context):
        return await xs.x_search(context, grok_fetch=grok, post_fetch=post)

    store, runner = runtime(tmp_path, handler)
    job = store.create_job("x.search", {"query": "q", "xai_profile": "grok"})
    assert (await runner.run(job["id"]))["status"] == "paused"
    saved = {r["source"] for r in store.observations(job["id"])}
    assert saved == {"grok", "x"}, "the overview and the post read before the pause must be committed"

    store.transition(job["id"], "pending")
    result = await runner.run(job["id"])
    assert result["status"] == "complete" and result["summary"]["returned"] == 3
    assert calls["grok"] == 1


async def test_grok_failure_is_reported_without_post_requests(tmp_path):
    async def grok(context, options):
        raise xs.XSearchError("grok_http_429")

    async def post(context, ref):
        raise AssertionError("no post fetch after a failed search")

    async def handler(context):
        return await xs.x_search(context, grok_fetch=grok, post_fetch=post)

    store, runner = runtime(tmp_path, handler)
    job = store.create_job("x.search", {"query": "q", "xai_profile": "grok"})
    result = await runner.run(job["id"])
    assert result["status"] == "partial"
    assert result["summary"]["search_status"] == "grok_unavailable" and result["summary"]["reason"] == "grok_http_429"
    assert store.observations(job["id"]) == []


def test_xai_profiles_are_supported_and_listed_without_key(tmp_path):
    saved = ModelProfileStore(tmp_path).save("grok", provider="xai", base_url="https://api.x.ai/v1/",
                                             model="grok-4.7", api_key=KEY)
    assert saved["provider"] == "xai" and saved["base_url"] == "https://api.x.ai/v1"
    assert KEY not in json.dumps(ModelProfileStore(tmp_path).list())


def test_parse_oembed_reads_a_recorded_live_response():
    # Recorded from publish.x.com on 2026-12-05.
    data = json.loads((Path(__file__).parent / "fixtures" / "x_oembed_real.json").read_text(encoding="utf-8"))
    post = xs.parse_oembed(data)
    assert post["text"].startswith("Entering Twitter HQ") and "pic.twitter.com/D68z4K2wq7" in post["text"]
    assert post["author_handle"] == "elonmusk" and post["posted_label"] == "October 26, 2022"


async def test_post_text_is_requested_from_the_current_oembed_host(tmp_path):
    seen = []

    def handler(request):
        seen.append(request.url)
        return httpx.Response(200, json=oembed("xai", "hello"))

    class Ctx:
        params = {}
    import research_crawler.search.x_search as module
    original = module.open_http

    async def fake_open_http(context, **kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    module.open_http = fake_open_http
    try:
        post = await xs.request_oembed(Ctx(), {"id": "1", "handle": "xai", "url": "https://x.com/xai/status/1"})
    finally:
        module.open_http = original
    assert seen[0].host == "publish.x.com" and seen[0].params["url"] == "https://x.com/xai/status/1"
    assert post["text"].startswith("hello")
