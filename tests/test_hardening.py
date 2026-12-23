"""Regressions found by the December 2026 independent review."""
import asyncio
import gzip
import json
import os
import stat
import subprocess
import sys
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import httpx
import pytest

try:
    import resource
except ImportError:  # Windows
    resource = None
from fastapi.testclient import TestClient

from research_crawler import mcp_server
from research_crawler.core import crawl_safety
from research_crawler.core.browser_downloads import BrowserDownloads
from research_crawler.core.errors import BlockedAddress, describe, ignored_parameters, safe_message
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.records import Record
from research_crawler.core.sessions import close_within
from research_crawler.core.store import Store
from research_crawler.intelligence.answer_review import strip_fence
from research_crawler.search.local import LocalSearch
from research_crawler.service import create_app
from research_crawler.web.document import extract_text_document
from research_crawler.web.http_encoding import decode_http_text, is_plain_text
from research_crawler.web.runtime import collect_web

ROOT = Path(__file__).resolve().parents[1]
MARKDOWN = "# Guide\n\nUse `Vec<String>` and `if (a<b)`.\n\n## Limits\n\n100 requests per minute, see https://docs.example.com/a.\n"


def bomb():
    packer = zlib.compressobj(9, zlib.DEFLATED, zlib.MAX_WBITS | 16)
    return packer.compress(b"<p>") + b"".join(packer.compress(b"a" * 1_000_000) for _ in range(400)) + packer.flush()


PACKED = {
    "/packed": ("gzip", gzip.compress(b"<h1>Packed</h1><p>Readable packed text.</p>")),
    "/deflate": ("deflate", zlib.compress(b"<h1>Packed</h1><p>Readable packed text.</p>")[2:-4]),
    "/twice": ("gzip, gzip", gzip.compress(gzip.compress(b"<p>twice</p>"))),
    "/bomb": ("gzip", bomb()),
}


class Site(BaseHTTPRequestHandler):
    seen = []

    def do_GET(self):
        type(self).seen.append((self.path, dict(self.headers)))
        routes = {
            "/page": (200, "text/html", b"<h1>Fine page</h1><p>Readable evidence text.</p>"),
            "/guide.md": (200, "text/plain; charset=utf-8", MARKDOWN.encode()),
            "/broken.pdf": (200, "application/pdf", b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog"),
            "/missing": (404, "text/html", b"gone"),
        }
        if self.path.startswith("/to?"):
            self.send_response(302)
            self.send_header("Location", self.path[4:])
            self.end_headers()
            return
        if self.path in PACKED:
            coding, body = PACKED[self.path]
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Encoding", coding)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/slow"):
            time.sleep(1.5)
        status, kind, body = routes.get(self.path, (200, "text/html", b"<p>Slow evidence page</p>"))
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def site():
    Site.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def app(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    runner.register("web.collect", collect_web)
    return paths, store, runner


async def run(app, params):
    _, store, runner = app
    job = store.create_job("web.collect", params)
    result = await runner.run(job["id"])
    return result, store.observations(job["id"])


# --- network boundary -------------------------------------------------------

class Context:
    def __init__(self, tmp_path, kind="web.collect", **params):
        self.params, self.kind, self.paths = params, kind, AppPaths.discover(tmp_path)


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://localhost/", "http://10.0.0.8/", "http://169.254.169.254/latest",
                                 "http://[::1]/", "http://[::ffff:127.0.0.1]/", "http://0x7f.1/", "http://2130706433/", "ws://192.168.1.1/"])
async def test_public_scope_and_public_seeds_never_reach_private_addresses(tmp_path, url):
    for context in (Context(tmp_path, network_scope="public", urls=[url]), Context(tmp_path, urls=["https://1.1.1.1/"]),
                    Context(tmp_path, kind="research.answer")):
        with pytest.raises(BlockedAddress):
            await crawl_safety.guard_network_scope(context, url)
    await crawl_safety.guard_network_scope(Context(tmp_path, network_scope="any"), url)


