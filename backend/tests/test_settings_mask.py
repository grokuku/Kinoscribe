"""
Settings masking tests — sensitive keys are masked on GET and preserved on update.
"""

import pytest

from app.models.database import Setting
from app.services.settings_service import settings_service


async def _seed(session, key, value, input_type="password", category="llm"):
    s = Setting(key=key, value=value, description="", input_type=input_type, category=category)
    session.add(s)
    await session.commit()


async def test_get_masks_sensitive_keys(async_client, async_session):
    await _seed(async_session, "openai_api_key", "sk-very-secret")
    await _seed(async_session, "tmdb_api_key", "tmdb-secret")
    await _seed(async_session, "provider", "openai")

    r = await async_client.get("/api/settings/")
    assert r.status_code == 200
    by_key = {s["key"]: s["value"] for s in r.json()}

    assert by_key["openai_api_key"] == settings_service.SENSITIVE_MASK
    assert by_key["tmdb_api_key"] == settings_service.SENSITIVE_MASK
    # Non-sensitive keys are unchanged.
    assert by_key["provider"] == "openai"

    # Stored values are untouched.
    s = await async_session.get(Setting, "openai_api_key")
    assert s.value == "sk-very-secret"


async def test_get_leaves_empty_sensitive_alone(async_client, async_session):
    await _seed(async_session, "openai_api_key", "")
    r = await async_client.get("/api/settings/")
    by_key = {s["key"]: s["value"] for s in r.json()}
    assert by_key["openai_api_key"] == ""


@pytest.mark.parametrize("masked_value", ["", settings_service.SENSITIVE_MASK, "********"])
async def test_update_preserves_stored_when_masked(async_client, async_session, masked_value):
    await _seed(async_session, "openai_api_key", "real-secret-value")

    r = await async_client.put(
        "/api/settings/", json={"updates": {"openai_api_key": masked_value}}
    )
    assert r.status_code == 200

    s = await async_session.get(Setting, "openai_api_key")
    assert s.value == "real-secret-value"


async def test_update_sets_real_value(async_client, async_session):
    await _seed(async_session, "openai_api_key", "old-value")

    r = await async_client.put(
        "/api/settings/", json={"updates": {"openai_api_key": "new-real-key"}}
    )
    assert r.status_code == 200

    s = await async_session.get(Setting, "openai_api_key")
    assert s.value == "new-real-key"
