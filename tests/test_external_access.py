"""Admin-managed external access grants (/v1/admin/external-access) and how
they feed is_email_allowed on every auth path.

The MySQL user store is FakeUserStore here (tests/test_user_store_contract.py
runs the grant methods against it and real MySQL). Grants follow the same
rules as ADDITIONAL_ALLOWED_EMAILS: Google (or dev) sign-in only.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import date, datetime, timedelta, timezone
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


def current_grant_id(store: FakeUserStore, email: str = GUEST) -> int:
    return next(g.id for g in store._grants if g.email == email and g.revoked_at is None)


def revoke(client: TestClient, store: FakeUserStore, email: str = GUEST):
    return client.post(revoke_url(email), json={"grant_id": current_grant_id(store, email)})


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

    grant_id = {"grant_id": body["grant"]["id"]}
    revoked = admin.post(revoke_url(GUEST), json=grant_id)
    assert revoked.status_code == 200
    assert revoked.json()["grant"]["status"] == "revoked"
    assert revoked.json()["grant"]["revoked_by"] == ADMIN
    # A stale id is a 409 even when nothing replaced the grant.
    assert admin.post(revoke_url(GUEST), json=grant_id).status_code == 409
    assert admin.post(revoke_url(GUEST), json={}).status_code == 422  # grant_id is required

    expires_on = datetime.now(timezone.utc).date() + timedelta(days=30)
    regrant = admin.post(GRANTS, json={"email": GUEST, "reason": "back", "expires_on": expires_on.isoformat()})
    assert regrant.json()["created"] is True
    # Access lasts through the end of expires_on (UTC).
    assert regrant.json()["grant"]["expires_at"].startswith(f"{expires_on + timedelta(days=1)}T00:00:00")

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
        ({"email": ".guest@example.com", "reason": "x"}, 422, "valid email"),
        ({"email": "guest.@example.com", "reason": "x"}, 422, "valid email"),
        ({"email": "guest..name@example.com", "reason": "x"}, 422, "valid email"),
        ({"email": "guest@-example.com", "reason": "x"}, 422, "valid email"),
        ({"email": "guest@example-.com", "reason": "x"}, 422, "valid email"),
        ({"email": "guest@example", "reason": "x"}, 422, "valid email"),
        ({"email": "x" * 65 + "@example.com", "reason": "x"}, 422, "valid email"),
        # Kelvin sign U+212A lowercases to ASCII "k": refused, not normalized.
        ({"email": "\u212aate@example.com", "reason": "x"}, 422, "valid email"),
        ({"email": "kate@example.\u212az", "reason": "x"}, 422, "valid email"),
        ({"email": GUEST, "reason": "x", "expires_on": "9999-12-31"}, 422, "within"),
        ({"email": GUEST, "reason": "x", "expires_on": (date.today() + timedelta(days=5 * 365 + 2)).isoformat()},
         422, "within"),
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
    assert viewer.post(revoke_url(GUEST), json={"grant_id": current_grant_id(store)}).status_code == 403
    assert TestClient(app).get(GRANTS).status_code == 401
    assert [g.status() for g in store._grants] == ["active"]


def test_writes_need_same_origin_json(store):
    cross = session(ADMIN, same_origin=False)
    assert cross.post(GRANTS, json={"email": GUEST, "reason": "x"}).status_code == 403
    assert session(ADMIN).post(GRANTS, content="email=x", headers={"Content-Type": "text/plain"}).status_code == 415
    assert store._grants == []


def test_admin_api_keys_are_refused_on_every_endpoint(store, keys):
    """Grants are managed from a browser session only: an admin-owned API key
    gets 403 on list, add and revoke, while the same admin's session works."""
    grant(store)
    headers = api_key_headers(keys, ADMIN)
    client = TestClient(app, headers=headers)
    listing = client.get(GRANTS)
    assert listing.status_code == 403
    assert "API keys" in listing.json()["detail"]
    assert client.post(GRANTS, json={"email": "other@example.com", "reason": "script"}).status_code == 403
    assert client.post(revoke_url(GUEST), json={"grant_id": current_grant_id(store)}).status_code == 403
    assert [(g.email, g.status()) for g in store._grants] == [(GUEST, "active")]

    admin = session(ADMIN)
    assert admin.get(GRANTS).status_code == 200
    assert admin.post(GRANTS, json={"email": "other@example.com", "reason": "browser"}).status_code == 200
    assert revoke(admin, store).status_code == 200


