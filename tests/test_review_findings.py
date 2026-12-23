"""Regressions from the second independent review of the merged branch."""
import asyncio
import gzip
import hashlib
import json
import socket
import subprocess
import sys
import time
import zlib
from pathlib import Path
from types import SimpleNamespace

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


async def test_local_names_are_refused_behind_a_proxy(tmp_path):
    from research_crawler.core.crawl_safety import guard_network_scope
    from research_crawler.core.errors import BlockedAddress

    def task(**params):
        return SimpleNamespace(params={"proxy_id": "home", **params}, kind="web.collect", paths=AppPaths.discover(tmp_path))
    for host in ("intranet", "router.lan", "nas.local"):
        with pytest.raises(BlockedAddress):
            await guard_network_scope(task(urls=[f"http://{host}/"], network_scope="public"), f"http://{host}/")
        with pytest.raises(BlockedAddress):
            await guard_network_scope(task(urls=["https://site.test/"]), f"http://{host}/")
        await guard_network_scope(task(urls=[f"http://{host}/"]), f"http://{host}/")
    await guard_network_scope(task(urls=["https://site.test/"], network_scope="public"), "https://site.test/")


async def test_a_redirect_cannot_close_another_site_for_later_tasks(tmp_path):
    from research_crawler.core.crawl_safety import CrawlAccessPaused, before_crawl_request, isolate_sites, pause_for_access
    _, store, _ = runtime(tmp_path)

    def task(url):
        found = SimpleNamespace(params={"urls": [url], "proxy_id": "home"}, kind="web.collect", store=store,
                                paths=AppPaths.discover(tmp_path / "home"))
        isolate_sites(found)
        return found
    hostile, normal = task("https://hostile.test/"), task("https://victim.test/")
    for again in range(2):  # The refused site is left alone for the rest of the hostile task.
        with pytest.raises(CrawlAccessPaused):
            await (pause_for_access(hostile, "https://victim.test/deny", reason="access_denied", status=403) if not again
                   else before_crawl_request(hostile, "https://victim.test/other"))
    await before_crawl_request(normal, "https://victim.test/")
    with pytest.raises(CrawlAccessPaused):
        await pause_for_access(normal, "https://victim.test/deny", reason="access_denied", status=403)
    with pytest.raises(CrawlAccessPaused):
        await before_crawl_request(task("https://victim.test/"), "https://victim.test/")


async def test_compressed_pages_are_whole_or_refused():
    from research_crawler.core.errors import UnreadableEncoding
    from research_crawler.core.sessions import UnpackedStream

    async def unpack(data, coding="gzip", size=7):
        async def parts():
            for start in range(0, len(data), size):
                yield data[start:start + size]
        return b"".join([part async for part in UnpackedStream(parts(), coding, 10_000_000)])
    page = bytes(range(256)) * 40
    packed = gzip.compress(page)
    assert await unpack(packed) == page and await unpack(packed + b"\0" * 20) == page
    assert await unpack(packed + gzip.compress(b"second"), size=100_000) == page + b"second"
    assert await unpack(packed + gzip.compress(b"second"), size=len(packed)) == page + b"second"
    raw = zlib.compressobj(wbits=-15)
    assert await unpack(raw.compress(page) + raw.flush(), "deflate") == page
    assert await unpack(b"") == b""
    with pytest.raises(UnreadableEncoding):
        await unpack(packed[:-60])


def test_library_search_reads_only_new_page_texts(tmp_path):
    _, store, _ = runtime(tmp_path)
    job = store.create_job("web.collect", {})
    store.transition(job["id"], "running")
    record = lambda name, **payload: Record("web", "page", name, f"https://x.test/{name}", payload, coverage={"complete": True})
    store.commit_page(job["id"], "web", [
        record("long", title="爬虫入门教程", markdown="从零开始。" * 400), record("short", title="日志", markdown="今天写爬虫。"),
        record("cpp", title="Notes", markdown="Modern C++ templates explained at length. " * 5), record("c", title="Notes", markdown="C language"),
        record("empty", html="<p></p>"), record("blocked", title="x", markdown="y", source_usable=False)],
        next_cursor=None, exhausted=True, expected_revision=0)
    search = LocalSearch(store)
    assert search.search("爬虫")["results"][0]["title"] == "爬虫入门教程"
    assert "C++" in search.search("C++")["results"][0]["excerpt"]
    statements = []
    with store.connection() as db:
        db.set_trace_callback(statements.append)
        assert search._refresh(db)["indexed_records"] == 4
    assert not any("payload_json" in statement for statement in statements)


@pytest.mark.parametrize("body, content_type", [
    ('<meta charset="gbk"><p>望远镜观测结果</p>'.encode("gbk"), "text/html; charset=utf-8"),
    ('<meta charset="gbk"><p>望远镜观测结果</p>'.encode(), "text/html")])
def test_a_wrong_encoding_declaration_is_corrected(body, content_type):
    decoded = decode_http_text(body, {"content-type": content_type})
    assert "望远镜观测结果" in decoded.text and decoded.replacement_characters == 0
    assert "wrong_charset_declaration" in decoded.warnings


def test_a_page_the_parser_cut_off_says_so():
    from research_crawler.web.document import extract_document
    page = lambda depth: "<div>" * depth + "deep" + "</div>" * depth + "<p>after</p>"
    assert "structure_truncated" not in extract_document(page(200), "https://x.test/", {})
    result = extract_document(page(300), "https://x.test/", {})
    assert result["structure_truncated"] and "after" not in result["markdown"]


def test_an_ended_task_cannot_be_cancelled_out_of_reach(tmp_path):
    paths, store, runner = runtime(tmp_path)
    job = store.create_job("web.collect", {"urls": ["https://x.test"]})["id"]
    store.transition(job, "running")
    store.transition(job, "partial", expected="running")
    with TestClient(create_app(paths.root, runner_override=runner), base_url="http://127.0.0.1") as client:
        client.headers["X-Research-Token"] = (paths.root / "state/api-token").read_text()
        assert client.post(f"/api/jobs/{job}/cancel").status_code == 409
    assert store.job(job)["status"] == "partial"


def test_a_second_copy_that_cannot_start_leaves_the_port_protected(tmp_path):
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        (tmp_path / "state").mkdir()
        (tmp_path / "state/service-port").write_text("9201")
        port = str(busy.getsockname()[1])
        run = subprocess.run([sys.executable, "-m", "research_crawler.cli", "--home", str(tmp_path), "serve", "--port", port],
                             capture_output=True, text=True, timeout=60)
    assert run.returncode == 2 and "already in use" in run.stderr
    assert (tmp_path / "state/service-port").read_text() == "9201"


def test_fixed_notes_follow_the_language_of_the_question():
    from research_crawler.intelligence.grounded_answer import render_public_grounded_limits
    assert "evidence is not enough" in render_public_grounded_limits({"insufficient": True}, "Why does it cancel?")
    assert "现有证据不足" in render_public_grounded_limits({"insufficient": True}, "为什么会取消？")


def test_one_odd_character_does_not_stop_an_excel_export():
    from research_crawler.exports.writers import _NOT_XML
    assert _NOT_XML.search("a\uffff") and _NOT_XML.search("a\ud800") and not _NOT_XML.search("普通 text 😀")
