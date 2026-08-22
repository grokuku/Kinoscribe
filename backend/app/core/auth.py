"""
Session authentication via HTTP-only signed cookies (HMAC-SHA256).

Stateless — there is no user table. A cookie carries a signed payload
{u, exp}. We authenticate via cookies rather than Authorization headers
because EventSource (SSE) and <img>/<video> tags cannot send headers.
"""

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from typing import Optional

from fastapi import HTTPException, Request
from starlette.responses import Response

from app.core.config import settings

logger = logging.getLogger(__name__)

COOKIE_NAME = "kinoscribe_session"

# Lazily generated password when none is configured (logged once).
_generated_password: Optional[str] = None


def is_auth_enabled() -> bool:
    """Whether the auth middleware should protect the API."""
    return settings.auth_enabled


# ─── Signing ───────────────────────────────────────────────────────────────

def _sign(payload: dict, secret: Optional[str] = None) -> str:
    """Sign a payload dict with HMAC-SHA256 and return a compact token."""
    secret = secret or settings.secret_key
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    encoded = base64.urlsafe_b64encode(body.encode("utf-8")).decode("ascii").rstrip("=")
    mac = hmac.new(secret.encode("utf-8"), encoded.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{encoded}.{mac}"


def _verify(token: str, secret: Optional[str] = None) -> Optional[dict]:
    """Verify a token's signature and expiry. Returns payload or None."""
    secret = secret or settings.secret_key
    try:
        encoded, mac = token.rsplit(".", 1)
    except (ValueError, AttributeError):
        return None
    expected = hmac.new(
        secret.encode("utf-8"), encoded.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(mac, expected):
        return None
    try:
        padding = "=" * (-len(encoded) % 4)
        body = base64.urlsafe_b64decode(encoded + padding).decode("utf-8")
        payload = json.loads(body)
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    exp = payload.get("exp", 0)
    if isinstance(exp, (int, float)) and exp < time.time():
        return None
    return payload


# ─── Session cookie helpers ────────────────────────────────────────────────

def create_session_cookie(username: str) -> str:
    """Build a signed session token (cookie value) for a username."""
    payload = {
        "u": username,
        "exp": int(time.time()) + settings.auth_session_ttl,
    }
    return _sign(payload)


def set_session_cookie(response: Response, username: str) -> None:
    """Attach an HTTP-only, same-site session cookie to a response."""
    token = create_session_cookie(username)
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=settings.auth_session_ttl,
        httponly=True,
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    """Expire/delete the session cookie."""
    response.delete_cookie(key=COOKIE_NAME, path="/")


def get_current_user(request: Request) -> str:
    """Return the authenticated username from the signed cookie, or raise 401."""
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    payload = _verify(token)
    if not payload or not payload.get("u"):
        raise HTTPException(status_code=401, detail="Invalid or expired session")
    return payload["u"]


# ─── Credential checking ───────────────────────────────────────────────────

def _effective_password() -> str:
    """Return the configured password, generating (and logging) one if empty."""
    global _generated_password
    if settings.auth_password:
        return settings.auth_password
    if _generated_password is None:
        _generated_password = secrets.token_urlsafe(24)
        logger.warning(
            "AUTH_PASSWORD not set — generated a random password. "
            "Set AUTH_USERNAME / AUTH_PASSWORD (or AUTH_PASSWORD_HASH) to control login. "
            "Generated credentials -> user: %s, password: %s",
            settings.auth_username,
            _generated_password,
        )
    return _generated_password


def authenticate(username: str, password: str) -> bool:
    """Verify credentials against AUTH_PASSWORD_HASH or AUTH_PASSWORD.

    Uses constant-time comparison for both.
    """
    if not hmac.compare_digest(username, settings.auth_username):
        return False

    if settings.auth_password_hash:
        # AUTH_PASSWORD_HASH is the sha256 hex digest of the plaintext password.
        provided = hashlib.sha256(password.encode("utf-8")).hexdigest()
        return hmac.compare_digest(provided, settings.auth_password_hash)

    expected = _effective_password()
    return hmac.compare_digest(password, expected)