async def test_private_seed_may_stay_private_but_never_reads_the_service_itself(tmp_path):
    context = Context(tmp_path, urls=["http://127.0.0.1:8000/docs"])
    await crawl_safety.guard_network_scope(context, "http://127.0.0.1:8000/next")
    (tmp_path / "state").mkdir()
    (tmp_path / "state/service-port").write_text("9555")
    for port in (8946, 9555):
        for scope in ("seeded", "any"):
            context = Context(tmp_path, urls=[f"http://localhost:{port}/"], network_scope=scope)
            with pytest.raises(BlockedAddress, match="own address"):
                await crawl_safety.guard_network_scope(context, f"http://localhost:{port}/")


@pytest.mark.parametrize("answer,blocked", [("192.168.1.20", True), ("198.18.0.77", False), ("93.184.215.14", False)])
async def test_names_are_resolved_and_fake_ip_proxies_keep_working(tmp_path, monkeypatch, answer, blocked):
    monkeypatch.setattr(crawl_safety.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", (answer, 0))])
    context = Context(tmp_path, network_scope="public")
    if blocked:
        with pytest.raises(BlockedAddress):
            await crawl_safety.guard_network_scope(context, "http://name.example/")
    else:
        await crawl_safety.guard_network_scope(context, "http://name.example/")


async def test_public_scope_job_reports_the_refusal_and_makes_no_request(app, site):
    result, records = await run(app, {"urls": [site + "/page"], "network_scope": "public"})
    assert result["status"] == "partial" and records == [] and Site.seen == []
    assert "private or local network" in result["summary"]["errors"][0]["message"]


async def test_supplied_headers_stay_with_the_first_site(app, site):
    target = site.replace("127.0.0.1", "localhost") + "/page"
    result, _ = await run(app, {"urls": [f"{site}/to?{target}"], "headers": {"X-Tenant": "first-only"}})
    assert result["status"] == "complete"
    first, second = Site.seen
    assert first[1]["X-Tenant"] == "first-only" and "X-Tenant" not in second[1]


def test_mcp_collects_web_addresses_only():
    for bad in (["file:///etc/passwd"], ["raw:<p>x</p>"], ["https://a.example/", "file://c:/x"], [], ["http://"], [3]):
        with pytest.raises(ValueError):
            mcp_server.web_addresses(bad)
    assert mcp_server.web_addresses(["https://a.example/"])


def test_private_state_is_not_an_input_and_network_shares_are_refused(tmp_path):
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        token = tmp_path / "state/api-token"
        headers = {"X-Research-Token": token.read_text()}
        for params in ({"urls": [token.as_uri()]}, {"local_files": [str(token)]},
                       {"urls": ["file:////evil.example/share/a.txt"]}):
            assert client.post("/api/jobs", headers=headers, json={"kind": "web.collect", "params": params}).status_code == 422


# --- local service ----------------------------------------------------------

@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_state_is_private_to_the_account_including_older_installations(tmp_path):
    create_app(tmp_path)
    token = tmp_path / "state/api-token"
    token.chmod(0o644)
    (tmp_path / "state").chmod(0o755)
    create_app(tmp_path)
    assert stat.S_IMODE(token.stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "state").stat().st_mode) == 0o700


def test_service_rejects_bad_hosts_tokens_and_credentials(tmp_path):
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        token = (tmp_path / "state/api-token").read_text()
        for host in ("evil.example", "127.0.0.1:80.evil.example", "127.0.0.1@evil.example", "localhost.evil.example"):
            assert client.get("/", headers={"Host": host}).status_code == 403
        assert client.get("/", headers={"Host": "127.0.0.1:8946"}).status_code == 200
        assert client.get("/api/status", headers={"X-Research-Token": "\u00e9".encode("latin-1")}).status_code == 401
        assert client.get("/openapi.json").status_code == 404
        client.headers["X-Research-Token"] = token
        refused = client.post("/api/jobs", json={"kind": "web.collect", "params": {
            "urls": ["https://a.example/"], "headers": {"X-Auth-Token": "SECRETVALUE"}}})
        assert refused.status_code == 422 and "SECRETVALUE" not in refused.text
        assert client.get("/api/jobs").json()["jobs"] == []