def test_redis_backend_is_read_only(keys, monkeypatch):
    monkeypatch.setattr(settings, "user_store_backend", "redis")
    monkeypatch.setattr(settings, "additional_allowed_emails", ENV_GUEST)
    put(ADMIN, "admin")
    admin = session(ADMIN)
    listing = admin.get(GRANTS).json()
    assert listing == {"grants": [], "next_cursor": None, "env_emails": [ENV_GUEST], "writable": False}
    assert admin.post(GRANTS, json={"email": GUEST, "reason": "x"}).status_code == 409
    assert admin.post(revoke_url(GUEST), json={"grant_id": 1}).status_code == 409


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
    revoke(session(ADMIN), store)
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
    # Cold cache: SSO never reads grants, so the address is simply not authorized.
    cold = oauth_login("keycloak", GUEST)
    assert cold.status_code == 403
    assert settings.auth_cookie_name not in cold.cookies
    # Warm cache (e.g. after a Google sign-in): the refusal says why.
    asyncio.run(refresh_external_grants())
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
    revoke(session(ADMIN), store)
    assert guest.get(PROTECTED).status_code == 401


def test_session_of_granted_address_minted_by_sso_is_refused(store):
    grant(store)
    assert guest_session(provider="keycloak").get(PROTECTED).status_code == 401


def test_api_key_owner_recheck_sees_revocation(store, keys):
    grant(store)
    put(GUEST, "viewer")
    headers = api_key_headers(keys, GUEST)
    assert TestClient(app).get(PROTECTED, headers=headers).status_code == 404
    revoke(session(ADMIN), store)
    assert TestClient(app).get(PROTECTED, headers=headers).status_code == 401


def test_other_process_sees_revocation_within_ttl(store, monkeypatch):
    """A revocation made by another process (directly in the store, no local
    invalidation) applies once this process's copy is older than the TTL."""
    clock = [1000.0]
    monkeypatch.setattr(auth_module, "_monotonic", lambda: clock[0])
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
    monkeypatch.setattr(auth_module, "_monotonic", lambda: clock[0])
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
    asyncio.run(refresh_external_grants())
    assert is_email_allowed(GUEST, provider="dev")[0] == allowed
    assert is_email_allowed(GUEST, provider="google")[0]


def test_expiry_up_to_five_years_is_accepted(store):
    expires_on = (datetime.now(timezone.utc).date() + timedelta(days=5 * 365)).isoformat()
    response = session(ADMIN).post(GRANTS, json={"email": GUEST, "reason": "x", "expires_on": expires_on})
    assert response.status_code == 200, response.text


def test_stale_revoke_confirmation_does_not_revoke_the_replacement(store):
    """An admin confirms revoking grant A after another admin revoked A and
    granted B: the request names A, so it's refused and B stays active."""
    admin = session(ADMIN)
    first = admin.post(GRANTS, json={"email": GUEST, "reason": "first"}).json()["grant"]["id"]
    assert revoke(admin, store).status_code == 200
    second = admin.post(GRANTS, json={"email": GUEST, "reason": "second"}).json()["grant"]["id"]
    stale = admin.post(revoke_url(GUEST), json={"grant_id": first})
    assert stale.status_code == 409
    assert "Reload" in stale.json()["detail"]
    assert current_grant_id(store) == second
    assert [g.status() for g in store._grants if g.id == second] == ["active"]
    assert admin.post(revoke_url(GUEST), json={"grant_id": second}).status_code == 200


# ---------------------------------------------------------------------------
# Refresh can't stall auth
# ---------------------------------------------------------------------------


def _slow_failing_read(store: FakeUserStore, delay: float = 6.0):
    calls = []

    async def read(at=None):
        calls.append(time.monotonic())
        await asyncio.sleep(delay)
        raise RuntimeError("store too slow")

    store.list_active_external_grants = read
    return calls


