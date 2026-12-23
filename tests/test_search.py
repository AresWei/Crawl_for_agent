import pytest

from research_crawler.adapters.search import register
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.records import Record
from research_crawler.core.store import Store
from research_crawler.search import LocalSearch


def runtime(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    register(runner)
    return store, runner


def collect(store, *records):
    job = store.create_job("fixture.collect", {})
    store.transition(job["id"], "running")
    store.commit_page(job["id"], "fixture", records, next_cursor=None, exhausted=True)
    store.transition(job["id"], "complete")


@pytest.mark.asyncio
async def test_chinese_query_exact_excerpt_and_source_dates(tmp_path):
    store, runner = runtime(tmp_path)
    source = Record("web", "page", "one", "https://example.test/research",
                    {"title": "研究记录", "markdown": "我们研究中文证据检索的实际边界。"},
                    observed_at="2026-11-06T10:00:00Z", source_date="2025-01-02",
                    source_date_field="published_at", coverage={"scope": "excerpt_only"})
    collect(store, source)
    job = store.create_job("search.local", {"query": "中文证据", "limit": 2})
    result = await runner.run(job["id"])
    assert result["status"] == "complete"
    hit = result["summary"]["results"][0]
    assert hit["retrieval_method"] == "literal_substring"
    assert hit["reference"] == f"record:{source.key}@{source.content_hash}"
    assert hit["source_date"] == "2025-01-02" and hit["observed_at"] == "2026-11-06T10:00:00Z"
    assert hit["coverage"] == {"scope": "excerpt_only"}
    span = hit["excerpt_range"]
    assert hit["excerpt"] == source.payload[hit["excerpt_field"]][span["start"]:span["end"]]
    assert LocalSearch(store).search("中文证据")["returned"] == 1


@pytest.mark.asyncio
async def test_answer_is_cited_extract_only_and_no_evidence_is_not_an_answer(tmp_path):
    store, runner = runtime(tmp_path)
    collect(store, Record("web", "page", "one", "https://example.test/one",
                          {"text": "A telescope observed a distant star."}))
    job = store.create_job("answer.local", {"query": "telescope"})
    result = (await runner.run(job["id"]))["summary"]
    assert result["mode"] == "extractive_evidence" and result["model_used"] is False
    assert result["answer"] == "[1] A telescope observed a distant star."
    assert result["evidence"][0]["source_date"] is None
    assert result["evidence"][0]["citation"] == 1
    empty = store.create_job("answer.local", {"query": "unknown evidence"})
    missing = (await runner.run(empty["id"]))["summary"]
    assert missing["answer_status"] == "no_evidence"
    assert missing["answer"] is None and missing["evidence"] == []
    assert LocalSearch(store).search("telescope")["index"]["indexed_records"] == 1
    assert LocalSearch(store).search("telescope OR unknown")["results"] == []


def test_latest_observed_version_replaces_stale_index(tmp_path):
    store, _ = runtime(tmp_path)
    old = Record("web", "page", "one", "https://example.test/old", {"text": "obsolete finding"},
                 observed_at="2026-01-01T00:00:00Z")
    collect(store, old)
    search = LocalSearch(store)
    assert search.search("obsolete")["returned"] == 1
    latest = Record("web", "page", "one", "https://example.test/new", {"desc": "revised finding"},
                    observed_at="2026-01-02T00:00:00Z")
    collect(store, latest)
    assert search.search("obsolete")["results"] == []
    hit = search.search("revised")["results"][0]
    assert hit["content_hash"] == latest.content_hash and hit["url"].endswith("/new")
    assert hit["excerpt_field"] == "desc"
    assert search.search("revised")["index"]["updated_records"] == 0


def test_model_and_annotation_output_cannot_become_original_evidence(tmp_path):
    store, _ = runtime(tmp_path)
    collect(store, Record("web", "page", "source", "https://example.test/source", {"text": "Actual observation"}))
    for source in ("local_model", "comment_analysis", "web_search"):
        collect(store, Record(source, "report", source, "", {"text": "Invented conclusion"}))
    search = LocalSearch(store)
    assert search.search("Invented")["results"] == []
    assert search.search("Actual")["returned"] == 1
