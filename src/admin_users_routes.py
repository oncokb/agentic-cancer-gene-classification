"""Admin user management (/v1/admin): list users, change roles and statuses,
read the change log, and manage external access grants (individual
addresses outside the allowlists that may sign in with Google).

Admins only (an API key acts with its owner's current role). Changes go
through UserStore.change_user_access, which writes one role_changes row per
changed field with the acting admin as actor, and refuses (in the same
transaction) to leave no active admin. Changes and the change log need
USER_STORE_BACKEND=mysql: on redis the user list is read-only and the other
endpoints answer 409. Every store failure is a 503; nothing fails open.
"""

from __future__ import annotations

import logging
import re
from dataclasses import asdict
from datetime import date, datetime, time, timedelta, timezone
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from src import auth
from src.auth import (
    AuthenticatedUser,
    UserProfile,
    UserStoreUnavailable,
    describe_store_error,
    invalidate_external_grants,
    is_normally_allowed,
    load_user_profile_strict,
    mysql_user_store_enabled,
    require_auth,
)
from src.config import settings
from src.request_origin import require_same_origin_json
from src.pipeline.user_store import (
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    ExternalAccessGrant,
    ExternalGrantChanged,
    ExternalGrantNotFound,
    LastActiveAdmin,
    RoleChange,
    UserFilters,
    UserNotFound,
    decode_user_cursor,
    encode_user_cursor,
    normalize_actor,
    normalize_email,
    search_key,
    to_utc,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/admin", tags=["admin"])

READ_ONLY_DETAIL = (
    "User management requires USER_STORE_BACKEND=mysql; with the Redis user store "
    "users are read-only and there is no change log."
)
LAST_ADMIN_DETAIL = "This change would leave no active admin. Promote or re-enable another admin first."
SELF_DISABLE_DETAIL = "You can't disable your own account. Ask another admin."
UNAVAILABLE_DETAIL = "The user store is unavailable right now. Please retry shortly."
USER_NOT_FOUND_DETAIL = "User not found."
GRANTS_READ_ONLY_DETAIL = (
    "External access grants require USER_STORE_BACKEND=mysql; use ADDITIONAL_ALLOWED_EMAILS instead."
)
GRANT_NOT_FOUND_DETAIL = "No active or expired grant for this address."
INVALID_GRANT_EMAIL_DETAIL = "Enter a valid email address."
ALREADY_ADMITTED_DETAIL = (
    "This address is already admitted by ALLOWED_EMAIL_DOMAINS / ALLOWED_EMAILS; no grant is needed."
)
PAST_EXPIRY_DETAIL = "The expiry date must be today or later."
GRANT_MAX_DAYS = 5 * 365
FAR_EXPIRY_DETAIL = f"The expiry date must be within {GRANT_MAX_DAYS} days (about 5 years)."
GRANT_CHANGED_DETAIL = (
    "This grant is no longer the address's current grant (it was revoked, and may have been "
    "replaced). Reload the list and try again."
)
SESSION_REQUIRED_DETAIL = (
    "External access is managed from a browser session on /admin/users; API keys can't use it."
)
# ASCII only: an address here must match the one Google reports exactly, and
# ASCII has no Unicode-normalization variants. Local part: dot-separated atoms
# (no leading, trailing or doubled dot), at most 64 characters. Domain: two or
# more labels of letters, digits and inner hyphens, each at most 63 characters.
_ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_GRANT_EMAIL_RE = re.compile(rf"^(?=.{{1,64}}@){_ATOM}(?:\.{_ATOM})*@{_LABEL}(?:\.{_LABEL})+$")


class AdminUser(BaseModel):
    email: str
    name: str
    domain: str
    provider: str
    role: str
    status: str
    role_updated_by: Optional[str] = None
    role_updated_at: Optional[datetime] = None
    first_login_at: Optional[datetime] = None
    last_login_at: Optional[datetime] = None
    login_count: int = 0
    annotation_count: int = 0
    last_annotation_at: Optional[datetime] = None


class AdminUserPage(BaseModel):
    users: List[AdminUser]
    next_cursor: Optional[str] = Field(description="Opaque cursor for the next page; null at the end.")
    backend: Literal["mysql", "redis"] = Field(description="The USER_STORE_BACKEND in use.")
    writable: bool = Field(description="False on the Redis user store: changes answer 409.")


class AccessChangeRequest(BaseModel):
    role: Optional[Literal["viewer", "curator", "admin"]] = None
    # Approve (pending -> active), disable, re-enable; nobody is moved back to pending.
    status: Optional[Literal["active", "disabled"]] = None
    reason: Optional[str] = Field(default=None, max_length=1000)


class RoleChangeInfo(BaseModel):
    id: int
    email: str
    field: str
    old_value: Optional[str] = None
    new_value: str
    actor: str
    reason: Optional[str] = None
    request_id: Optional[int] = None
    created_at: datetime


class AccessChangeResponse(BaseModel):
    user: AdminUser
    changes: List[RoleChangeInfo] = Field(description="One entry per changed field; [] for a no-op.")


class RoleChangePageResponse(BaseModel):
    changes: List[RoleChangeInfo]
    next_cursor: Optional[str] = Field(description="Opaque cursor for the next page; null at the end.")


class ExternalGrantInfo(BaseModel):
    id: int
    email: str
    reason: str
    granted_by: str
    created_at: datetime
    expires_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None
    revoked_by: Optional[str] = None
    status: Literal["active", "expired", "revoked"]


class ExternalGrantPage(BaseModel):
    grants: List[ExternalGrantInfo] = Field(description="Active, expired and revoked grants, newest first.")
    next_cursor: Optional[str] = Field(description="Opaque cursor for the next page; null at the end.")
    env_emails: List[str] = Field(description="Addresses in ADDITIONAL_ALLOWED_EMAILS (not editable here).")
    writable: bool = Field(description="False unless USER_STORE_BACKEND=mysql: grants can't be managed.")


class ExternalGrantRequest(BaseModel):
    email: str = Field(max_length=255)
    reason: str = Field(min_length=1, max_length=1000)
    # Access lasts through the end of this day (UTC); omit for no expiry.
    expires_on: Optional[date] = None


class ExternalGrantRevokeRequest(BaseModel):
    # The grant the admin saw; refused (409) if it's no longer the address's
    # current grant, so a stale confirmation can't revoke its replacement.
    grant_id: int


class ExternalGrantResponse(BaseModel):
    grant: ExternalGrantInfo
    created: bool = Field(description="False when an active grant already existed (returned unchanged).")


async def require_admin_role(current_user: AuthenticatedUser = Depends(require_auth)) -> AuthenticatedUser:
    """The caller's current role must be admin. Unlike require_admin, ACGC dev
    mode doesn't open this up: it changes who may use the app."""
    if current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator privileges required for this action.",
        )
    return current_user


