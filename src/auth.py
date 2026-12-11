"""
SSO & Google OAuth authentication, Enterprise SAML 2.0 claims processing,
JIT (Just-In-Time) provisioning, and domain-based access control.
Restricts access to @mskcc.org and @openevidence.com accounts.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import secrets
import time
import uuid
import weakref
import xml.etree.ElementTree as ET
import zlib
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode

import httpx
from fastapi import HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from src.api_keys import (
    api_key_inactive_reason,
    api_key_matches,
    bearer_token,
    check_api_key_rate_limit,
    hash_api_key,
    looks_like_api_key,
    parse_api_key,
    should_touch_last_used,
)
from src.config import settings

if TYPE_CHECKING:  # src.pipeline.user_store imports this module
    from src.pipeline.user_store import UserRecord, UserStore

logger = logging.getLogger(__name__)

# Fallback in-memory secret if AUTH_SECRET_KEY is omitted in non-production environments
_ephemeral_secret: Optional[str] = None
_redis_client = None

OVERRIDE_ALLOWED_PROVIDERS = frozenset({"google", "dev", "api_key"})

GOOGLE_AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_ENDPOINT = "https://openidconnect.googleapis.com/v1/userinfo"

SAML_NS = {
    "saml": "urn:oasis:names:tc:SAML:2.0:assertion",
    "samlp": "urn:oasis:names:tc:SAML:2.0:protocol",
    "md": "urn:oasis:names:tc:SAML:2.0:metadata",
}


class AuthenticatedUser(BaseModel):
    email: str
    name: str
    picture: Optional[str] = None
    domain: str
    role: str = "viewer"
    status: str = "active"
    provider: str = "google"
    groups: List[str] = Field(default_factory=list)
    # "session" (cookie / session bearer token) or "api_key" (Authorization: Bearer acgc_...)
    auth_method: str = "session"
    api_key_id: Optional[str] = None


class UserProfile(BaseModel):
    email: str
    name: str
    picture: Optional[str] = None
    domain: str
    role: str = "viewer"
    status: str = "active"
    provider: str = "google"
    groups: List[str] = Field(default_factory=list)
    claims: Dict[str, Any] = Field(default_factory=dict)
    first_login_at: str
    last_login_at: str
    login_count: int = 1
    annotation_count: int = 0
    last_annotation_at: Optional[str] = None


class AuthUserResponse(BaseModel):
    email: str
    name: str
    picture: Optional[str] = None
    domain: str
    role: str = "viewer"
    status: str = "active"
    provider: str = "google"
    groups: List[str] = Field(default_factory=list)
    first_login_at: Optional[str] = None
    last_login_at: Optional[str] = None
    login_count: int = 1
    annotation_count: int = 0
    last_annotation_at: Optional[str] = None


class AuthMeResponse(BaseModel):
    auth_enabled: bool
    authenticated: bool
    user: Optional[AuthUserResponse] = None
    allowed_domains: List[str] = Field(default_factory=list)
    saml_enabled: bool = False
    jit_provisioning_enabled: bool = True
    dev_login_enabled: bool = False
    keycloak_enabled: bool = False
    # Whether the current user may edit curated overrides (see require_curator).
    can_curate: bool = False


class SAMLAssertionData(BaseModel):
    name_id: str
    attributes: Dict[str, List[str]] = Field(default_factory=dict)
    groups: List[str] = Field(default_factory=list)
    display_name: str = ""
    issuer: str = ""
    session_index: Optional[str] = None


# ---------------------------------------------------------------------------
# Roles
# ---------------------------------------------------------------------------

# Roles allowed to edit curated overrides. Admins are included so the
# curation flow can be exercised without a separate curator account. Roles are
# granted on /admin/users (recorded in role_changes); sign-in never derives a
# role from IdP groups.
CURATION_ROLES = frozenset({"curator", "admin"})


def can_curate(user: Optional["AuthenticatedUser"]) -> bool:
    """True when `user` may edit curated overrides (always, with auth disabled).

    `user` must carry the CURRENT role and status, as require_auth returns
    them (re-read from the user store on every request)."""
    if not settings.auth_enabled:
        return True
    return bool(user) and user.status == "active" and user.role in CURATION_ROLES


# ---------------------------------------------------------------------------
# JIT User Store (Redis + In-Memory Fallback)
# ---------------------------------------------------------------------------

_user_store: Dict[str, UserProfile] = {}
# Usage counters kept beside (not in) the profile; see record_user_annotation_activity.
_user_activity: Dict[str, Dict[str, Any]] = {}
_user_store_lock = asyncio.Lock()


async def _get_auth_redis_client():
    global _redis_client
    redis_url = settings.redis_url.strip()
    if not redis_url:
        return None
    if _redis_client is None:
        try:
            import redis.asyncio as redis
            _redis_client = redis.from_url(redis_url, decode_responses=True)
        except (ImportError, ConnectionError, TimeoutError, OSError, ValueError, RuntimeError) as exc:
            logger.debug("Failed to initialize Redis auth client: %s", exc)
            return None
    return _redis_client


class UserStoreUnavailable(RuntimeError):
    """The user profile store could not be read; callers must fail closed.

    Messages never name a user: they're logged and shown to operators."""


def describe_store_error(exc: BaseException) -> str:
    """A log-safe description of a user-store failure: exception classes and
    MySQL error codes along the cause chain, never a driver's message or args
    (they can quote row data such as emails). Messages of our own
    UserStoreUnavailable / UserStoreStartupError are kept: they never name a user."""
    parts = []
    seen = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (UserStoreUnavailable, UserStoreStartupError)):
            parts.append(f"{type(current).__name__}: {current}")
        else:
            code = current.args[0] if current.args and isinstance(current.args[0], int) else None
            parts.append(type(current).__name__ + (f" (MySQL error {code})" if code is not None else ""))
        current = current.__cause__ or current.__context__
    return " <- ".join(parts)


# ---------------------------------------------------------------------------
# MySQL user store (USER_STORE_BACKEND=mysql)
# ---------------------------------------------------------------------------

# New users signing in with the MySQL store; only admin actions and bootstrap
# grants change a role after that.
MYSQL_NEW_USER_ROLE = "viewer"
BOOTSTRAP_ADMIN_REASON = "bootstrap admin grant (BOOTSTRAP_ADMIN_EMAILS)"
# Logged when a usage counter write to the MySQL user store fails.
ACTIVITY_WRITE_FAILED_LOG_KEY = "user_store.activity_write_failed"

_mysql_user_store: Optional["UserStore"] = None


def mysql_user_store_enabled() -> bool:
    return settings.user_store_backend == "mysql"


def configure_mysql_user_store(store: Optional["UserStore"]) -> None:
    """Set the store used when USER_STORE_BACKEND=mysql (the app's RunStore)."""
    global _mysql_user_store
    _mysql_user_store = store


def _mysql_store() -> "UserStore":
    if _mysql_user_store is None:
        raise UserStoreUnavailable("USER_STORE_BACKEND=mysql but no MySQL user store is configured")
    return _mysql_user_store


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value is not None else None


def _profile_from_record(record: "UserRecord") -> UserProfile:
    return UserProfile(
        email=record.email,
        name=record.name,
        picture=record.picture,
        domain=record.domain,
        role=record.role,
        status=record.status,
        provider=record.provider,
        groups=[str(g) for g in record.groups],
        claims=dict(record.claims),
        first_login_at=_iso(record.first_login_at),
        last_login_at=_iso(record.last_login_at),
        login_count=record.login_count,
        annotation_count=record.annotation_count,
        last_annotation_at=_iso(record.last_annotation_at),
    )


async def _mysql_get_user(email: str) -> Optional["UserRecord"]:
    """One users-table read, failing closed.

    The email is validated first: a malformed one can't name a user (None,
    so 401). After that, any exception from the store, including a
    ValueError from decoding a stored row, is UserStoreUnavailable (503).
    """
    from src.pipeline.user_store import normalize_email

    try:
        clean_email = normalize_email(email)
    except ValueError:
        return None
    store = _mysql_store()
    try:
        return await store.get_user(clean_email)
    except UserStoreUnavailable:
        raise
    except Exception as exc:
        raise UserStoreUnavailable("User store get_user failed") from exc


