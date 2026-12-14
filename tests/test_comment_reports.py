import asyncio
import hashlib
import json
from pathlib import Path

import pytest

from research_crawler.adapters.comment_reports import analyze_comments, build_report
from research_crawler.analysis.comments import rule_annotation, unknown_labels, validate_annotation
from research_crawler.analysis.reports import aggregate
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.records import Record
from research_crawler.core.store import Store
from research_crawler.intelligence.model_types import ModelCompletion


def runtime(tmp_path, texts=("视频精彩，谢谢", "价格太贵，很失望", "什么意思？"), source_status="partial"):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    source = store.create_job("platform.collect", {"platform": "bili"})
    store.transition(source["id"], "running")
    records = [Record("bili", "comment", str(index), f"https://example.test/video#reply{index}",
        {"content": text, "cookie": "NEVER_EXPORT_THIS", "author": "private"},
        source_date="2026-11-06T00:00:00Z", source_date_field="ctime") for index, text in enumerate(texts)]
    video = Record("bili", "video", "video", "https://example.test/video", {"content": "not a comment"})
    store.commit_page(source["id"], "source", records + [video], next_cursor=None, exhausted=True)
    store.transition(source["id"], source_status, summary={"coverage_complete": source_status == "complete"})
    runner = JobRunner(store, paths)
    runner.register("comments.analyze", analyze_comments)
    runner.register("report.build", build_report)
    return store, runner, source, records, video


@pytest.mark.asyncio
async def test_rules_process_real_comment_types_and_preserve_provenance(tmp_path):
    store, runner, source, records, _ = runtime(tmp_path)
    job = store.create_job("comments.analyze", {"source_job_id": source["id"], "record_keys": [r.key for r in records], "mode": "rules"})
    result = await runner.run(job["id"])
    assert result["status"] == "partial" and result["summary"]["processing_complete"]
    assert result["summary"]["counts"]["sample_size"] == 3
    assert result["summary"]["counts"]["emotion"]["negative"]["count"] == 1
    assert result["summary"]["counts"]["stance"]["unknown"]["count"] == 3
    annotations = store.observations(job["id"])
    first = next(row["payload"] for row in annotations if row["payload"]["evidence"]["native_id"] == "0")
    assert first["evidence"]["content_hash"] == records[0].content_hash
    assert first["evidence"]["source_date_field"] == "ctime"
    assert first["method"] == "rules" and first["model"] is None
    assert "NEVER_EXPORT_THIS" not in json.dumps(annotations)
    assert store.checkpoint(job["id"], "comments.analyze")["exhausted"]


@pytest.mark.asyncio
async def test_wrong_record_selection_fails_without_annotations(tmp_path):
    store, runner, source, _, video = runtime(tmp_path)
    job = store.create_job("comments.analyze", {"source_job_id": source["id"], "record_keys": [video.key], "mode": "rules"})
    assert (await runner.run(job["id"]))["status"] == "failed"
    assert store.counts(job["id"])["records"] == 0


def test_schema_rejects_invented_quotes_missing_target_and_extra_fields():
    value = unknown_labels()
    value["emotion"] = {"label": "positive", "quote": "不存在"}
    with pytest.raises(ValueError):
        validate_annotation(json.dumps(value), "精彩", "")
    value = unknown_labels()
    value["stance"] = {"label": "support", "quote": "支持"}
    with pytest.raises(ValueError):
        validate_annotation(json.dumps(value), "支持", "")
    value["extra"] = "not accepted"
    with pytest.raises(ValueError):
        validate_annotation(json.dumps(value), "支持", "target")


@pytest.mark.asyncio
async def test_report_artifacts_escape_html_count_latest_versions_and_exclude_credentials(tmp_path):
    store, runner, source, _, _ = runtime(tmp_path, texts=("<script>alert('x')</script>精彩", "Cookie: SUPER_SECRET", "失望"))
    analysis = store.create_job("comments.analyze", {"source_job_id": source["id"], "mode": "rules"})
    await runner.run(analysis["id"])
    report = store.create_job("report.build", {"source_job_id": analysis["id"], "formats": ["markdown", "html"]})
    result = await runner.run(report["id"])
    assert result["status"] == "partial"
    summary = result["summary"]
    assert summary["processing_complete"] and summary["counts"]["sample_size"] == 3
    assert not summary["model_used_for_statistics"]
    for artifact in summary["files"]:
        raw = Path(artifact["path"]).read_bytes()
        assert len(raw) == artifact["bytes"] and hashlib.sha256(raw).hexdigest() == artifact["sha256"]
        assert b"SUPER_SECRET" not in raw and b"NEVER_EXPORT_THIS" not in raw
        if "html" in artifact["content_type"]:
            assert b"<script>" not in raw
        else:
            assert b"\n    <script>" in raw  # Indented Markdown code, never raw HTML.
    html = next(Path(item["path"]).read_text(encoding="utf-8") for item in summary["files"] if "html" in item["content_type"])
    assert "&lt;script&gt;" in html and "Content-Security-Policy" in html


@pytest.mark.asyncio
async def test_pdf_failure_keeps_usable_outputs_and_retries_only_missing_format(tmp_path):
    store, runner, source, _, _ = runtime(tmp_path, texts=("精彩",), source_status="complete")
    analysis = store.create_job("comments.analyze", {"source_job_id": source["id"], "mode": "rules"})
    await runner.run(analysis["id"])
    async def broken(*args): raise RuntimeError("Do not expose private error body")
    async def first(ctx): return await build_report(ctx, pdf_printer=broken)
    runner.handlers["report.build"] = first
    report = store.create_job("report.build", {"source_job_id": analysis["id"]})
    result = await runner.run(report["id"])
    assert result["status"] == "partial" and len(result["summary"]["files"]) == 2
    assert "private error" not in json.dumps(result)
    async def restored(ctx, html, path): path.write_bytes(b"%PDF-fixture-not-a-real-render")
    async def second(ctx): return await build_report(ctx, pdf_printer=restored)
    runner.handlers["report.build"] = second
    store.transition(report["id"], "pending")
    result = await runner.run(report["id"])
    assert result["status"] == "complete" and len(result["summary"]["files"]) == 3


def test_multilabel_counts_use_comments_as_denominator():
    first = {"labels": rule_annotation("价格贵，质量精彩"), "annotation_status": "valid"}
    second = {"labels": unknown_labels(), "annotation_status": "invalid"}
    stats = aggregate([first, second])
    assert stats["aspect"]["price"] == {"count": 1, "percent_of_sample": 50.0}
    assert stats["aspect"]["quality"] == {"count": 1, "percent_of_sample": 50.0}
    assert stats["emotion"]["unknown"]["count"] == 1
