"""Admin-managed external access grants (/v1/admin/external-access) and how
they feed is_email_allowed on every auth path.

The MySQL user store is FakeUserStore here (tests/test_user_store_contract.py
runs the grant methods against it and real MySQL). Grants follow the same
rules as ADDITIONAL_ALLOWED_EMAILS: Google (or dev) sign-in only.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from src import auth as auth_module
from src import main as main_module
from src.auth import (
    AuthenticatedUser,
    create_oauth_state,
    create_session_token,
    invalidate_external_grants,
    is_email_allowed,
    refresh_external_grants,
)
from src.config import settings
from src.main import app
from src.pipeline.user_store_fake import FakeUserStore
from tests.test_admin_users_api import api_key_headers, put, session
from tests.test_api_keys import FakeStore
from tests.test_auth import make_mock_saml_response

ADMIN = "admin@mskcc.org"
VIEWER = "viewer@mskcc.org"
GUEST = "collaborator@example.com"
ENV_GUEST = "env-collaborator@example.com"
GRANTS = "/v1/admin/external-access"
PROTECTED = "/v1/annotate/jobs/nonexistent-id"  # require_auth; 404 once authenticated


def revoke_url(email: str) -> str:
    return f"{GRANTS}/{quote(email, safe='')}/revoke"


@pytest.fixture
def keys(monkeypatch):
    """Auth on, mskcc.org only, and an API-key store (as in test_admin_users_api)."""
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "agcg_dev_mode", False)
    monkeypatch.setattr(settings, "auth_secret_key", "external-access-test-secret")
    monkeypatch.setattr(settings, "allowed_email_domains", "mskcc.org")
    monkeypatch.setattr(settings, "allowed_emails", "")
    monkeypatch.setattr(main_module, "record_user_action", lambda *args, **kwargs: None)
    fake_keys = FakeStore()
    previous = getattr(app.state, "run_store", None)
    app.state.run_store = fake_keys
    yield fake_keys
    if previous is None:
        del app.state.run_store
    else:
        app.state.run_store = previous


@pytest.fixture
def store(keys, monkeypatch) -> FakeUserStore:
    fake = FakeUserStore()
    monkeypatch.setattr(settings, "user_store_backend", "mysql")
    monkeypatch.setattr(auth_module, "_mysql_user_store", fake)
    monkeypatch.setattr(settings, "additional_allowed_emails", "")
    monkeypatch.setattr(settings, "jit_require_admin_approval", False)
    put(ADMIN, "admin")
    put(VIEWER, "viewer")
    return fake


def grant(store: FakeUserStore, email: str = GUEST, expires_at=None):
    return asyncio.run(store.add_external_grant(email, granted_by=ADMIN, reason="collaboration", expires_at=expires_at))


def guest_session(email: str = GUEST, provider: str = "google") -> TestClient:
    put(email, "viewer")
    client = TestClient(app)
    client.cookies.set(
        settings.auth_cookie_name,
        create_session_token(AuthenticatedUser(email=email, name="Guest", domain=email.split("@")[1], provider=provider)),
    )
    return client


def oauth_login(provider: str, email: str):
    userinfo = {"email": email, "email_verified": True, "name": "Guest"}
    with patch(f"src.main.exchange_{provider}_code", AsyncMock(return_value={"access_token": "t"})), \
         patch(f"src.main.get_{provider}_user_info", AsyncMock(return_value=userinfo)):
        return TestClient(app).get(
            f"/auth/callback/{provider}",
            params={"code": "code", "state": create_oauth_state("/")},
            follow_redirects=False,
        )


# ---------------------------------------------------------------------------
# Admin API
# ---------------------------------------------------------------------------


def test_add_list_and_revoke_record_the_acting_admins(store):
    admin = session(ADMIN)
    response = admin.post(GRANTS, json={"email": "  Collaborator@Example.COM ", "reason": " volunteer "})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["created"] is True
    assert body["grant"]["email"] == GUEST
    assert body["grant"]["reason"] == "volunteer"
    assert body["grant"]["granted_by"] == ADMIN
    assert body["grant"]["status"] == "active"
    assert body["grant"]["expires_at"] is None

    again = admin.post(GRANTS, json={"email": GUEST, "reason": "again"})
    assert again.status_code == 200
    assert again.json()["created"] is False
    assert again.json()["grant"]["id"] == body["grant"]["id"]
    assert again.json()["grant"]["reason"] == "volunteer"

    revoked = admin.post(revoke_url(GUEST), json={})
    assert revoked.status_code == 200
    assert revoked.json()["grant"]["status"] == "revoked"
    assert revoked.json()["grant"]["revoked_by"] == ADMIN
    assert admin.post(revoke_url(GUEST), json={}).status_code == 404

    regrant = admin.post(GRANTS, json={"email": GUEST, "reason": "back", "expires_on": "2999-01-31"})
    assert regrant.json()["created"] is True
    assert regrant.json()["grant"]["expires_at"].startswith("2999-02-01T00:00:00")

    listing = admin.get(GRANTS)
    assert listing.status_code == 200
    data = listing.json()
    assert data["writable"] is True
    assert [(g["email"], g["status"]) for g in data["grants"]] == [(GUEST, "active"), (GUEST, "revoked")]


def test_listing_paginates_and_shows_expired_and_env_addresses(store, monkeypatch):
    monkeypatch.setattr(settings, "additional_allowed_emails", ENV_GUEST)
    grant(store, "a@example.com")
    grant(store, "b@example.com", expires_at=datetime.now(timezone.utc) - timedelta(minutes=1))
    grant(store, "c@example.com")
    admin = session(ADMIN)
    first = admin.get(GRANTS, params={"limit": 2}).json()
    assert [g["email"] for g in first["grants"]] == ["c@example.com", "b@example.com"]
    assert first["grants"][1]["status"] == "expired"
    assert first["env_emails"] == [ENV_GUEST]
    second = admin.get(GRANTS, params={"limit": 2, "cursor": first["next_cursor"]}).json()
    assert [g["email"] for g in second["grants"]] == ["a@example.com"]
    assert second["next_cursor"] is None
    assert admin.get(GRANTS, params={"cursor": "!!"}).status_code == 422


def test_expired_grant_can_be_regranted_and_keeps_history(store):
    grant(store, expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
    response = session(ADMIN).post(GRANTS, json={"email": GUEST, "reason": "renewed"})
    assert response.json()["created"] is True
    statuses = sorted(g.status() for g in store._grants)
    assert statuses == ["active", "revoked"]


@pytest.mark.parametrize(
    "payload, status_code, detail",
    [
        ({"email": "not-an-email", "reason": "x"}, 422, "valid email"),
        ({"email": "a b@example.com", "reason": "x"}, 422, "valid email"),
        ({"email": "josé@example.com", "reason": "x"}, 422, "valid email"),
        ({"email": GUEST, "reason": "   "}, 422, "reason"),
        ({"email": GUEST}, 422, None),
        ({"email": "someone@MSKCC.org", "reason": "x"}, 409, "no grant is needed"),
        ({"email": GUEST, "reason": "x", "expires_on": "2000-01-01"}, 422, "today or later"),
    ],
)
def test_add_validation(store, payload, status_code, detail):
    response = session(ADMIN).post(GRANTS, json=payload)
    assert response.status_code == status_code, response.text
    if detail:
        assert detail in str(response.json()["detail"])
    assert store._grants == []


def test_non_admins_are_refused(store):
    viewer = session(VIEWER, "viewer")
    put(VIEWER, "viewer")
    assert viewer.get(GRANTS).status_code == 403
    assert viewer.post(GRANTS, json={"email": GUEST, "reason": "x"}).status_code == 403
    grant(store)
    assert viewer.post(revoke_url(GUEST), json={}).status_code == 403
    assert TestClient(app).get(GRANTS).status_code == 401
    assert [g.status() for g in store._grants] == ["active"]


def test_writes_need_same_origin_json_for_sessions_but_not_api_keys(store, keys):
    cross = session(ADMIN, same_origin=False)
    assert cross.post(GRANTS, json={"email": GUEST, "reason": "x"}).status_code == 403
    headers = api_key_headers(keys, ADMIN)
    response = TestClient(app).post(GRANTS, json={"email": GUEST, "reason": "script"}, headers=headers)
    assert response.status_code == 200
    assert response.json()["grant"]["granted_by"] == ADMIN


def test_redis_backend_is_read_only(keys, monkeypatch):
    monkeypatch.setattr(settings, "user_store_backend", "redis")
    monkeypatch.setattr(settings, "additional_allowed_emails", ENV_GUEST)
    put(ADMIN, "admin")
    admin = session(ADMIN)
    listing = admin.get(GRANTS).json()
    assert listing == {"grants": [], "next_cursor": None, "env_emails": [ENV_GUEST], "writable": False}
    assert admin.post(GRANTS, json={"email": GUEST, "reason": "x"}).status_code == 409
    assert admin.post(revoke_url(GUEST), json={}).status_code == 409


def test_store_failure_is_503(store):
    admin = session(ADMIN)
    original = store.list_external_grants

    async def broken(**kwargs):
        store.unavailable = True
        try:
            return await original(**kwargs)
        finally:
            store.unavailable = False

    store.list_external_grants = broken
    assert admin.get(GRANTS).status_code == 503


# ---------------------------------------------------------------------------
# Sign-in and rechecks
# ---------------------------------------------------------------------------


def test_google_login_accepted_for_grant_then_refused_after_revoke(store):
    assert oauth_login("google", GUEST).status_code == 403
    session(ADMIN).post(GRANTS, json={"email": GUEST, "reason": "x"})
    accepted = oauth_login("google", GUEST)
    assert accepted.status_code == 303
    assert settings.auth_cookie_name in accepted.cookies
    session(ADMIN).post(revoke_url(GUEST), json={})
    refused = oauth_login("google", GUEST)
    assert refused.status_code == 403
    assert settings.auth_cookie_name not in refused.cookies


def test_google_login_refused_after_expiry(store, monkeypatch):
    expires = datetime.now(timezone.utc) + timedelta(hours=1)
    grant(store, expires_at=expires)
    assert oauth_login("google", GUEST).status_code == 303

    later = expires + timedelta(seconds=1)

    class _Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return later if tz else later.replace(tzinfo=None)

    # The cached copy carries expires_at, so expiry needs no reload.
    monkeypatch.setattr(auth_module, "datetime", _Later)
    assert oauth_login("google", GUEST).status_code == 403


def test_keycloak_and_saml_refused_for_granted_address(store, monkeypatch):
    grant(store)
    monkeypatch.setattr(settings, "keycloak_client_id", "test-client")
    monkeypatch.setattr(settings, "keycloak_allowed_roles", "")
    keycloak = oauth_login("keycloak", GUEST)
    assert keycloak.status_code == 403
    assert "only sign in with Google" in keycloak.text

    monkeypatch.setattr(settings, "saml_enabled", True)
    monkeypatch.setattr(settings, "saml_allowed_groups", "")
    assertion = make_mock_saml_response(email=GUEST, name="Guest", groups=[])
    saml = TestClient(app).post("/auth/saml/acs", data={"SAMLResponse": assertion})
    assert saml.status_code == 403
    assert "only sign in with Google" in saml.text
    assert settings.auth_cookie_name not in saml.cookies

    # A domain user's SSO sign-in is unchanged.
    assert oauth_login("keycloak", VIEWER).status_code == 303


def test_env_and_db_grants_are_a_union(store, monkeypatch):
    monkeypatch.setattr(settings, "additional_allowed_emails", ENV_GUEST)
    grant(store)
    asyncio.run(refresh_external_grants())
    assert is_email_allowed(GUEST, provider="google")[0]
    assert is_email_allowed(ENV_GUEST, provider="google")[0]
    assert not is_email_allowed("other@example.com", provider="google")[0]
    assert not is_email_allowed(GUEST, provider="saml")[0]
    assert is_email_allowed(VIEWER, provider="saml")[0]


def test_store_unavailable_fails_closed_for_db_grants_only(store, monkeypatch, caplog):
    monkeypatch.setattr(settings, "additional_allowed_emails", ENV_GUEST)
    grant(store)
    store.unavailable = True
    with caplog.at_level(logging.WARNING, logger="src.auth"):
        asyncio.run(refresh_external_grants())
    assert "External access grants unavailable" in caplog.text
    assert GUEST not in caplog.text
    assert not is_email_allowed(GUEST, provider="google")[0]
    assert is_email_allowed(ENV_GUEST, provider="google")[0]
    assert is_email_allowed(VIEWER, provider="google")[0]

    # Recovery: after the retry backoff the grant is honored again.
    store.unavailable = False
    monkeypatch.setattr(auth_module, "_external_grants_next_attempt", 0.0)
    asyncio.run(refresh_external_grants())
    assert is_email_allowed(GUEST, provider="google")[0]


def test_no_mysql_store_configured_fails_closed(store, monkeypatch):
    grant(store)
    monkeypatch.setattr(auth_module, "_mysql_user_store", None)
    asyncio.run(refresh_external_grants())
    assert not is_email_allowed(GUEST, provider="google")[0]


def test_session_recheck_sees_revocation_immediately(store):
    grant(store)
    guest = guest_session()
    assert guest.get(PROTECTED).status_code == 404
    session(ADMIN).post(revoke_url(GUEST), json={})
    assert guest.get(PROTECTED).status_code == 401


def test_session_of_granted_address_minted_by_sso_is_refused(store):
    grant(store)
    assert guest_session(provider="keycloak").get(PROTECTED).status_code == 401


def test_api_key_owner_recheck_sees_revocation(store, keys):
    grant(store)
    put(GUEST, "viewer")
    headers = api_key_headers(keys, GUEST)
    assert TestClient(app).get(PROTECTED, headers=headers).status_code == 404
    session(ADMIN).post(revoke_url(GUEST), json={})
    assert TestClient(app).get(PROTECTED, headers=headers).status_code == 401


def test_other_process_sees_revocation_within_ttl(store, monkeypatch):
    """A revocation made by another process (directly in the store, no local
    invalidation) applies once this process's copy is older than the TTL."""
    clock = [1000.0]
    monkeypatch.setattr(auth_module.time, "monotonic", lambda: clock[0])
    grant(store)
    guest = guest_session()
    assert guest.get(PROTECTED).status_code == 404
    asyncio.run(store.revoke_external_grant(GUEST, revoked_by="other-admin@mskcc.org"))
    clock[0] += auth_module.EXTERNAL_GRANTS_TTL_SECONDS - 1
    assert guest.get(PROTECTED).status_code == 404  # still within the TTL
    clock[0] += 1
    assert guest.get(PROTECTED).status_code == 401
    assert auth_module.EXTERNAL_GRANTS_TTL_SECONDS <= 60


