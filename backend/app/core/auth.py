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
        secure=settings.auth_cookie_secure,
    )


def clear_session_cookie(response: Response) -> None:
    """Expire/delete the session cookie."""
    response.delete_cookie(key=COOKIE_NAME, path="/")


# ─── Logout revocation (in-memory denylist) ────────────────────────────────
#
# The session cookie is stateless: there is no server-side session store, so a
# stolen cookie keeps working until its `exp` timestamp. To make logout actually
# invalidate a token we keep a small in-memory denylist keyed by the token value,
# retained only until the token's own expiry. This is deliberately minimal:
#
#   - Per-process memory, not shared across instances (acceptable for a single-
#     node deployment; scale-out would need a shared store like Redis).
#   - Entries self-prune on expiry, so the map stays bounded by active tokens.
#   - After a process restart the denylist is empty again (the tradeoff of a
#     stateless, restart-safe design); the bounded TTL (auth_session_ttl)
#     keeps the exposure window finite.
_revoked_tokens: dict[str, float] = {}


def _prune_revoked(now: float) -> None:
    for token in list(_revoked_tokens):
        if _revoked_tokens[token] < now:
            del _revoked_tokens[token]


def revoke_token(token: str) -> None:
    """Add a session token to the in-memory denylist until its own expiry.

    If the token is invalid/already expired we still record it so a forged
    re-play can't resurrect a session; pruning keeps the map bounded.
    """
    now = time.time()
    payload = _verify(token)
    exp = payload.get("exp", now) if isinstance(payload, dict) else now
    _revoked_tokens[token] = exp
    _prune_revoked(now)


def is_token_revoked(token: str) -> bool:
    """True if a token has been invalidated by logout (and not yet expired)."""
    _prune_revoked(time.time())
    return token in _revoked_tokens


def reset_session_store() -> None:
    """Clear the revocation denylist (test helper / admin reset)."""
    _revoked_tokens.clear()


def get_current_user(request: Request) -> str:
    """Return the authenticated username from the signed cookie, or raise 401."""
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    if is_token_revoked(token):
        raise HTTPException(status_code=401, detail="Session revoked")
    payload = _verify(token)
    if not payload or not payload.get("u"):
        raise HTTPException(status_code=401, detail="Invalid or expired session")
    return payload["u"]


# ─── Login rate limiting (in-memory) ───────────────────────────────────────
#
# A simple brute-force guard for POST /api/auth/login. Per client IP we track a
# sliding window of *failed* attempts; once `LOGIN_MAX_FAILURES` are seen within
# `LOGIN_WINDOW` seconds the IP is blocked for `LOGIN_BLOCK` seconds.
#
# In-memory only (per process), so it does not scale across instances — the
# tradeoff is documented and acceptable for a single-node deployment.
import collections

LOGIN_MAX_FAILURES = 5      # failed attempts allowed in the window
LOGIN_WINDOW = 60           # seconds
LOGIN_BLOCK = 60            # seconds the IP stays blocked once the limit is hit

_login_failures: dict[str, collections.deque] = {}
_login_blocked_until: dict[str, float] = {}


def _prune_login_failures(now: float, ip: str) -> None:
    q = _login_failures.get(ip)
    if not q:
        return
    while q and q[0] < now - LOGIN_WINDOW:
        q.popleft()
    if not q:
        _login_failures.pop(ip, None)


def login_is_blocked(ip: str) -> bool:
    """Whether the given client IP is currently blocked from logging in."""
    now = time.time()
    until = _login_blocked_until.get(ip, 0.0)
    if until > now:
        return True
    if until:
        _login_blocked_until.pop(ip, None)
    _prune_login_failures(now, ip)
    return False


def record_login_failure(ip: str) -> None:
    """Record a failed login attempt for an IP; block it once the limit is hit."""
    now = time.time()
    _prune_login_failures(now, ip)
    q = _login_failures.setdefault(ip, collections.deque())
    q.append(now)
    if len(q) >= LOGIN_MAX_FAILURES:
        _login_blocked_until[ip] = now + LOGIN_BLOCK
        _login_failures.pop(ip, None)  # counter resets once the block lifts


def record_login_success(ip: str) -> None:
    """On a successful login, drop the failure history for that IP."""
    _login_failures.pop(ip, None)
    _login_blocked_until.pop(ip, None)


def reset_login_limiter() -> None:
    """Clear the rate-limiter state (test helper)."""
    _login_failures.clear()
    _login_blocked_until.clear()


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