async def require_admin_write(
    request: Request, current_user: AuthenticatedUser = Depends(require_admin_role),
) -> AuthenticatedUser:
    """require_admin_role for a state change. A browser session (cookie) must
    also prove the request came from this app's own origin with a JSON body:
    SameSite=Lax cookies are still sent from same-site sibling origins. An
    API key (Authorization: Bearer) isn't sent ambiently, so it's exempt."""
    if current_user.auth_method != "api_key":
        require_same_origin_json(request)
    return current_user


async def require_admin_session(
    current_user: AuthenticatedUser = Depends(require_admin_role),
) -> AuthenticatedUser:
    """require_admin_role from a browser session: API keys are refused."""
    if current_user.auth_method == "api_key":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=SESSION_REQUIRED_DETAIL)
    return current_user


async def require_admin_session_write(
    current_user: AuthenticatedUser = Depends(require_admin_write),
) -> AuthenticatedUser:
    """require_admin_write (admin role, same-origin JSON) from a browser session."""
    if current_user.auth_method == "api_key":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=SESSION_REQUIRED_DETAIL)
    return current_user


def _store_unavailable(exc: BaseException) -> HTTPException:
    logger.error("Admin user management: user store failed: %s", describe_store_error(exc))
    return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=UNAVAILABLE_DETAIL)


def _require_mysql() -> None:
    if not mysql_user_store_enabled():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=READ_ONLY_DETAIL)


