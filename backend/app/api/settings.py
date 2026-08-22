"""
Settings API routes: read, update, test connections.
Supports both legacy Ollama and new OpenAI-compatible providers.
"""

from typing import List

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_session
from app.core.logging import get_logger
from app.models.schemas import OpenAIModelsRequest, SettingOut, SettingsUpdate
from app.services.settings_service import settings_service

logger = get_logger(__name__)
router = APIRouter(prefix="/settings", tags=["settings"])


@router.get("/", response_model=List[SettingOut])
async def list_settings(
    session: AsyncSession = Depends(get_session),
):
    """Get all application settings."""
    await settings_service.seed_if_empty(session)
    return await settings_service.get_all_masked(session)


@router.put("/", response_model=List[SettingOut])
async def update_settings(
    body: SettingsUpdate,
    session: AsyncSession = Depends(get_session),
):
    """Bulk update settings with validation."""
    try:
        updated = await settings_service.update(session, body.updates)
        logger.info("Settings updated", keys=list(body.updates.keys()))
        return updated
    except ValueError as e:
        raise HTTPException(422, str(e))



@router.post("/test-openai")
async def test_openai(session: AsyncSession = Depends(get_session)):
    """Test connectivity to the configured OpenAI-compatible API."""
    from app.core.runtime_settings import get_network_allow_private
    from app.core.net_safety import assert_safe_destination

    base_url = await settings_service.get_async("openai_base_url") or "https://api.openai.com/v1"
    allow_private = await get_network_allow_private(session=session)
    try:
        assert_safe_destination(base_url, allow_private=allow_private)
    except ValueError as e:
        return {"ok": False, "error": str(e)}

    result = await settings_service.test_openai_connection()
    if result["ok"]:
        logger.info("OpenAI connection OK", models_count=len(result.get("models", [])))
    else:
        logger.warning("OpenAI connection failed", error=result.get("error"))
    return result


@router.post("/openai-models")
async def list_openai_models(
    body: OpenAIModelsRequest,
    session: AsyncSession = Depends(get_session),
):
    """Fetch the list of available models from an OpenAI-compatible API.

    The api_key is optional: if empty (or masked), the key stored in the DB is
    used. Sending it in the POST body (not the query string) keeps it out of
    access logs.
    """
    from app.core.runtime_settings import get_network_allow_private
    from app.core.net_safety import assert_safe_destination

    # SSRF: refuse private/internal base URLs unless explicitly allowed.
    allow_private = await get_network_allow_private(session=session)
    try:
        assert_safe_destination(
            body.base_url,
            allow_private=allow_private,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))

    result = await settings_service.test_openai_connection(
        base_url=body.base_url,
        api_key=(body.api_key or None if body.api_key != settings_service.SENSITIVE_MASK else None),
    )
    if result["ok"]:
        return {"ok": True, "models": result.get("models", [])}
    return {"ok": False, "models": [], "error": result.get("error", "")}