def test_slow_failing_read_bounds_waiters_and_backs_off_from_the_failure(store, monkeypatch):
    """A read that would take 6s then fail is cut off at the deadline; queued
    verifications wait about that long, not 6s; there's exactly one read
    until EXTERNAL_GRANTS_RETRY_SECONDS after the failure."""
    monkeypatch.setattr(settings, "external_grants_refresh_timeout_seconds", 0.2)
    grant(store)
    calls = _slow_failing_read(store)
    clock = [1000.0]
    monkeypatch.setattr(auth_module, "_monotonic", lambda: clock[0])

    async def scenario():
        started = time.monotonic()
        results = await asyncio.gather(*[auth_module._verify_session(_guest_token()) for _ in range(5)])
        return time.monotonic() - started, results

    put(GUEST, "viewer")
    elapsed, results = asyncio.run(scenario())
    assert elapsed < 2.0
    assert len(calls) == 1
    assert all(user is None and reason == "invalid" for user, reason in results)  # DB grant refused
    clock[0] += auth_module.EXTERNAL_GRANTS_RETRY_SECONDS - 0.1
    asyncio.run(auth_module._verify_session(_guest_token()))
    assert len(calls) == 1  # still backing off, measured from the failure
    clock[0] += 0.1
    asyncio.run(auth_module._verify_session(_guest_token()))
    assert len(calls) == 2