def test_record_text_is_read_in_slices(app, tmp_path):
    _, store, runner = app
    job = store.create_job("fixture", {})
    store.transition(job["id"], "running")
    record = Record("web", "page", "1", "https://a.example/", {"title": "T", "markdown": "0123456789" * 10})
    store.commit_page(job["id"], "s", [record], next_cursor=None, exhausted=True)
    store.transition(job["id"], "complete", summary={})
    version = store.observations(job["id"])[0]["content_hash"]
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        client.headers["X-Research-Token"] = (tmp_path / "state/api-token").read_text()
        part = client.get(f"/api/records/{record.key}/{version}?offset=95&limit=50").json()
        assert part["text"] == "56789" and part["next_offset"] is None and part["total_characters"] == 100
        assert client.get(f"/api/records/{record.key}/{version}?limit=10").json()["next_offset"] == 10
        assert client.get(f"/api/records/{'0' * 64}/{version}").status_code == 404
        brief = client.get(f"/api/jobs/{job['id']}?view=brief").json()
        assert brief["records"][0]["payload"]["markdown"].startswith("0123") and "events" not in brief


# --- failures a caller can act on -------------------------------------------

def raised(function):
    try:
        function()
    except Exception as error:
        return error


def test_only_fixed_package_messages_are_repeated():
    from research_crawler.web.document import normalize_url
    assert "HTTP(S) URL" in safe_message(raised(lambda: normalize_url("ftp://user:SECRET@x/")))
    assert safe_message(raised(lambda: int("SECRET"))) is None
    assert safe_message(raised(lambda: (_ for _ in ()).throw(ValueError("written outside the package")))) is None
    response = httpx.Response(404, request=httpx.Request("GET", "https://a.example/?key=SECRET"))
    assert describe(raised(response.raise_for_status)) == {"type": "HTTPStatusError", "status_code": 404}


async def test_job_errors_name_the_problem_and_misspelled_parameters(app, site):
    _, store, runner = app
    from research_crawler.search.local import search_local
    runner.register("search.local", search_local)
    job = await runner.run(store.create_job("search.local", {"query": "x", "limit": 500})["id"])
    assert job["error"] == {"code": "invalid_parameters", "type": "ValueError", "message": "limit must be an integer from 1 to 50"}
    result, _ = await run(app, {"urls": [site + "/page"], "maxpages": 3})
    assert result["summary"]["ignored_parameters"] == [{"name": "maxpages", "closest": "max_pages"}]
    assert ignored_parameters({"urls": [], "max_pages": 1, "network_scope": "any"}) == []
    result, _ = await run(app, {"urls": [site + "/missing"]})
    assert result["summary"]["errors"][0]["status_code"] == 404


# --- collection -------------------------------------------------------------

async def test_plain_text_is_saved_whole(app, site):
    result, records = await run(app, {"urls": [site + "/guide.md"]})
    payload = records[0]["payload"]
    assert result["status"] == "complete" and payload["markdown"] == MARKDOWN and payload["title"] == "Guide"
    assert [link["url"] for link in payload["links"]] == ["https://docs.example.com/a"]


def test_plain_text_detection_and_json():
    assert is_plain_text("application/json", '{"a": "<b>"}') and is_plain_text("text/markdown", "# x")
    assert not is_plain_text("text/plain", "<!DOCTYPE html><p>x") and not is_plain_text("text/html", "x")
    assert not is_plain_text(None, "x") and not is_plain_text("application/rss+xml", "<rss/>")
    assert extract_text_document('{"a": "x<y"}', "https://a.example/", {})["markdown"] == '{"a": "x<y"}'


async def test_one_damaged_pdf_does_not_stop_the_other_pages(app, site):
    result, records = await run(app, {"urls": [site + "/page", site + "/broken.pdf", site + "/guide.md"], "concurrency": 1})
    assert result["status"] == "partial" and result["summary"]["pages"] == 2 and len(records) == 2
    assert "PDF is damaged" in result["summary"]["errors"][0]["message"]


async def test_deadline_summary_reports_saved_progress(app, site):
    result, records = await run(app, {"urls": [f"{site}/slow{i}" for i in range(5)], "max_seconds": 3, "concurrency": 1})
    summary = result["summary"]
    assert result["status"] == "partial" and summary["reason"] == "time_budget"
    assert summary["pages"] == len(records) >= 1 and summary["pending"] >= 1


def test_web_encoding_labels_follow_browsers():
    text = "朱镕基与喆玥"
    for label in ("gb2312", "GBK", "gb18030"):
        decoded = decode_http_text(text.encode("gb18030"), {"content-type": f"text/html; charset={label}"})
        assert decoded.text == text and decoded.replacement_characters == 0
    assert decode_http_text(b"\x93quoted\x94 \x80", {"content-type": "text/html; charset=iso-8859-1"}).text == "“quoted” €"
    assert decode_http_text(b"a\x81b", {"content-type": "text/html; charset=windows-1252"}).text == "a\x81b"


