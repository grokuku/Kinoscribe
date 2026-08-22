"""
OpenAI models endpoint tests — the api_key is moved out of the query string.

Covers:
  - POST /settings/openai-models accepts JSON body.
  - Empty / masked api_key falls back to the stored DB key.
  - The old GET /settings/openai-models no longer exists (405).
"""

import pytest

from app.models.database import Setting
from app.services.settings_service import settings_service


async def _seed(session, key, value):
    s = Setting(key=key, value=value, description="", input_type="password", category="llm")
    session.add(s)
    await session.commit()


async def test_get_openai_models_no_longer_exists(async_client):
    """The old GET route is gone — a GET to /settings/openai-models must 405."""
    r = await async_client.get("/api/settings/openai-models")
    assert r.status_code == 405


@pytest.mark.parametrize("sent_key,expected_key", [
    ("", None),  # empty → fall back to stored
    (settings_service.SENSITIVE_MASK, None),  # masked → fall back to stored
    ("sk-direct-key", "sk-direct-key"),  # real key forwarded as-is
])
async def test_post_openai_models_key_handling(
    async_client, async_session, monkeypatch, sent_key, expected_key
):
    # Store a key in the DB.
    await _seed(async_session, "openai_api_key", "sk-stored-key")

    captured = {}

    async def fake_test_openai_connection(base_url=None, api_key=None):
        captured["base_url"] = base_url
        captured["api_key"] = api_key
        return {"ok": True, "models": ["gpt-4o", "gpt-4o-mini"]}

    monkeypatch.setattr(settings_service, "test_openai_connection", fake_test_openai_connection)

    r = await async_client.post(
        "/api/settings/openai-models",
        json={"base_url": "https://api.openai.com/v1", "api_key": sent_key},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["models"] == ["gpt-4o", "gpt-4o-mini"]

    # base_url is forwarded.
    assert captured["base_url"] == "https://api.openai.com/v1"
    # A masked/empty key is translated to None so the service falls back to the
    # stored key; a real key is passed through.
    assert captured["api_key"] == expected_key


async def test_post_openai_models_missing_base_url_422(async_client):
    r = await async_client.post("/api/settings/openai-models", json={"api_key": "x"})
    assert r.status_code == 422


@pytest.mark.parametrize("sent_key", ["", settings_service.SENSITIVE_MASK])
async def test_service_falls_back_to_stored_key(monkeypatch, sent_key):
    """The service-level fallback: empty/masked api_key resolves to the stored key."""
    import aiohttp
    from aiohttp import web

    async def handler(request):
        auth = request.headers.get("Authorization")
        assert auth == "Bearer sk-stored-key"
        return web.json_response({"data": [{"id": "gpt-4o"}, {"id": "gpt-4o-mini"}]})

    app = web.Application()
    app.router.add_get("/v1/models", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    base_url = f"http://127.0.0.1:{port}/v1"

    # Stored key read from DB.
    monkeypatch.setattr(
        settings_service, "get_async",
        lambda key: _fake_get_async(key, stored="sk-stored-key"),
    )

    try:
        result = await settings_service.test_openai_connection(
            base_url=base_url, api_key=sent_key
        )
    finally:
        await runner.cleanup()

    assert result["ok"] is True
    assert result["models"] == ["gpt-4o", "gpt-4o-mini"]


async def _fake_get_async(key, stored):
    if key == "openai_api_key":
        return stored
    if key == "openai_base_url":
        return "https://api.openai.com/v1"
    return ""