def test_stale_copy_is_never_honored(store, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(auth_module.time, "monotonic", lambda: clock[0])
    grant(store)
    asyncio.run(refresh_external_grants())
    assert is_email_allowed(GUEST, provider="google")[0]
    clock[0] += auth_module.EXTERNAL_GRANTS_TTL_SECONDS
    # No refresh: the copy has aged out, so the grant isn't honored.
    assert not is_email_allowed(GUEST, provider="google")[0]


def test_refresh_racing_an_admin_change_does_not_install_stale_grants(store):
    grant(store)

    async def scenario():
        original = store.list_active_external_grants
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow(at=None):
            result = await original(at)
            started.set()
            await release.wait()
            return result

        store.list_active_external_grants = slow
        task = asyncio.create_task(refresh_external_grants())
        await started.wait()
        await store.revoke_external_grant(GUEST, revoked_by=ADMIN)
        invalidate_external_grants()
        release.set()
        await task
        assert not is_email_allowed(GUEST, provider="google")[0]
        store.list_active_external_grants = original
        await refresh_external_grants()
        assert not is_email_allowed(GUEST, provider="google")[0]

    asyncio.run(scenario())


def test_dev_login_accepts_granted_address(store, monkeypatch):
    monkeypatch.setattr(settings, "dev_login_enabled", True)
    grant(store)
    response = TestClient(app).get("/auth/dev/login", params={"email": GUEST}, follow_redirects=False)
    assert response.status_code == 303


@pytest.mark.parametrize("dev_login_enabled, dev_mode", [(True, False), (False, True), (False, False)])
def test_dev_session_of_granted_address_needs_dev_login_or_dev_mode(store, monkeypatch, dev_login_enabled, dev_mode):
    """A DB grant follows the same dev gating as ADDITIONAL_ALLOWED_EMAILS:
    a dev-provider session is honored only while dev login or dev mode is on."""
    grant(store)
    guest = guest_session(provider="dev")
    monkeypatch.setattr(settings, "dev_login_enabled", dev_login_enabled)
    monkeypatch.setattr(settings, "agcg_dev_mode", dev_mode)
    allowed = dev_login_enabled or dev_mode
    assert guest.get(PROTECTED).status_code == (404 if allowed else 401)
    assert is_email_allowed(GUEST, provider="dev")[0] == allowed
    assert is_email_allowed(GUEST, provider="google")[0]