@pytest.mark.parametrize("text,expected", [('```json\n{"a":1}\n```', '{"a":1}'), ('```\n{"a":1}\n```\n', '{"a":1}'), ('{"a":"```"}', '{"a":"```"}')])
def test_fenced_model_json_is_unwrapped(text, expected):
    assert strip_fence(text) == expected


# --- local search -----------------------------------------------------------

def library(store, documents):
    job = store.create_job("fixture", {})
    store.transition(job["id"], "running")
    store.commit_page(job["id"], "s", [Record("web", "page", str(i), f"https://a.example/{i}", {"title": title, "markdown": body})
                                       for i, (title, body) in enumerate(documents)], next_cursor=None, exhausted=True)
    return LocalSearch(store)


def test_chinese_results_are_ranked_and_questions_find_their_page(app):
    noise = [(f"随笔{i}", "今天提到量子计算一次。天气不错，去公园散步。" * 3) for i in range(12)]
    search = library(app[1], noise + [("量子计算入门", "量子计算利用量子比特。望远镜观测结果显示有水汽。"),
                                     ("Telescope", "The telescope observed water vapour.")])
    titles = lambda query: [item["title"] for item in search.search(query, 5)["results"]]
    assert titles("量子计算")[0] == "量子计算入门"
    assert titles("望远镜观测结果是什么") == ["量子计算入门"]
    assert titles("What did the telescope observe?") == ["Telescope"]
    assert search.search("完全无关的词语组合", 5)["results"] == [] and "hint" in search.search("zzzz", 5)


def test_first_index_of_long_pages_is_fast_and_leaves_the_database_writable(app):
    store = app[1]
    search = library(store, [(f"t{i}", f"word{i} " + "正文内容" * 2500) for i in range(400)])
    started = time.monotonic()
    assert search.search("word7", 3)["results"][0]["title"] == "t7"
    assert time.monotonic() - started < 15  # The table scan per record took minutes at this size.
    store.create_job("fixture", {})


# --- command line -----------------------------------------------------------

def cli(tmp_path, *args):
    return [sys.executable, "-m", "research_crawler.cli", "--home", str(tmp_path), *args]