async def grant_bootstrap_admin_if_listed(email: str) -> Optional[str]:
    """Grant the admin role once to a BOOTSTRAP_ADMIN_EMAILS user (MySQL store).

    grant_bootstrap_admin logs the grant in role_changes under the same
    actor as the migration script, and refuses when any earlier grant was
    logged, so an admin's later demotion is never undone. Returns the store's
    outcome, or None when the email isn't listed.
    """
    clean_email = email.strip().lower()
    if clean_email not in settings.bootstrap_admin_emails_list:
        return None
    outcome = await _mysql_store().grant_bootstrap_admin(clean_email, reason=BOOTSTRAP_ADMIN_REASON)
    logger.info("Bootstrap admin for %s: %s", clean_email, outcome)
    return outcome


class UserStoreStartupError(RuntimeError):
    """The MySQL user store isn't usable at startup; the app must not serve.

    Raised without its cause: the server prints a startup failure's whole
    traceback, and a driver's message there can quote row data (emails). The
    message carries the redacted cause (describe_store_error) instead."""


async def bootstrap_admins_at_startup() -> None:
    """Check the MySQL user store and apply BOOTSTRAP_ADMIN_EMAILS to listed
    users already in it. Raises UserStoreStartupError, so startup fails, when
    the store can't be read or a grant fails: serving would leave the operator
    without the admins they configured. Listed users who haven't signed in
    yet are skipped and granted at their first sign-in.
    """
    from src.pipeline.user_store import UserNotFound

    store = _mysql_store()
    try:
        admins = await store.count_admins()
    except Exception as exc:
        raise UserStoreStartupError(
            "USER_STORE_BACKEND=mysql but the MySQL user store can't be read at startup; "
            f"refusing to start ({describe_store_error(exc)})"
        ) from None
    logger.info("MySQL user store ready: %d active admin(s)", admins)
    for position, email in enumerate(settings.bootstrap_admin_emails_list, start=1):
        try:
            await grant_bootstrap_admin_if_listed(email)
        except UserNotFound:
            logger.info("Bootstrap admin %s has not signed in yet; granting at first sign-in", email)
        except Exception as exc:
            raise UserStoreStartupError(
                f"Granting the bootstrap admin role to BOOTSTRAP_ADMIN_EMAILS entry {position} "
                f"failed; refusing to start ({describe_store_error(exc)})"
            ) from None


async def _profile_store_redis():
    """The Redis client backing authoritative profile reads.

    Returns None only when Redis is intentionally unconfigured (REDIS_URL
    empty), in which case the in-process store is the profile store. Raises
    UserStoreUnavailable when Redis is configured but the client failed to
    initialize, rather than silently degrading to the in-process copy.
    """
    if not settings.redis_url.strip():
        return None
    redis_client = await _get_auth_redis_client()
    if redis_client is None:
        raise UserStoreUnavailable("Redis is configured but the auth client could not be initialized")
    return redis_client


async def load_user_profile_strict(email: str) -> Optional[UserProfile]:
    """Read a user profile from the authoritative store, failing closed.

    With USER_STORE_BACKEND=mysql the users table alone decides, the same
    way. With Redis configured, Redis alone decides: a miss means the profile
    was deleted (None) and any error raises UserStoreUnavailable. The in-process
    store, which save_user_profile also populates, may hold a stale copy and
    is consulted only when Redis is intentionally unconfigured.
    """
    clean_email = email.strip().lower()
    if mysql_user_store_enabled():
        record = await _mysql_get_user(clean_email)
        return _profile_from_record(record) if record is not None else None
    redis_client = await _profile_store_redis()
    if redis_client is None:
        async with _user_store_lock:
            return _user_store.get(clean_email)
    try:
        payload = await redis_client.get(f"agcg:user:{clean_email}")
        return UserProfile.model_validate_json(payload) if payload else None
    except Exception as exc:
        raise UserStoreUnavailable("Failed to read a user profile from Redis") from exc


async def get_user_profile(email: str) -> Optional[UserProfile]:
    if mysql_user_store_enabled():
        return await load_user_profile_strict(email)
    clean_email = email.strip().lower()
    redis_client = await _get_auth_redis_client()
    if redis_client is not None:
        try:
            payload = await redis_client.get(f"agcg:user:{clean_email}")
            if payload:
                return UserProfile.model_validate_json(payload)
        except Exception as exc:
            logger.debug("Redis error reading user %s: %s", clean_email, exc)

    async with _user_store_lock:
        return _user_store.get(clean_email)


async def save_user_profile(profile: UserProfile) -> None:
    clean_email = profile.email.strip().lower()
    redis_client = await _get_auth_redis_client()
    if redis_client is not None:
        try:
            await redis_client.set(f"agcg:user:{clean_email}", profile.model_dump_json())
            await redis_client.sadd("agcg:users", clean_email)
        except Exception as exc:
            logger.debug("Redis error saving user %s: %s", clean_email, exc)

    async with _user_store_lock:
        _user_store[clean_email] = profile


def _with_activity(profile: UserProfile, activity: Dict[str, Any]) -> UserProfile:
    """Overlay the separately stored usage counters on a profile.

    A profile's own annotation_count/last_annotation_at are the totals from
    before usage moved to its own record; new usage only lands in `activity`.
    """
    if not activity:
        return profile
    return profile.model_copy(
        update={
            "annotation_count": profile.annotation_count + int(activity.get("annotation_count") or 0),
            "last_annotation_at": activity.get("last_annotation_at") or profile.last_annotation_at,
        }
    )


async def _list_mysql_user_profiles() -> List[UserProfile]:
    from src.pipeline.user_store import MAX_PAGE_LIMIT, UserFilters

    store = _mysql_store()
    profiles: List[UserProfile] = []
    cursor: Optional[str] = None
    try:
        while True:
            page = await store.list_users(UserFilters(), limit=MAX_PAGE_LIMIT, cursor=cursor)
            profiles.extend(_profile_from_record(record) for record in page.users)
            cursor = page.next_cursor
            if cursor is None:
                return profiles  # already most recent login first
    except UserStoreUnavailable:
        raise
    except Exception as exc:
        raise UserStoreUnavailable("Failed to list users") from exc


async def list_user_profiles() -> List[UserProfile]:
    if mysql_user_store_enabled():
        return await _list_mysql_user_profiles()
    redis_client = await _get_auth_redis_client()
    if redis_client is not None:
        try:
            emails = await redis_client.smembers("agcg:users")
            users = []
            for email in emails:
                u = await get_user_profile(email)
                if u:
                    users.append(_with_activity(u, await redis_client.hgetall(_activity_key(u.email))))
            if users:
                users.sort(key=lambda x: x.last_login_at, reverse=True)
                return users
        except Exception as exc:
            logger.debug("Redis error listing users: %s", exc)

    async with _user_store_lock:
        users = [_with_activity(u, _user_activity.get(u.email, {})) for u in _user_store.values()]
        users.sort(key=lambda x: x.last_login_at, reverse=True)
        return users


