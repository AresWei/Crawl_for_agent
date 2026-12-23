"""Explain failures to callers without repeating anything a job or a source supplied."""
from __future__ import annotations

import difflib
import re
import sqlite3
from functools import lru_cache
from pathlib import Path

import httpx

PACKAGE = Path(__file__).resolve().parents[1]


class BlockedAddress(ValueError):
    """A collection request pointed at this machine or a private network."""


def safe_message(error: BaseException) -> str | None:
    """Return the text of a ValueError only when this package wrote it as a fixed literal.

    Exception text can carry URLs, tokens or page content. A message that is a string
    constant of the raising function cannot, so it is safe to persist and return.
    """
    if not isinstance(error, ValueError) or len(error.args) != 1 or not isinstance(error.args[0], str):
        return None
    trace = error.__traceback__
    if trace is None:
        return None
    while trace.tb_next is not None:
        trace = trace.tb_next
    code = trace.tb_frame.f_code
    try:
        ours = Path(code.co_filename).resolve().is_relative_to(PACKAGE)
    except (OSError, ValueError):
        return None
    return error.args[0] if ours and error.args[0] in code.co_consts else None


_LIMITS = {"html_byte_budget": "The page is larger than max_html_bytes"}


class UnreadableEncoding(httpx.DecodingError, ValueError):
    """A compressed response this program refuses to unpack."""


def describe(error: BaseException) -> dict:
    """Type, plus a fixed explanation or an HTTP status when one is known."""
    detail = {"type": type(error).__name__}
    message = safe_message(error)
    if message:
        detail["message"] = message
    elif isinstance(error, sqlite3.OperationalError) and "locked" in str(error):
        detail["message"] = "The local database is busy; resume the task in a moment"
    elif type(error).__module__.startswith(("playwright", "patchright")) and "Executable doesn't exist" in str(error):
        detail["message"] = "The browser is not installed; run: python -m playwright install chromium"
    elif isinstance(error, httpx.ConnectError):
        detail["message"] = "The site could not be reached; check the address, or name a saved proxy in proxy_id if this network needs one"
    elif isinstance(error, httpx.TimeoutException):
        detail["message"] = "The site did not answer within timeout_seconds"
    elif isinstance(error, FileNotFoundError):
        detail["message"] = "A file this task needs was not found; check the path"
    elif isinstance(error, ValueError) and str(error).startswith(("invalid literal for int()", "could not convert string to float")):
        detail["message"] = "A parameter that must be a number holds something else"
    elif type(error).__name__ == "LimitReached" and str(error) in _LIMITS:
        detail["message"] = _LIMITS[str(error)]
    status = getattr(getattr(error, "response", None), "status_code", None)
    if type(status) is int:
        detail["status_code"] = status
    return detail


@lru_cache(maxsize=1)
def _known_names() -> frozenset[str]:
    # Any parameter this package reads appears in its source as an identifier or a literal.
    names: set[str] = set()
    for path in PACKAGE.rglob("*.py"):
        names.update(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", path.read_text(encoding="utf-8")))
    return frozenset(names)


_QUERY = {"q": "query", "keyword": "query", "keywords": "query", "count": "limit", "max_results": "limit", "top_k": "limit"}
# Names that another task understands, or that sound right, but that this task does not read.
_MIXED_UP = {
    "web.collect": {"url": "urls", "depth": "max_depth", "limit": "max_pages", "pages": "max_pages",
                    "timeout": "timeout_seconds", "proxy": "proxy_id", "selector": "css_selector", "wait": "wait_for"},
    "web.search": {**_QUERY, "proxy": "proxy_id"}, "search.local": _QUERY, "search.semantic": _QUERY,
    "answer.local": _QUERY, "answer.model": {**_QUERY, "backend": "answer_backend", "profile": "api_profile"},
    "research.answer": {"q": "query", "backend": "answer_backend", "profile": "api_profile", "proxy": "proxy_id"},
    "export.records": {"format": "formats"}, "report.build": {"format": "formats"},
    "media.download": {"url": "urls"},
    "platform.collect": {"limit": "max_posts", "count": "max_posts", "pages": "max_pages", "comments": "max_comments",
                         "proxy": "proxy_id"},
    "x.search": {"handles": "allowed_handles", "profile": "xai_profile", "api_profile": "xai_profile", "count": "limit"},
}


def ignored_parameters(params: dict, kind: str = "") -> list[dict]:
    """Parameter names that have no effect: unknown to the whole package, or a known mix-up for this task."""
    mixed_up = _MIXED_UP.get(kind, {})
    found = [{"name": name, "closest": mixed_up[name]} for name in params if name in mixed_up]
    names = [key for key in params if isinstance(key, str) and key not in mixed_up and key not in _known_names()]
    if names:
        candidates = [name for name in _known_names() if "_" in name or len(name) > 3]
        found += [{"name": name[:80], "closest": next(iter(difflib.get_close_matches(name, candidates, n=1, cutoff=.8)), None)}
                  for name in names[:20]]
    return sorted(found, key=lambda item: item["name"])
