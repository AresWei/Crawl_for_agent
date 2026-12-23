"""Regressions from the second independent review of the merged branch."""
import asyncio
import hashlib
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from research_crawler.core.errors import ignored_parameters
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.records import Record
from research_crawler.core.store import Store, reject_credential_headers
from research_crawler.search.local import LocalSearch
from research_crawler.service import create_app
from research_crawler.web.http_encoding import decode_http_text
from research_crawler.web.runtime import collect_web


def runtime(tmp_path):
    paths = AppPaths.discover(tmp_path / "home")
    paths.initialize()
    store = Store(paths.database)
    return paths, store, JobRunner(store, paths)


async def test_local_text_files_keep_every_character(tmp_path):
    _, store, runner = runtime(tmp_path)
    runner.register("web.collect", collect_web)
    contents = {"j.json": '{"a": "x<y", "b": [1, 2]}', "n.md": "# Title\n\n`Vec<String>`\nif (a<b) stop\n", "t.txt": "one < two\nthree"}
    for name, text in contents.items():
        (tmp_path / name).write_text(text, encoding="utf-8", newline="")
    (tmp_path / "page.html").write_text("<h1>Page</h1><p>Body text</p>", encoding="utf-8")
    job = store.create_job("web.collect", {"urls": [(tmp_path / name).as_uri() for name in [*contents, "page.html"]]})
    assert (await runner.run(job["id"]))["status"] == "complete"
    saved = {row["url"].rsplit("/", 1)[1]: row["payload"]["markdown"] for row in store.observations(job["id"])}
    assert {name: saved[name] for name in contents} == contents
    assert "<" not in saved["page.html"] and "Body text" in saved["page.html"]


def test_charset_detection_stays_fast_on_an_unbroken_run():
    page = "<p>望远镜观测结果</p>".encode("gbk") * 20 + b"a" * 60_000
    started = time.monotonic()
    assert "望远镜" in decode_http_text(page, {"content-type": "text/html"}).text
    assert time.monotonic() - started < 3


async def test_words_that_touch_chinese_text_are_found_and_titles_come_first(tmp_path):
    _, store, _ = runtime(tmp_path)
    job = store.create_job("web.collect", {})
    pages = [Record("web", "page", f"n{i}", f"https://x.test/{i}", {"title": "随笔", "markdown": f"第{i}篇杂文，偶尔提到Python有关的事。" + "闲话" * 80},
                    coverage={"complete": True}) for i in range(40)]
    pages.append(Record("web", "page", "best", "https://x.test/best", {"title": "Python爬虫入门教程", "markdown": "从零开始学Python爬虫。"},
                        coverage={"complete": True}))
    store.transition(job["id"], "running")
    store.commit_page(job["id"], "web", pages, next_cursor=None, exhausted=True, expected_revision=0)
    search = LocalSearch(store)
    assert search.search("Python", 5)["results"][0]["title"] == "Python爬虫入门教程"
    assert search.search("ython爬", 5)["results"][0]["title"] == "Python爬虫入门教程"
    assert search.search("python 入门", 5)["results"][0]["title"] == "Python爬虫入门教程"


def test_names_that_belong_to_another_task_are_reported():
    assert ignored_parameters({"urls": ["https://x.test"], "depth": 2, "limit": 3}, "web.collect") == [
        {"name": "depth", "closest": "max_depth"}, {"name": "limit", "closest": "max_pages"}]
    assert ignored_parameters({"format": "csv"}, "export.records") == [{"name": "format", "closest": "formats"}]
    assert ignored_parameters({"query": "x", "limit": 3}, "search.local") == []


@pytest.mark.parametrize("params", [{"urls": ["https://user:secret@site.test/"]}, {"run_configs": [{"cookies": [{"name": "a"}]}]},
                                    {"cookies": {"sid": "1"}}])
def test_logins_never_reach_stored_parameters(params):
    with pytest.raises(ValueError):
        reject_credential_headers(params)
    reject_credential_headers({"urls": ["https://site.test/@user:name", "https://site.test/a?b=c:d@e"]})