def test_backoff_is_measured_from_the_failure_not_the_start(store, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(auth_module, "_monotonic", lambda: clock[0])

    async def read(at=None):
        clock[0] += 6.0  # the read takes 6s (fake clock) and then fails
        raise RuntimeError("down")

    store.list_active_external_grants = read
    asyncio.run(refresh_external_grants())
    assert auth_module._external_grants_next_attempt == 1006.0 + auth_module.EXTERNAL_GRANTS_RETRY_SECONDS


def _guest_token(email: str = GUEST) -> str:
    return create_session_token(AuthenticatedUser(email=email, name="Guest", domain=email.split("@")[1]))


def test_domain_and_malformed_sessions_never_wait_on_a_slow_refresh(store, monkeypatch):
    monkeypatch.setattr(settings, "external_grants_refresh_timeout_seconds", 5.0)
    grant(store)
    read = _StalledRead(store)
    calls = read.calls

    async def scenario():
        read.bind()
        slow = asyncio.create_task(auth_module._verify_session(_guest_token()))
        await asyncio.wait_for(read.started.wait(), timeout=2)
        assert len(calls) == 1 and not slow.done()  # the grants read is in flight
        started = time.monotonic()
        domain_user = await auth_module._verify_session(_guest_token(VIEWER))
        malformed = await auth_module._verify_session("not-a-token")
        forged = await auth_module._verify_session(_guest_token() + "x")
        elapsed = time.monotonic() - started
        slow.cancel()
        return elapsed, domain_user, malformed, forged

    put(GUEST, "viewer")
    elapsed, domain_user, malformed, forged = asyncio.run(scenario())
    assert elapsed < 0.5
    assert domain_user[0] is not None and domain_user[0].email == VIEWER
    assert malformed == (None, "invalid") and forged == (None, "invalid")
    assert len(calls) == 1


def test_warm_cache_expiring_during_an_outage_refuses_db_grants_only(store, monkeypatch):
    monkeypatch.setattr(settings, "additional_allowed_emails", ENV_GUEST)
    clock = [1000.0]
    monkeypatch.setattr(auth_module, "_monotonic", lambda: clock[0])
    grant(store)
    asyncio.run(refresh_external_grants())
    assert is_email_allowed(GUEST, provider="google")[0]

    async def outage(at=None):
        raise RuntimeError("grants table unreachable")

    store.list_active_external_grants = outage  # only the grants read fails
    clock[0] += auth_module.EXTERNAL_GRANTS_TTL_SECONDS
    asyncio.run(auth_module.refresh_external_grants_for(GUEST, "google"))
    assert not is_email_allowed(GUEST, provider="google")[0]
    assert is_email_allowed(ENV_GUEST, provider="google")[0]
    assert is_email_allowed(VIEWER, provider="google")[0]
    put(GUEST, "viewer")
    put(ENV_GUEST, "viewer")
    assert asyncio.run(auth_module._verify_session(_guest_token()))[0] is None
    assert asyncio.run(auth_module._verify_session(_guest_token(ENV_GUEST)))[0] is not None


def test_refresh_is_skipped_when_grants_cannot_decide(store, monkeypatch):
    monkeypatch.setattr(settings, "additional_allowed_emails", ENV_GUEST)
    calls = []

    async def read(at=None):
        calls.append(1)
        return []

    store.list_active_external_grants = read
    for email in (VIEWER, ENV_GUEST, "not-an-email", ""):
        asyncio.run(auth_module.refresh_external_grants_for(email, "google"))
    for provider in ("saml", "keycloak", None, "dev"):  # dev login is off here
        asyncio.run(auth_module.refresh_external_grants_for(GUEST, provider))
    assert calls == []
    asyncio.run(auth_module.refresh_external_grants_for(GUEST, "google"))
    assert calls == [1]


def test_sso_sign_in_outside_the_domains_never_waits_for_grants(store, monkeypatch):
    """Cold cache and a slow store: an outside-domain SAML or Keycloak identity
    is refused at once (grants can't admit it), with no grants read."""
    monkeypatch.setattr(settings, "external_grants_refresh_timeout_seconds", 5.0)
    grant(store)
    calls = _slow_failing_read(store, delay=4.0)
    monkeypatch.setattr(settings, "keycloak_client_id", "test-client")
    monkeypatch.setattr(settings, "keycloak_allowed_roles", "")
    monkeypatch.setattr(settings, "saml_enabled", True)
    monkeypatch.setattr(settings, "saml_allowed_groups", "")
    started = time.monotonic()
    keycloak = oauth_login("keycloak", GUEST)
    assertion = make_mock_saml_response(email=GUEST, name="Guest", groups=[])
    saml = TestClient(app).post("/auth/saml/acs", data={"SAMLResponse": assertion})
    assert time.monotonic() - started < 2.0
    assert keycloak.status_code == 403 and saml.status_code == 403
    assert calls == []


class _StalledRead:
    """A fake grants read that announces it started (it now "owns its
    connection") and then never receives data: it waits on an event nobody
    sets, recording whether it was cancelled. Optionally answers later calls."""

    def __init__(self, store: FakeUserStore, *, then=None):
        self.calls = []
        self.cancelled = 0
        self.then = then
        self.started = None
        store.list_active_external_grants = self.read

    def bind(self):
        """Create the events on the running loop (call inside it)."""
        self.started = asyncio.Event()

    async def read(self, at=None):
        self.calls.append(1)
        if self.then is not None and len(self.calls) > 1:
            return await self.then(at)
        self.started.set()
        try:
            await asyncio.Event().wait()  # no data ever arrives
        except asyncio.CancelledError:
            self.cancelled += 1
            raise


def test_stalled_read_leaves_waiters_bounded_and_shutdown_completes(store, monkeypatch):
    """Waiters give up at the refresh deadline and refuse the grant; app
    shutdown cancels the stalled read and returns promptly."""
    monkeypatch.setattr(settings, "external_grants_refresh_timeout_seconds", 0.2)
    monkeypatch.setattr(settings, "external_grants_read_timeout_seconds", 60.0)
    grant(store)
    read = _StalledRead(store)

    async def scenario():
        read.bind()
        loop = asyncio.get_running_loop()
        waiter = asyncio.create_task(auth_module.refresh_external_grants_for(GUEST, "google"))
        await asyncio.wait_for(read.started.wait(), timeout=2)
        started = time.monotonic()
        await asyncio.wait_for(waiter, timeout=2)
        assert time.monotonic() - started < 0.5
        assert not is_email_allowed(GUEST, provider="google")[0]  # fail closed
        task = auth_module._external_grants_tasks[loop][0]
        assert not task.done()  # the read is still stuck
        # A request still waiting when shutdown starts fails closed, quietly.
        monkeypatch.setattr(settings, "external_grants_refresh_timeout_seconds", 30.0)
        monkeypatch.setattr(auth_module, "_external_grants_next_attempt", 0.0)  # past the backoff
        late = asyncio.create_task(auth_module.refresh_external_grants())
        await asyncio.sleep(0)  # one scheduling step: refresh has no await before it waits on the read
        assert not late.done()
        started = time.monotonic()
        await asyncio.wait_for(auth_module.shutdown_external_grants(), timeout=2)
        assert time.monotonic() - started < 1.0
        assert task.done() and read.cancelled == 1
        assert loop not in auth_module._external_grants_tasks
        await asyncio.wait_for(late, timeout=1)  # returned, didn't raise CancelledError
        assert not is_email_allowed(GUEST, provider="google")[0]

        # Cancelling a waiter itself still propagates.
        monkeypatch.setattr(auth_module, "_external_grants_next_attempt", 0.0)
        read.started.clear()
        waiting = asyncio.create_task(auth_module.refresh_external_grants())
        await asyncio.wait_for(read.started.wait(), timeout=2)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        await auth_module.shutdown_external_grants()

    asyncio.run(scenario())


def test_hard_deadline_frees_the_single_flight_slot(store, monkeypatch):
    """A stalled read is cancelled at EXTERNAL_GRANTS_READ_TIMEOUT_SECONDS;
    after the backoff a new read runs and the grant is honored again."""
    monkeypatch.setattr(settings, "external_grants_refresh_timeout_seconds", 0.1)
    monkeypatch.setattr(settings, "external_grants_read_timeout_seconds", 0.3)
    clock = [1000.0]
    monkeypatch.setattr(auth_module, "_monotonic", lambda: clock[0])
    grant(store)
    read = _StalledRead(store, then=store.list_active_external_grants)

    async def scenario():
        read.bind()
        loop = asyncio.get_running_loop()
        await auth_module.refresh_external_grants_for(GUEST, "google")
        assert not is_email_allowed(GUEST, provider="google")[0]
        task = auth_module._external_grants_tasks[loop][0]
        await asyncio.wait_for(asyncio.shield(task), timeout=2)  # ends at the hard deadline
        assert read.cancelled == 1 and not task.cancelled()
        # Still backing off: no new read yet.
        await auth_module.refresh_external_grants_for(GUEST, "google")
        assert len(read.calls) == 1
        clock[0] += auth_module.EXTERNAL_GRANTS_RETRY_SECONDS
        await auth_module.refresh_external_grants_for(GUEST, "google")
        assert len(read.calls) == 2
        assert is_email_allowed(GUEST, provider="google")[0]

    asyncio.run(scenario())


def test_single_flight_is_per_event_loop(store, monkeypatch):
    """A read in flight on one loop is neither replaced nor awaited by
    another loop, which runs its own."""
    import threading

    monkeypatch.setattr(settings, "external_grants_refresh_timeout_seconds", 0.1)
    monkeypatch.setattr(settings, "external_grants_read_timeout_seconds", 60.0)
    clock = [1000.0]
    monkeypatch.setattr(auth_module, "_monotonic", lambda: clock[0])
    grant(store)
    calls = []

    async def stalled(at=None):
        calls.append(asyncio.get_running_loop())
        await asyncio.Event().wait()

    store.list_active_external_grants = stalled
    other = asyncio.new_event_loop()
    thread = threading.Thread(target=other.run_forever, daemon=True)
    thread.start()
    try:
        asyncio.run_coroutine_threadsafe(
            auth_module.refresh_external_grants_for(GUEST, "google"), other,
        ).result(timeout=2)
        other_task = auth_module._external_grants_tasks[other][0]
        assert not other_task.done()
        clock[0] += auth_module.EXTERNAL_GRANTS_RETRY_SECONDS

        async def here():
            loop = asyncio.get_running_loop()
            await auth_module.refresh_external_grants_for(GUEST, "google")
            assert auth_module._external_grants_tasks[loop][0] is not other_task
            assert auth_module._external_grants_tasks[other][0] is other_task and not other_task.done()
            await auth_module.shutdown_external_grants()

        asyncio.run(here())
        assert len(calls) == 2 and calls[0] is other and calls[1] is not other
    finally:
        asyncio.run_coroutine_threadsafe(auth_module.shutdown_external_grants(), other).result(timeout=2)
        other.call_soon_threadsafe(other.stop)
        thread.join(timeout=2)
        other.close()


def test_failed_read_task_exception_is_retrieved(caplog):
    async def scenario():
        async def boom():
            raise RuntimeError("unexpected")

        task = asyncio.get_running_loop().create_task(boom())
        task.add_done_callback(auth_module._retrieve_task_exception)
        await asyncio.wait([task])
        await asyncio.sleep(0)  # let the done-callback run

    with caplog.at_level(logging.WARNING, logger="src.auth"):
        asyncio.run(scenario())
    assert "External access grants read failed: RuntimeError" in caplog.text


def test_stalled_mysql_read_never_touches_the_shared_pool(store, monkeypatch):
    """Real MySQL: the grants read runs on its own connection. With a
    one-connection shared pool and a read that never answers (SELECT SLEEP
    without the time-limit hint), an unrelated pool acquisition proceeds
    immediately; waiters fail closed in time; the hard deadline cancels the
    read and frees the slot; shutdown with a stalled read completes; the pool
    still has its connection; and the real query then reads the grant."""
    import aiomysql

    from src.pipeline import user_store as user_store_module
    from src.pipeline.run_store import RunStore
    from tests.test_user_store_contract import _mysql_unavailable

    monkeypatch.setattr(settings, "mysql_pool_minsize", 1)
    monkeypatch.setattr(settings, "mysql_pool_maxsize", 1)
    monkeypatch.setattr(settings, "external_grants_refresh_timeout_seconds", 0.2)
    monkeypatch.setattr(settings, "external_grants_read_timeout_seconds", 1.0)
    clock = [1000.0]
    monkeypatch.setattr(auth_module, "_monotonic", lambda: clock[0])
    real_sql = user_store_module._ACTIVE_GRANTS_SQL
    monkeypatch.setattr(user_store_module, "_ACTIVE_GRANTS_SQL", "SELECT SLEEP(30), %s /* {max_ms} */")
    connected = []
    real_connect = aiomysql.connect

    async def watched_connect(*args, **kwargs):
        conn = await real_connect(*args, **kwargs)
        connected[-1].set()
        return conn

    monkeypatch.setattr(aiomysql, "connect", watched_connect)

    async def scenario():
        try:
            run_store = await RunStore.create()
        except Exception as exc:
            if not _mysql_unavailable(exc):
                raise
            pytest.skip(f"MySQL not reachable: {exc}")
        pool = run_store._pool
        monkeypatch.setattr(auth_module, "_mysql_user_store", run_store)
        loop = asyncio.get_running_loop()
        try:
            async with pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("DELETE FROM external_access_grants WHERE email = %s", (GUEST,))
            await run_store.add_external_grant(GUEST, granted_by=ADMIN, reason="dedicated connection")

            connected.append(asyncio.Event())
            waiter = asyncio.create_task(auth_module.refresh_external_grants_for(GUEST, "google"))
            await asyncio.wait_for(connected[-1].wait(), timeout=5)  # the read owns its connection
            task = auth_module._external_grants_tasks[loop][0]

            started = time.monotonic()
            async with pool.acquire() as conn:  # the only pooled connection is free
                async with conn.cursor() as cur:
                    await cur.execute("SELECT 1")
                    assert (await cur.fetchone())[0] == 1
            assert time.monotonic() - started < 0.5
            assert not task.done()

            await asyncio.wait_for(waiter, timeout=2)
            assert not is_email_allowed(GUEST, provider="google")[0]  # fail closed
            await asyncio.wait_for(asyncio.shield(task), timeout=5)  # hard deadline
            assert pool.size == 1 and pool.freesize == 1

            # Shutdown with a read stalled on its own connection.
            clock[0] += auth_module.EXTERNAL_GRANTS_RETRY_SECONDS
            connected.append(asyncio.Event())
            waiter = asyncio.create_task(auth_module.refresh_external_grants_for(GUEST, "google"))
            await asyncio.wait_for(connected[-1].wait(), timeout=5)
            started = time.monotonic()
            await asyncio.wait_for(auth_module.shutdown_external_grants(), timeout=3)
            assert time.monotonic() - started < 2.0
            await asyncio.wait_for(waiter, timeout=2)
            assert pool.size == 1 and pool.freesize == 1

            # The real query (with its MAX_EXECUTION_TIME hint) reads the grant.
            user_store_module._ACTIVE_GRANTS_SQL = real_sql
            clock[0] += auth_module.EXTERNAL_GRANTS_RETRY_SECONDS
            connected.append(asyncio.Event())
            await auth_module.refresh_external_grants_for(GUEST, "google")
            assert is_email_allowed(GUEST, provider="google")[0]
        finally:
            user_store_module._ACTIVE_GRANTS_SQL = real_sql
            async with pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("DELETE FROM external_access_grants WHERE email = %s", (GUEST,))
            await asyncio.wait_for(run_store.close(), timeout=5)

    asyncio.run(scenario())


def test_grant_read_tls_against_real_mysql(store, monkeypatch):
    """Real MySQL with TLS (opt-in: ACGC_TEST_MYSQL_SSL_CA names the server's
    CA bundle). The production MYSQL_SSL_CA context is applied to the
    dedicated grants-read connection (here it refuses a server certificate
    that strict verification rejects: fail closed). With the CA trusted and
    only strict mode / the hostname check relaxed (test-only), the read goes
    over a TLSRequiredConnection whose session reports an Ssl_cipher."""
    import os
    import ssl

    from src import mysql_tls
    from src.pipeline.run_store import RunStore, _mysql_connection_kwargs
    from tests.test_user_store_contract import _mysql_unavailable

    ca = os.environ.get("ACGC_TEST_MYSQL_SSL_CA", "")
    if not ca:
        pytest.skip("set ACGC_TEST_MYSQL_SSL_CA to the MySQL server's CA bundle")
    monkeypatch.setattr(settings, "mysql_ssl_ca", "")

    async def scenario():
        try:
            setup = await RunStore.create()  # plaintext pool, only to seed a grant
        except Exception as exc:
            if not _mysql_unavailable(exc):
                raise
            pytest.skip(f"MySQL not reachable: {exc}")
        base = _mysql_connection_kwargs()
        try:
            async with setup._pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("DELETE FROM external_access_grants WHERE email = %s", (GUEST,))
            await setup.add_external_grant(GUEST, granted_by=ADMIN, reason="tls check")

            # 1. The production context (CERT_REQUIRED, hostname, strict): refused, nothing read.
            verifying = RunStore(None, {**base, **mysql_tls.mysql_tls_kwargs(ca)})
            with pytest.raises(Exception) as excinfo:
                await verifying.list_active_external_grants()
            chain, cause = [], excinfo.value
            while cause is not None:
                chain.append(cause)
                cause = cause.__cause__ or cause.__context__
            assert any(isinstance(c, ssl.SSLCertVerificationError) for c in chain)

            # 2. Test-only relaxed context: TLS really is in effect on the dedicated connection.
            relaxed = ssl.create_default_context(cafile=ca)
            relaxed.check_hostname = False
            relaxed.verify_flags &= ~ssl.VERIFY_X509_STRICT
            seen = {}
            real_connect = mysql_tls.connect_mysql

            async def inspecting_connect(**kwargs):
                conn = await real_connect(**kwargs)
                seen["class"] = type(conn)
                seen["encrypted"] = mysql_tls.connection_is_encrypted(conn)
                async with conn.cursor() as cur:
                    await cur.execute("SHOW SESSION STATUS LIKE 'Ssl_cipher'")
                    seen["cipher"] = (await cur.fetchone())[1]
                return conn

            monkeypatch.setattr(mysql_tls, "connect_mysql", inspecting_connect)
            tls_store = RunStore(None, {**base, "ssl": relaxed})
            grants = await tls_store.list_active_external_grants()
            assert GUEST in [g.email for g in grants]
            assert seen["class"] is mysql_tls.TLSRequiredConnection
            assert seen["encrypted"] and seen["cipher"]
        finally:
            async with setup._pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("DELETE FROM external_access_grants WHERE email = %s", (GUEST,))
            await setup.close()

    asyncio.run(scenario())
