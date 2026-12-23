"""X (Twitter) discovery through Grok's server-side X Search, with public post text as evidence.

Grok finds posts; it does not become the evidence. The model's summary is stored for
orientation only (``source_usable: False``). Each cited post is then read through X's
public oEmbed endpoint, and only that text enters local search and answers.

A resumed job never repeats the billed Grok call once its post list is saved; only
post-text retrieval that failed earlier is retried.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from datetime import date
from urllib.parse import urlencode

import httpx
from bs4 import BeautifulSoup

from ..core.accounts import ProxyStore
from ..core.jobs import BudgetExceeded, JobContext
from ..core.model_profiles import ModelProfileStore
from ..core.records import Record
from ..core.sessions import budget_for, controlled, open_http

STREAM = "x_search"
OEMBED = "https://publish.x.com/oembed"
HANDLE = re.compile(r"[A-Za-z0-9_]{1,15}")
STATUS_URL = re.compile(r"^https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,15}|i(?:/web)?)/status(?:es)?/(\d{1,25})", re.I)
USAGE_KEYS = {"input_tokens", "output_tokens", "total_tokens", "prompt_tokens", "completion_tokens"}
TOOL_USAGE_KEYS = {"x_search_calls", "x_posts_fetched", "x_users_fetched", "web_search_calls"}

INSTRUCTION = (
    "Search X for posts that are directly relevant to the request below. "
    "Prefer original posts over reposts and cover different viewpoints when they exist. "
    "Write a short neutral overview, and cite every post you rely on inline with its URL. "
    "Do not invent posts or URLs.\n\nRequest: "
)


class XSearchError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _handles(value, field):
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 20:
        raise ValueError("allowed_handles and excluded_handles take a list of at most 20 X handles")
    cleaned = []
    for item in value:
        handle = item.lstrip("@") if isinstance(item, str) else ""
        if not HANDLE.fullmatch(handle):
            raise ValueError("invalid X handle: it has 1 to 15 letters, digits or underscores")
        cleaned.append(handle)
    return list(dict.fromkeys(cleaned))


def _day(value, field):
    if value is None:
        return None
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    raise ValueError("from_date and to_date must be written as YYYY-MM-DD")


def parameters(params: dict) -> dict:
    query = params.get("query", "")
    if not isinstance(query, str) or not query.strip() or len(query) > 300:
        raise ValueError("query must contain 1..300 characters")
    limit = params.get("limit", 8)
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("limit must be 1..20")
    profile = params.get("xai_profile")
    if not isinstance(profile, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", profile):
        raise ValueError("x.search requires xai_profile, the name of a saved xai model API profile")
    allowed = _handles(params.get("allowed_handles"), "allowed_handles")
    excluded = _handles(params.get("excluded_handles"), "excluded_handles")
    if allowed and excluded:
        raise ValueError("allowed_handles and excluded_handles cannot be combined")
    start, end = _day(params.get("from_date"), "from_date"), _day(params.get("to_date"), "to_date")
    if start and end and start >= end:
        raise ValueError("from_date must be earlier than to_date (to_date is exclusive)")
    fetch_posts = params.get("fetch_posts", True)
    if type(fetch_posts) is not bool:
        raise ValueError("fetch_posts must be a boolean")
    return {"query": query.strip(), "limit": limit, "profile": profile, "allowed": allowed,
            "excluded": excluded, "from_date": start, "to_date": end, "fetch_posts": fetch_posts}


def tool_config(options: dict) -> dict:
    tool = {"type": "x_search"}
    if options["allowed"]:
        tool["allowed_x_handles"] = options["allowed"]
    if options["excluded"]:
        tool["excluded_x_handles"] = options["excluded"]
    if options["from_date"]:
        tool["from_date"] = options["from_date"]
    if options["to_date"]:
        tool["to_date"] = options["to_date"]
    return tool


def post_ref(url: str) -> dict | None:
    match = STATUS_URL.match(url.strip()) if isinstance(url, str) else None
    if not match:
        return None
    handle = match.group(1)
    if handle.lower() in {"i", "i/web"}:
        handle = None  # X's handle-less permalink form
    post_id = match.group(2)
    return {"id": post_id, "handle": handle,
            "url": f"https://x.com/{handle or 'i'}/status/{post_id}"}


def parse_response(data: dict) -> dict:
    """Extract the overview text, cited X posts (in citation order) and numeric usage."""
    texts, urls = [], []
    for item in data.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for block in item.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "output_text":
                if isinstance(block.get("text"), str):
                    texts.append(block["text"])
                for note in block.get("annotations") or []:
                    if isinstance(note, dict) and note.get("type") == "url_citation":
                        urls.append(note.get("url"))
    urls.extend(u for u in data.get("citations") or [] if isinstance(u, str))
    posts, seen = [], set()
    for url in urls:
        ref = post_ref(url)
        if ref and ref["id"] not in seen:
            seen.add(ref["id"])
            posts.append(ref)
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    counters = {k: v for k, v in usage.items() if k in USAGE_KEYS and type(v) is int and v >= 0}
    details = usage.get("server_side_tool_usage_details")
    if isinstance(details, dict):
        counters.update({k: v for k, v in details.items() if k in TOOL_USAGE_KEYS and type(v) is int and v >= 0})
    return {"overview": "\n\n".join(t.strip() for t in texts if t.strip()), "posts": posts, "usage": counters,
            "response_id": data.get("id") if isinstance(data.get("id"), str) else None}


async def request_grok(context: JobContext, options: dict, *, transport=None) -> dict:
    """One billed Responses API call with the X Search tool. Errors are sanitized."""
    try:
        profile = ModelProfileStore(context.paths.root).load(options["profile"])
    except (OSError, ValueError, KeyError, RuntimeError):
        raise XSearchError("xai_profile_unavailable") from None
    if profile["provider"] != "xai":
        raise XSearchError("xai_profile_required")
    timeout = min(300.0, max(10.0, float(context.params.get("grok_timeout_seconds", 180))))
    try:  # The same saved proxy as post retrieval, for networks that cannot reach api.x.ai directly.
        proxy = ProxyStore(context.paths).get(context.params.get("proxy_id")) if transport is None else None
    except (KeyError, OSError, ValueError):
        raise XSearchError("proxy_unavailable") from None
    payload = {"model": profile["model"], "input": [{"role": "user", "content": INSTRUCTION + options["query"]}],
               "tools": [tool_config(options)], "store": False}
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, transport=transport, proxy=proxy,
                                 timeout=httpx.Timeout(timeout, connect=min(timeout, 10))) as client:
        try:
            async with client.stream("POST", profile["base_url"] + "/responses", json=payload,
                                     headers={"Authorization": "Bearer " + profile["api_key"]}) as response:
                if response.status_code != 200:
                    raise XSearchError("grok_http_" + str(response.status_code))
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > 4_000_000:
                        raise XSearchError("grok_response_byte_limit")
        except httpx.HTTPError:
            raise XSearchError("grok_request_failed") from None
    try:
        data = json.loads(body)
    except ValueError:
        raise XSearchError("grok_invalid_json") from None
    if not isinstance(data, dict) or data.get("status") not in (None, "completed"):
        raise XSearchError("grok_incomplete_response")
    return {**parse_response(data), "model": profile["model"], "profile_revision": profile["revision"]}


def parse_oembed(data: dict) -> dict:
    html = data.get("html") if isinstance(data, dict) else None
    if not isinstance(html, str) or "<blockquote" not in html:
        raise XSearchError("oembed_unexpected_response")
    quote = BeautifulSoup(html, "html.parser").find("blockquote")
    paragraph = quote.find("p") if quote else None
    if paragraph is None:
        raise XSearchError("oembed_unexpected_response")
    for br in paragraph.find_all("br"):
        br.replace_with("\n")
    text = paragraph.get_text().strip()
    links = quote.find_all("a")
    posted = links[-1].get_text(strip=True) if links else None
    author_url = data.get("author_url") if isinstance(data.get("author_url"), str) else ""
    handle = author_url.rstrip("/").rsplit("/", 1)[-1] if author_url else None
    if not text:
        raise XSearchError("oembed_empty_text")
    return {"text": text, "author_name": data.get("author_name"), "author_handle": handle if handle and HANDLE.fullmatch(handle) else None,
            "posted_label": posted, "html_sha256": hashlib.sha256(html.encode("utf-8")).hexdigest()}


async def request_oembed(context: JobContext, ref: dict) -> dict:
    client = await open_http(context, platform="x", headers={"User-Agent": "ResearchCrawler/0.1 (local research)"},
                             timeout=min(30, max(1, float(context.params.get("timeout_seconds", 15)))))
    url = OEMBED + "?" + urlencode({"url": ref["url"], "omit_script": "true", "dnt": "true"})
    response = await client.get(url)
    if response.status_code == 404:
        raise XSearchError("post_unavailable")  # deleted, protected or age-restricted
    if response.status_code != 200 or len(response.content) > 500_000:
        raise XSearchError("oembed_http_" + str(response.status_code))
    try:
        return parse_oembed(response.json())
    except ValueError as error:
        raise error if isinstance(error, XSearchError) else XSearchError("oembed_invalid_json")


def _post_record(query: str, ref: dict, post: dict) -> Record:
    handle = post["author_handle"] or ref["handle"]
    url = f"https://x.com/{handle or 'i'}/status/{ref['id']}"
    payload = {"title": f"@{handle} on X" if handle else "Post on X", "text": post["text"], "url": url, "post_id": ref["id"],
               "author_name": post["author_name"], "author_handle": handle, "posted_label": post["posted_label"],
               "query": query, "discovered_by": "grok_x_search", "retrieval": "x_public_oembed",
               "oembed_html_sha256": post["html_sha256"]}
    return Record("x", "post", ref["id"], url, payload,
                  coverage={"complete": True, "scope": "public_post_text", "source_page_fetched": True,
                            "media_included": False, "replies_included": False})


def _summary_record(query: str, found: dict, options: dict) -> Record:
    payload = {"title": "Grok X Search overview", "overview": found["overview"], "query": query,
               "cited_posts": [p["url"] for p in found["posts"]], "model": found["model"],
               "response_id": found["response_id"], "tool": tool_config(options), "usage": found["usage"],
               "source_usable": False, "note": "Model summary for orientation. Use the post records as evidence."}
    return Record("grok", "x_search_overview", hashlib.sha256(json.dumps([query, tool_config(options)]).encode()).hexdigest(),
                  "https://x.com/search?" + urlencode({"q": query}), payload,
                  coverage={"complete": False, "scope": "model_summary", "evidence": False})


async def x_search(context: JobContext, *, grok_fetch=request_grok, post_fetch=request_oembed) -> dict:
    options = parameters(context.params)
    checkpoint = await context.checkpoint(STREAM)
    if checkpoint and checkpoint["exhausted"]:
        return dict(checkpoint["metadata"]["summary"])
    revision = checkpoint["revision"] if checkpoint else 0
    state = dict(checkpoint["metadata"].get("state", {})) if checkpoint else {}
    started = time.monotonic()

    def build_summary(status):
        return {"status": status, "mode": "grok_x_search", "query": options["query"],
                "tool": tool_config(options), "model": state["model"], "grok_response_id": state["response_id"],
                "posts_cited": state["candidates"], "posts": [{**p, **state["fetched"].get(p["id"], {}),
                    **({"failure": state["failures"][p["id"]]} if p["id"] in state["failures"] else {})} for p in state["posts"]],
                "returned": len(state["fetched"]), "limit": options["limit"], "usage": state["usage"],
                "post_text_retrieval": "x_public_oembed" if options["fetch_posts"] else "skipped",
                "evidence_note": "Only post records carry source text; the Grok overview is not evidence.",
                "coverage": {"scope": "grok_selected_posts", "full_x_coverage": False, "replies_included": False},
                "requests": budget_for(context).requests, "elapsed_seconds": round(time.monotonic() - started, 3)}

    async def save(records, *, exhausted=False, status="partial"):
        # Every commit carries the full state, so a pause, interruption or time limit at any
        # point keeps the billed search and each post already read.
        nonlocal revision
        summary = build_summary(status)
        result = await context.commit_page(STREAM, records, next_cursor=None, exhausted=exhausted,
                                           expected_revision=revision, metadata={"summary": summary, "state": state})
        revision = result["revision"]
        return summary

    if "posts" not in state:
        await context.check_control()
        try:
            found = await controlled(context, grok_fetch(context, options))
        except XSearchError as error:
            # Same convention as web.search providers: report the reason, keep the job resumable.
            summary = {"status": "partial", "mode": "grok_x_search", "query": options["query"],
                       "search_status": "grok_unavailable", "reason": error.code, "tool": tool_config(options),
                       "posts": [], "returned": 0, "limit": options["limit"],
                       "evidence_note": "No posts were found because the Grok X Search call did not complete."}
            await context.commit_page(STREAM, [], next_cursor=None, exhausted=False, expected_revision=revision,
                                      metadata={"summary": summary, "state": state})
            return summary
        state = {"posts": found["posts"][:options["limit"]], "candidates": len(found["posts"]), "usage": found["usage"],
                 "model": found["model"], "response_id": found["response_id"], "fetched": {}, "failures": {}}
        await save([_summary_record(options["query"], found, options)])
    pending = [p for p in state["posts"] if p["id"] not in state["fetched"]
               and state["failures"].get(p["id"]) != "post_unavailable"] if options["fetch_posts"] else []
    for ref in pending:
        await context.check_control()
        try:
            post = await controlled(context, asyncio.wait_for(post_fetch(context, ref), 45))
        except (XSearchError, httpx.HTTPError, TimeoutError, BudgetExceeded) as error:
            state["failures"][ref["id"]] = getattr(error, "code", getattr(error, "reason", type(error).__name__))
            if isinstance(error, BudgetExceeded):
                break
            continue
        record = _post_record(options["query"], ref, post)
        state["fetched"][ref["id"]] = {"url": record.url, "reference": f"record:{record.key}@{record.content_hash}"}
        state["failures"].pop(ref["id"], None)
        await save([record])
    retryable = {k: v for k, v in state["failures"].items() if v != "post_unavailable"}
    done = not options["fetch_posts"] or not retryable
    return await save([], exhausted=done, status="complete" if done else "partial")