async def provision_or_update_user(
    email: str,
    name: str,
    picture: Optional[str] = None,
    domain: Optional[str] = None,
    provider: str = "google",
    groups: Optional[List[str]] = None,
    claims: Optional[Dict[str, Any]] = None,
    role: Optional[str] = None,
    require_approval: Optional[bool] = None,
) -> UserProfile:
    """
    Just-In-Time (JIT) provisioning: creates a new user profile on first login,
    or updates login timestamp, groups, and claims for returning users.

    Reads the profile from the authoritative store (load_user_profile_strict):
    with Redis configured, a profile missing there is a new user subject to the
    new-user rules (incl. approval), even if a stale in-process copy exists, and
    a store error raises UserStoreUnavailable instead of provisioning from that
    copy. `require_approval` overrides JIT_REQUIRE_ADMIN_APPROVAL for new users
    (logins admitted without JIT provisioning pass False); returning users
    always get the same merge rules.
    """
    clean_email = email.strip().lower()
    extracted_domain = domain or clean_email.split("@")[-1]
    if mysql_user_store_enabled():
        return await _provision_mysql_user(
            clean_email, name=name, picture=picture, domain=extracted_domain, provider=provider,
            groups=groups or [], claims=claims or {}, require_approval=require_approval,
        )
    now_iso = datetime.now(timezone.utc).isoformat()
    user_groups = groups or []
    user_claims = claims or {}

    # Derive role from SAML/OIDC groups or defaults
    effective_role = role or settings.jit_default_role
    if any(g in settings.saml_admin_groups_list for g in user_groups):
        effective_role = "admin"
    if any(g in settings.keycloak_admin_roles_list for g in user_groups):
        effective_role = "admin"

    existing = await load_user_profile_strict(clean_email)
    if existing is None:
        if require_approval is None:
            require_approval = settings.jit_require_admin_approval
        status_val = "pending" if require_approval else "active"
        logger.info(
            "JIT provisioning new user: %s (domain=%s, role=%s, provider=%s, status=%s, groups=%s)",
            clean_email, extracted_domain, effective_role, provider, status_val, user_groups,
        )
        profile = UserProfile(
            email=clean_email,
            name=name or clean_email,
            picture=picture,
            domain=extracted_domain,
            role=effective_role,
            status=status_val,
            provider=provider,
            groups=user_groups,
            claims=user_claims,
            first_login_at=now_iso,
            last_login_at=now_iso,
            login_count=1,
        )
    else:
        logger.info("JIT sync for returning user %s (login_count=%d)", clean_email, existing.login_count + 1)
        resolved_role = "admin" if (effective_role == "admin" or existing.role == "admin") else existing.role
        merged_groups = list(dict.fromkeys(existing.groups + user_groups))
        profile = existing.model_copy(
            update={
                "name": name or existing.name,
                "picture": picture or existing.picture,
                "last_login_at": now_iso,
                "login_count": existing.login_count + 1,
                "groups": merged_groups,
                "claims": {**existing.claims, **user_claims},
                "role": resolved_role,
            }
        )

    await save_user_profile(profile)
    return profile


async def _provision_mysql_user(
    email: str,
    *,
    name: str,
    picture: Optional[str],
    domain: str,
    provider: str,
    groups: List[str],
    claims: Dict[str, Any],
    require_approval: Optional[bool],
) -> UserProfile:
    """Sign-in against the MySQL users table.

    upsert_login creates a new user as an active viewer (pending when approval
    is required) and, for an existing user, refreshes identity, groups, claims
    and login counters but never role or status: IdP groups (Keycloak roles,
    SAML admin groups) are stored, not mapped to a role. A listed bootstrap
    admin is then granted admin once. Store errors raise UserStoreUnavailable.
    """
    from src.pipeline.user_store import BOOTSTRAP_GRANTED, LoginIdentity

    if require_approval is None:
        require_approval = settings.jit_require_admin_approval
    identity = LoginIdentity(
        email=email, name=name, picture=picture, domain=domain, provider=provider,
        groups=groups, claims=claims,
    )
    store = _mysql_store()
    try:
        record = await store.upsert_login(
            identity,
            default_role=MYSQL_NEW_USER_ROLE,
            default_status="pending" if require_approval else "active",
        )
        logger.info(
            "Sign-in for %s (provider=%s, role=%s, status=%s, login_count=%d)",
            record.email, provider, record.role, record.status, record.login_count,
        )
        if await grant_bootstrap_admin_if_listed(record.email) == BOOTSTRAP_GRANTED:
            record = await store.get_user(record.email) or record
    except UserStoreUnavailable:
        raise
    except Exception as exc:
        raise UserStoreUnavailable("User store sign-in failed") from exc
    return _profile_from_record(record)


def _activity_key(email: str) -> str:
    return f"agcg:user_activity:{email}"


async def record_user_annotation_activity(email: str, count: int = 1) -> None:
    """Records usage metrics upon annotation completion (shown by list_user_profiles).

    Write-only: the counters live beside the profile instead of in it, so
    recording usage neither adds a profile read to the request nor rewrites
    the profile (a read-modify-write here could undo a concurrent demotion).
    """
    clean_email = email.strip().lower()
    if mysql_user_store_enabled():
        # Usage counters aren't an access check, and this runs after the work:
        # on failure the response still succeeds, the count is dropped (never
        # buffered in-process) and an error is logged under a stable key.
        # Only the exception type is logged, never the email.
        try:
            await _mysql_store().incr_activity(clean_email, max(1, count))
        except Exception as exc:
            logger.error(
                "%s: dropped an annotation usage count of %d (%s)",
                ACTIVITY_WRITE_FAILED_LOG_KEY, max(1, count), type(exc).__name__,
            )
        return
    now_iso = datetime.now(timezone.utc).isoformat()
    if settings.redis_url.strip():
        # Redis is the store: on failure drop the increment rather than buffer
        # it in-process, where it would never reach Redis after recovery.
        redis_client = await _get_auth_redis_client()
        if redis_client is None:
            logger.warning("Dropped annotation activity for %s: Redis auth client unavailable", clean_email)
            return
        try:
            pipe = redis_client.pipeline()
            pipe.hincrby(_activity_key(clean_email), "annotation_count", max(1, count))
            pipe.hset(_activity_key(clean_email), "last_annotation_at", now_iso)
            await pipe.execute()
        except Exception as exc:
            logger.warning("Dropped annotation activity for %s: Redis error: %s", clean_email, exc)
        return

    async with _user_store_lock:
        activity = _user_activity.setdefault(clean_email, {})
        activity["annotation_count"] = int(activity.get("annotation_count") or 0) + max(1, count)
        activity["last_annotation_at"] = now_iso


# ---------------------------------------------------------------------------
# Signing & State
# ---------------------------------------------------------------------------

def get_auth_secret_key() -> str:
    global _ephemeral_secret
    configured = settings.auth_secret_key.strip()
    if configured:
        return configured
    if _ephemeral_secret is None:
        _ephemeral_secret = secrets.token_hex(32)
        logger.warning(
            "AUTH_SECRET_KEY not set. Using generated ephemeral secret. "
            "Sessions will expire upon application restart. Configure AUTH_SECRET_KEY in production."
        )
    return _ephemeral_secret


# ---------------------------------------------------------------------------
# External access grants (admin-managed ADDITIONAL_ALLOWED_EMAILS)
# ---------------------------------------------------------------------------

# How long a process trusts its copy of the active grants. Admin changes
# invalidate the copy in the process that made them at once; other processes
# see a revocation within this many seconds. A copy older than this is never
# honored (is_email_allowed fails closed), so a call site that skipped the
# refresh denies granted users rather than honoring stale grants.
EXTERNAL_GRANTS_TTL_SECONDS = 30.0
# After a failed or timed-out read, wait this long (from the failure) before
# trying the store again.
EXTERNAL_GRANTS_RETRY_SECONDS = 5.0

# The clock for the grant cache; tests replace it (never time.monotonic itself,
# which the event loop also reads).
_monotonic = time.monotonic

# email -> expires_at (None: no expiry), as of _external_grants_loaded_at.
_external_grants: Dict[str, Optional[datetime]] = {}
_external_grants_loaded_at: Optional[float] = None
_external_grants_next_attempt: float = 0.0
# Bumped by invalidate_external_grants so a read that started before an
# admin change can't install what it read.
_external_grants_generation = 0
# The in-flight read per event loop (single flight per loop), with the
# generation it was started for. Weak keys: a closed loop drops out.
_external_grants_tasks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Tuple[asyncio.Task[None], int]]" = (
    weakref.WeakKeyDictionary()
)


def invalidate_external_grants() -> None:
    """Drop this process's copy of the active grants (after an admin change)."""
    global _external_grants, _external_grants_loaded_at, _external_grants_next_attempt
    global _external_grants_generation
    _external_grants_generation += 1
    _external_grants = {}
    _external_grants_loaded_at = None
    _external_grants_next_attempt = 0.0


def _external_grants_fresh(now: float) -> bool:
    return _external_grants_loaded_at is not None and now - _external_grants_loaded_at < EXTERNAL_GRANTS_TTL_SECONDS


def _external_grants_backoff(reason: str, generation: int) -> None:
    global _external_grants, _external_grants_loaded_at, _external_grants_next_attempt
    logger.warning("External access grants unavailable; only ADDITIONAL_ALLOWED_EMAILS is honored: %s", reason)
    if generation == _external_grants_generation:
        _external_grants = {}
        _external_grants_loaded_at = None
        _external_grants_next_attempt = max(
            _external_grants_next_attempt, _monotonic() + EXTERNAL_GRANTS_RETRY_SECONDS,
        )


