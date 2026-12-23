"""Mark what a plain checkout cannot run, with the reason shown in the report.

``browser`` tests need the Playwright browsers. They are skipped when those are not
installed, except with RESEARCH_REQUIRE_BROWSERS=1, which CI sets so that nothing is
skipped there. ``upstream_source`` tests compare migrated code with the frozen
upstream trees, which docs/PROVENANCE.md keeps out of this repository.
"""
import os
from functools import lru_cache
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
UNPUBLISHED_TOOLS = {
    "test_comment_evidence_candidate.py": "scripts/comment_evidence_candidate.py",
    "test_comment_evidence_contract_v2.py": "scripts/comment_evidence_contract_v2.py",
    "test_research_blind_pack.py": "scripts/research-blind-pack.py",
}
collect_ignore = [name for name, tool in UNPUBLISHED_TOOLS.items() if not (ROOT / tool).is_file()]


def pytest_report_header():
    return [f"not collected: {name} (needs the maintainer's unpublished {UNPUBLISHED_TOOLS[name]})" for name in collect_ignore]


@lru_cache(maxsize=1)
def missing_browsers() -> tuple[str, ...]:
    from playwright.sync_api import sync_playwright
    with sync_playwright() as engine:
        return tuple(name for name in ("chromium", "firefox", "webkit")
                     if not Path(getattr(engine, name).executable_path).is_file())


def pytest_collection_modifyitems(config, items):
    # RESEARCH_TEST_PART=1/3 keeps every third test file, so CI can share the suite between jobs.
    if share := os.environ.get("RESEARCH_TEST_PART"):
        part, parts = map(int, share.split("/"))
        files = sorted({item.path for item in items})
        kept = set(files[part::parts])
        config.hook.pytest_deselected(items=[item for item in items if item.path not in kept])
        items[:] = [item for item in items if item.path in kept]
    upstream = (ROOT / "upstream").is_dir()
    browser_items = [item for item in items if item.get_closest_marker("browser")]
    absent = () if os.environ.get("RESEARCH_REQUIRE_BROWSERS") == "1" or not browser_items else missing_browsers()
    for item in browser_items:
        if absent:
            item.add_marker(pytest.mark.skip(reason="playwright install " + " ".join(absent)))
    for item in items:
        if item.get_closest_marker("upstream_source") and not upstream:
            item.add_marker(pytest.mark.skip(reason="needs the frozen upstream source trees, which are not published"))
