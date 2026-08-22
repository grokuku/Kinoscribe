"""
Auth tests — session cookie protection and login/logout flow.

conftest disables auth by default; each test here re-enables it via the
`enable_auth` fixture (except the "public when disabled" tests).
"""

import hashlib

import pytest

from app.core.config import settings
from app.core import auth


@pytest.fixture(autouse=True)
def _reset_auth_state():
    """Start each test from a clean limiter / denylist (module-level state)."""
    auth.reset_login_limiter()
    auth.reset_session_store()
    yield
    auth.reset_login_limiter()
    auth.reset_session_store()


@pytest.fixture
def enable_auth(monkeypatch):
    """Enable auth enforcement and set fixed credentials for the test."""
    monkeypatch.setattr(auth, "is_auth_enabled", lambda: True)
    monkeypatch.setattr(settings, "auth_username", "admin")
    monkeypatch.setattr(settings, "auth_password", "secret-password")
    monkeypatch.setattr(settings, "auth_password_hash", "")
    yield


async def test_requires_auth_without_cookie(async_client, enable_auth):
    r = await async_client.get("/api/films/")
    assert r.status_code == 401


async def test_login_ok_then_access(async_client, enable_auth):
    r = await async_client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "secret-password"},
    )
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert auth.COOKIE_NAME in r.cookies

    # httpx keeps the cookie jar — subsequent requests are authenticated.
    r2 = await async_client.get("/api/films/")
    assert r2.status_code == 200


async def test_login_wrong_password(async_client, enable_auth):
    r = await async_client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "wrong-password"},
    )
    assert r.status_code == 401


async def test_login_wrong_username(async_client, enable_auth):
    r = await async_client.post(
        "/api/auth/login",
        json={"username": "attacker", "password": "secret-password"},
    )
    assert r.status_code == 401


async def test_logout_clears_cookie(async_client, enable_auth):
    r = await async_client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "secret-password"},
    )
    assert r.status_code == 200

    r2 = await async_client.post("/api/auth/logout")
    assert r2.status_code == 200

    r3 = await async_client.get("/api/films/")
    assert r3.status_code == 401


async def test_media_and_sse_protected(async_client, enable_auth):
    # No cookie → 401 on media and SSE endpoints too.
    for path in ["/api/films/abc/video-stream", "/api/films/abc/poster", "/api/tasks/events"]:
        r = await async_client.get(path)
        assert r.status_code == 401, f"expected 401 for {path}"


async def test_auth_routes_are_public(async_client, enable_auth):
    # /api/auth/* must remain reachable without a cookie.
    r = await async_client.get("/api/auth/me")
    assert r.status_code == 200
    assert r.json()["authenticated"] is False


async def test_me_authenticated_with_cookie(async_client, enable_auth):
    r = await async_client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "secret-password"},
    )
    assert r.status_code == 200
    r2 = await async_client.get("/api/auth/me")
    assert r2.status_code == 200
    assert r2.json()["authenticated"] is True
    assert r2.json()["username"] == "admin"


# ─── Auth disabled (public) ────────────────────────────────────────────────

async def test_public_when_auth_disabled(async_client):
    # conftest keeps auth disabled → API is freely reachable.
    r = await async_client.get("/api/films/")
    assert r.status_code == 200


async def test_login_public_when_auth_disabled(async_client):
    r = await async_client.post(
        "/api/auth/login",
        json={"username": "whatever", "password": "whatever"},
    )
    assert r.status_code == 200
    assert r.json()["ok"] is True


# ─── Credential helpers ────────────────────────────────────────────────────

def test_password_hash_takes_precedence(monkeypatch):
    monkeypatch.setattr(settings, "auth_username", "admin")
    monkeypatch.setattr(settings, "auth_password", "plain")
    monkeypatch.setattr(
        settings,
        "auth_password_hash",
        hashlib.sha256(b"hashed-pw").hexdigest(),
    )
    assert auth.authenticate("admin", "hashed-pw") is True
    assert auth.authenticate("admin", "plain") is False


# ─── Cookie Secure flag ───────────────────────────────────────────────────

async def test_cookie_not_secure_by_default(async_client, enable_auth):
    r = await async_client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "secret-password"},
    )
    set_cookie = r.headers.get("set-cookie", "").lower()
    assert "secure" not in set_cookie
    assert "httponly" in set_cookie
    assert "samesite=lax" in set_cookie


async def test_cookie_secure_when_enabled(async_client, enable_auth, monkeypatch):
    monkeypatch.setattr(settings, "auth_cookie_secure", True)
    r = await async_client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "secret-password"},
    )
    set_cookie = r.headers.get("set-cookie", "").lower()
    assert "secure" in set_cookie
    assert "httponly" in set_cookie
    assert "samesite=lax" in set_cookie


# ─── Login rate limiting ──────────────────────────────────────────────────

async def test_login_rate_limited_after_repeated_failures(async_client, enable_auth):
    # Under the limit: each wrong attempt is a clean 401.
    for _ in range(auth.LOGIN_MAX_FAILURES):
        r = await async_client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "wrong"},
        )
        assert r.status_code == 401

    # Once the limit is reached the IP is blocked: even correct creds → 429.
    r = await async_client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "secret-password"},
    )
    assert r.status_code == 429

    # A further wrong attempt is also blocked.
    r = await async_client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "wrong"},
    )
    assert r.status_code == 429

    # After the block window passes, login works again (simulate block expiry).
    auth._login_blocked_until = {}
    r = await async_client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "secret-password"},
    )
    assert r.status_code == 200


async def test_login_success_resets_failures(async_client, enable_auth):
    # Four failures (< limit) don't block; a correct login then succeeds and
    # clears the failure history.
    for _ in range(4):
        r = await async_client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "wrong"},
        )
        assert r.status_code == 401

    r = await async_client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "secret-password"},
    )
    assert r.status_code == 200
    assert auth._login_failures == {}


# ─── Logout revocation (in-memory denylist) ───────────────────────────────

async def test_logout_revokes_token(async_client, enable_auth):
    r = await async_client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "secret-password"},
    )
    assert r.status_code == 200
    token = r.cookies[auth.COOKIE_NAME]
    assert token

    # Normal logout clears the cookie.
    await async_client.post("/api/auth/logout")

    # Replaying the old cookie value must now be rejected (revoked), not just
    # cleared. Use a fresh client so httpx's cookie jar doesn't interfere.
    from httpx import AsyncClient, ASGITransport
    from app.main import app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as fresh:
        r3 = await fresh.get(
            "/api/films/",
            headers={"Cookie": f"{auth.COOKIE_NAME}={token}"},
        )
        assert r3.status_code == 401


async def test_revoked_token_rejected_by_me(async_client, enable_auth):
    r = await async_client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "secret-password"},
    )
    token = r.cookies[auth.COOKIE_NAME]
    await async_client.post("/api/auth/logout")
    assert auth.is_token_revoked(token) is True

    from httpx import AsyncClient, ASGITransport
    from app.main import app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as fresh:
        r = await fresh.get(
            "/api/auth/me",
            headers={"Cookie": f"{auth.COOKIE_NAME}={token}"},
        )
        assert r.status_code == 200
        assert r.json()["authenticated"] is False
