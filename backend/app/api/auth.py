"""
Authentication API routes: login, logout, me.

These routes are always public (the auth middleware skips /api/auth/*).
"""

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from app.core import auth

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str = ""
    password: str = ""


@router.post("/login")
async def login(body: LoginRequest, request: Request, response: Response):
    """Verify credentials and set an HTTP-only session cookie on success."""
    if not auth.is_auth_enabled():
        # Auth disabled — nothing to log in to.
        return {"ok": True, "username": body.username}

    # Brute-force guard (in-memory, per IP). Applied even on success so a
    # blocked IP cannot bypass the limit by submitting correct credentials.
    ip = request.client.host if request.client else "unknown"
    if auth.login_is_blocked(ip):
        raise HTTPException(status_code=429, detail="Too many login attempts. Try again later.")

    if not auth.authenticate(body.username, body.password):
        auth.record_login_failure(ip)
        raise HTTPException(status_code=401, detail="Invalid credentials")

    auth.record_login_success(ip)
    auth.set_session_cookie(response, body.username)
    return {"ok": True, "username": body.username}


@router.post("/logout")
async def logout(request: Request, response: Response):
    # Stateless tokens can't be revoked server-side, but we add the presented
    # token to an in-memory denylist so it stops working immediately (until its
    # own expiry). This makes logout effective even if the cookie value leaks.
    token = request.cookies.get(auth.COOKIE_NAME)
    if token:
        auth.revoke_token(token)
    auth.clear_session_cookie(response)
    return {"ok": True}


@router.get("/me")
async def me(request: Request):
    if not auth.is_auth_enabled():
        # Auth disabled → everyone is effectively authenticated.
        return {"authenticated": True, "username": None}
    try:
        user = auth.get_current_user(request)
    except HTTPException:
        return {"authenticated": False, "username": None}
    return {"authenticated": True, "username": user}
