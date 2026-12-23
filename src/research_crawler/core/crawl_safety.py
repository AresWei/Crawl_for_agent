"""Share site access holds and operator-supplied limits across collection jobs."""
from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import urlsplit

from .errors import BlockedAddress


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


SERVICE_PORTS = frozenset({8946, 8950})
_PUBLIC_KINDS = frozenset({"research.answer", "web.search"})


def _is_private(address):
    value = ipaddress.ip_address(address.split("%", 1)[0])
    value = getattr(value, "ipv4_mapped", None) or value
    return not value.is_global or value.is_multicast


def _addresses(host):
    try:
        return [str(ipaddress.ip_address(host.strip("[]")))]
    except ValueError:
        pass
    if host == "localhost" or host.endswith(".localhost"):
        return ["127.0.0.1"]
    try:
        # inet_aton also accepts the short, decimal and octal spellings that browsers accept.
        return [socket.inet_ntoa(socket.inet_aton(host))]
    except (OSError, ValueError):
        return None


_FAKE_IP = ipaddress.ip_network("198.18.0.0/15")


def _resolved(host):
    try:
        found = sorted({item[4][0] for item in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)})
    except (OSError, UnicodeError):
        return []  # The request itself reports the lookup failure.
    # Clash, mihomo and sing-box answer every public name from this range in fake-ip
    # mode and look the name up at the proxy, so the answer says nothing about the target.
    if any(ipaddress.ip_address(value.split("%", 1)[0]) in _FAKE_IP for value in found if ":" not in value):
        return []
    return found


def _service_ports(paths):
    try:
        return SERVICE_PORTS | {int((paths.root / "state" / "service-port").read_text(encoding="ascii"))}
    except (OSError, ValueError):
        return SERVICE_PORTS


def _seed_urls(value):
    """URLs the task named itself; media tasks may list objects with backup URLs."""
    if isinstance(value, str):
        return [value] if value.startswith(("http://", "https://")) else []
    if isinstance(value, dict):
        value = list(value.values())
    return [url for item in value for url in _seed_urls(item)] if isinstance(value, list) else []


async def _host_addresses(context, host):
    known = getattr(context, "_host_addresses", None)
    if known is None:
        known = context._host_addresses = {}
    if host not in known:
        found = _addresses(host)
        if found is None:
            # A saved proxy does its own lookups; a local one would be wrong and would leak the name.
            found = [] if context.params.get("proxy_id") or context.params.get("proxy_policy") else \
                await asyncio.to_thread(_resolved, host)
        known[host] = found
    return known[host]


async def guard_network_scope(context, url):
    """Keep collection out of this program's own service and, by default, private networks.

    A task may read the private hosts named in its own seed URLs (local documentation, a
    LAN wiki). A public page, redirect, link or search result may not lead into a private
    address. ``network_scope`` overrides this: "public" never allows private addresses,
    "any" always does. The program's own local ports are never collected.
    """
    parsed = urlsplit(str(url))
    if parsed.scheme not in {"http", "https", "ws", "wss"} or not parsed.hostname:
        return
    scope = context.params.get("network_scope", "seeded")
    if scope not in {"seeded", "public", "any"}:
        raise ValueError("network_scope must be seeded, public or any")
    host = parsed.hostname.lower().rstrip(".")
    addresses = await _host_addresses(context, host)
    private = [value for value in addresses if _is_private(value)]
    if not private:
        return
    port = parsed.port or (443 if parsed.scheme in {"https", "wss"} else 80)
    if port in _service_ports(context.paths) and any(
            ipaddress.ip_address(value).is_loopback or ipaddress.ip_address(value).is_unspecified for value in private):
        raise BlockedAddress("The research service's own address cannot be collected")
    if scope == "any":
        return
    if scope == "seeded":
        seeds = _seed_urls(context.params.get("urls"))
        if not seeds and getattr(context, "kind", "") not in _PUBLIC_KINDS:
            return  # Not a URL task: platform, export and signing endpoints are fixed by the program.
        for seed in seeds:
            seed_host = (urlsplit(seed).hostname or "").lower().rstrip(".")
            if seed_host and (seed_host == host or set(private) & set(await _host_addresses(context, seed_host))):
                return
    raise BlockedAddress("A private or local network address was refused; set network_scope to any to allow it")


async def before_crawl_request(context, url, *, platform="web"):
    await guard_network_scope(context, url)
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
