"""Explain failures to callers without repeating anything a job or a source supplied."""
from __future__ import annotations

import difflib
import re
import sqlite3
from functools import lru_cache
from pathlib import Path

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


def ignored_parameters(params: dict) -> list[dict]:
    """Top-level parameter names that nothing in the package can read, such as a misspelling."""
    names = [key for key in params if isinstance(key, str) and key not in _known_names()]
    if not names:
        return []
    candidates = [name for name in _known_names() if "_" in name or len(name) > 3]
    return [{"name": name[:80], "closest": next(iter(difflib.get_close_matches(name, candidates, n=1, cutoff=.8)), None)}
            for name in sorted(names)[:20]]