def _store():
    try:
        return auth._mysql_store()
    except UserStoreUnavailable as exc:
        raise _store_unavailable(exc) from None


def _user_from_record(record) -> AdminUser:
    return AdminUser(
        email=record.email, name=record.name, domain=record.domain, provider=record.provider,
        role=record.role, status=record.status, role_updated_by=record.role_updated_by,
        role_updated_at=record.role_updated_at, first_login_at=record.first_login_at,
        last_login_at=record.last_login_at, login_count=record.login_count,
        annotation_count=record.annotation_count, last_annotation_at=record.last_annotation_at,
    )


def _user_from_profile(profile: UserProfile) -> AdminUser:
    return AdminUser(
        email=profile.email, name=profile.name, domain=profile.domain, provider=profile.provider,
        role=profile.role, status=profile.status, first_login_at=profile.first_login_at,
        last_login_at=profile.last_login_at, login_count=profile.login_count,
        annotation_count=profile.annotation_count, last_annotation_at=profile.last_annotation_at,
    )


def _change_info(change: RoleChange) -> RoleChangeInfo:
    return RoleChangeInfo(**asdict(change))


def _target_email(email: str) -> str:
    try:
        return normalize_email(email)
    except ValueError:
        # A malformed address can't name a user.
        raise HTTPException(status_code=404, detail=USER_NOT_FOUND_DETAIL) from None


async def _redis_profiles() -> List[UserProfile]:
    """Every Redis-backend profile, read strictly: any Redis error raises
    UserStoreUnavailable instead of falling back to the in-process copy."""
    redis_client = await auth._profile_store_redis()
    if redis_client is None:
        async with auth._user_store_lock:
            return [
                auth._with_activity(p, auth._user_activity.get(p.email, {}))
                for p in auth._user_store.values()
            ]
    try:
        emails = sorted(await redis_client.smembers("agcg:users"))
        profiles = []
        for email in emails:
            email = email.decode() if isinstance(email, bytes) else email
            profile = await load_user_profile_strict(email)
            if profile is not None:
                activity = await redis_client.hgetall(auth._activity_key(profile.email))
                profiles.append(auth._with_activity(profile, activity))
        return profiles
    except UserStoreUnavailable:
        raise
    except Exception as exc:
        raise UserStoreUnavailable("Failed to list users from Redis") from exc


async def _list_redis_users(filters: UserFilters, limit: int, cursor: Optional[str]) -> AdminUserPage:
    """The MySQL listing's order, filters, search and cursors over Redis profiles."""
    after = decode_user_cursor(cursor) if cursor is not None else None
    needle = search_key(filters.search)
    users = []
    for profile in await _redis_profiles():
        user = _user_from_profile(profile)
        key = (to_utc(user.last_login_at), user.email)
        if (
            (filters.role is None or user.role == filters.role)
            and (filters.status is None or user.status == filters.status)
            and (not needle or needle in search_key(user.email) or needle in search_key(user.name))
            and (after is None or key < after)
        ):
            users.append((key, user))
    users.sort(key=lambda item: item[0], reverse=True)
    page = [user for _, user in users[:limit]]
    next_cursor = encode_user_cursor(page[-1].last_login_at, page[-1].email) if len(users) > limit else None
    return AdminUserPage(users=page, next_cursor=next_cursor, backend="redis", writable=False)


@router.get("/users", response_model=AdminUserPage)
async def list_users(
    search: Optional[str] = Query(default=None, max_length=255, description="Substring of email or name."),
    role: Optional[Literal["viewer", "curator", "admin"]] = Query(default=None),
    user_status: Optional[Literal["pending", "active", "disabled"]] = Query(default=None, alias="status"),
    limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    cursor: Optional[str] = Query(default=None),
    current_user: AuthenticatedUser = Depends(require_admin_role),
) -> AdminUserPage:
    """Users by most recent login first, filtered by role/status and searched
    by email or name (case-insensitive substring)."""
    filters = UserFilters(role=role, status=user_status, search=search)
    try:
        if not mysql_user_store_enabled():
            return await _list_redis_users(filters, limit, cursor)
        page = await _store().list_users(filters, limit=limit, cursor=cursor)
    except UserStoreUnavailable as exc:
        raise _store_unavailable(exc) from None
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid cursor.") from None
    return AdminUserPage(
        users=[_user_from_record(u) for u in page.users], next_cursor=page.next_cursor,
        backend="mysql", writable=True,
    )


