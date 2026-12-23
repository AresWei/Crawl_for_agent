from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from fastapi import FastAPI, Header, HTTPException, Path as PathParam, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .core.jobs import JobRunner, NeedsLogin
from .core.paths import AppPaths
from .core.store import StateConflict, Store, platform_resume_limits, reject_credential_headers
from .core.accounts import AccountStore, ProxyStore
from .core.errors import ignored_parameters, safe_message


LIBRARY_KINDS = frozenset({"search.local", "answer.local"})


class NewJob(BaseModel):
    kind: str
    params: dict = Field(default_factory=dict)


class NewAccount(BaseModel):
    platform: str
    account: str
    domains: list[str] | None = None


class NewProxy(BaseModel):
    name: str
    url: str


class PoolDefinition(BaseModel):
    platform: str
    members: list[dict]
    expected_revision: str | None = None


class PoolMemberState(BaseModel):
    state: str
    expected_revision: str


async def codex_model_health(root):
    """Account-login status only; never run a completion or use API fallback."""
    try:
        from .intelligence.codex_model import CodexModelClient
        async with CodexModelClient(root) as model:
            return await model.health()
    except (ImportError, OSError, RuntimeError, ValueError, TimeoutError) as error:
        return {'available':False,'provider':'codex_chatgpt','status':'unavailable',
                'reason':type(error).__name__,'api_fallback':False}


def build_runner(store: Store, paths: AppPaths) -> tuple[JobRunner, dict]:
    runner = JobRunner(store, paths)
    modules = {}
    for name in ("web", "platforms", "search", "analysis", "accounts", "discovery", "media", "media_analysis", "comment_reports", "exports", "seeding", "platform_discovery", "cache_transfer", "grok"):
        module_name = f"research_crawler.adapters.{name}"
        if importlib.util.find_spec(module_name) is None:
            modules[name] = {"status": "not_implemented"}
            continue
        try:
            module = importlib.import_module(module_name)
            module.register(runner)
            modules[name] = {"status": "registered", "capabilities": getattr(module, "CAPABILITIES", {})}
        except ImportError as error:
            modules[name] = {"status": "dependency_missing", "type": type(error).__name__}
    return runner, modules


def brief_record(item: dict) -> dict:
    """Identity and the opening text of one saved record, without its page source."""
    payload = item["payload"]
    kept = {key: payload[key] for key in ("title", "url", "source_usable") if key in payload}
    for key in ("text", "markdown", "content", "desc", "description", "snippet"):
        if isinstance(payload.get(key), str) and payload[key].strip():
            kept[key] = payload[key][:2000]
            break
    return {**{key: item.get(key) for key in ("source", "kind", "url", "record_key", "content_hash")}, "payload": kept}


