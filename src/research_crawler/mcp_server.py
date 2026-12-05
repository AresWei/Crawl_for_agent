"""MCP server for Grok Build, Claude Code, Codex and other MCP hosts.

A thin client of the local Crawl_for_agent service: it submits jobs to
``http://127.0.0.1:8946`` and returns their persisted summaries. It holds no
credentials of its own; the local API token is read from the configured clone and
never returned to the host. Start the service first (``scripts/start-research.ps1``).

Run: ``research-crawler-mcp`` (stdio). With the editable install (``pip install -e ".[mcp]"``) the
clone is found automatically; set RESEARCH_CRAWLER_HOME to point at a different one.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import httpx

TERMINAL = {"complete", "partial", "auth_required", "failed", "paused", "cancelled", "interrupted"}
DEFAULT_URL = "http://127.0.0.1:8946"


def default_home() -> Path | None:
    """The clone this package was installed from in editable mode, if any."""
    root = Path(__file__).resolve().parents[2]
    return root if (root / "pyproject.toml").is_file() and (root / "src" / "research_crawler").is_dir() else None


class LocalService:
    def __init__(self, home: str | Path | None = None, base_url: str | None = None, *, transport=None):
        root = home or os.environ.get("RESEARCH_CRAWLER_HOME") or default_home()
        if not root:
            raise RuntimeError("Install with pip install -e \".[mcp]\" from the clone, or set RESEARCH_CRAWLER_HOME to it")
        self.root = Path(root).expanduser().resolve()
        self.base_url = (base_url or os.environ.get("RESEARCH_CRAWLER_URL") or DEFAULT_URL).rstrip("/")
        host = httpx.URL(self.base_url).host
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise RuntimeError("The research service must be reached on a loopback address")
        self._transport = transport

    def _token(self) -> str:
        path = self.root / "state" / "api-token"
        try:
            return path.read_text(encoding="utf-8").strip()
        except OSError:
            raise RuntimeError("The research service has not created its local token yet; start it first") from None

    async def request(self, method: str, path: str, body: dict | None = None) -> Any:
        async with httpx.AsyncClient(base_url=self.base_url, trust_env=False, transport=self._transport,
                                     timeout=30, headers={"X-Research-Token": self._token()}) as client:
            try:
                response = await client.request(method, path, json=body)
            except httpx.ConnectError:
                raise RuntimeError("The local research service is not running; start it with scripts/start-research.ps1") from None
        if response.status_code >= 400:
            try:
                detail = response.json().get("detail")
            except ValueError:
                detail = None
            raise RuntimeError(f"Research service returned HTTP {response.status_code}: {detail or 'request rejected'}")
        return response.json()

    async def run(self, kind: str, params: dict, wait_seconds: float = 120, poll: float = 2.0) -> dict:
        job = await self.request("POST", "/api/jobs", {"kind": kind, "params": params})
        return await self.wait(job["id"], wait_seconds, poll)

    async def wait(self, job_id: str, wait_seconds: float = 120, poll: float = 2.0) -> dict:
        deadline = asyncio.get_running_loop().time() + max(0.0, min(float(wait_seconds), 600.0))
        while True:
            state = await self.request("GET", f"/api/jobs/{job_id}")
            job = state["job"]
            if job["status"] in TERMINAL or asyncio.get_running_loop().time() >= deadline:
                return brief(state)
            await asyncio.sleep(poll)


def brief(state: dict, record_text_chars: int = 600) -> dict:
    """Job outcome plus short record excerpts; full text stays in the local library."""
    job = state["job"]
    out = {"job_id": job["id"], "kind": job["kind"], "status": job["status"], "summary": job.get("summary"),
           "error": job.get("error"), "counts": state.get("counts")}
    if job["status"] not in TERMINAL:
        out["note"] = "Still running. Call job_status with this job_id later."
    records = []
    for item in state.get("records", [])[:20]:
        payload = item.get("payload", {})
        if payload.get("source_usable") is False:
            continue
        text = next((payload[k] for k in ("text", "markdown", "content", "desc", "description", "snippet") if isinstance(payload.get(k), str)), "")
        records.append({"source": item.get("source"), "kind": item.get("kind"), "url": payload.get("url") or item.get("url"),
                        "title": payload.get("title"), "excerpt": text[:record_text_chars],
                        "reference": f"record:{item.get('record_key')}@{item.get('content_hash')}"})
    if records:
        out["records"] = records
    return out


def _drop_none(params: dict) -> dict:
    return {k: v for k, v in params.items() if v is not None}


def build_server(service: LocalService | None = None):
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("crawl-for-agent")
    get = (lambda: service) if service else (lambda: LocalService())

    @mcp.tool()
    async def status() -> dict:
        """Show which research capabilities and answer backends are available in the local service."""
        data = await get().request("GET", "/api/status")
        return {"version": data.get("version"), "handlers": data.get("handlers"), "active_jobs": data.get("active")}

    @mcp.tool()
    async def x_search(query: str, xai_profile: str, limit: int = 8, allowed_handles: list[str] | None = None,
                       excluded_handles: list[str] | None = None, from_date: str | None = None,
                       to_date: str | None = None, proxy_id: str | None = None, wait_seconds: int = 180) -> dict:
        """Find X posts with Grok's X Search and save each post's public text as evidence.

        xai_profile is the name of a saved xAI model profile (the key stays in the local service).
        Dates are YYYY-MM-DD; to_date is exclusive. Handles are without @. proxy_id names a proxy
        saved in the service, for networks that need one. Grok's overview is orientation only;
        cite the returned post records."""
        return await get().run("x.search", _drop_none({"query": query, "xai_profile": xai_profile, "limit": limit,
            "allowed_handles": allowed_handles, "excluded_handles": excluded_handles,
            "from_date": from_date, "to_date": to_date, "proxy_id": proxy_id}), wait_seconds)

    @mcp.tool()
    async def web_search(query: str, limit: int = 5, wait_seconds: int = 60) -> dict:
        """Search the public web (Brave, Bing, DuckDuckGo). Results are leads, not evidence."""
        return await get().run("web.search", {"query": query, "limit": limit}, wait_seconds)

    @mcp.tool()
    async def collect_pages(urls: list[str], max_pages: int = 5, wait_seconds: int = 120) -> dict:
        """Fetch and save explicit web pages so their text can be searched and cited."""
        return await get().run("web.collect", {"urls": urls, "max_pages": max_pages}, wait_seconds)

    @mcp.tool()
    async def platform_search(platform: str, keywords: list[str], account: str, max_posts: int = 10,
                              max_comments: int = 5, wait_seconds: int = 300) -> dict:
        """Search a Chinese platform with an account the user already saved locally.

        platform: xhs (Xiaohongshu), dy (Douyin), wb (Weibo), bili, ks, tieba or zhihu."""
        return await get().run("platform.collect", {"platform": platform, "mode": "search", "account": account,
            "keywords": keywords, "max_posts": max_posts, "max_comments": max_comments, "max_replies": 0,
            "max_pages": 2, "max_requests": 40, "max_seconds": wait_seconds}, wait_seconds)

    @mcp.tool()
    async def search_saved(query: str, limit: int = 8) -> dict:
        """Search material already saved in the local research library, with no new network fetch."""
        return await get().run("search.local", {"query": query, "limit": limit}, 30)

    @mcp.tool()
    async def research_answer(question: str, query: str | None = None, answer_backend: str | None = None,
                              api_profile: str | None = None, fetch_top: int = 3, wait_seconds: int = 600) -> dict:
        """Run search, collection and a cited answer in one persisted job.

        answer_backend: codex (default), api (needs api_profile, e.g. a saved xai profile) or local."""
        return await get().run("research.answer", _drop_none({"query": query or question[:300], "question": question,
            "answer_backend": answer_backend, "api_profile": api_profile, "fetch_top": fetch_top,
            "max_seconds": wait_seconds}), wait_seconds)

    @mcp.tool()
    async def job_status(job_id: str, wait_seconds: int = 0) -> dict:
        """Read a job's persisted status, summary and record excerpts; optionally wait for it to finish."""
        return await get().wait(job_id, wait_seconds)

    return mcp


def main() -> None:
    build_server().run()


if __name__ == "__main__":
    main()
