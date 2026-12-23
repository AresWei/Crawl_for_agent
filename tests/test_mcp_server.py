"""MCP server: talks only to the loopback service, never exposes the local token."""
import json
from pathlib import Path

import httpx
import pytest

from research_crawler import mcp_server as ms

TOKEN = "t" * 40
JOB = "a" * 32


def home(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "api-token").write_text(TOKEN, encoding="utf-8")
    return tmp_path


def fake_service(tmp_path, statuses):
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path, request.headers.get("x-research-token"),
                      json.loads(request.content) if request.content else None))
        if request.method == "POST":
            return httpx.Response(202, json={"id": JOB})
        status = statuses.pop(0) if len(statuses) > 1 else statuses[0]
        return httpx.Response(200, json={"job": {"id": JOB, "kind": "x.search", "status": status,
            "summary": {"returned": 1}, "error": None}, "counts": {"records": 2}, "records": [
            {"source": "grok", "kind": "x_search_overview", "payload": {"source_usable": False, "overview": "o"}},
            {"source": "x", "kind": "post", "record_key": "k", "content_hash": "h",
             "payload": {"url": "https://x.com/xai/status/1", "title": "@xai on X", "text": "a" * 900}}]})
    service = ms.LocalService(home(tmp_path), transport=httpx.MockTransport(handler))
    return service, calls


async def test_run_submits_polls_and_returns_evidence_excerpts_only(tmp_path):
    service, calls = fake_service(tmp_path, ["running", "complete"])
    result = await service.run("x.search", {"query": "q", "xai_profile": "grok"}, wait_seconds=10, poll=0)
    assert result["status"] == "complete" and len(result["records"]) == 1
    record = result["records"][0]
    assert record["url"] == "https://x.com/xai/status/1" and len(record["excerpt"]) == 600
    assert record["reference"] == "record:k@h"
    assert calls[0][:2] == ("POST", "/api/jobs") and all(c[2] == TOKEN for c in calls)
    assert TOKEN not in json.dumps(result)


async def test_wait_returns_running_job_with_a_follow_up_note(tmp_path):
    service, _ = fake_service(tmp_path, ["running"])
    result = await service.wait(JOB, wait_seconds=0, poll=0)
    assert result["status"] == "running" and "job_status" in result["note"]


def test_brief_reads_platform_description_fields():
    state = {"job": {"id": "j", "kind": "platform.collect", "status": "complete"}, "records": [
        {"source": "xhs", "kind": "note", "payload": {"title": "t", "desc": "笔记正文"}}]}
    assert ms.brief(state)["records"][0]["excerpt"] == "笔记正文"


def test_remote_service_url_is_refused(tmp_path):
    with pytest.raises(RuntimeError, match="loopback"):
        ms.LocalService(home(tmp_path), base_url="https://example.com")


async def test_missing_token_and_stopped_service_give_clear_errors(tmp_path):
    with pytest.raises(RuntimeError, match="start it first"):
        await ms.LocalService(tmp_path).request("GET", "/api/status")

    def refuse(request):
        raise httpx.ConnectError("refused")
    service = ms.LocalService(home(tmp_path), transport=httpx.MockTransport(refuse))
    with pytest.raises(RuntimeError, match="not running"):
        await service.request("GET", "/api/status")


async def test_server_exposes_research_tools(tmp_path):
    pytest.importorskip("mcp")
    service, calls = fake_service(tmp_path, ["complete"])
    server = ms.build_server(service)
    names = {tool.name for tool in await server.list_tools()}
    assert {"x_search", "web_search", "platform_search", "search_saved", "research_answer", "job_status"} <= names
    await server.call_tool("x_search", {"query": "grok build", "xai_profile": "grok", "from_date": "2026-11-01"})
    submitted = calls[0][3]
    assert submitted == {"kind": "x.search", "params": {"query": "grok build", "xai_profile": "grok", "limit": 8,
                                                        "from_date": "2026-11-01"}}


def test_editable_install_finds_the_clone_without_env(monkeypatch):
    monkeypatch.delenv("RESEARCH_CRAWLER_HOME", raising=False)
    root = Path(ms.__file__).resolve().parents[2]
    assert ms.LocalService().root == root
    assert (root / "pyproject.toml").is_file()