@pytest.mark.parametrize("how", ["kill", "terminate"])
def test_killed_command_line_task_can_be_resumed(tmp_path, site, how):
    environment = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    process = subprocess.Popen(cli(tmp_path, "collect", *[f"{site}/slow{i}" for i in range(4)]), env=environment,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    store, deadline = Store(tmp_path / "state/research.db"), time.monotonic() + 30
    while time.monotonic() < deadline and not (store.jobs() and store.counts(store.jobs()[0]["id"])["records"]):
        time.sleep(.1)
    getattr(process, how)()
    process.wait(timeout=20)
    job = store.jobs()[0]
    resumed = subprocess.run(cli(tmp_path, "resume", job["id"]), env=environment, capture_output=True, text=True, timeout=60)
    assert resumed.returncode == 0, resumed.stderr
    assert json.loads(resumed.stdout)["job"]["status"] == "complete"
    assert store.counts(job["id"])["records"] == 4


async def test_mixed_dns_answers_and_embedded_addresses_stay_private(tmp_path, monkeypatch):
    answers = {"evil.test": ["198.18.0.1", "127.0.0.1"], "fake.test": ["198.18.0.7", "fdfe:dcba:9876::7"],
               "inside.example.com": ["10.0.0.8"], "wiki.lan": ["10.0.0.9"]}
    monkeypatch.setattr(crawl_safety.socket, "getaddrinfo",
                        lambda host, *a, **k: [(0, 0, 0, "", (value, 0)) for value in answers[host]])
    guard = crawl_safety.guard_network_scope
    for scope in ("public", "seeded"):
        with pytest.raises(BlockedAddress):
            await guard(Context(tmp_path, urls=["https://1.1.1.1/"], network_scope=scope), "http://evil.test/")
        await guard(Context(tmp_path, urls=["https://1.1.1.1/"], network_scope=scope), "http://fake.test/")
    # A public name that points inside is not a private host the user chose; a local name is.
    for params in ({"urls": ["http://inside.example.com/"]}, {"url": "http://inside.example.com/"}, {"domain": "inside.example.com"}):
        with pytest.raises(BlockedAddress):
            await guard(Context(tmp_path, kind="web.map", **params), "http://inside.example.com/")
    await guard(Context(tmp_path, urls=["http://wiki.lan/"]), "http://wiki.lan/a")
    for literal in ("[64:ff9b::7f00:1]", "[::127.0.0.1]", "[::ffff:0:192.168.1.1]"):
        with pytest.raises(BlockedAddress):
            await guard(Context(tmp_path, network_scope="public"), f"http://{literal}/")
    # The name was public when checked, but the connection reached this machine.
    with pytest.raises(BlockedAddress):
        await crawl_safety.guard_connection(Context(tmp_path, network_scope="public"), "http://fake.test/", "127.0.0.1")
    await crawl_safety.guard_connection(Context(tmp_path, network_scope="public"), "http://fake.test/", "198.18.0.7")


def test_a_stage_of_an_answer_keeps_its_network_boundary(tmp_path):
    from research_crawler.core.jobs import JobContext
    from research_crawler.search.remote import scoped_context
    parent = JobContext("job", {}, None, AppPaths.discover(tmp_path), None, kind="research.answer")
    assert scoped_context(parent, {"render": "http"}).kind == "research.answer"


async def test_packed_pages_cannot_exhaust_memory(app, site):
    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss if resource else 0
    result, _ = await run(app, {"urls": [f"{site}/packed", f"{site}/twice", f"{site}/bomb", f"{site}/deflate"], "render": "http"})
    pages = {row["url"].rsplit("/", 1)[1]: row for row in app[1].observations(result["id"])}
    assert set(pages) == {"packed", "deflate"} and "Readable packed text" in pages["packed"]["payload"]["markdown"]
    messages = {error["url"].rsplit("/", 1)[1]: error for error in result["summary"]["errors"]}
    assert messages["twice"]["message"] == "The page uses an unsupported or repeated compression"
    assert messages["bomb"]["type"] == "LimitReached"
    if resource and sys.platform == "linux":  # Kilobytes; the page unpacks to 400 MB.
        assert resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before < 150_000


async def test_a_browser_that_stops_answering_cannot_hold_the_task():
    async def closes():
        return "closed"

    async def never():
        await asyncio.Event().wait()
    assert await close_within(closes) == "closed"
    started = time.monotonic()
    await close_within(never, .1)
    assert time.monotonic() - started < 2


async def test_a_briefly_locked_partial_download_does_not_fail_the_task(tmp_path, monkeypatch):
    downloads = object.__new__(BrowserDownloads)
    downloads.temporary = tmp_path / "staging"
    downloads.temporary.mkdir()
    (downloads.temporary / "partial.crdownload").write_bytes(b"x")
    unlink, refusals = Path.unlink, iter([True, True])

    def held(path, *args, **kwargs):
        if next(refusals, False):
            raise PermissionError(13, "in use")
        return unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", held)
    await downloads.cleanup_staging()
    assert not downloads.temporary.exists()


def test_two_processes_can_create_the_library_at_once(tmp_path):
    code = "import sys,time;from research_crawler.core.store import Store;time.sleep(max(0,float(sys.argv[2])-time.time()));Store(sys.argv[1])"
    environment = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    for attempt in range(3):
        start = str(time.time() + 3)
        starters = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path / f"{attempt}.db"), start], env=environment,
                                     stderr=subprocess.PIPE, text=True) for _ in range(6)]
        assert [process.communicate(timeout=60)[1] for process in starters] == [""] * 6


def test_command_line_reports_unknown_jobs_and_empty_collections(tmp_path):
    environment = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    unknown = subprocess.run(cli(tmp_path, "job", "nope"), env=environment, capture_output=True, text=True, timeout=60)
    assert unknown.returncode == 2 and "Task not found" in unknown.stderr and "Traceback" not in unknown.stderr
    nothing = subprocess.run(cli(tmp_path, "collect", "http://127.0.0.1:9/"), env=environment, capture_output=True, text=True, timeout=60)
    assert nothing.returncode == 1 and '"partial"' in nothing.stdout