# {email:path}: an address may contain '/' (sent percent-encoded as %2F).
@router.post("/users/{email:path}/changes", response_model=AccessChangeResponse)
async def change_user_access(
    email: str,
    payload: AccessChangeRequest,
    current_user: AuthenticatedUser = Depends(require_admin_write),
) -> AccessChangeResponse:
    """Set a user's role and/or status in one transaction, logged in
    role_changes with the acting admin as actor. A no-op writes nothing."""
    if payload.role is None and payload.status is None:
        raise HTTPException(status_code=422, detail="Give a role, a status, or both.")
    _require_mysql()
    target = _target_email(email)
    actor = normalize_actor(current_user.email)
    if payload.status == "disabled" and target == actor:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=SELF_DISABLE_DETAIL)
    reason = (payload.reason or "").strip() or None
    store = _store()
    try:
        changes = await store.change_user_access(
            target, role=payload.role, status=payload.status, actor=actor, reason=reason,
        )
        record = await store.get_user(target)
    except UserNotFound:
        raise HTTPException(status_code=404, detail=USER_NOT_FOUND_DETAIL) from None
    except LastActiveAdmin:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=LAST_ADMIN_DETAIL) from None
    except UserStoreUnavailable as exc:
        raise _store_unavailable(exc) from None
    if record is None:
        raise HTTPException(status_code=404, detail=USER_NOT_FOUND_DETAIL)
    for change in changes:
        logger.info(
            "Admin %s changed %s of %s from %s to %s",
            actor, change.field, target, change.old_value, change.new_value,
        )
    return AccessChangeResponse(user=_user_from_record(record), changes=[_change_info(c) for c in changes])


async def _role_change_page(email: Optional[str], limit: int, cursor: Optional[str]) -> RoleChangePageResponse:
    _require_mysql()
    store = _store()
    try:
        if email is not None and await store.get_user(email) is None:
            raise HTTPException(status_code=404, detail=USER_NOT_FOUND_DETAIL)
        page = await store.list_role_changes(email=email, limit=limit, cursor=cursor)
    except UserStoreUnavailable as exc:
        raise _store_unavailable(exc) from None
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid cursor.") from None
    return RoleChangePageResponse(
        changes=[_change_info(c) for c in page.changes], next_cursor=page.next_cursor,
    )


@router.get("/role-changes", response_model=RoleChangePageResponse)
async def list_role_changes(
    limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    cursor: Optional[str] = Query(default=None),
    current_user: AuthenticatedUser = Depends(require_admin_role),
) -> RoleChangePageResponse:
    """Every role/status change, newest first."""
    return await _role_change_page(None, limit, cursor)


@router.get("/users/{email:path}/changes", response_model=RoleChangePageResponse)
async def list_user_role_changes(
    email: str,
    limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    cursor: Optional[str] = Query(default=None),
    current_user: AuthenticatedUser = Depends(require_admin_role),
) -> RoleChangePageResponse:
    """One user's role/status changes, newest first."""
    return await _role_change_page(_target_email(email), limit, cursor)


# ---------------------------------------------------------------------------
# External access grants
# ---------------------------------------------------------------------------


def _grant_info(grant: ExternalAccessGrant) -> ExternalGrantInfo:
    return ExternalGrantInfo(
        id=grant.id, email=grant.email, reason=grant.reason, granted_by=grant.granted_by,
        created_at=grant.created_at, expires_at=grant.expires_at, revoked_at=grant.revoked_at,
        revoked_by=grant.revoked_by, status=grant.status(),
    )


def _grant_email(email: str) -> str:
    # Validate before lowercasing: str.lower() maps some non-ASCII characters
    # to ASCII (the Kelvin sign U+212A becomes "k"), which must be refused,
    # not normalized into a different address.
    clean = email.strip()
    if len(clean) > 255 or not clean.isascii() or not _GRANT_EMAIL_RE.match(clean):
        raise HTTPException(status_code=422, detail=INVALID_GRANT_EMAIL_DETAIL)
    return clean.lower()


