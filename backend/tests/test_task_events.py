"""
Tests for the per-task SSE event hub and the GET /tasks/{task_id}/events route.
"""

import asyncio
import json

from app.services.task_events import TaskEventHub, drain_task_events, task_event_hub, EVENT_QUEUE_MAXSIZE
from app.main import app


async def test_hub_queue_is_bounded_and_drops_oldest():
    """M2: subscriber queues must be bounded so a slow client can't grow memory
    without limit. When full, publish() drops the OLDEST event and keeps the newest."""
    hub = TaskEventHub()
    q = await hub.subscribe("bounded")
    # Fill the queue past its bound. The newest events must be retained and the
    # oldest dropped once the queue is full.
    for i in range(EVENT_QUEUE_MAXSIZE + 3):
        hub.publish("bounded", {"type": "line", "index": i})
    # The first EVENT_QUEUE_MAXSIZE+... events overflowed; the oldest (index 0..2)
    # must have been dropped. What remains should be the last EVENT_QUEUE_MAXSIZE.
    assert q.qsize() == EVENT_QUEUE_MAXSIZE
    # The first remaining event must be index 3 (indices 0,1,2 dropped).
    first = q.get_nowait()
    assert first["index"] == 3
    hub.unsubscribe("bounded", q)


async def test_events_route_404_unknown_task(async_client):
    """m5: GET /tasks/{id}/events must 404 for an unknown task instead of
    streaming an endless heartbeat."""
    resp = await async_client.get("/api/tasks/does-not-exist/events")
    assert resp.status_code == 404


def _paths() -> set:
    return set(app.openapi()["paths"])


class FakeRequest:
    """Minimal fake Request with is_disconnected returning False until N calls."""

    def __init__(self, limit: int = 1000):
        self._calls = 0
        self._limit = limit

    async def is_disconnected(self):
        self._calls += 1
        return self._calls > self._limit


# ─── Hub ────────────────────────────────────────────────────────────────────

async def test_hub_subscribe_publish_unsubscribe():
    hub = TaskEventHub()
    q = await hub.subscribe("t1")
    assert q.empty()

    hub.publish("t1", {"type": "line", "index": 1, "text": "bonjour"})
    ev = q.get_nowait()
    assert ev == {"type": "line", "index": 1, "text": "bonjour"}
    assert q.empty()

    # Unsubscribed queues no longer receive events
    hub.unsubscribe("t1", q)
    hub.publish("t1", {"type": "line", "index": 2})
    assert q.empty()


async def test_hub_publish_no_subscribers_is_noop():
    hub = TaskEventHub()
    # Should not raise even when nobody is subscribed
    hub.publish("no-subscribers", {"type": "status", "status": "translating"})


async def test_hub_multiple_subscribers_all_receive():
    hub = TaskEventHub()
    q1 = await hub.subscribe("multi")
    q2 = await hub.subscribe("multi")
    hub.publish("multi", {"type": "line", "index": 0, "text": "x"})
    assert q1.get_nowait()["index"] == 0
    assert q2.get_nowait()["index"] == 0
    hub.unsubscribe("multi", q1)
    hub.unsubscribe("multi", q2)


# ─── Route registration ─────────────────────────────────────────────────────

def test_task_events_route_registered():
    assert "/api/tasks/{task_id}/events" in _paths(), \
        "Per-task SSE route must be registered at /api/tasks/{task_id}/events"
    methods = app.openapi()["paths"]["/api/tasks/{task_id}/events"]
    assert "get" in methods


# ─── Generator ─────────────────────────────────────────────────────────────

async def _pump_once(task_id: str, delay: float):
    await asyncio.sleep(delay)
    task_event_hub.publish(task_id, {"type": "line", "index": 1, "text": "hello"})


async def test_drain_emits_line_then_heartbeat():
    task_id = "drain-test-1"
    fake_req = FakeRequest()
    pump = asyncio.create_task(_pump_once(task_id, 0.01))

    gen = drain_task_events(task_id, fake_req, timeout=0.05)
    chunks = []
    async for chunk in gen:
        chunks.append(chunk)
        if len(chunks) >= 2:
            break
    pump.cancel()

    assert len(chunks) == 2
    first = json.loads(chunks[0][len("data: "):])
    assert first["type"] == "line"
    assert first["index"] == 1
    assert first["text"] == "hello"

    second = json.loads(chunks[1][len("data: "):])
    assert second["type"] == "heartbeat"


async def test_drain_stops_on_disconnect():
    task_id = "drain-test-2"
    fake_req = FakeRequest(limit=0)  # disconnects on the first is_disconnected() check
    chunks = []
    async for chunk in drain_task_events(task_id, fake_req, timeout=0.05):
        chunks.append(chunk)
    assert chunks == []