def create_app(root: str | Path | None = None, *, runner_override: JobRunner | None = None) -> FastAPI:
    paths = AppPaths.discover(root)
    paths.initialize()
    store = Store(paths.database)
    if runner_override is None:
        runner, modules = build_runner(store, paths)
    else:
        runner, modules = runner_override, {"test": {"status": "registered"}}
    active: dict[str, asyncio.Task] = {}
    library: set[str] = set()
    admission = asyncio.Lock()
    codex_health_cache = {'expires':0.0, 'value':None}
    codex_health_lock = asyncio.Lock()
    token_file = paths.root / "state" / "api-token"
    if not token_file.exists():
        try:
            descriptor = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(secrets.token_urlsafe(32))
        except FileExistsError:
            pass
    if os.name != "nt":
        token_file.chmod(0o600)  # Earlier versions created it with the default permissions.
    token = token_file.read_text(encoding="utf-8").strip()
    if len(token) < 32:
        raise RuntimeError("Invalid local API token; refusing to expose the application")

    @asynccontextmanager
    async def lifespan(app):
        await asyncio.to_thread(store.recover_interrupted)
        yield
        for task in list(active.values()):
            task.cancel()
        if active:
            await asyncio.gather(*active.values(), return_exceptions=True)

    app = FastAPI(title="Research Crawler", version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.paths, app.state.store, app.state.runner = paths, store, runner
    ui = Path(__file__).parent / "ui"
    app.mount("/assets", StaticFiles(directory=ui), name="assets")

    @app.middleware("http")
    async def local_access(request: Request, call_next):
        # Compare the raw header: URL parsing accepts malformed values such as 127.0.0.1:80.example.
        if re.fullmatch(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?",
                        request.headers.get("host", ""), re.I) is None:
            return JSONResponse({"detail": "Local host required"}, status_code=403)
        origin = request.headers.get("origin")
        if origin and origin != f"{request.url.scheme}://{request.url.netloc}" and not request.url.path.startswith('/bridge/v1/'):
            return JSONResponse({"detail": "Cross-origin access denied"}, status_code=403)
        if request.url.path.startswith("/api/"):
            provided = request.headers.get("x-research-token", "")
            if not secrets.compare_digest(provided.encode("utf-8"), token.encode("utf-8")):
                return JSONResponse({"detail": "Local API authentication required"}, status_code=401)
            length = request.headers.get("content-length", "0")
            if "chunked" in request.headers.get("transfer-encoding", "").lower():
                return JSONResponse({"detail": "Send the request with a Content-Length"}, status_code=411)
            if not length.isdigit() or int(length) > 32_000_000:
                return JSONResponse({"detail": "The request body is larger than 32 MB"}, status_code=413)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        if request.url.path == "/":
            response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; frame-ancestors 'none'; base-uri 'none'"
        return response

    @app.exception_handler(sqlite3.OperationalError)
    async def database_busy(request: Request, error: sqlite3.OperationalError):
        if "locked" not in str(error) and "busy" not in str(error):
            raise error
        return JSONResponse({"detail": "The local database is busy; try again in a moment"}, status_code=503)

    @app.exception_handler(KeyError)
    async def missing(request: Request, error: KeyError):
        return JSONResponse({"detail": "Task not found"}, status_code=404)

    @app.exception_handler(StateConflict)
    async def conflict(request: Request, error: StateConflict):
        return JSONResponse({"detail": str(error)}, status_code=409)

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return (ui / "index.html").read_text(encoding="utf-8").replace("__LOCAL_TOKEN__", token)

    @app.get("/api/status")
    async def status():
        from .core.model_profiles import ModelProfileStore
        try:
            api_profiles = await asyncio.to_thread(ModelProfileStore(paths.root).list)
            api_status = {'supported': True, 'configured': bool(api_profiles),
                          'profiles': api_profiles, 'explicit_selection_required': True}
        except (OSError, ValueError):
            api_status = {'supported': True, 'configured': False, 'profiles': [],
                          'status': 'configuration_unavailable', 'explicit_selection_required': True}
        model_status = {"available": False, "status": "removed"}
        codex_status = {'available':False,'status':'not_registered'}
        if any(kind in runner.handlers for kind in ('answer.model','research.answer')):
            # One login/status subprocess group per 30 seconds, even when
            # several UI/API callers poll concurrently. Negative checks cache too.
            async with codex_health_lock:
                if codex_health_cache['value'] is None or time.monotonic() >= codex_health_cache['expires']:
                    codex_health_cache['value'] = await codex_model_health(paths.root)
                    codex_health_cache['expires'] = time.monotonic()+30
                codex_status = dict(codex_health_cache['value'])
        return {"version": __version__, "home": str(paths.root), "modules": modules,
                "handlers": list(runner.handlers), "active": list(active),
                "model": model_status, "codex_model":codex_status, "model_api": api_status,
                "collection_safety": {"protected_aliases": ["main"], "dedicated_session_required": True,
                                      "shared_access_holds": True},
                "acceptance": "in_progress", "paid_api_enabled": api_status['configured']}

    @app.get('/api/model-profiles')
    async def model_profiles():
        from .core.model_profiles import ModelProfileStore
        try:
            return {'profiles': await asyncio.to_thread(ModelProfileStore(paths.root).list)}
        except (OSError, ValueError):
            raise HTTPException(503, '模型 API 配置暂时无法读取。') from None

    @app.put('/api/model-profiles/{name}')
    async def save_model_profile(name: str, request: Request):
        from .core.model_profiles import ModelProfileStore
        # Parse privately: validation responses must never echo the key/body.
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > 16384:
                raise HTTPException(413, '模型 API 配置超过大小限制。')
        try:
            value = json.loads(data)
            fields = {'provider', 'base_url', 'model', 'api_key'}
            if not isinstance(value, dict) or set(value) != fields or not all(isinstance(value[key], str) for key in fields):
                raise ValueError()
            return await asyncio.to_thread(ModelProfileStore(paths.root).save, name, **value)
        except (ValueError, TypeError, KeyError):
            raise HTTPException(422, '请检查配置名称、提供方、服务地址、模型名称和密钥。') from None
        except OSError:
            raise HTTPException(503, '模型 API 配置无法安全保存。') from None

    @app.delete('/api/model-profiles/{name}')
    async def delete_model_profile(name: str):
        from .core.model_profiles import ModelProfileStore
        try:
            await asyncio.to_thread(ModelProfileStore(paths.root).delete, name)
            return {'deleted': True}
        except ValueError:
            raise HTTPException(422, '配置名称无效。') from None
        except OSError:
            raise HTTPException(503, '模型 API 配置暂时无法删除。') from None

    @app.get("/api/jobs")
    def jobs(view: Literal["full", "summary"] = "full"):
        return JSONResponse({"jobs": store.job_summaries() if view == "summary" else store.jobs()})

    @app.get("/api/accounts")
    async def accounts():
        return {"accounts": AccountStore(paths).list()}

    @app.get('/api/account-pools')
    async def account_pools():
        from .core.account_pool import AccountPoolStore
        return {'pools': await asyncio.to_thread(AccountPoolStore(paths, store).list)}

    @app.put('/api/account-pools/{name}')
    async def save_account_pool(name: str, body: PoolDefinition):
        from .core.account_pool import AccountPoolStore
        try:
            return await asyncio.to_thread(AccountPoolStore(paths, store).save, name,
                body.platform, body.members, expected_revision=body.expected_revision)
        except NeedsLogin:
            raise HTTPException(422, '请先完成所选账号的登录。') from None
        except (ValueError, KeyError, TypeError):
            raise HTTPException(422, '选择已保存的账号和已登记的代理；每个账号只能绑定一条代理。') from None

    @app.patch('/api/account-pools/{name}/members/{account}')
    async def set_pool_member(name: str, account: str, body: PoolMemberState):
        from .core.account_pool import AccountPoolStore
        try:
            return await asyncio.to_thread(AccountPoolStore(paths, store).set_member_state,
                name, account, body.state, expected_revision=body.expected_revision)
        except NeedsLogin:
            raise HTTPException(422, '请先重新登录该账号，再启用池成员。') from None
        except (ValueError, KeyError, TypeError):
            raise HTTPException(422, '选择池中的账号并设置 enabled 或 paused。') from None

    @app.get('/api/browser-profiles')
    async def browser_profiles():
        from .core.browser_profiles import BrowserProfileStore
        return {'profiles':await asyncio.to_thread(BrowserProfileStore(paths).list_profiles)}

    @app.delete('/api/browser-profiles/{name}')
    async def delete_browser_profile(name:str):
        from .core.browser_profiles import BrowserProfileStore,ProfileBusy
        try:
            return {'deleted':await asyncio.to_thread(BrowserProfileStore(paths).delete,name)}
        except ProfileBusy:raise HTTPException(409,'Browser profile is in use')
        except (ValueError,OSError):raise HTTPException(422,'Invalid or unavailable project browser profile')

    @app.post('/api/browser-profiles/{name}/shrink')
    async def shrink_browser_profile(name:str,level:str='light',apply:bool=False):
        from .core.browser_profiles import BrowserProfileStore,ProfileBusy
        try:
            return await asyncio.to_thread(BrowserProfileStore(paths).shrink,name,level,dry_run=not apply)
        except ProfileBusy:raise HTTPException(409,'Browser profile is in use')
        except (ValueError,OSError):raise HTTPException(422,'Invalid or unavailable project browser profile')

    @app.post("/api/accounts", status_code=201)
    async def add_account(body: NewAccount):
        from .core.collection_identity import CollectionIdentityDenied

        try:
            return AccountStore(paths).create(body.platform, body.account, domains=body.domains)
        except CollectionIdentityDenied as error:
            raise HTTPException(409, str(error)) from None
        except ValueError:
            raise HTTPException(422, "Choose a supported platform and an account name using letters, digits, dots, dashes or underscores")

    @app.delete("/api/accounts/{platform}/{account}")
    async def revoke_account(platform: str, account: str):
        for job_id in active:
            active_job = store.job(job_id)
            params, kind = active_job["params"], active_job["kind"]
            selected_platform = params.get("platform", "bili" if kind == "platform.collect" else "web")
            selected_account = params.get("account", "main" if kind in {"account.login","account.check"} else None)
            if selected_platform == platform and selected_account == account:
                raise HTTPException(409, "Finish or cancel the selected account's active task before revoking its state")
        try:
            result = AccountStore(paths).revoke(platform, account)
            if hasattr(app.state, 'cookiebridge'):
                app.state.cookiebridge.revoke_account(platform, account)
            return result
        except ValueError:
            raise HTTPException(422, "Invalid account name")

    @app.get("/api/proxies")
    async def proxies():
        return {"proxies": ProxyStore(paths).list()}

    @app.get("/api/export-targets")
    async def export_targets():
        from .exports.remote import RemoteTargetStore
        return {"targets": RemoteTargetStore(paths).list()}

    @app.post("/api/export-targets", status_code=201)
    async def save_export_target(request: Request):
        from .exports.remote import RemoteTargetStore
        # Credentials bypass task history and Pydantic error echoes.
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > 16384:
                raise HTTPException(413, "Database configuration exceeds the size limit")
        try:
            value = json.loads(data)
            if not isinstance(value, dict) or set(value) - {'name', 'backend', 'dsn', 'database', 'project_upstream'}:
                raise ValueError()
            if any(store.job(job_id)['kind'] == 'export.remote' and
                   store.job(job_id)['params'].get('target_name') == value.get('name') for job_id in active):
                raise HTTPException(409, "Finish or cancel this target's active export first")
            return RemoteTargetStore(paths).save(value['name'], value['backend'], value['dsn'],
                database=value.get('database'), project_upstream=value.get('project_upstream', True))
        except (ValueError, TypeError, KeyError):
            raise HTTPException(422, "Provide a valid named database target; credentials were not returned") from None

    @app.delete("/api/export-targets/{name}")
    async def delete_export_target(name: str):
        from .exports.remote import RemoteTargetStore
        if any(store.job(job_id)['kind'] == 'export.remote' and
               store.job(job_id)['params'].get('target_name') == name for job_id in active):
            raise HTTPException(409, "Finish or cancel this target's active export first")
        try:
            RemoteTargetStore(paths).delete(name)
            return {'name': name, 'deleted': True}
        except ValueError:
            raise HTTPException(422, "Invalid database target name") from None

    @app.post("/api/proxies", status_code=201)
    async def add_proxy(body: NewProxy):
        try:
            return ProxyStore(paths).save(body.name, body.url)
        except ValueError:
            raise HTTPException(422, "Expected a named HTTP/HTTPS/SOCKS5 proxy endpoint")

    def launch(job_id):
        task = asyncio.create_task(runner.run(job_id))
        active[job_id] = task
        def finished(done):
            active.pop(job_id, None)
            library.discard(job_id)
            if not done.cancelled():
                done.exception()  # Consume worker failures; persisted state remains authoritative.
        task.add_done_callback(finished)

    @app.post("/api/jobs", status_code=202)
    async def submit(body: NewJob):
        if body.kind not in runner.handlers:
            raise HTTPException(422, "This capability is not implemented in the current build")
        if body.kind == 'export.remote':
            from .exports.remote_jobs import validate_params
            try:
                validate_params(body.params)
            except (ValueError, TypeError):
                raise HTTPException(422, "Use a named database target; connection credentials must not be job parameters") from None
        if body.kind == "web.collect":
            urls = body.params.get("urls", [])
            local_files = body.params.get("local_files", [])
            raw_html = body.params.get("raw_html")
            if not isinstance(urls, list) or not isinstance(local_files, list) or len(urls) + len(local_files) > 50:
                raise HTTPException(422, "Provide at most 50 explicit sources")
            if raw_html is not None and (not isinstance(raw_html, str) or not raw_html.strip() or len(raw_html.encode("utf-8")) > 5_000_000):
                raise HTTPException(422, "raw_html must contain at most 5000000 UTF-8 bytes")
            if not urls and not local_files and raw_html is None:
                raise HTTPException(422, "Provide urls, local_files or raw_html")
            from .web.inputs import allowed_local, local_path
            for value in local_files:
                if (not isinstance(value, str) or value.startswith(("//", "\\\\")) or not Path(value).is_absolute()
                        or not Path(value).is_file()):
                    raise HTTPException(422, "local_files must identify explicit existing absolute file paths")
                try:
                    allowed_local(value, paths.root / "state")
                except ValueError as error:
                    raise HTTPException(422, str(error)) from None
            for url in urls:
                try:
                    parsed = urlparse(url) if isinstance(url, str) else None
                    valid = parsed is not None and parsed.scheme in {"http", "https"} and parsed.hostname
                    if parsed and parsed.scheme == "raw":
                        valid = bool(parsed.path or parsed.netloc) and len(url.encode("utf-8")) <= 5_000_000
                    elif parsed and parsed.scheme == "file":
                        valid = allowed_local(local_path(url), paths.root / "state").is_file()
                except (ValueError, OSError):
                    valid = False
                if not valid:
                    raise HTTPException(422, "Each URL must be an HTTP(S), explicit local file or raw source")
            if type(body.params.get("max_pages", 8)) is not int or not 1 <= body.params.get("max_pages", 8) <= 50:
                raise HTTPException(422, "max_pages must be between 1 and 50")
        async with admission:
            # Reading the saved library takes no network and no browser, so it does not wait for a slot.
            reading = body.kind in LIBRARY_KINDS
            if len(library if reading else active.keys() - library) >= (4 if reading else 2):
                raise HTTPException(429, "Too many library searches at once; try again in a moment" if reading else
                                    "Two tasks are already running; wait or pause one")
            try:
                reject_credential_headers(body.params)
                job = await asyncio.to_thread(store.create_job, body.kind, body.params)
            except ValueError as error:
                raise HTTPException(422, safe_message(error) or
                    '任务参数无效。API 回答请指定配置名称，密钥和连接参数应在模型 API 配置中保存。') from None
            if reading:
                library.add(job["id"])
            launch(job["id"])
        ignored = await asyncio.to_thread(ignored_parameters, body.params, body.kind)
        return {**job, "ignored_parameters": ignored} if ignored else job

    @app.get("/api/jobs/{job_id}")
    def inspect_job(job_id: str, view: Literal["full", "brief", "progress"] = "full"):
        if view == "progress":
            result = store.job_progress(job_id)
        else:
            job = store.job(job_id)
            result = {"job": job, "counts": store.counts(job_id), "resume_limits": platform_resume_limits(job)}
            if view == "brief":
                result["records"] = [brief_record(item) for item in store.observations(job_id, limit=20)]
            else:
                result.update(records=store.observations(job_id), events=store.events(job_id))
        result["waiting_for_login"] = job_id in getattr(getattr(runner, "login_manager", None), "waiting", {})
        return JSONResponse(result)

    @app.get("/api/records/{record_key}/{content_hash}")
    def record_text(record_key: str = PathParam(pattern=r"^[0-9a-f]{64}$"),
                    content_hash: str = PathParam(pattern=r"^[0-9a-f]{64}$"),
                    offset: int = Query(0, ge=0, le=2**31-1), limit: int = Query(8000, ge=1, le=40000)):
        """A slice of one saved version's readable text, for callers that hold a record: reference."""
        with store.connection() as db:
            row = db.execute("""SELECT r.source,r.kind,r.url,v.payload_json,v.source_date FROM record_versions v
                JOIN records r ON r.key=v.record_key WHERE v.record_key=? AND v.content_hash=?""",
                (record_key, content_hash)).fetchone()
        if row is None:
            raise HTTPException(404, "Record version not found")
        payload = json.loads(row["payload_json"])
        field = next((name for name in ("markdown", "text", "content", "desc", "description", "snippet")
                      if isinstance(payload.get(name), str) and payload[name].strip()), None)
        text = payload[field] if field else ""
        end = min(len(text), offset + limit)
        return JSONResponse({"reference": f"record:{record_key}@{content_hash}", "source": row["source"], "kind": row["kind"],
            "url": payload.get("url") or row["url"], "title": payload.get("title"), "source_date": row["source_date"],
            "source_usable": payload.get("source_usable") is not False, "field": field, "text": text[offset:end],
            "offset": offset, "total_characters": len(text), "next_offset": end if end < len(text) else None})

    @app.get("/api/jobs/{job_id}/records")
    def job_records(job_id: str, offset: int = Query(0, ge=0, le=2**31-1), limit: int = Query(20, ge=1, le=50)):
        return JSONResponse(store.workbench_records(job_id, offset, limit))

    @app.get("/api/jobs/{job_id}/evidence/{answer_key}/{claim_index}/{support_index}")
    def evidence_peek(job_id: str, answer_key: str = PathParam(pattern=r"^[0-9a-f]{64}$"),
                      claim_index: int = PathParam(ge=0, le=2**31-1),
                      support_index: int = PathParam(ge=0, le=2**31-1),
                      content_hash: str = Query(pattern=r"^[0-9a-f]{64}$"),
                      records_revision: str = Query(pattern=r"^[0-9]{1,20}$")):
        from .workbench_evidence import EvidenceUnavailable, workbench_evidence
        try:
            return workbench_evidence(store, job_id, answer_key, claim_index, support_index,
                                      content_hash=content_hash, records_revision=records_revision)
        except EvidenceUnavailable:
            raise HTTPException(404, "Verified evidence unavailable") from None

    @app.post("/api/jobs/{job_id}/{action}")
    async def control(job_id: str, action: str, body: dict | None = None):
        if body and (action != "resume" or set(body) - {"max_items", "confirm_access"}):
            raise HTTPException(422, "Only resume accepts max_items and confirm_access")
        if body is not None and "max_items" in body and (type(body["max_items"]) is not int or not 1 <= body["max_items"] <= 1000):
            raise HTTPException(422, "max_items must be an integer from 1 to 1000")
        if action == "confirm-login":
            manager = getattr(runner, "login_manager", None)
            if manager is None or job_id not in manager.waiting:
                await asyncio.to_thread(store.job, job_id)
                raise HTTPException(409, "This task is not waiting for a login confirmation")
            manager.confirm(job_id)
        elif action == "resume":
            async with admission:
                job = await asyncio.to_thread(store.job, job_id)
                if job_id in active:
                    raise HTTPException(409, "Task is already active")
                if job["kind"] not in LIBRARY_KINDS and len(active.keys() - library) >= 2:
                    raise HTTPException(429, "Worker capacity reached")
                if job["kind"] not in runner.handlers:
                    raise HTTPException(422, "Task handler unavailable")
                try:
                    resumed = await asyncio.to_thread(store.resume_job, job_id, max_items=(body or {}).get("max_items"),
                        expected_status=job["status"], confirm_access=(body or {}).get("confirm_access", False))
                except ValueError as error:
                    raise HTTPException(422, str(error)) from None
                launch(job_id)
                return resumed
        elif action in {"pause", "cancel"}:
            job = await asyncio.to_thread(store.job, job_id)
            if job["status"] == "running":
                await asyncio.to_thread(store.request_action, job_id, action)
            elif action == "cancel" and job["status"] in {"partial", "failed"}:
                raise HTTPException(409, "This task has already ended; what it saved is kept and it can be resumed")
            elif action == "cancel":
                await asyncio.to_thread(store.transition, job_id, "cancelled", expected=job["status"])
            else:
                raise HTTPException(409, "Only a running task can pause")
        else:
            await asyncio.to_thread(store.job, job_id)
            raise HTTPException(404, "Unknown action")
        return await asyncio.to_thread(store.job, job_id)

    @app.get("/api/jobs/{job_id}/export/evidence.zip", response_class=Response)
    def export_evidence(job_id: str, request: Request, answer_key: str, content_hash: str, records_revision: str,
                        view: Literal["classic", "reading"] = "classic"):
        from .exports.evidence_projection import evidence_projection
        if (any(len(request.query_params.getlist(key)) != 1
                for key in ("answer_key", "content_hash", "records_revision"))
                or len(request.query_params.getlist("view")) > 1
                or not all(re.fullmatch("[0-9a-f]{64}", key) for key in (answer_key, content_hash))
                or not re.fullmatch("[0-9]{1,20}", records_revision)):
            raise HTTPException(422, "Invalid evidence selection")
        try:
            projection = evidence_projection(store, job_id, answer_key, content_hash, records_revision)
            from .exports.evidence_package import build_package
            package = build_package(projection, reading=True) if view == "reading" else build_package(projection)
        except ValueError:
            raise HTTPException(404, "Verified evidence package unavailable") from None
        return Response(package, media_type="application/zip", headers={
            "Content-Disposition": 'attachment; filename="research-evidence.zip"'})

    @app.get("/api/jobs/{job_id}/export/json")
    def export(job_id: str, records_revision: str | None = Query(None, max_length=20)):
        return JSONResponse(store.export_observations(job_id, records_revision), headers={
            "Content-Disposition": f'attachment; filename="research-{job_id}.json"'})

    @app.get("/api/jobs/{job_id}/files/{record_key}/{file_index}")
    def export_file(job_id: str, record_key: str, file_index: int,
                    content_hash: str | None = Query(None, pattern=r"^[a-f0-9]{64}$")):
        with store.connection() as db:
            if db.execute("SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone() is None:
                raise KeyError(job_id)
            row = db.execute("""SELECT v.payload_json FROM observations o JOIN record_versions v
                ON v.record_key=o.record_key AND v.content_hash=o.content_hash
                WHERE o.job_id=? AND o.record_key=? AND (? IS NULL OR o.content_hash=?)
                ORDER BY o.observed_at DESC,o.content_hash DESC LIMIT 1""",
                (job_id, record_key, content_hash, content_hash)).fetchone()
        if row is None:
            raise HTTPException(404, "File record not found")
        payload = json.loads(row[0])
        files = payload.get("files", [])
        if not files and isinstance(payload.get("artifacts"), dict):
            files = [{"path": path} for _, path in sorted(payload["artifacts"].items())]
        if file_index < 0 or file_index >= len(files):
            raise HTTPException(404, "File not found")
        file = Path(files[file_index].get("path", "")).resolve()
        if not file.is_relative_to(paths.run(job_id).resolve()) or not file.is_file():
            raise HTTPException(404, "File is unavailable or outside this task")
        return FileResponse(file, filename=file.name, media_type="application/octet-stream")

    from .adapters.cookiebridge import register_routes
    register_routes(app, paths, store, runner)
    return app
