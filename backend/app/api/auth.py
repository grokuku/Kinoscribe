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
async def login(body: LoginRequest, response: Response):
    """Verify credentials and set an HTTP-only session cookie on success."""
    if not auth.is_auth_enabled():
        # Auth disabled — nothing to log in to.
        return {"ok": True, "username": body.username}
    if not auth.authenticate(body.username, body.password):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    auth.set_session_cookie(response, body.username)
    return {"ok": True, "username": body.username}


@router.post("/logout")
async def logout(response: Response):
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