async def _read_external_grants(generation: int) -> None:
    """The background read, cut off at EXTERNAL_GRANTS_READ_TIMEOUT_SECONDS.
    The store reads over a dedicated connection, so cancelling it (at that
    deadline, or at shutdown) never touches the shared pool. Installs what it
    read unless an admin change happened meanwhile or a newer read already
    installed. Never raises except CancelledError."""
    global _external_grants, _external_grants_loaded_at, _external_grants_next_attempt
    started = _monotonic()
    timeout = settings.external_grants_read_timeout_seconds
    try:
        grants = await asyncio.wait_for(_mysql_store().list_active_external_grants(), timeout=timeout)
        loaded = {g.email: g.expires_at for g in grants}
    except asyncio.TimeoutError:
        _external_grants_backoff(f"the read took longer than {timeout}s and was cancelled", generation)
        return
    except Exception as exc:
        _external_grants_backoff(describe_store_error(exc), generation)
        return
    if generation != _external_grants_generation:
        return  # an admin change landed while reading; the next call reloads
    if _external_grants_loaded_at is not None and _external_grants_loaded_at > started:
        return  # a read that started later (on another loop) already installed
    _external_grants = loaded
    _external_grants_loaded_at = started
    _external_grants_next_attempt = 0.0


def _retrieve_task_exception(task: "asyncio.Task[None]") -> None:
    """Done-callback: consume any exception so none goes unretrieved."""
    if not task.cancelled() and task.exception() is not None:
        logger.warning("External access grants read failed: %s", describe_store_error(task.exception()))


async def refresh_external_grants() -> None:
    """Reload the active DB grants when this process's copy is older than
    EXTERNAL_GRANTS_TTL_SECONDS. Never raises.

    At most one read per event loop runs at a time, as a background task
    shared by every caller on that loop. Callers wait for it at most
    EXTERNAL_GRANTS_REFRESH_TIMEOUT_SECONDS and then go on without DB grants
    (fail closed; ADDITIONAL_ALLOWED_EMAILS still applies). The read itself is
    cut off at EXTERNAL_GRANTS_READ_TIMEOUT_SECONDS, so the single-flight slot
    always frees up. After a failure or a waiter timeout no new read starts
    for EXTERNAL_GRANTS_RETRY_SECONDS."""
    if not mysql_user_store_enabled():
        if _external_grants_loaded_at is not None:
            invalidate_external_grants()
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + settings.external_grants_refresh_timeout_seconds
    while True:
        now = _monotonic()
        if _external_grants_fresh(now) or now < _external_grants_next_attempt:
            return
        entry = _external_grants_tasks.get(loop)
        if entry is None or entry[0].done():
            # A finished read either installed fresh grants or set the
            # backoff (both return above), or was for an older generation.
            generation = _external_grants_generation
            task = loop.create_task(_read_external_grants(generation))
            task.add_done_callback(_retrieve_task_exception)
            entry = (task, generation)
            _external_grants_tasks[loop] = entry
        task, task_generation = entry
        remaining = deadline - loop.time()
        try:
            if remaining <= 0:
                raise asyncio.TimeoutError
            await asyncio.wait_for(asyncio.shield(task), timeout=remaining)
        except asyncio.TimeoutError:
            _external_grants_backoff(
                f"no answer within {settings.external_grants_refresh_timeout_seconds}s "
                "(the read continues in the background)",
                task_generation,
            )
            return
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if task.cancelled() and not (current is not None and current.cancelling()):
                return  # the read was cancelled (shutdown): go on without DB grants
            raise  # this waiter itself was cancelled
        if task.cancelled():
            return  # shutting down


async def shutdown_external_grants(timeout: float = 5.0) -> None:
    """Cancel this loop's in-flight grants read and wait (bounded) for it to
    finish, so app shutdown never waits on a stalled read. Safe because the
    read uses its own connection."""
    entry = _external_grants_tasks.pop(asyncio.get_running_loop(), None)
    if entry is None or entry[0].done():
        return
    task = entry[0]
    task.cancel()
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
    except (asyncio.CancelledError, asyncio.TimeoutError):
        pass


def grants_may_decide(email: str, provider: Optional[str] = None) -> bool:
    """Whether a DB grant could change is_email_allowed for `email` signing in
    with `provider`: not for malformed addresses, addresses the allowlists
    admit, addresses already in ADDITIONAL_ALLOWED_EMAILS, or providers an
    override-only address may not use (SAML, Keycloak, dev while off), which
    are refused whatever the grants say."""
    clean_email = (email or "").strip().lower()
    return (
        "@" in clean_email
        and override_provider_allowed(provider)
        and not is_normally_allowed(clean_email)
        and clean_email not in settings.additional_allowed_emails_list
    )


async def refresh_external_grants_for(email: str, provider: Optional[str] = None) -> None:
    """refresh_external_grants, only when the decision for `email` with
    `provider` depends on grants, so domain users and SSO sign-ins never wait
    on (or for) the grants read."""
    if grants_may_decide(email, provider):
        await refresh_external_grants()


def has_external_grant(clean_email: str) -> bool:
    """Whether this process's fresh copy holds an active grant for the
    (stripped, lowercased) email. A stale or missing copy grants nothing."""
    if not mysql_user_store_enabled() or not _external_grants_fresh(_monotonic()):
        return False
    if clean_email not in _external_grants:
        return False
    expires_at = _external_grants[clean_email]
    return expires_at is None or expires_at > datetime.now(timezone.utc)


def override_provider_allowed(provider: Optional[str]) -> bool:
    """Whether an override-only address (env list or DB grant) may use
    `provider`: Google, an API key, or dev login while it (or dev mode) is on."""
    return provider in OVERRIDE_ALLOWED_PROVIDERS and (
        provider != "dev" or settings.dev_login_enabled or settings.agcg_dev_mode
    )


def is_normally_allowed(email: str) -> bool:
    """Admitted by ALLOWED_EMAIL_DOMAINS / ALLOWED_EMAILS alone, with any provider."""
    clean_email = email.strip().lower()
    if "@" not in clean_email:
        return False
    domain = clean_email.split("@")[-1]
    allowed_domains = settings.allowed_domains_list
    allowed_emails = settings.allowed_emails_list
    return (not allowed_domains or domain in allowed_domains) and (
        not allowed_emails or clean_email in allowed_emails
    )


def is_email_allowed(email: str, provider: Optional[str] = None) -> Tuple[bool, str]:
    """
    Validates whether an email is permitted access based on domain whitelist
    (@mskcc.org and @openevidence.com) and optional explicit user allowlist.

    Addresses outside those lists may still sign in with Google (or dev
    login) when listed in ADDITIONAL_ALLOWED_EMAILS or holding an active
    admin-managed grant; DB grants are read from the copy loaded by
    refresh_external_grants_for, which async callers await first.
    """
    clean_email = email.strip().lower()
    if "@" not in clean_email:
        return False, "Invalid email address format."

    domain = clean_email.split("@")[-1]
    allowed_domains = settings.allowed_domains_list

    allowed_emails = settings.allowed_emails_list
    if is_normally_allowed(clean_email):
        return True, "Authorized"
    if clean_email in settings.additional_allowed_emails_list or has_external_grant(clean_email):
        if override_provider_allowed(provider):
            return True, "Authorized"
        return False, "This account may only sign in with Google."

    if allowed_domains and domain not in allowed_domains:
        allowed_desc = ", ".join(f"@{d}" for d in allowed_domains)
        return (
            False,
            f"Domain '@{domain}' is not authorized. Access is strictly limited to {allowed_desc} accounts.",
        )

    if allowed_emails and clean_email not in allowed_emails:
        return (
            False,
            f"User '{clean_email}' is not on the authorized user list. Please request access from an administrator.",
        )

    return True, "Authorized"


