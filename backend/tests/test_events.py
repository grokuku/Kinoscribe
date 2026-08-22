"""
Tests for the SSE events route.

The SSE endpoint streams indefinitely, so instead of consuming the stream
we assert (via the OpenAPI schema, which reflects the resolved routes) that
the endpoint is exposed at the exact path expected by the frontend
(/api/tasks/events) and not at the stale /api/events path.
"""

from unittest.mock import patch
from httpx import ASGITransport, AsyncClient

from app.main import app


def _paths() -> set:
    return set(app.openapi()["paths"])


def test_events_route_registered_at_expected_path():
    """SSE endpoint must be reachable at /api/tasks/events (used by frontend + docs)."""
    assert "/api/tasks/events" in _paths(), "SSE route must be exposed at /api/tasks/events"


def test_events_route_not_at_stale_path():
    """The stale /api/events path must no longer be exposed."""
    assert "/api/events" not in _paths()


def test_events_route_is_get_stream():
    """The /api/tasks/events route must be a GET (SSE) route."""
    methods = app.openapi()["paths"]["/api/tasks/events"]
    assert "get" in methods


def test_events_route_has_event_stream_method():
    """GET /api/tasks/events must advertise text/event-stream in its OpenAPI 200 response.

    Restored test (it had been deleted instead of fixed). Root cause of the
    original failure — fixed in CODE, not by relaxing the assertion: the
    endpoint returned StreamingResponse(media_type="text/event-stream"), but
    FastAPI derives the documented 200 content type from the route's DECLARED
    response_class, which defaulted to JSONResponse. The schema therefore
    advertised "application/json" for an SSE stream. app/api/events.py now
    declares response_class=EventStreamResponse whose class-level media_type
    is "text/event-stream", so the contract matches reality.
    """
    op = app.openapi()["paths"]["/api/tasks/events"]["get"]
    content = op["responses"]["200"].get("content", {})
    assert "text/event-stream" in content, (
        f"SSE route must document text/event-stream, got {sorted(content)}"
    )


def _fake_generator(request, limit=50):
    """Immediate SSE generator so the request doesn't stream forever."""
    yield "data: {}\n\n"


async def test_global_events_route_reachable_not_shadowed():
    """M4 regression: GET /api/tasks/events must reach the global SSE endpoint.

    events_router must be registered before tasks_router, otherwise the
    parameterised GET /api/tasks/{task_id} route captures the request and
    returns 404 (task_id='events' doesn't exist). The generator is patched so
    the test completes instead of hanging on the infinite SSE stream.
    """
    with patch("app.api.events.task_events_generator", _fake_generator):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/api/tasks/events")
    assert resp.status_code == 200, (
        f"GET /api/tasks/events must return 200 (global SSE reachable), got {resp.status_code}"
    )
