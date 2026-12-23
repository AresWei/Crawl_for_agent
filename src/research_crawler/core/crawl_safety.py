"""Share site access holds and operator-supplied limits across collection jobs."""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import urlsplit


class CrawlAccessPaused(RuntimeError):
    """A site restriction or shared budget paused collection at a durable boundary."""

    def __init__(self, detail):
        super().__init__(detail["reason"])
        self.detail = detail
        self.summary = None


def access_scopes(url, platform):
    parsed = urlsplit(str(url))
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return ()
    host = parsed.hostname.lower().rstrip(".")
    from .accounts import PLATFORM_SITES, matches_domain

    scopes = {"host:" + host}
    for name, (_, domains) in PLATFORM_SITES.items():
        if name == "tieba":
            domains = ("tieba.baidu.com",)
        if name == "wb":
            domains = ("weibo.com", "weibo.cn")
        if name == platform or matches_domain(host, domains):
            scopes.add("platform:" + name)
    return tuple(sorted(scopes))


def _active_hold(db, scopes, now):
    marks = ",".join("?" for _ in scopes)
    row = db.execute(
        f"""SELECT scope, reason, http_status, resume_after, signal
            FROM crawl_access_holds WHERE scope IN ({marks})
            AND (resume_after IS NULL OR resume_after > ?)
            ORDER BY (resume_after IS NOT NULL) DESC, resume_after DESC LIMIT 1""",
        (*scopes, now),
    ).fetchone()
    return dict(row) if row else None


def _request_limits(context):
    if hasattr(context, "_crawl_request_limits"):
        return context._crawl_request_limits
    path = context.paths.root / "state" / "crawl-request-limits.json"
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        limits = {}
    else:
        if len(raw) > 32_768:
            raise ValueError("Crawl request policy is too large")
        limits = json.loads(raw)
        if not isinstance(limits, dict) or any(
            not key.startswith(("host:", "platform:")) or type(value) is not int or not 1 <= value <= 60_000
            for key, value in limits.items()
        ):
            raise ValueError("Crawl request policy requires requests-per-minute limits by scope")
    context._crawl_request_limits = limits
    return limits


def _admit(store, scopes, limits):
    with store.connection() as db:
        intervals = [(scope, 60 / limits[scope]) for scope in scopes if scope in limits]
        if intervals:
            db.execute("BEGIN IMMEDIATE")
        now = time.time()
        hold = _active_hold(db, scopes, now)
        if hold or not intervals:
            return hold
        for scope, _ in intervals:
            row = db.execute("SELECT next_at FROM crawl_request_pacing WHERE scope=?", (scope,)).fetchone()
            if row and row["next_at"] > now:
                return {"scope": scope, "reason": "shared_request_budget", "resume_after": row["next_at"]}
        for scope, interval in intervals:
            db.execute(
                """INSERT INTO crawl_request_pacing(scope,next_at) VALUES (?,?)
                   ON CONFLICT(scope) DO UPDATE SET next_at=excluded.next_at""",
                (scope, now + interval),
            )
    return None


async def before_crawl_request(context, url, *, platform="web"):
    scopes = access_scopes(url, platform)
    if not scopes:
        return
    held = await asyncio.to_thread(_admit, context.store, scopes, _request_limits(context))
    if held:
        error = CrawlAccessPaused(held)
        context._crawl_pause = error
        raise error


def _save_hold(store, scopes, reason, status, retry_after):
    signal = uuid.uuid4().hex
    with store.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        resume_after = (
            time.time() + max(1, retry_after) if reason == "rate_limited" and retry_after is not None else None
        )
        for scope in scopes:
            db.execute(
                """INSERT INTO crawl_access_holds(scope,reason,http_status,resume_after,signal)
                   VALUES (?,?,?,?,?) ON CONFLICT(scope,reason) DO UPDATE SET
                   http_status=excluded.http_status, signal=excluded.signal,
                   resume_after=CASE
                     WHEN crawl_access_holds.resume_after IS NULL OR excluded.resume_after IS NULL THEN NULL
                     ELSE MAX(crawl_access_holds.resume_after,excluded.resume_after) END""",
                (scope, reason, status, resume_after, signal),
            )
        return _active_hold(db, scopes, time.time())


async def pause_for_access(context, url, *, reason, platform="web", retry_after=None, status=None):
    scopes = access_scopes(url, platform)
    if not scopes:
        return
    held = await asyncio.to_thread(_save_hold, context.store, scopes, reason, status, retry_after)
    error = CrawlAccessPaused(held)
    context._crawl_pause = error
    raise error


def response_restriction(status, headers, *, platform="web"):
    if status == 429:
        from ..web.dispatch import retry_after_seconds

        return "rate_limited", retry_after_seconds(headers.get("retry-after"), now=datetime.now(timezone.utc))
    if headers.get("cf-mitigated", "").lower() == "challenge":
        return "challenge", None
    if status == 401:
        return "login_required", None
    if status == 403 or (platform != "web" and status in {412, 418, 461, 471}):
        return "access_denied", None
    if 300 <= status < 400:
        try:
            path = urlsplit(headers.get("location", "")).path.lower()
        except ValueError:
            return None
        if any(part in {"login", "signin", "captcha", "challenge"} for part in path.split("/")):
            return "challenge", None
    return None


def confirm_access_resume(db, summary, *, confirm):
    """Clear only a known manual hold, atomically with the job resume decision."""
    detail = summary.get("access_pause")
    if not isinstance(detail, dict):
        if confirm:
            raise ValueError("This task has no site access hold to confirm")
        return
    resume_after = detail.get("resume_after")
    if resume_after is not None and resume_after > time.time():
        raise ValueError("The site's waiting period has not ended")
    signal = detail.get("signal")
    if not isinstance(signal, str):
        return
    manual = db.execute(
        "SELECT 1 FROM crawl_access_holds WHERE signal=? AND resume_after IS NULL", (signal,),
    ).fetchone()
    if manual and not confirm:
        raise ValueError("Confirm that the site has restored authorised access before resuming")
    if manual:
        db.execute("DELETE FROM crawl_access_holds WHERE signal=? AND resume_after IS NULL", (signal,))