@router.get("/external-access", response_model=ExternalGrantPage)
async def list_external_grants(
    limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    cursor: Optional[str] = Query(default=None),
    current_user: AuthenticatedUser = Depends(require_admin_session),
) -> ExternalGrantPage:
    """Every external access grant (active, expired and revoked), newest
    first, plus the ADDITIONAL_ALLOWED_EMAILS addresses. Without the MySQL
    user store there are no grants and `writable` is false."""
    env_emails = settings.additional_allowed_emails_list
    if not mysql_user_store_enabled():
        return ExternalGrantPage(grants=[], next_cursor=None, env_emails=env_emails, writable=False)
    try:
        page = await _store().list_external_grants(limit=limit, cursor=cursor)
    except UserStoreUnavailable as exc:
        raise _store_unavailable(exc) from None
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid cursor.") from None
    return ExternalGrantPage(
        grants=[_grant_info(g) for g in page.grants], next_cursor=page.next_cursor,
        env_emails=env_emails, writable=True,
    )


@router.post("/external-access", response_model=ExternalGrantResponse)
async def add_external_grant(
    payload: ExternalGrantRequest,
    current_user: AuthenticatedUser = Depends(require_admin_session_write),
) -> ExternalGrantResponse:
    """Let one address outside the allowlists sign in with Google.
    Idempotent: an active grant for the address is returned unchanged."""
    if not mysql_user_store_enabled():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=GRANTS_READ_ONLY_DETAIL)
    email = _grant_email(payload.email)
    if is_normally_allowed(email):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=ALREADY_ADMITTED_DETAIL)
    reason = payload.reason.strip()
    if not reason:
        raise HTTPException(status_code=422, detail="Give a reason for the grant.")
    expires_at = None
    if payload.expires_on is not None:
        today = datetime.now(timezone.utc).date()
        if payload.expires_on < today:
            raise HTTPException(status_code=422, detail=PAST_EXPIRY_DETAIL)
        if payload.expires_on > today + timedelta(days=GRANT_MAX_DAYS):
            raise HTTPException(status_code=422, detail=FAR_EXPIRY_DETAIL)
        expires_at = datetime.combine(payload.expires_on + timedelta(days=1), time.min, tzinfo=timezone.utc)
    actor = normalize_actor(current_user.email)
    store = _store()
    try:
        grant, created = await store.add_external_grant(
            email, granted_by=actor, reason=reason, expires_at=expires_at,
        )
    except UserStoreUnavailable as exc:
        raise _store_unavailable(exc) from None
    invalidate_external_grants()
    if created:
        logger.info("Admin %s granted external access to %s (expires %s)", actor, email, expires_at)
    return ExternalGrantResponse(grant=_grant_info(grant), created=created)


@router.post("/external-access/{email:path}/revoke", response_model=ExternalGrantResponse)
async def revoke_external_grant(
    email: str,
    payload: ExternalGrantRevokeRequest,
    current_user: AuthenticatedUser = Depends(require_admin_session_write),
) -> ExternalGrantResponse:
    """Revoke an address's grant `grant_id`: 409 unless that is the
    address's current unrevoked grant (it was revoked or replaced meanwhile). The row is kept (revoked_at/revoked_by).
    Sessions and API keys of the address stop working on their next request
    in this process, and within EXTERNAL_GRANTS_TTL_SECONDS in any other."""
    if not mysql_user_store_enabled():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=GRANTS_READ_ONLY_DETAIL)
    target = email.strip().lower()
    actor = normalize_actor(current_user.email)
    store = _store()
    try:
        grant = await store.revoke_external_grant(target, revoked_by=actor, grant_id=payload.grant_id)
    except (ExternalGrantNotFound, ValueError):
        raise HTTPException(status_code=404, detail=GRANT_NOT_FOUND_DETAIL) from None
    except ExternalGrantChanged:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=GRANT_CHANGED_DETAIL) from None
    except UserStoreUnavailable as exc:
        raise _store_unavailable(exc) from None
    invalidate_external_grants()
    logger.info("Admin %s revoked external access for %s", actor, target)
    return ExternalGrantResponse(grant=_grant_info(grant), created=False)