def is_saml_group_allowed(groups: List[str]) -> Tuple[bool, str]:
    """
    Checks if SAML/Enterprise claims satisfy the required group constraints.
    """
    allowed_groups = settings.saml_allowed_groups_list
    if not allowed_groups:
        return True, "No group restriction configured"

    matched = set(groups) & set(allowed_groups)
    if not matched:
        return (
            False,
            f"Access requires membership in one of: {', '.join(allowed_groups)}. Your account groups: {', '.join(groups) or 'none'}.",
        )
    return True, f"Authorized via group(s): {', '.join(matched)}"


def create_session_token(user: AuthenticatedUser, ttl_seconds: Optional[int] = None) -> str:
    """
    Creates a cryptographically signed HMAC-SHA256 session token.
    Token format: base64url(payload).base64url(signature)
    """
    ttl = ttl_seconds if ttl_seconds is not None else settings.auth_session_ttl_seconds
    now = int(time.time())
    payload = {
        "email": user.email.strip().lower(),
        "name": user.name,
        "picture": user.picture,
        "domain": user.domain.strip().lower(),
        "role": user.role,
        "status": user.status,
        "provider": user.provider,
        "groups": user.groups,
        "iat": now,
        "exp": now + ttl,
    }
    payload_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload_bytes).decode("utf-8").rstrip("=")

    secret = get_auth_secret_key().encode("utf-8")
    sig = hmac.new(secret, payload_b64.encode("utf-8"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("utf-8").rstrip("=")

    return f"{payload_b64}.{sig_b64}"


def _verified_session_payload(token: str) -> Optional[Dict[str, Any]]:
    """The payload of a token with a valid signature that hasn't expired."""
    if not token or "." not in token:
        return None
    try:
        payload_b64, sig_b64 = token.split(".", 1)
        secret = get_auth_secret_key().encode("utf-8")
        expected_sig = hmac.new(secret, payload_b64.encode("utf-8"), hashlib.sha256).digest()
        expected_sig_b64 = base64.urlsafe_b64encode(expected_sig).decode("utf-8").rstrip("=")
        if not hmac.compare_digest(sig_b64, expected_sig_b64):
            return None
        padding = "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64 + padding).decode("utf-8"))
        if not isinstance(payload, dict) or payload.get("exp", 0) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def session_token_identity(token: str) -> Optional[Tuple[str, Optional[str]]]:
    """(email, provider) of a validly signed, unexpired session token, else
    None. No allowlist check (decode_session_token does that)."""
    payload = _verified_session_payload(token)
    email = payload.get("email") if payload else None
    if not isinstance(email, str):
        return None
    provider = payload.get("provider")
    return email.strip().lower(), provider if isinstance(provider, str) else None


def decode_session_token(token: str) -> Optional[AuthenticatedUser]:
    """
    Verifies signature, expiration, and domain authorization of a session token.
    Returns AuthenticatedUser if valid, None otherwise.
    """
    if not token or "." not in token:
        return None

    try:
        payload_b64, sig_b64 = token.split(".", 1)
        secret = get_auth_secret_key().encode("utf-8")

        expected_sig = hmac.new(secret, payload_b64.encode("utf-8"), hashlib.sha256).digest()
        expected_sig_b64 = base64.urlsafe_b64encode(expected_sig).decode("utf-8").rstrip("=")

        if not hmac.compare_digest(sig_b64, expected_sig_b64):
            logger.warning("Session token HMAC verification failed.")
            return None

        padding = "=" * (-len(payload_b64) % 4)
        payload_json = base64.urlsafe_b64decode(payload_b64 + padding).decode("utf-8")
        payload = json.loads(payload_json)

        now = int(time.time())
        if payload.get("exp", 0) < now:
            logger.info("Session token expired for %s", payload.get("email"))
            return None

        email = payload.get("email", "").strip().lower()
        allowed, reason = is_email_allowed(email, provider=payload.get("provider"))
        if not allowed:
            logger.warning("Session token rejected for %s: %s", email, reason)
            return None

        # role/status are login-time snapshots, informational only: session
        # requests are authorized with the live profile's (_verify_session).
        return AuthenticatedUser(
            email=email,
            name=payload.get("name") or email,
            picture=payload.get("picture"),
            domain=payload.get("domain") or email.split("@")[-1],
            role=payload.get("role", settings.jit_default_role),
            status=payload.get("status", "active"),
            provider=payload.get("provider", "google"),
            groups=payload.get("groups", []),
        )
    except Exception:
        logger.exception("Failed to decode session token")
        return None


def validate_redirect_to(value: Any) -> str:
    """Accept only local absolute paths, never browser-normalized external URLs."""
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or value.startswith("//")
        or "\\" in value
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        return "/"
    return value


def create_oauth_state(redirect_to: str = "/") -> str:
    """
    Generates a tamper-proof state token for CSRF protection during OAuth / SAML flow.
    """
    now = int(time.time())
    payload = {
        "nonce": secrets.token_hex(16),
        "redirect_to": validate_redirect_to(redirect_to),
        "iat": now,
        "exp": now + 900,  # 15 minutes
    }
    payload_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload_bytes).decode("utf-8").rstrip("=")

    secret = get_auth_secret_key().encode("utf-8")
    sig = hmac.new(secret, payload_b64.encode("utf-8"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("utf-8").rstrip("=")

    return f"{payload_b64}.{sig_b64}"


def verify_oauth_state(state: str) -> Optional[Dict[str, Any]]:
    """
    Verifies that the state parameter is authentic and unexpired.
    """
    if not state or "." not in state:
        return None

    try:
        payload_b64, sig_b64 = state.split(".", 1)
        secret = get_auth_secret_key().encode("utf-8")

        expected_sig = hmac.new(secret, payload_b64.encode("utf-8"), hashlib.sha256).digest()
        expected_sig_b64 = base64.urlsafe_b64encode(expected_sig).decode("utf-8").rstrip("=")

        if not hmac.compare_digest(sig_b64, expected_sig_b64):
            return None

        padding = "=" * (-len(payload_b64) % 4)
        payload_json = base64.urlsafe_b64decode(payload_b64 + padding).decode("utf-8")
        payload = json.loads(payload_json)

        if payload.get("exp", 0) < int(time.time()):
            return None

        return payload
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None


# ---------------------------------------------------------------------------
# Google OAuth 2.0 / OIDC Helpers
# ---------------------------------------------------------------------------

def get_google_auth_url(redirect_uri: str, state: str) -> str:
    params = {
        "client_id": settings.google_client_id,
        "response_type": "code",
        "scope": "openid email profile",
        "redirect_uri": redirect_uri,
        "state": state,
        "access_type": "online",
        "prompt": "select_account",
    }
    return f"{GOOGLE_AUTH_ENDPOINT}?{urlencode(params)}"


async def exchange_google_code(code: str, redirect_uri: str) -> Dict[str, Any]:
    if not settings.google_client_secret or not settings.google_client_secret.strip():
        logger.error("Google OAuth token exchange failed: GOOGLE_CLIENT_SECRET is missing or empty in environment.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=(
                "Google OAuth misconfigured: GOOGLE_CLIENT_SECRET is not set in the server environment. "
                "Ensure Kubernetes Secret 'acgc' has GOOGLE_CLIENT_SECRET and the pod has been restarted."
            ),
        )

    data = {
        "code": code,
        "client_id": settings.google_client_id,
        "client_secret": settings.google_client_secret,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(GOOGLE_TOKEN_ENDPOINT, data=data)
        if resp.status_code != 200:
            logger.error("Failed Google token exchange (%s): %s", resp.status_code, resp.text)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Google authentication failed during token exchange: {resp.text}",
            )
        return resp.json()


async def get_google_user_info(access_token: str) -> Dict[str, Any]:
    headers = {"Authorization": f"Bearer {access_token}"}
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(GOOGLE_USERINFO_ENDPOINT, headers=headers)
        if resp.status_code != 200:
            logger.error("Failed to fetch Google user info (%s): %s", resp.status_code, resp.text)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Failed to retrieve user profile from Google.",
            )
        return resp.json()


# ---------------------------------------------------------------------------
# Enterprise SAML 2.0 & Claims Helpers
# ---------------------------------------------------------------------------

def build_saml_authn_request(acs_url: str, relay_state: str = "/") -> Tuple[str, str]:
    """
    Builds a standard SAML 2.0 AuthnRequest, deflates and base64 encodes it.
    Returns (request_id, redirect_url).
    """
    request_id = f"id_{uuid.uuid4().hex}"
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    issuer = settings.saml_sp_entity_id.strip() or acs_url
    destination = settings.saml_idp_sso_url.strip()

    xml = (
        f'<samlp:AuthnRequest xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol" '
        f'xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" '
        f'ID="{request_id}" Version="2.0" IssueInstant="{now_iso}" '
        f'Destination="{html.escape(destination)}" '
        f'ProtocolBinding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST" '
        f'AssertionConsumerServiceURL="{html.escape(acs_url)}">'
        f'<saml:Issuer>{html.escape(issuer)}</saml:Issuer>'
        f'<samlp:NameIDPolicy Format="urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress" AllowCreate="true"/>'
        f'</samlp:AuthnRequest>'
    )

    deflated = zlib.compress(xml.encode("utf-8"))[2:-4]
    b64_request = base64.b64encode(deflated).decode("utf-8")
    params = {"SAMLRequest": b64_request, "RelayState": validate_redirect_to(relay_state)}
    redirect_url = f"{destination}?{urlencode(params)}"
    return request_id, redirect_url


def parse_saml_response(saml_response_b64: str) -> SAMLAssertionData:
    """
    Decodes and parses a SAML 2.0 Response XML, extracting NameID, attributes, and groups.
    """
    try:
        xml_bytes = base64.b64decode(saml_response_b64)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid Base64 in SAMLResponse") from exc

    try:
        root = ET.fromstring(xml_bytes)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Malformed XML in SAMLResponse") from exc

    # Validate status
    status_elem = root.find(".//samlp:StatusCode", SAML_NS)
    if status_elem is not None:
        status_val = status_elem.attrib.get("Value", "")
        if "Success" not in status_val:
            raise HTTPException(status_code=401, detail=f"SAML Authentication failed at IdP: {status_val}")

    # Extract issuer
    issuer_elem = root.find(".//saml:Issuer", SAML_NS)
    issuer = issuer_elem.text.strip() if issuer_elem is not None and issuer_elem.text else ""

    # Extract NameID / Subject
    name_id_elem = root.find(".//saml:Subject/saml:NameID", SAML_NS)
    name_id = name_id_elem.text.strip() if name_id_elem is not None and name_id_elem.text else ""

    # Extract all AttributeStatement attributes
    attributes: Dict[str, List[str]] = {}
    attr_elems = root.findall(".//saml:AttributeStatement/saml:Attribute", SAML_NS)
    for attr in attr_elems:
        attr_name = attr.attrib.get("Name", "")
        values = []
        for val in attr.findall("saml:AttributeValue", SAML_NS):
            if val.text:
                values.append(val.text.strip())
        if attr_name and values:
            attributes[attr_name] = values

    # Resolve email from claims or NameID
    email = ""
    for email_key in [
        "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress",
        "http://schemas.microsoft.com/identity/claims/emailaddress",
        "email",
        "mail",
        "User.Email",
    ]:
        if email_key in attributes:
            email = attributes[email_key][0]
            break
    if not email:
        email = name_id

    # Resolve display name
    display_name = ""
    for name_key in [
        "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name",
        "http://schemas.microsoft.com/identity/claims/displayname",
        "displayName",
        "name",
        "cn",
    ]:
        if name_key in attributes:
            display_name = attributes[name_key][0]
            break
    if not display_name:
        display_name = email

    # Resolve groups / roles
    groups = []
    for group_key in [
        "http://schemas.microsoft.com/ws/2008/06/identity/claims/groups",
        "http://schemas.xmlsoap.org/claims/Group",
        "groups",
        "group",
        "roles",
        "role",
        "memberOf",
    ]:
        if group_key in attributes:
            groups.extend(attributes[group_key])

    authn_statement = root.find(".//saml:AuthnStatement", SAML_NS)
    session_index = authn_statement.attrib.get("SessionIndex") if authn_statement is not None else None

    return SAMLAssertionData(
        name_id=email,
        attributes=attributes,
        groups=list(dict.fromkeys(groups)),
        display_name=display_name,
        issuer=issuer,
        session_index=session_index,
    )


def generate_sp_metadata_xml(acs_url: str, sp_entity_id: Optional[str] = None) -> str:
    """
    Generates standard SAML 2.0 SP Metadata XML for MSK IT and IdP configuration.
    """
    entity_id = sp_entity_id or settings.saml_sp_entity_id.strip() or acs_url
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata" entityID="{html.escape(entity_id)}">
    <md:SPSSODescriptor AuthnRequestsSigned="false" WantAssertionsSigned="true" protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol">
        <md:NameIDFormat>urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress</md:NameIDFormat>
        <md:NameIDFormat>urn:oasis:names:tc:SAML:2.0:nameid-format:persistent</md:NameIDFormat>
        <md:AssertionConsumerService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST" Location="{html.escape(acs_url)}" index="1" isDefault="true"/>
    </md:SPSSODescriptor>
</md:EntityDescriptor>"""


# ---------------------------------------------------------------------------
# Cookie & Dependency Helpers
# ---------------------------------------------------------------------------

def set_session_cookie(response: Response, token: str, is_secure: bool = False) -> None:
    response.set_cookie(
        key=settings.auth_cookie_name,
        value=token,
        max_age=settings.auth_session_ttl_seconds,
        httponly=True,
        samesite="lax",
        secure=is_secure,
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=settings.auth_cookie_name, path="/")


def _uses_api_key(request: Request) -> bool:
    """True when the request authenticates with an ACGC API key rather than a session.

    A session cookie takes precedence, matching get_current_user's lookup order.
    """
    if request.cookies.get(settings.auth_cookie_name):
        return False
    return looks_like_api_key(bearer_token(request.headers.get("Authorization")))


# request.state attribute caching the API-key resolution for the current request,
# so the observability middleware and require_auth share a single DB lookup.
_API_KEY_STATE_ATTR = "acgc_api_key_auth"
_API_KEY_RATE_CHECKED_ATTR = "acgc_api_key_rate_checked"
# Same idea for session tokens: (user, failure reason) after the live profile
# check, so each request reads the user profile at most once.
_SESSION_STATE_ATTR = "acgc_session_auth"


def _session_token(request: Request) -> Optional[str]:
    return request.cookies.get(settings.auth_cookie_name) or bearer_token(request.headers.get("Authorization"))


def get_current_user(request: Request) -> Optional[AuthenticatedUser]:
    """The caller's identity as already verified for this request.

    API keys and session tokens both need an async lookup (the key record and
    the live user profile respectively), so this sync helper only returns what
    resolve_api_key_user() / resolve_session_user() verified, and None
    otherwise. user_context_middleware resolves both on every request.
    """
    attr = _API_KEY_STATE_ATTR if _uses_api_key(request) else _SESSION_STATE_ATTR
    cached = getattr(request.state, attr, None)
    return cached[0] if cached else None


async def _verify_session(token: str) -> Tuple[Optional[AuthenticatedUser], Optional[str]]:
    # Signature and expiry first: a malformed or expired token never waits on
    # the grants read, and only an address grants could admit triggers it.
    identity = session_token_identity(token)
    if identity is None:
        return None, "invalid"
    await refresh_external_grants_for(*identity)
    claims = decode_session_token(token)
    if claims is None:
        return None, "invalid"

    # The token's role/status are a snapshot from login. Authorize against the
    # current profile so demotions take effect on already-issued sessions.
    try:
        profile = await load_user_profile_strict(claims.email)
    except UserStoreUnavailable as exc:
        # No traceback or email: a cause's message can quote stored data.
        logger.error("User profile lookup failed for a session: %s", describe_store_error(exc))
        return None, "unavailable"

    if profile is None:
        logger.warning("Session rejected for %s: user profile no longer exists", claims.email)
        return None, "invalid"

    if profile.status != "active":
        logger.warning("Session rejected for %s: account status is %s", claims.email, profile.status)
        return None, "inactive"

    return claims.model_copy(update={"role": profile.role, "status": profile.status}), None


async def resolve_session_user(request: Request) -> Optional[AuthenticatedUser]:
    """Verify the session cookie / session bearer token (once per request, cached).

    Returns None for API-key requests, a missing/invalid/expired token, a
    deleted or non-active profile, or an unreadable profile store; the cached
    failure reason ("invalid", "inactive", "unavailable") tells them apart.
    """
    if _uses_api_key(request):
        return None
    cached = getattr(request.state, _SESSION_STATE_ATTR, None)
    if cached is None:
        token = _session_token(request)
        if not token:
            cached = (None, None)
        elif not settings.auth_enabled:
            # Auth disabled: nothing to authorize against, so keep the token's
            # claims (and its pre-existing rejection of inactive snapshots).
            claims = decode_session_token(token)
            cached = (claims if claims and claims.status == "active" else None, None)
        else:
            cached = await _verify_session(token)
        setattr(request.state, _SESSION_STATE_ATTR, cached)
    return cached[0]


def session_store_unavailable(request: Request) -> bool:
    """True when this request's session couldn't be checked against the user store."""
    cached = getattr(request.state, _SESSION_STATE_ATTR, None)
    return bool(cached) and cached[1] == "unavailable"


async def _verify_api_key(request: Request, plaintext: str) -> Tuple[Optional[AuthenticatedUser], Optional[str]]:
    store = getattr(request.app.state, "run_store", None)
    if store is None:
        return None, "unavailable"
    try:
        # Every well-formed key takes the same path: one indexed lookup by its
        # full SHA-256, so the lookup reveals nothing about partial matches.
        record = await store.get_api_key_by_hash(hash_api_key(plaintext))
    except Exception:
        logger.exception("API key lookup failed")
        return None, "unavailable"

    if record is None or not api_key_matches(plaintext, record):
        logger.warning("API key rejected: unknown key")
        return None, "invalid"

    inactive = api_key_inactive_reason(record)
    if inactive:
        logger.warning("API key %s rejected: %s", record.id, inactive)
        return None, "invalid"

    # Re-check the owner against the live allowlist so offboarded users and
    # domains lose access even though their key was never revoked.
    owner_email = record.owner_email.strip().lower()
    await refresh_external_grants_for(owner_email, "api_key")
    # Keys are created only through an authenticated session; existing records
    # do not retain the provider that created them.
    allowed, reason = is_email_allowed(owner_email, provider="api_key")
    if not allowed:
        logger.warning("API key %s rejected for %s: %s", record.id, owner_email, reason)
        return None, "invalid"

    now = datetime.now(timezone.utc)
    if should_touch_last_used(record.last_used_at, settings.api_key_last_used_update_seconds, now):
        try:
            await store.touch_api_key(record.id, now)
        except Exception as exc:
            logger.warning("Failed to update last_used_at for API key %s: %s", record.id, exc)

    # Same authoritative read as sessions: with MySQL or Redis as the store,
    # an owner missing there was deleted. Without either the in-process store
    # is lost on restart, so a missing owner keeps the default-role behaviour.
    try:
        profile = await load_user_profile_strict(owner_email)
    except UserStoreUnavailable as exc:
        logger.error(
            "User profile lookup failed for API key %s owner: %s", record.id, describe_store_error(exc)
        )
        return None, "unavailable"
    if profile is None and (mysql_user_store_enabled() or settings.redis_url.strip()):
        logger.warning("API key %s rejected: owner %s has no user profile", record.id, owner_email)
        return None, "invalid"

    return (
        AuthenticatedUser(
            email=owner_email,
            name=(profile.name if profile else None) or owner_email,
            picture=profile.picture if profile else None,
            domain=owner_email.split("@")[-1],
            role=profile.role if profile else settings.jit_default_role,
            status=profile.status if profile else "active",
            provider="api_key",
            groups=list(profile.groups) if profile else [],
            auth_method="api_key",
            api_key_id=record.id,
        ),
        None,
    )


async def resolve_api_key_user(request: Request) -> Optional[AuthenticatedUser]:
    """Verify an `Authorization: Bearer acgc_...` key (once per request, cached).

    Returns the key owner's identity, or None when auth is disabled, the request
    doesn't carry an API key, or the key is unknown/revoked/expired/disallowed.
    """
    if not settings.auth_enabled or not _uses_api_key(request):
        return None
    cached = getattr(request.state, _API_KEY_STATE_ATTR, None)
    if cached is None:
        plaintext = parse_api_key(bearer_token(request.headers.get("Authorization")))
        if plaintext is None:
            cached = (None, "invalid")
        else:
            cached = await _verify_api_key(request, plaintext)
        setattr(request.state, _API_KEY_STATE_ATTR, cached)
    return cached[0]


async def get_request_user(request: Request) -> Optional[AuthenticatedUser]:
    """Async counterpart of get_current_user that resolves API keys and sessions."""
    await resolve_api_key_user(request)
    await resolve_session_user(request)
    return get_current_user(request)


async def _enforce_api_key_rate_limit(request: Request, user: AuthenticatedUser) -> None:
    if not user.api_key_id or getattr(request.state, _API_KEY_RATE_CHECKED_ATTR, False):
        return
    setattr(request.state, _API_KEY_RATE_CHECKED_ATTR, True)
    allowed, retry_after = await check_api_key_rate_limit(
        user.api_key_id,
        settings.api_key_rate_limit_per_minute,
        redis_client=await _get_auth_redis_client(),
    )
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="API key rate limit exceeded. Please slow down and retry later.",
            headers={"Retry-After": str(retry_after)},
        )


_INACTIVE_ACCOUNT_DETAIL = "Your account is pending administrator approval. Please contact your AGCG administrator."


async def require_auth(request: Request) -> AuthenticatedUser:
    if not settings.auth_enabled:
        return AuthenticatedUser(
            email="local@internal",
            name="Local Developer",
            domain="internal",
            role="admin",
            provider="local",
            groups=["Admins"],
        )

    uses_api_key = _uses_api_key(request)
    if uses_api_key:
        user = await resolve_api_key_user(request)
        if not user and getattr(request.state, _API_KEY_STATE_ATTR, (None, None))[1] == "unavailable":
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="API key verification is temporarily unavailable.",
            )
        if not user:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid, revoked, or expired API key.",
                headers={"WWW-Authenticate": "Bearer"},
            )
    else:
        user = await resolve_session_user(request)
        reason = getattr(request.state, _SESSION_STATE_ATTR, (None, None))[1]
        if reason == "unavailable":
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Session verification is temporarily unavailable. Please retry shortly.",
            )
        if reason == "inactive":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_INACTIVE_ACCOUNT_DETAIL)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required. Please sign in with your MSK (@mskcc.org) or OpenEvidence (@openevidence.com) account.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if user.status != "active":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_INACTIVE_ACCOUNT_DETAIL,
        )

    if uses_api_key:
        await _enforce_api_key_rate_limit(request, user)
        logger.debug("Request authenticated with API key %s for %s", user.api_key_id, user.email)

    return user


async def require_admin(request: Request) -> AuthenticatedUser:
    user = await require_auth(request)
    if user.role != "admin" and not settings.agcg_dev_mode:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator privileges required for this action.",
        )
    return user


async def require_curator(request: Request) -> AuthenticatedUser:
    """Allow curators and admins to edit curated overrides.

    require_auth re-reads the user's current role and status from the user
    store on every request (sessions and API keys alike), so a promotion or
    demotion on /admin/users applies to the very next request.
    """
    user = await require_auth(request)
    if not can_curate(user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Curator privileges required for this action.",
        )
    return user


def render_access_denied_html(email: str, reason: str, login_url: str = "/auth/login") -> str:
    escaped_email = html.escape(email)
    escaped_reason = html.escape(reason)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Access Restricted — Agentic Cancer Gene Classification</title>
  <style>
    :root {{
      --bg: #f5f7f8;
      --card-bg: #ffffff;
      --line: #cdd6dc;
      --text: #152026;
      --muted: #60717c;
      --accent: #0f766e;
      --danger: #b42318;
      --danger-bg: #fef3f2;
    }}
    body {{
      margin: 0;
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      background: var(--bg);
      font-family: Inter, ui-sans-serif, system-ui, -apple-system, sans-serif;
      color: var(--text);
      padding: 24px;
      box-sizing: border-box;
    }}
    .auth-card {{
      background: var(--card-bg);
      border: 1px solid var(--line);
      border-radius: 12px;
      padding: 36px 32px;
      max-width: 480px;
      width: 100%;
      box-shadow: 0 18px 40px rgba(22, 34, 42, 0.08);
      text-align: center;
    }}
    .badge {{
      display: inline-block;
      background: var(--danger-bg);
      color: var(--danger);
      font-weight: 600;
      font-size: 12px;
      letter-spacing: 0.05em;
      text-transform: uppercase;
      padding: 4px 10px;
      border-radius: 999px;
      margin-bottom: 16px;
    }}
    h1 {{
      font-size: 22px;
      font-weight: 600;
      margin: 0 0 12px;
    }}
    .email-box {{
      background: #f8fafc;
      border: 1px dashed var(--line);
      padding: 10px;
      border-radius: 6px;
      font-family: monospace;
      font-size: 14px;
      margin: 16px 0;
      word-break: break-all;
    }}
    p {{
      color: var(--muted);
      font-size: 14px;
      line-height: 1.5;
      margin: 0 0 18px;
    }}
    .allowed-tags {{
      display: flex;
      gap: 8px;
      justify-content: center;
      margin: 12px 0 24px;
    }}
    .domain-tag {{
      background: #eef2f4;
      color: var(--text);
      font-size: 13px;
      font-weight: 500;
      padding: 4px 8px;
      border-radius: 4px;
    }}
    .btn {{
      display: inline-block;
      background: var(--accent);
      color: white;
      text-decoration: none;
      font-size: 14px;
      font-weight: 500;
      padding: 10px 20px;
      border-radius: 6px;
      transition: background 0.15s ease;
    }}
    .btn:hover {{
      background: #0b5f59;
    }}
    .support-note {{
      font-size: 12px;
      color: var(--muted);
      margin-top: 24px;
    }}
  </style>
</head>
<body>
  <div class="auth-card">
    <span class="badge">Access Restricted</span>
    <h1>Domain Not Authorized</h1>
    <p>You authenticated with:</p>
    <div class="email-box">{escaped_email}</div>
    <p>{escaped_reason}</p>
    <div class="allowed-tags">
      <span class="domain-tag">@mskcc.org</span>
      <span class="domain-tag">@openevidence.com</span>
    </div>
    <a href="{login_url}" class="btn">Sign In with an Authorized Account</a>
    <div class="support-note">
      If you are a member of MSK or OpenEvidence and believe this is an error, please contact your systems administrator.
    </div>
  </div>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Keycloak OIDC & PingID SSO Helpers (keycloak.oncokb.org)
# ---------------------------------------------------------------------------


def get_keycloak_realm_base_url() -> str:
    base = settings.keycloak_url.rstrip("/")
    realm = settings.keycloak_realm.strip()
    return f"{base}/realms/{realm}"


def get_keycloak_auth_url(redirect_uri: str, state: str, idp_hint: Optional[str] = None) -> str:
    """Constructs Keycloak OpenID Connect authorization URL.

    If idp_hint is provided (or defaults to keycloak_ping_idp_alias, e.g. 'msk-ping'),
    appends kc_idp_hint to redirect directly to MSK PingFederate without presenting
    an intermediate Keycloak login screen.
    """
    realm_url = get_keycloak_realm_base_url()
    auth_endpoint = f"{realm_url}/protocol/openid-connect/auth"
    params = {
        "client_id": settings.keycloak_client_id,
        "response_type": "code",
        "scope": "openid email profile",
        "redirect_uri": redirect_uri,
        "state": state,
    }
    hint = idp_hint if idp_hint is not None else settings.keycloak_ping_idp_alias
    if hint and hint.strip() and hint.strip().lower() != "none":
        params["kc_idp_hint"] = hint.strip()

    return f"{auth_endpoint}?{urlencode(params)}"


async def exchange_keycloak_code(code: str, redirect_uri: str) -> Dict[str, Any]:
    """Exchanges authorization code for OIDC tokens with Keycloak token endpoint."""
    if not settings.keycloak_client_secret or not settings.keycloak_client_secret.strip():
        logger.error("Keycloak token exchange failed: KEYCLOAK_CLIENT_SECRET is missing or empty in environment.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=(
                "Keycloak OAuth misconfigured: KEYCLOAK_CLIENT_SECRET is not set in the server environment. "
                "Ensure Kubernetes Secret has KEYCLOAK_CLIENT_SECRET and the pod has been restarted."
            ),
        )

    realm_url = get_keycloak_realm_base_url()
    token_endpoint = f"{realm_url}/protocol/openid-connect/token"
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": settings.keycloak_client_id,
        "client_secret": settings.keycloak_client_secret,
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(token_endpoint, data=data)
        if resp.status_code != 200:
            logger.error("Failed Keycloak token exchange (%s): %s", resp.status_code, resp.text)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Keycloak authentication failed during token exchange: {resp.text}",
            )
        return resp.json()


async def get_keycloak_user_info(access_token: str) -> Dict[str, Any]:
    """Fetches user claims from Keycloak userinfo endpoint."""
    realm_url = get_keycloak_realm_base_url()
    userinfo_endpoint = f"{realm_url}/protocol/openid-connect/userinfo"
    headers = {"Authorization": f"Bearer {access_token}"}
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(userinfo_endpoint, headers=headers)
        if resp.status_code != 200:
            logger.error("Failed to fetch Keycloak user info (%s): %s", resp.status_code, resp.text)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Failed to retrieve user profile from Keycloak.",
            )
        return resp.json()


def parse_keycloak_user(token_data: Dict[str, Any], userinfo: Dict[str, Any]) -> AuthenticatedUser:
    """Parses user claims from Keycloak token data and userinfo response."""
    email = userinfo.get("email") or ""
    if not email and "id_token" in token_data:
        try:
            parts = token_data["id_token"].split(".")
            if len(parts) >= 2:
                payload_json = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)).decode("utf-8")
                id_claims = json.loads(payload_json)
                email = id_claims.get("email", "")
        except Exception:
            pass

    clean_email = email.strip().lower()
    if not clean_email or "@" not in clean_email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Keycloak user profile does not contain a valid email address.",
        )

    # Name extraction
    name = userinfo.get("name")
    if not name:
        given = userinfo.get("given_name", "").strip()
        family = userinfo.get("family_name", "").strip()
        if given or family:
            name = f"{given} {family}".strip()
        else:
            name = userinfo.get("preferred_username") or clean_email.split("@")[0]

    domain = clean_email.split("@")[-1]

    # Roles and groups extraction
    groups: List[str] = []
    if "groups" in userinfo and isinstance(userinfo["groups"], list):
        groups.extend(userinfo["groups"])
    if "roles" in userinfo and isinstance(userinfo["roles"], list):
        groups.extend(userinfo["roles"])

    for tok_key in ("access_token", "id_token"):
        tok = token_data.get(tok_key)
        if tok and isinstance(tok, str) and "." in tok:
            try:
                parts = tok.split(".")
                if len(parts) >= 2:
                    p = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)).decode("utf-8"))
                    realm_access = p.get("realm_access", {})
                    if isinstance(realm_access, dict):
                        roles = realm_access.get("roles", [])
                        if isinstance(roles, list):
                            groups.extend(roles)
                    resource_access = p.get("resource_access", {})
                    if isinstance(resource_access, dict):
                        client_access = resource_access.get(settings.keycloak_client_id, {})
                        if isinstance(client_access, dict):
                            roles = client_access.get("roles", [])
                            if isinstance(roles, list):
                                groups.extend(roles)
                    if "groups" in p and isinstance(p["groups"], list):
                        groups.extend(p["groups"])
            except Exception:
                pass

    unique_groups = sorted(list(set(groups)))

    # Determine user role
    role = settings.jit_default_role
    admin_roles = set(settings.keycloak_admin_roles_list)
    if admin_roles and any(r in admin_roles for r in unique_groups):
        role = "admin"
    elif settings.saml_admin_groups_list and any(g in set(settings.saml_admin_groups_list) for g in unique_groups):
        role = "admin"

    return AuthenticatedUser(
        email=clean_email,
        name=name,
        picture=userinfo.get("picture"),
        domain=domain,
        role=role,
        status="active",
        provider="keycloak",
        groups=unique_groups,
    )

