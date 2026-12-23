"""Local synthetic visible-reply coverage; no platform/account access."""
from contextlib import AsyncExitStack

import pytest

from research_crawler.core.jobs import JobContext
from research_crawler.core.paths import AppPaths
from research_crawler.core.store import Store
from research_crawler.platforms.xiaohongshu import collect_replies, comments, normalize_comment


@pytest.fixture
async def ctx(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    job = store.create_job("fixture.replies", {})
    store.transition(job["id"], "running", expected="pending")
    async with AsyncExitStack() as resources:
        yield JobContext(job["id"], {"replies": True}, store, paths, resources)


def comment(identity, **values):
    return {"id": str(identity), "content": "Synthetic visible comment", **values}


class Client:
    def __init__(self, *pages):
        self.pages = list(pages)
        self.calls = []

    async def api(self, path, values):
        self.calls.append((path, dict(values)))
        assert path in {"/api/sns/web/v2/comment/sub/page", "/api/sns/web/v2/comment/page"}
        assert self.pages, "Unexpected additional reply request"
        return self.pages.pop(0)


async def branch(ctx, client, item, **limits):
    return await collect_replies(ctx, client, "note", "fixture-token", item,
        normalize_comment("note", item), {"max_replies": 20, "max_pages": 5, **limits})


def cp(ctx, root="root"):
    return ctx.store.checkpoint(ctx.job_id, "xhs:replies:note:" + root)


@pytest.mark.parametrize("flag", [None, "false"])
async def test_missing_or_uncertain_root_flag_requires_existing_child_endpoint(ctx, flag):
    item = comment("root", sub_comment_count=2, sub_comment_has_more=flag)
    client = Client({"comments": [comment("a"), comment("b")], "has_more": False, "cursor": ""})
    result = await branch(ctx, client, item)
    assert result["complete"] and len(client.calls) == 1
    assert result["reply_coverage"]["expected_count"] == result["reply_coverage"]["actual_count"] == 2
    assert result["reply_coverage"]["root_has_more"] is None


async def test_missing_child_flag_is_partial_and_same_cursor_resumes(ctx):
    item = comment("root", sub_comment_count=2)
    client = Client({"comments": [comment("a")], "cursor": "unconfirmed"},
                    {"comments": [comment("a"), comment("b")], "has_more": False, "cursor": ""})
    first = await branch(ctx, client, item)
    assert not first["complete"] and first["reason"] == "missing_reply_pagination_flag"
    assert first["reply_coverage"]["actual_count"] == 1 and cp(ctx)["cursor"] == ""
    assert not cp(ctx)["exhausted"]
    second = await branch(ctx, client, item)
    assert second["complete"] and second["reply_coverage"]["actual_count"] == 2
    assert [call[1]["cursor"] for call in client.calls] == ["", ""]
    assert set(cp(ctx)["metadata"]["seen_ids"]) == {"a", "b"}


async def test_final_count_mismatch_retained_and_only_unfinished_branch_requested(ctx):
    pending = comment("root", sub_comment_count=3, sub_comments=[comment("a")], sub_comment_has_more=False)
    empty = comment("empty", sub_comment_count=0)
    client = Client({"comments": [comment("a"), comment("b")], "has_more": False, "cursor": ""},
                    {"comments": [comment("b"), comment("c")], "has_more": False, "cursor": ""})
    assert (await branch(ctx, client, empty))["complete"]
    first = await branch(ctx, client, pending)
    assert not first["complete"] and first["reason"] == "reply_count_mismatch"
    assert first["reply_coverage"]["actual_count"] == 2 and not cp(ctx)["exhausted"]
    assert (await branch(ctx, client, empty))["complete"]
    final = await branch(ctx, client, pending)
    assert final["complete"] and final["reply_coverage"]["actual_count"] == 3
    assert len(client.calls) == 2 and all(call[1]["root_comment_id"] == "root" for call in client.calls)
    assert cp(ctx)["metadata"]["reply_coverage"]["complete"]


async def test_record_cap_retains_input_cursor_and_deduplicates_replay(ctx):
    item = comment("root", sub_comment_count=3, sub_comments=[comment("a")],
                   sub_comment_has_more=True, sub_comment_cursor="next")
    response = {"comments": [comment("b"), comment("c")], "has_more": False, "cursor": ""}
    client = Client(response, response)
    result = await branch(ctx, client, item, max_replies=2)
    assert not result["complete"] and result["reason"] == "record_limit"
    assert result["reply_coverage"]["actual_count"] == 2 and cp(ctx)["cursor"] == "next"
    result = await branch(ctx, client, item, max_replies=3)
    assert result["complete"] and result["reply_coverage"]["actual_count"] == 3
    assert [call[1]["cursor"] for call in client.calls] == ["next", "next"]
    # Root metadata still says its embedded preview has more, but the durable
    # completed branch must not be reopened on the parent's required replay.
    assert (await branch(ctx, client, item, max_replies=3))["complete"]
    assert len(client.calls) == 2


async def test_page_cap_and_old_exhausted_checkpoint_repair(ctx):
    item = comment("root", sub_comment_count=2, sub_comment_has_more=False)
    await ctx.commit_page("xhs:replies:note:root", [], next_cursor=None, exhausted=True,
        metadata={"seen_ids": [], "seen_cursors": [], "reason": "end"})
    client = Client({"comments": [comment("a"), comment("b")], "has_more": False, "cursor": ""})
    first = await branch(ctx, client, item, max_pages=1)
    assert not first["complete"] and first["reason"] == "page_limit" and not client.calls
    final = await branch(ctx, client, item, max_pages=1)
    assert final["complete"] and len(client.calls) == 1


async def test_missing_continuation_cursor_retains_partial(ctx):
    item = comment("root", sub_comment_count=2)
    client = Client({"comments": [comment("a")], "has_more": True})
    result = await branch(ctx, client, item)
    assert not result["complete"] and result["reason"] == "missing_reply_cursor"
    assert result["reply_coverage"]["actual_count"] == 1 and not cp(ctx)["exhausted"]


async def test_not_requested_replies_are_not_claimed_complete(ctx):
    ctx.params["replies"] = False
    client = Client({"comments": [comment("root", sub_comment_count=8)], "has_more": False, "cursor": ""})
    result = await comments(ctx, client, "note", "fixture-token",
        {"max_comments": 5, "max_replies": 20, "max_pages": 5})
    assert result["complete"] and len(client.calls) == 1
    payload = ctx.store.observations(ctx.job_id)[0]["payload"]
    assert payload["reply_coverage"]["requested"] is False
    assert payload["reply_coverage"]["complete"] is None
    assert payload["reply_coverage"]["expected_count"] == 8


async def test_parent_comment_checkpoint_replays_only_unfinished_reply_branch(ctx):
    roots = {"comments": [comment("root", sub_comment_count=2, sub_comments=[comment("a")],
                        sub_comment_has_more=True, sub_comment_cursor="next"),
                        comment("empty", sub_comment_count=0)], "has_more": False, "cursor": ""}
    client = Client(roots, roots, {"comments": [comment("b")], "has_more": False, "cursor": ""})
    budget = {"max_comments": 2, "max_replies": 10, "max_pages": 1}
    first = await comments(ctx, client, "note", "fixture-token", budget)
    assert not first["complete"] and first["reason"] == "child_limit"
    parent = ctx.store.checkpoint(ctx.job_id, "xhs:comments:note")
    assert parent["metadata"]["child_pending"] and parent["cursor"] == ""
    final = await comments(ctx, client, "note", "fixture-token", budget)
    assert final["complete"]
    child_calls = [call for call in client.calls if call[0].endswith("/sub/page")]
    assert len(child_calls) == 1 and child_calls[0][1]["root_comment_id"] == "root"
    assert child_calls[0][1]["cursor"] == "next"
    assert cp(ctx)["metadata"]["reply_coverage"]["actual_count"] == 2
    assert cp(ctx, "empty")["metadata"]["reply_coverage"]["complete"]


async def test_new_more_signal_invalidates_previously_empty_branch(ctx):
    client = Client({"comments": [comment("a")], "has_more": False, "cursor": ""})
    assert (await branch(ctx, client, comment("root", sub_comment_count=0)))["complete"]
    changed = comment("root", sub_comment_count=0, sub_comment_has_more=True)
    result = await branch(ctx, client, changed)
    assert len(client.calls) == 1
    assert not result["complete"] and result["reason"] == "reply_count_mismatch"
    assert result["reply_coverage"]["actual_count"] == 1