def test_library_search_does_not_wait_for_a_collection_slot(tmp_path):
    paths, store, runner = runtime(tmp_path)
    release = asyncio.Event()

    async def busy(context):
        while not release.is_set():
            await context.check_control()
            await asyncio.sleep(.05)
        return {}

    async def quick(context):
        return {}
    runner.register("media.download", busy)
    runner.register("search.local", quick)
    with TestClient(create_app(paths.root, runner_override=runner), base_url="http://127.0.0.1") as client:
        client.headers["X-Research-Token"] = (paths.root / "state/api-token").read_text()
        submit = lambda kind: client.post("/api/jobs", json={"kind": kind, "params": {"query": "x"}}).status_code
        assert [submit("media.download"), submit("media.download"), submit("media.download")] == [202, 202, 429]
        assert submit("search.local") == 202
        for job in store.jobs():
            if job["status"] == "running":
                client.post(f"/api/jobs/{job['id']}/cancel")
        # The size limit cannot be avoided by leaving the size out.
        body = json.dumps({"kind": "search.local", "params": {}}).encode()
        assert client.post("/api/jobs", content=iter([body]), headers={"Content-Type": "application/json"}).status_code == 411
        # The host name of test clients is not accepted from anyone.
        assert client.get("/", headers={"Host": "testserver"}).status_code == 403


def test_every_recorded_hash_matches_the_file_it_names():
    package = Path(__file__).resolve().parents[1] / "src/research_crawler"
    names = ("target", "target_path", "destination", "path", "file", "driver")
    checked, wrong = 0, []

    def visit(node, manifest, inside_sources=False):
        nonlocal checked
        if isinstance(node, list):
            for item in node:
                visit(item, manifest, inside_sources)
        if not isinstance(node, dict):
            return
        target = next((node[name].replace("\\", "/") for name in names if isinstance(node.get(name), str)), None)
        file = next((path for path in (package.parents[1] / target, manifest.parent / target) if path.is_file()), None) if target else None
        for key, value in node.items():
            if key.endswith("sha256") and "source" not in key and not inside_sources and file:
                checked += 1
                if hashlib.sha256(file.read_bytes()).hexdigest() != value:
                    wrong.append(f"{manifest.name}: {target}")
            visit(value, manifest, inside_sources or key == "sources")
    for manifest in package.rglob("*manifest*.json"):
        visit(json.loads(manifest.read_text(encoding="utf-8-sig")), manifest)
    assert checked > 40 and wrong == []


@pytest.mark.parametrize("body", ["<p>café 望远镜</p>".encode(), "<p>caf\xe9</p>".encode("latin-1")])
def test_a_server_default_charset_does_not_garble_utf8(body):
    assert "café" in decode_http_text(body, {"content-type": "text/html; charset=ISO-8859-1"}).text


def test_doctor_checks_the_installation_and_not_the_data_folder(tmp_path):
    from research_crawler.core.doctor import diagnose
    assert diagnose(tmp_path)["errors"] == 0


async def test_agent_tools_separate_waiting_from_the_task_budget(monkeypatch):
    pytest.importorskip("mcp")
    from research_crawler import mcp_server
    sent = []

    class Service:
        async def run(self, kind, params, wait_seconds, **_):
            sent.append((kind, params, wait_seconds))
            return {}

        async def request(self, method, path, body=None):
            return {"jobs": [{"id": "a" * 32, "kind": "web.search", "status": "complete", "created_at": "now",
                              "params": {"query": "telescope"}, "summary": {"dispatch": {}}}] * 3}
    server = mcp_server.build_server(Service())
    await server.call_tool("research_answer", {"question": "q", "wait_seconds": 0, "proxy_id": "home"})
    await server.call_tool("platform_search", {"platform": "xhs", "account": "me", "keywords": ["x"], "wait_seconds": 0})
    assert [(params["max_seconds"], wait) for _, params, wait in sent] == [(600, 0), (300, 0)]
    assert sent[0][1]["proxy_id"] == "home" and "proxy_id" not in sent[1][1]
    listed = await server.call_tool("list_jobs", {"limit": 2})
    assert "telescope" in str(listed) and "dispatch" not in str(listed)
