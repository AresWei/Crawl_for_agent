"""Independent interruption review for source eligibility after capture."""
import asyncio

import pytest

from test_web import runtime
from research_crawler.search.local import LocalSearch
from research_crawler.search.semantic import _corpus
from research_crawler.web.cache import utc_now
from research_crawler.web.runtime import WebSession


@pytest.mark.asyncio
async def test_cancelled_browser_snapshot_keeps_blocking_exclusion(tmp_path, monkeypatch):
    _, store, runner = runtime(tmp_path)
    reached = asyncio.Event()
    url = "https://fixture.invalid/challenge"
    challenge = '<html><body><p>BlockedReviewMarker Pardon Our Interruption</p></body></html>'

    async def collect(self, address):
        # The real browser stores this snapshot before optional screenshots,
        # PDF or MHTML work. Cancellation can occur during those artifacts.
        self.snapshots[address] = {
            "html": challenge, "final_url": address, "status_code": 200,
            "artifacts": {}, "source_fetched_at": utc_now(),
        }
        reached.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(WebSession, "collect", collect)
    job = store.create_job("web.collect", {
        "urls": [url], "render": "browser", "detect_blocking": True,
        "max_pages": 1, "cache_mode": "enabled",
    })
    task = asyncio.create_task(runner.run(job["id"]))
    try:
        await asyncio.wait_for(reached.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    rows = store.observations(job["id"])
    assert len(rows) == 1 and rows[0]["payload"]["html"] == challenge
    assert rows[0]["payload"].get("source_usable") is False
    assert rows[0]["payload"]["blocking"]["status"] == "suspected_block"
    assert not LocalSearch(store).search("BlockedReviewMarker")["results"]
    assert not _corpus(store, {"source_job_id": job["id"]})[0]


@pytest.mark.asyncio
async def test_browser_http_error_is_unusable_even_when_not_challenge(tmp_path, monkeypatch):
    _, store, runner = runtime(tmp_path)
    url = "https://fixture.invalid/authentication"
    # Upstream explicitly exempts JSON-like data from its 403 heuristic. HTTP
    # authorization failure still must not become a successful answer source.
    original = '<html><body><pre>{"error":"BrowserErrorMarker not authorized"}</pre></body></html>'

    async def collect(self, address):
        return original, address, 403, {}, "browser"

    monkeypatch.setattr(WebSession, "collect", collect)
    job = store.create_job("web.collect", {
        "urls": [url], "render": "browser", "detect_blocking": True, "max_pages": 1,
    })
    result = await runner.run(job["id"])
    payload = store.observations(job["id"])[0]["payload"]
    assert payload["blocking"]["status"] == "clear"
    assert result["status"] == "partial"
    assert payload["source_usable"] is False
    assert not LocalSearch(store).search("BrowserErrorMarker")["results"]
