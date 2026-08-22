"""
Auth tests — session cookie protection and login/logout flow.

conftest disables auth by default; each test here re-enables it via the
`enable_auth` fixture (except the "public when disabled" tests).
"""

import hashlib

import pytest

from app.core.config import settings
from app.core import auth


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
