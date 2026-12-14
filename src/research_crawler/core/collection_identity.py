"""Application-owned collection permission and durable, non-secret task identity.

An alias is not a remote account identifier. Only a fresh, explicitly opted-in
managed login grants collection use; importing or replacing saved state does not.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import secrets

from .accounts import AccountStore, ProxyStore, read_private, write_private
from .records import canonical_json
from .store import StateConflict

STREAM = "collection_identity"

class CollectionIdentityDenied(RuntimeError):
    def __init__(self, reason="collection_identity_denied"):
        self.reason = reason
        self.reason_code = reason
        super().__init__("采集身份未获授权或已改变；请使用明确授权的专用登录并新建任务。")


def reject_protected_account(account):
    if isinstance(account, str) and account.casefold() == "main":
        raise CollectionIdentityDenied("protected_account")


def collection_metadata(info):
    result = dict(info)
    protected = str(info.get("account", "")).casefold() == "main"
    grant = info.get("collection_approval") or {}
    allowed = (not protected and bool(info.get("session_revision"))
        and grant.get("source") == "managed_login"
        and grant.get("session_revision") == info.get("session_revision")
        and info.get("status") not in {"not_logged_in", "revoked", "auth_required"})
    result.update(collection_allowed=allowed, collection_protected=protected)
    return result


def require_collection_account(paths, platform, account):
    """Check permission before reading any selected credentials."""
    reject_protected_account(account)
    try:
        info = AccountStore(paths).info(platform, account)
    except (KeyError, ValueError, TypeError):
        raise CollectionIdentityDenied("unknown_collection_account") from None
    if not info["collection_allowed"]:
        raise CollectionIdentityDenied("collection_session_not_approved")
    return info


def validate_bound_collection_identity(paths, binding):
    """Cheap request-gate check: metadata only, no credential or route decryption."""
    if not binding.get("account"):
        return
    info = require_collection_account(paths, binding["platform"], binding["account"])
    if info.get("session_revision") != binding.get("session_revision"):
        raise CollectionIdentityDenied("collection_identity_changed")


def _route_revision(paths, proxy):
    if proxy is None:
        return "direct"
    folder = paths.root / "state/collection-identity"
    with AccountStore._locked(folder):
        key_path = folder / "route-key.private"
        if not key_path.exists():
            write_private(key_path, {"key": secrets.token_hex(32)})
        key = bytes.fromhex(read_private(key_path)["key"])
    return hmac.new(key, proxy.encode(), hashlib.sha256).hexdigest()


def _snapshot(context, platform, account, proxy_id):
    if account:
        store = AccountStore(context.paths)
        reject_protected_account(account)
        with store._locked(context.paths.profile(platform, account)):
            info = require_collection_account(context.paths, platform, account)
            state = store.state(platform, account, required=True)
            revision = info["session_revision"]
    else:
        state, revision = {"cookies": [], "origins": []}, None
    try:
        proxy = ProxyStore(context.paths).get(proxy_id)
    except (KeyError, ValueError, TypeError):
        raise CollectionIdentityDenied("collection_route_unavailable") from None
    frozen = getattr(context, "_pool_identity", None)
    if frozen is not None:
        if (frozen["platform"], frozen["account"], frozen["proxy_id"], frozen["session_revision"]) != (platform, account, proxy_id, revision):
            raise CollectionIdentityDenied("collection_pool_identity_changed")
        if frozen["proxy_url"] != proxy:
            raise CollectionIdentityDenied("collection_route_changed")
        state = copy.deepcopy(frozen["account_state"])
    binding = {"platform": platform, "account": account or None, "proxy_id": proxy_id,
               "session_revision": revision, "route_revision": _route_revision(context.paths, proxy)}
    return {**binding, "account_state": state, "proxy_url": proxy, "binding": binding}


async def bind_collection_identity(context, platform, account, *, proxy_id=None):
    """Freeze selected state and persist aliases/revisions before any request.

    Callers use ``_collection_identity_snapshots[platform]`` immediately when
    constructing their transport. Repeated/restored calls recheck permission.
    """
    if proxy_id is None:
        proxy_id = context.params.get("proxy_id")
    if account is not None and (not isinstance(account, str) or not account):
        raise CollectionIdentityDenied("invalid_collection_account")
    lock = getattr(context, "_collection_identity_lock", None)
    if lock is None:
        lock = context._collection_identity_lock = asyncio.Lock()
    async with lock:
        job = await asyncio.to_thread(context.store.job, context.job_id)
        saved = await context.checkpoint(STREAM)
        old_bindings = (saved or {}).get("metadata", {}).get("bindings", {})
        previously_bound = any(item.get("platform") == platform and item.get("account") == account for item in old_bindings.values())
        if account and not previously_bound and job["params"].get("_collection_identity_version") != 1:
            raise CollectionIdentityDenied("legacy_authenticated_task_unbound")
        snapshot = await asyncio.to_thread(_snapshot, context, platform, account, proxy_id)
        binding = snapshot["binding"]
        key = hashlib.sha256(canonical_json([platform, account or None, proxy_id]).encode()).hexdigest()[:24]
        for attempt in range(3):
            bindings = dict((saved or {}).get("metadata", {}).get("bindings", {}))
            prior = bindings.get(key)
            if prior is not None and prior != binding:
                raise CollectionIdentityDenied("collection_identity_changed")
            # Authenticated platform identity may not change to anonymous/another
            # alias or route merely because a resumed caller passed new options.
            for old in bindings.values():
                if old.get("platform") == platform and (old.get("account") or account) and old != binding:
                    raise CollectionIdentityDenied("collection_identity_changed")
            if prior is not None:
                break
            bindings[key] = binding
            try:
                await context.commit_page(STREAM, [], next_cursor=None, exhausted=True,
                    expected_revision=saved["revision"] if saved else 0,
                    metadata={"schema_version": 1, "bindings": bindings})
                break
            except StateConflict:
                if attempt == 2:
                    raise
                saved = await context.checkpoint(STREAM)
        snapshots = getattr(context, "_collection_identity_snapshots", None)
        if snapshots is None:
            snapshots = context._collection_identity_snapshots = {}
        snapshots[platform] = snapshot
        return dict(binding)


def _has_identity(params):
    return any(params.get(key) for key in ("account", "accounts", "account_pool", "cdp_url", "browser_profile", "session_id"))


async def bind_media_source(context):
    """Resolve one unambiguous saved source route, never trust copied UI identity."""
    params = context.params
    keys = params.get("record_keys")
    if keys is not None and (not isinstance(keys, list) or not 1 <= len(keys) <= 500
                            or any(not isinstance(key, str) for key in keys)):
        raise CollectionIdentityDenied("invalid_media_record_selection")
    source_ids = set()
    if params.get("source_job_id"):
        source_ids.add(params["source_job_id"])
    elif params.get("record_keys"):
        def latest_sources():
            with context.store.connection() as db:
                found = []
                for key in params["record_keys"]:
                    row = db.execute("SELECT job_id FROM observations WHERE record_key=? ORDER BY observed_at DESC LIMIT 1", (key,)).fetchone()
                    if row is None:
                        raise CollectionIdentityDenied("media_source_missing")
                    found.append(row[0])
                return found
        source_ids.update(await asyncio.to_thread(latest_sources))
    if not source_ids:
        # Direct URLs are anonymous by default; explicit account scope is checked
        # by the ordinary transport binder after the URL's platform is resolved.
        if params.get("account_pool") or params.get("cdp_url") or params.get("browser_profile"):
            raise CollectionIdentityDenied("media_identity_ambiguous")
        context._media_collection_identities = {}
        return {}
    context._media_bound_source_ids = frozenset(source_ids)
    selected = {}
    for source_id in source_ids:
        job = await asyncio.to_thread(context.store.job, source_id)
        saved = await asyncio.to_thread(context.store.checkpoint, source_id, STREAM)
        bindings = list((saved or {}).get("metadata", {}).get("bindings", {}).values())
        if not bindings:
            if _has_identity(job["params"]) or _has_identity(params) or job["params"].get("proxy_id") or job["params"].get("proxy_policy"):
                raise CollectionIdentityDenied("media_source_identity_unbound")
            # Legacy anonymous imports can contain records from several
            # platforms even when the task itself has no platform parameter.
            def record_platforms():
                with context.store.connection() as db:
                    query = "SELECT DISTINCT r.source FROM observations o JOIN records r ON r.key=o.record_key WHERE o.job_id=?"
                    arguments = [source_id]
                    if keys:
                        query += " AND o.record_key IN (" + ",".join("?" for _ in keys) + ")"
                        arguments.extend(keys)
                    return [row[0] for row in db.execute(query, arguments)]
            platforms = await asyncio.to_thread(record_platforms)
            bindings = [{"platform": platform, "account": None, "proxy_id": None,
                         "session_revision": None, "route_revision": "direct"}
                        for platform in platforms or [job["params"].get("platform", "web")]]
        for binding in bindings:
            platform = binding["platform"]
            if platform in selected and selected[platform] != binding:
                raise CollectionIdentityDenied("media_source_identity_ambiguous")
            selected[platform] = binding
    routes = {item["proxy_id"] for item in selected.values()}
    if len(routes) != 1:
        raise CollectionIdentityDenied("media_source_routes_ambiguous")
    proxy_id = next(iter(routes))
    if "proxy_id" in params and params["proxy_id"] != proxy_id:
        raise CollectionIdentityDenied("media_identity_override")
    if params.get("proxy_policy") or params.get("account_pool") or params.get("cdp_url") or params.get("browser_profile"):
        raise CollectionIdentityDenied("media_identity_override")
    for platform, expected in selected.items():
        supplied = (params.get("accounts") or {}).get(platform, params.get("account"))
        if supplied is not None and supplied != expected["account"]:
            raise CollectionIdentityDenied("media_identity_override")
        current = await bind_collection_identity(context, platform, expected["account"], proxy_id=proxy_id)
        if current != expected:
            raise CollectionIdentityDenied("media_source_identity_changed")
    params.pop("account", None)
    params["accounts"] = {platform: binding["account"] for platform, binding in selected.items()}
    params["proxy_id"] = proxy_id
    context._media_collection_identities = selected
    return selected
