import ast
from pathlib import Path

import pytest

from research_crawler.web.antibot_detector import is_blocked
from research_crawler.web.block_detection import assess_blocking


ROOT = Path(__file__).resolve().parents[1]
ARTICLE = "<!doctype html><html><body><article><h1>Research source</h1><p>" + (
    "This source contains a substantial ordinary article with concrete facts. " * 30
) + "</p></article></body></html>"


@pytest.mark.upstream_source
def test_upstream_algorithm_ast_retained():
    upstream = ROOT / "upstream/crawl4ai/crawl4ai-838869bdda93f25e6d50b3f50ae9577d9b19a586/crawl4ai/antibot_detector.py"
    integrated = ROOT / "src/research_crawler/web/antibot_detector.py"
    assert ast.dump(ast.parse(upstream.read_text(encoding="utf-8"))) == ast.dump(
        ast.parse(integrated.read_text(encoding="utf-8")))


@pytest.mark.parametrize(("status", "body", "reason"), [
    (200, '<html><body><form id="challenge-form" action="/?__cf_chl_f_tk=test">Check</form></body></html>', "Cloudflare challenge form"),
    (429, '{"error":"rate limit"}', "HTTP 429 Too Many Requests"),
    (403, '<!doctype html><html><body><p>Access Denied</p></body></html>', "HTTP 403"),
    (503, ARTICLE, "HTTP 503 with HTML content"),
])
def test_signal_is_excluded_but_not_claimed_proven(status, body, reason):
    evidence = assess_blocking(status, body, enabled=True)
    assert evidence["status"] == "suspected_block"
    assert evidence["blocked"] and evidence["exclude_from_answers"] and evidence["heuristic"]
    assert reason in evidence["reason"]
    assert evidence["limitations"]
    assert body not in str(evidence)


def test_ordinary_article_and_false_positive_are_distinct():
    clear = assess_blocking(200, ARTICLE, enabled=True)
    assert clear["status"] == "clear" and not clear["exclude_from_answers"]
    # A legitimate tiny HTML document demonstrates why this cannot be treated
    # as an authoritative anti-bot diagnosis or enabled without explanation.
    tiny = "<html><body><p>OK</p></body></html>"
    assert is_blocked(200, tiny)[0]
    assert assess_blocking(200, tiny)["status"] == "disabled"
    flagged = assess_blocking(200, tiny, enabled=True)
    assert flagged["status"] == "suspected_block"
    assert "legitimate small page" in flagged["limitations"][0]


@pytest.mark.parametrize("options,reason", [
    ({"source_kind": "raw"}, "caller_supplied_source"),
    ({"source_kind": "local"}, "caller_supplied_source"),
    ({"source_kind": "pdf"}, "binary_source"),
    ({"downloaded": True}, "binary_source"),
    ({"placeholder": True}, "placeholder_source"),
])
def test_raw_binary_placeholder_skip(options, reason):
    result = assess_blocking(429, "", enabled=True, **options)
    assert result["status"] == "skipped" and result["reason"] == reason
    assert result["blocked"] is None and not result["exclude_from_answers"]


def test_explicit_option_and_no_body_in_receipt():
    with pytest.raises(ValueError, match="boolean"):
        assess_blocking(200, ARTICLE, enabled="false")
    private = ARTICLE + '<script>window._pxAppId="private-value";</script>'
    receipt = assess_blocking(200, private, enabled=True, source_kind="browser")
    assert receipt["exclude_from_answers"]
    assert "private-value" not in str(receipt)


def test_large_challenge_deep_scan_retained():
    source = "<html><head><style>" + "a{}" * 6000 + "</style></head><body>blocked by network security</body></html>"
    evidence = assess_blocking(200, source, enabled=True)
    assert evidence["reason"] == "Network security block"
