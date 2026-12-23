from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import uuid
import psutil
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator

from .records import Record, canonical_json, utcnow


def validate_answer_params(kind: str, params: dict) -> None:
    """Reject model credentials/configuration before they can enter task history."""
    if (kind == 'comments.analyze' and params.get('mode') == 'local_model'
            and 'answer_backend' not in params):
        raise ValueError('Model comment annotations require explicit answer_backend=codex')
    supported = kind in {'answer.model', 'research.answer'}
    backend = params.get('answer_backend', 'local')
    if supported or 'answer_backend' in params or 'api_profile' in params:
        if not isinstance(backend, str) or backend not in {'local', 'codex', 'api'}:
            raise ValueError('answer_backend must be codex or api')
        if params.get('answer_backend') == 'local':
            raise ValueError('The local model was removed; choose answer_backend codex or api')
        if backend == 'api' and not supported:
            raise ValueError('API answers are supported only by answer.model and research.answer')
        if backend == 'api':
            name = params.get('api_profile')
            if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,99}', name):
                raise ValueError('API answers require a valid named api_profile')
        elif 'api_profile' in params:
            raise ValueError('api_profile requires answer_backend=api')
        forbidden = {'apikey', 'accesstoken', 'authorization', 'proxyauthorization',
                     'openaiapikey', 'anthropicapikey', 'apitoken', 'bearertoken',
                     'secret', 'secretkey', 'clientsecret', 'baseurl', 'apibase',
                     'apiurl', 'endpoint', 'apiendpoint', 'headers', 'provider', 'model', 'modelid'}
        def inspect(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    normalized = re.sub(r'[^a-z0-9]', '', str(key).lower())
                    if normalized in forbidden:
                        # Never echo a supplied key/value into a persisted error.
                        raise ValueError('Model secrets and connection settings belong in a configured profile, not job parameters')
                    inspect(item)
            elif isinstance(value, list):
                for item in value:
                    inspect(item)
        inspect(params)
        if backend == 'api' and params.get('evidence_selection') == 'context':
            budget = params.get('source_context_chars', 64000)
            if type(budget) is not int or not 1 <= budget <= 64000:
                raise ValueError('API source_context_chars must be an integer 1..64000')


_CREDENTIAL_HEADER = re.compile(r"authorization|cookie|token|secret|api[-_]?key|password", re.I)


def reject_credential_headers(params: dict) -> None:
    """Task parameters are stored and shown in plain text, so they must not carry a login."""
    configs = params.get("run_configs")
    for item in [params, *(configs if isinstance(configs, list) else [])]:
        headers = item.get("headers") if isinstance(item, dict) else None
        if isinstance(headers, dict) and any(_CREDENTIAL_HEADER.search(str(name)) for name in headers):
            raise ValueError("Credential headers are not accepted in task parameters; save a site account instead")
        if isinstance(item, dict) and item.get("cookies"):
            raise ValueError("Cookies are not accepted in task parameters; save a site account instead")
    if _has_login_in_address(params):
        raise ValueError("An address with a user name and password is not accepted in task parameters")


def _has_login_in_address(value) -> bool:
    if isinstance(value, str):
        return re.match(r"\s*[a-z][a-z0-9+.-]*://[^/?#\s@]*:[^/?#\s]*@", value[:2000], re.I) is not None
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return any(_has_login_in_address(item) for item in items)


TRANSITIONS = {
    "pending": {"running", "cancelled"},
    "running": {"complete", "partial", "auth_required", "failed", "paused", "cancelled", "interrupted"},
    "paused": {"pending", "cancelled"}, "interrupted": {"pending", "cancelled"},
    "auth_required": {"pending", "cancelled"}, "failed": {"pending", "cancelled"},
    "partial": {"pending", "cancelled"}, "complete": set(), "cancelled": set(),
}


class StateConflict(RuntimeError):
    pass


class ResultsChanged(StateConflict):
    pass


def platform_resume_limits(job: dict) -> dict | None:
    """Read the actual platform cap without importing or running collectors."""
    if job["kind"] not in {"platform.collect", "platform.discover"}:
        return None
    params = job["params"]
    if job["kind"] == "platform.collect":
        effective = params.get("max_items", params.get("max_posts", 20))
        if params.get("platform") in {"xhs", "dy", "ks"}:
            effective = params.get("max_posts", effective)
    elif params.get("platform") == "stackexchange":
        effective = params.get("max_items", 100)
    else:
        effective = params.get("max_items", params.get("max_records", 20))
    try:
        previous = int(effective)
        declared = [int(params[key]) for key in ("max_items", "max_records", "max_posts") if key in params]
    except (ValueError, TypeError, OverflowError):
        return None
    if not 1 <= previous <= 1000 or any(not 1 <= value <= 1000 for value in declared):
        return None
    minimum = max([previous, *declared]) + 1
    return {"max_items": {"current": previous, "minimum": minimum, "maximum": 1000,
        "can_increase": minimum <= 1000 and "pending" in TRANSITIONS.get(job["status"], set())}}


class Store:
    """Short SQLite transactions; data and collection progress commit together.

    Network requests may repeat. Record versions and observations are idempotent;
    this is deliberately not an exactly-once claim about remote platforms.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            existing = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='schema_info'").fetchone()
            if existing:
                versions = db.execute("SELECT version FROM schema_info").fetchall()
                if len(versions) != 1 or versions[0][0] != 1:
                    raise RuntimeError("Unsupported database schema; do not modify this database")
            self._use_wal(db)
            # One writer creates the schema; a second process starting now waits for it.
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS schema_info (version INTEGER NOT NULL);
                INSERT INTO schema_info SELECT 1 WHERE NOT EXISTS (SELECT 1 FROM schema_info);
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, params_json TEXT NOT NULL,
                    status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    requested_action TEXT, error_json TEXT, summary_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL REFERENCES jobs(id),
                    at TEXT NOT NULL, type TEXT NOT NULL, data_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS records (
                    key TEXT PRIMARY KEY, source TEXT NOT NULL, kind TEXT NOT NULL,
                    native_id TEXT NOT NULL, url TEXT NOT NULL,
                    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
                    UNIQUE(source, kind, native_id)
                );
                CREATE TABLE IF NOT EXISTS record_versions (
                    record_key TEXT NOT NULL REFERENCES records(key), content_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL, source_date TEXT, source_date_field TEXT,
                    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
                    PRIMARY KEY(record_key, content_hash)
                );
                CREATE TABLE IF NOT EXISTS observations (
                    job_id TEXT NOT NULL REFERENCES jobs(id), record_key TEXT NOT NULL,
                    content_hash TEXT NOT NULL, observed_at TEXT NOT NULL, url TEXT NOT NULL,
                    coverage_json TEXT NOT NULL,
                    PRIMARY KEY(job_id, record_key, content_hash),
                    FOREIGN KEY(record_key, content_hash) REFERENCES record_versions(record_key, content_hash)
                );
                CREATE TABLE IF NOT EXISTS checkpoints (
                    job_id TEXT NOT NULL REFERENCES jobs(id), stream TEXT NOT NULL,
                    cursor_json TEXT NOT NULL, exhausted INTEGER NOT NULL,
                    revision INTEGER NOT NULL, metadata_json TEXT NOT NULL, updated_at TEXT NOT NULL,
                    PRIMARY KEY(job_id, stream)
                );
                CREATE TABLE IF NOT EXISTS crawl_access_holds (
                    scope TEXT NOT NULL, reason TEXT NOT NULL, http_status INTEGER,
                    resume_after REAL, signal TEXT NOT NULL, PRIMARY KEY(scope,reason)
                );
                CREATE TABLE IF NOT EXISTS crawl_request_pacing (
                    scope TEXT PRIMARY KEY, next_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS observation_jobs ON observations(job_id);
                CREATE INDEX IF NOT EXISTS event_jobs ON events(job_id, seq);
                CREATE INDEX IF NOT EXISTS result_events ON events(job_id, seq)
                    WHERE type='page_committed' AND json_extract(data_json,'$.received')>0;
            """)
            if db.execute("SELECT version FROM schema_info").fetchone()[0] != 1:
                raise RuntimeError("Unsupported database schema; do not modify this database")
            columns = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
            if "worker_pid" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN worker_pid INTEGER")
            if "worker_started" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN worker_started REAL")

    @staticmethod
    def _use_wal(db: sqlite3.Connection) -> None:
        # SQLite reports a lock here at once instead of honouring the busy timeout.
        deadline = time.monotonic() + 15
        while db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            try:
                db.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError as error:
                if "locked" not in str(error) or time.monotonic() > deadline:
                    raise
                time.sleep(.02)

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _event(db: sqlite3.Connection, job_id: str, kind: str, data: dict) -> None:
        db.execute("INSERT INTO events(job_id,at,type,data_json) VALUES(?,?,?,?)",
                   (job_id, utcnow(), kind, canonical_json(data)))

    def create_job(self, kind: str, params: dict[str, Any]) -> dict:
        if not isinstance(kind, str) or not kind.strip() or not isinstance(params, dict):
            raise ValueError("Job requires a kind and object parameters")
        if kind.startswith(("web.", "platform.", "account.")) or kind in {"media.download", "research.answer"}:
            params = {**params, "_collection_identity_version": 1}
        # Pin the chosen default on creation, so UI, CLI and API agree while
        # already stored jobs keep their original execution semantics on resume.
        if kind == "comments.analyze" and "mode" not in params:
            # Model annotations spend account quota, so only an explicit backend selects them.
            params = {**params, "mode": "local_model" if "answer_backend" in params else "rules"}
        if kind in {"answer.model", "research.answer"}:
            params = dict(params)
            params.setdefault("answer_backend", "codex")
            if kind == "research.answer" and params["answer_backend"] in ("codex", "api"):
                params.setdefault("evidence_selection", "context")
            if params["answer_backend"] == "api" and params.get('evidence_selection') == 'context':
                params.setdefault('source_context_chars', 64000)
        validate_answer_params(kind, params)
        job_id, now = uuid.uuid4().hex, utcnow()
        with self.connection() as db:
            if "source_records_revision" in params:
                db.execute("BEGIN IMMEDIATE")
                self.require_records_revision(db, params.get("source_job_id"),
                                              params["source_records_revision"])
            db.execute("INSERT INTO jobs(id,kind,params_json,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                       (job_id, kind, canonical_json(params), "pending", now, now))
            self._event(db, job_id, "created", {"kind": kind})
        return self.job(job_id)

    @staticmethod
    def _decode_job(row: sqlite3.Row) -> dict:
        result = dict(row)
        for name in ("params", "error", "summary"):
            value = result.pop(name + "_json")
            result[name] = json.loads(value) if value is not None else None
        return result

    def job(self, job_id: str) -> dict:
        with self.connection() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            return self._decode_job(row)

    @staticmethod
    def _read_requested_action(db: sqlite3.Connection, job_id: str) -> str | None:
        # Finish the statement before returning, including on a reused read-only
        # connection. No cursor or SQLite read snapshot spans control checks.
        with closing(db.execute("SELECT requested_action FROM jobs WHERE id=?", (job_id,))) as cursor:
            row = cursor.fetchone()
        if row is None:
            raise KeyError(job_id)
        return row[0]

    def requested_action(self, job_id: str) -> str | None:
        with self.connection() as db:
            return self._read_requested_action(db, job_id)

    def jobs(self, limit: int = 50) -> list[dict]:
        with self.connection() as db:
            return [self._decode_job(row) for row in db.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (max(1, min(limit, 500)),))]

    def job_summaries(self) -> list[dict]:
        fields = ("urls[0]", "url", "files[0]", "ids[0]", "creators[0]", "keywords[0]", "question", "query")
        labels = ", ".join(f"NULLIF(substr(json_extract(params_json,'$.{field}'),1,240),'')"
                           for field in fields)
        with self.connection() as db:
            return [dict(row) for row in db.execute(f"""SELECT id,kind,status,created_at,updated_at,
                COALESCE({labels},kind) AS label,
                substr(json_extract(params_json,'$.platform'),1,80) AS platform,
                substr(json_extract(params_json,'$.account'),1,100) AS account
                FROM jobs ORDER BY created_at DESC LIMIT 50""")]

    @staticmethod
    def records_revision(db: sqlite3.Connection, job_id: str) -> str:
        row = db.execute("""SELECT seq FROM events
            WHERE job_id=? AND type='page_committed' AND json_extract(data_json,'$.received')>0
            ORDER BY seq DESC LIMIT 1""", (job_id,)).fetchone()
        return str(row[0]) if row else "0"

    @classmethod
    def require_records_revision(cls, db: sqlite3.Connection, job_id: Any, revision: Any) -> None:
        if not isinstance(job_id, str) or not job_id or not isinstance(revision, str):
            raise ValueError("A source task and its result version are required")
        if db.execute("SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone() is None:
            raise KeyError(job_id)
        if cls.records_revision(db, job_id) != revision:
            raise ResultsChanged("来源任务已有新结果，请刷新任务详情后重试。")

    @contextmanager
    def source_connection(self, job_id: str, revision: str | None) -> Iterator[sqlite3.Connection]:
        with self.connection() as db:
            if revision is not None:
                db.execute("BEGIN")
                self.require_records_revision(db, job_id, revision)
            yield db

    def job_progress(self, job_id: str) -> dict:
        with self.connection() as db:
            db.execute("BEGIN")
            row = db.execute("""SELECT id,kind,status,created_at,updated_at,requested_action,
                json_extract(error_json,'$.code') AS error_code,
                json_extract(summary_json,'$.reason') AS reason,
                json_extract(summary_json,'$.pending') AS pending,
                substr(json_extract(summary_json,'$.message'),1,500) AS message,
                json_extract(summary_json,'$.account') AS account,
                json_extract(summary_json,'$.access_pause.reason') AS access_reason,
                json_extract(summary_json,'$.access_pause.resume_after') AS resume_after,
                CASE WHEN kind IN ('platform.collect','platform.discover') THEN
                    json_extract(params_json,'$.platform') END AS platform,
                CASE WHEN kind IN ('platform.collect','platform.discover') THEN
                    json_extract(params_json,'$.max_items') END AS max_items,
                CASE WHEN kind='platform.collect' THEN json_extract(params_json,'$.max_posts') END AS max_posts,
                CASE WHEN kind='platform.discover' THEN json_extract(params_json,'$.max_records') END AS max_records
                FROM jobs WHERE id=?""", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            params = {key: row[key] for key in ("platform", "max_items", "max_posts", "max_records")
                      if row[key] is not None}
            summary = {key: row[key] for key in ("reason", "pending", "message", "account") if row[key] is not None}
            if row["access_reason"] is not None:
                summary["access_pause"] = {"reason": row["access_reason"], "resume_after": row["resume_after"]}
            job = {key: row[key] for key in ("id", "kind", "status", "created_at", "updated_at", "requested_action")}
            job.update(summary=summary, error={"code": row["error_code"]} if row["error_code"] else None)
            return {"job": job, "counts": self._counts(db, job_id),
                    "resume_limits": platform_resume_limits({**job, "params": params}),
                    "records_revision": self.records_revision(db, job_id)}

    def transition(self, job_id: str, target: str, *, expected: str | None = None,
                   error: dict | None = None, summary: dict | None = None) -> dict:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status,requested_action FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            state = row[0]
            if expected is not None and state != expected:
                raise StateConflict(f"Expected {expected}, got {state}")
            # Resolve control requests under the same write lock as completion.
            # A successful request must not be cleared by a later success commit.
            if state == "running" and target in {"complete", "partial"} and row["requested_action"]:
                target = "paused" if row["requested_action"] == "pause" else "cancelled"
            if target not in TRANSITIONS.get(state, set()):
                raise StateConflict(f"Cannot transition {state} to {target}")
            db.execute("""UPDATE jobs SET status=?,updated_at=?,requested_action=NULL,error_json=?,
                          summary_json=COALESCE(?,summary_json) WHERE id=?""",
                       (target, utcnow(), canonical_json(error) if error else None,
                        canonical_json(summary) if summary is not None else None, job_id))
            if target == "running":
                db.execute("UPDATE jobs SET worker_pid=?,worker_started=? WHERE id=?",
                           (os.getpid(), psutil.Process().create_time(), job_id))
            else:
                db.execute("UPDATE jobs SET worker_pid=NULL,worker_started=NULL WHERE id=?", (job_id,))
            self._event(db, job_id, "state", {"from": state, "to": target})
        return self.job(job_id)

    def recover_interrupted(self) -> list[str]:
        """Recover jobs whose actual owning process is gone, preserving other live workers.

        Creation time prevents a reused PID from being mistaken for the old worker.
        AccessDenied is unknown, not proof of death, so those jobs are left alone.
        """
        recovered = []
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            for row in db.execute("SELECT id,worker_pid,worker_started FROM jobs WHERE status='running'").fetchall():
                alive = False
                if row["worker_pid"] is not None and row["worker_started"] is not None:
                    try:
                        process = psutil.Process(row["worker_pid"])
                        alive = (abs(process.create_time() - row["worker_started"]) < .01
                                 and process.is_running() and process.status() != psutil.STATUS_ZOMBIE)
                    except psutil.NoSuchProcess:
                        alive = False
                    except psutil.AccessDenied:
                        continue
                if alive:
                    continue
                db.execute("""UPDATE jobs SET status='interrupted',updated_at=?,requested_action=NULL,
                            worker_pid=NULL,worker_started=NULL,error_json=? WHERE id=?""",
                           (utcnow(), canonical_json({"code": "worker_lost"}), row["id"]))
                self._event(db, row["id"], "state", {"from": "running", "to": "interrupted", "reason": "worker_lost"})
                recovered.append(row["id"])
        return recovered

    def resume_job(self, job_id: str, *, max_items: int | None = None,
                   expected_status: str | None = None, confirm_access: bool = False) -> dict:
        """Resume unchanged, or explicitly extend only a platform record budget.

        The state claim and alias updates share one transaction. Checkpoints,
        observations, source selection and identity parameters are untouched.
        """
        if max_items is not None and (type(max_items) is not int or not 1 <= max_items <= 1000):
            raise ValueError("max_items must be an integer from 1 to 1000")
        if type(confirm_access) is not bool:
            raise ValueError("confirm_access must be a boolean")
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            state = row["status"]
            if expected_status is not None and state != expected_status:
                raise StateConflict("Task state changed before resume")
            resumable = "pending" in TRANSITIONS.get(state, set())
            if not resumable and not (state == "pending" and max_items is None):
                raise StateConflict("Task must be stopped in a resumable state")
            from .crawl_safety import confirm_access_resume
            confirm_access_resume(db, json.loads(row["summary_json"]), confirm=confirm_access)
            params = json.loads(row["params_json"])
            if max_items is not None:
                if row["kind"] not in {"platform.collect", "platform.discover"}:
                    raise ValueError("Record budget extension is only available for platform tasks")
                limits = platform_resume_limits({"kind": row["kind"], "params": params, "status": state})
                if limits is None:
                    raise ValueError("Existing record budget is invalid")
                previous = limits["max_items"]["current"]
                if max_items < limits["max_items"]["minimum"]:
                    raise ValueError("max_items must increase the existing record budget")
                params["max_items"] = max_items
                if "max_records" in params:
                    params["max_records"] = max_items
                if row["kind"] == "platform.collect":
                    params["max_posts"] = max_items
                self._event(db, job_id, "budget_extended", {"old_max_items": previous, "new_max_items": max_items})
            db.execute("""UPDATE jobs SET params_json=?,status='pending',updated_at=?,requested_action=NULL,
                       error_json=NULL,worker_pid=NULL,worker_started=NULL WHERE id=?""",
                       (canonical_json(params), utcnow(), job_id))
            if state != "pending":
                self._event(db, job_id, "state", {"from": state, "to": "pending"})
            return self._decode_job(db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())

    def request_action(self, job_id: str, action: str) -> dict:
        if action not in {"pause", "cancel"}:
            raise ValueError("Only pause or cancel may be requested")
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            if row[0] != "running":
                raise StateConflict("Control requests require a running job")
            db.execute("UPDATE jobs SET requested_action=?,updated_at=? WHERE id=?", (action, utcnow(), job_id))
            self._event(db, job_id, "control", {"action": action})
        return self.job(job_id)

    @staticmethod
    def _decode_checkpoint(row: sqlite3.Row) -> dict:
        result = dict(row)
        result["cursor"] = json.loads(result.pop("cursor_json"))
        result["metadata"] = json.loads(result.pop("metadata_json"))
        result["exhausted"] = bool(result["exhausted"])
        return result

    def checkpoint(self, job_id: str, stream: str) -> dict | None:
        with self.connection() as db:
            row = db.execute("SELECT * FROM checkpoints WHERE job_id=? AND stream=?", (job_id, stream)).fetchone()
        return self._decode_checkpoint(row) if row is not None else None

    def commit_page(self, job_id: str, stream: str, records: Iterable[Record], *,
                    next_cursor: Any, exhausted: bool, expected_revision: int = 0,
                    metadata: dict | None = None) -> dict:
        batch = list(records)
        # Serialize before acquiring the write lock; an invalid item cannot advance a checkpoint.
        values = []
        for record in batch:
            payload_json, version = record._serialized_version()
            values.append((record, record.key, version, payload_json, canonical_json(record.coverage)))
        cursor_json, meta_json = canonical_json(next_cursor), canonical_json(metadata or {})
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            job = db.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
            if job is None:
                raise KeyError(job_id)
            if job[0] != "running":
                raise StateConflict("Only a running job can commit results")
            previous = db.execute("SELECT revision FROM checkpoints WHERE job_id=? AND stream=?",
                                  (job_id, stream)).fetchone()
            actual_revision = previous[0] if previous else 0
            if actual_revision != expected_revision:
                raise StateConflict(f"Checkpoint revision changed: {actual_revision} != {expected_revision}")
            for record, key, version, payload_json, coverage_json in values:
                db.execute("""INSERT INTO records VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(key) DO UPDATE SET url=excluded.url,last_seen=MAX(records.last_seen,excluded.last_seen)""",
                    (key, record.source, record.kind, record.native_id, record.url,
                     record.observed_at, record.observed_at))
                db.execute("""INSERT INTO record_versions VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(record_key,content_hash) DO UPDATE SET
                    last_seen=MAX(record_versions.last_seen,excluded.last_seen)""",
                    (key, version, payload_json, record.source_date,
                     record.source_date_field, record.observed_at, record.observed_at))
                db.execute("""INSERT INTO observations VALUES(?,?,?,?,?,?)
                    ON CONFLICT(job_id,record_key,content_hash) DO UPDATE SET
                    observed_at=MAX(observations.observed_at,excluded.observed_at),
                    url=excluded.url,coverage_json=excluded.coverage_json""",
                    (job_id, key, version, record.observed_at, record.url, coverage_json))
            revision = actual_revision + 1
            db.execute("""INSERT INTO checkpoints VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(job_id,stream) DO UPDATE SET cursor_json=excluded.cursor_json,
                exhausted=excluded.exhausted,revision=excluded.revision,
                metadata_json=excluded.metadata_json,updated_at=excluded.updated_at""",
                (job_id, stream, cursor_json, int(exhausted), revision, meta_json, utcnow()))
            db.execute("UPDATE jobs SET updated_at=? WHERE id=?", (utcnow(), job_id))
            self._event(db, job_id, "page_committed", {"stream": stream, "revision": revision,
                                                      "received": len(batch), "exhausted": exhausted})
            # Capture our own revision before releasing the writer lock. A new
            # connection could see another writer's checkpoint instead.
            row = db.execute("SELECT * FROM checkpoints WHERE job_id=? AND stream=?", (job_id, stream)).fetchone()
            if row is None or row["revision"] != revision:
                raise StateConflict("Checkpoint changed during page commit")
        # Only decode and return the captured row after COMMIT succeeds.
        return self._decode_checkpoint(row)

    def observations(self, job_id: str, *, limit: int = 100, offset: int = 0,
                     revision: str | None = None) -> list[dict]:
        with self.source_connection(job_id, revision) as db:
            return self._observations(db, job_id, max(1, min(limit, 1000)), max(0, offset))

    @staticmethod
    def _observations(db: sqlite3.Connection, job_id: str, limit: int, offset: int,
                      *, topic_rank: bool = False) -> list[dict]:
        rank_order = """CASE WHEN r.source IN ('tieba','bili') AND r.kind='topic'
            AND json_type(o.coverage_json,'$.rank_at_observation')='integer'
            AND json_extract(o.coverage_json,'$.rank_at_observation')>0
            THEN json_extract(o.coverage_json,'$.rank_at_observation') END NULLS LAST, """ if topic_rank else ""
        rows = db.execute(f"""SELECT o.*,r.source,r.kind,r.native_id,v.payload_json,
            v.source_date,v.source_date_field FROM observations o
            JOIN records r ON r.key=o.record_key
            JOIN record_versions v ON v.record_key=o.record_key AND v.content_hash=o.content_hash
            WHERE o.job_id=? ORDER BY {rank_order}o.observed_at,o.record_key,o.content_hash LIMIT ? OFFSET ?""",
            (job_id, limit, offset))
        results = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json"))
            item["coverage"] = json.loads(item.pop("coverage_json"))
            results.append(item)
        return results

    @staticmethod
    def _counts(db: sqlite3.Connection, job_id: str) -> dict[str, int]:
        row = db.execute("""SELECT COUNT(*),COUNT(DISTINCT record_key)
                            FROM observations WHERE job_id=?""", (job_id,)).fetchone()
        return {"versions": row[0], "records": row[1]}

    def counts(self, job_id: str) -> dict[str, int]:
        with self.connection() as db:
            return self._counts(db, job_id)

    def workbench_records(self, job_id: str, offset: int, limit: int) -> dict:
        with self.connection() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT kind FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            categories = {(item["source"], item["kind"]) for item in db.execute("""
                SELECT DISTINCT r.source,r.kind FROM observations o
                JOIN records r ON r.key=o.record_key WHERE o.job_id=?""", (job_id,))}
            topic_rank = bool(categories & {("tieba", "topic"), ("bili", "topic")})
            return {"records": self._observations(db, job_id, limit, offset, topic_rank=topic_rank),
                    "total": db.execute("SELECT COUNT(*) FROM observations WHERE job_id=?", (job_id,)).fetchone()[0],
                    "records_revision": self.records_revision(db, job_id), "offset": offset, "limit": limit,
                    "available_actions": self._workbench_actions(db, job_id, row["kind"], categories)}

    @staticmethod
    def _workbench_actions(db: sqlite3.Connection, job_id: str, job_kind: str,
                           categories: set[tuple[str, str]]) -> list[str]:
        if not categories:
            return []
        actions = ["export.remote"]
        if job_kind != "export.records":
            actions.append("export.records")
        if job_kind == "comments.analyze":
            actions.append("report.build")
        if categories <= {("web", "page"), ("legacy_cache", "page")}:
            actions.append("cache.export")
        kinds = {kind for _, kind in categories}
        if "comment" in kinds:
            actions.append("comments.analyze")
        if db.execute("""SELECT 1 FROM observations o
            JOIN record_versions v ON v.record_key=o.record_key AND v.content_hash=o.content_hash
            WHERE o.job_id=? AND json_array_length(v.payload_json,'$.media')>0 LIMIT 1""", (job_id,)).fetchone():
            actions.append("media.download")
        if "media_asset" in kinds:
            suffixes = {row[0].lower().rsplit(".", 1)[-1] for row in db.execute("""
                SELECT DISTINCT json_extract(f.value,'$.path') FROM observations o
                JOIN records r ON r.key=o.record_key
                JOIN record_versions v ON v.record_key=o.record_key AND v.content_hash=o.content_hash
                JOIN json_each(v.payload_json,'$.files') f
                WHERE o.job_id=? AND r.kind='media_asset' AND f.type='object'
                AND json_type(f.value,'$.path')='text'""", (job_id,)) if "." in row[0]}
            video = {"mp4", "mkv", "webm", "mov"}
            images = {"png", "jpg", "jpeg", "webp"}
            if suffixes & (images | {"bmp", "tif", "tiff", "pdf"}):
                actions.append("media.ocr")
            if suffixes & (video | {"wav", "mp3", "m4a", "aac", "flac", "ogg", "opus"}):
                actions.append("media.transcribe")
        return actions

    def export_observations(self, job_id: str, revision: str | None) -> dict:
        with self.connection() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            if revision is not None:
                self.require_records_revision(db, job_id, revision)
            return {"job": self._decode_job(row), "records": self._observations(db, job_id, -1, 0)}

    def events(self, job_id: str, after: int = 0, limit: int = 100) -> list[dict]:
        with self.connection() as db:
            output = []
            for row in db.execute("SELECT * FROM events WHERE job_id=? AND seq>? ORDER BY seq LIMIT ?",
                                  (job_id, after, max(1, min(limit, 1000)))):
                item = dict(row)
                item["data"] = json.loads(item.pop("data_json"))
                output.append(item)
            return output
