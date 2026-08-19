"""
Per-task pub/sub event bus + SSE drain generator.

Enables real-time per-task streaming of translation events (lines, status,
cancellation) to connected clients, independently of the global polling-based
events.py endpoint.

Design:
  - TaskEventHub is a dict[task_id -> set[asyncio.Queue]].
  - The workflow publishes events into the hub as translation progresses.
  - Each SSE client subscribes to a queue and consumes events as they arrive,
    with a heartbeat timeout so idle connections stay alive.
"""

import asyncio
import json
from typing import AsyncGenerator, Dict, Set

from fastapi import Request

from app.core.logging import get_logger

logger = get_logger(__name__)

# Bounded per-subscriber event queue. If a slow client falls behind by more
# than this many undelivered events, the oldest events are dropped (kept live)
# instead of growing memory without bound.
EVENT_QUEUE_MAXSIZE = 5000


class TaskEventHub:
    """Simple in-memory pub/sub hub keyed by task id."""

    def __init__(self) -> None:
        self._subscribers: Dict[str, Set[asyncio.Queue]] = {}

    async def subscribe(self, task_id: str) -> asyncio.Queue:
        """Subscribe to a task's event stream and return a queue."""
        q: asyncio.Queue = asyncio.Queue(maxsize=EVENT_QUEUE_MAXSIZE)
        if task_id not in self._subscribers:
            self._subscribers[task_id] = set()
        self._subscribers[task_id].add(q)
        return q

    def unsubscribe(self, task_id: str, q: asyncio.Queue) -> None:
        """Remove a queue from the task's subscriber set (idempotent)."""
        subs = self._subscribers.get(task_id)
        if not subs:
            return
        subs.discard(q)
        if not subs:
            self._subscribers.pop(task_id, None)

    def publish(self, task_id: str, event: dict) -> None:
        """Push an event to every subscriber of the task (non-blocking)."""
        subs = self._subscribers.get(task_id)
        if not subs:
            return
        for q in list(subs):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                # Drop the oldest queued event to keep the stream live.
                try:
                    q.get_nowait()
                    q.put_nowait(event)
                except Exception:
                    pass
            except Exception:
                logger.debug("Failed to publish task event", task_id=task_id)


# Module-level singleton — import as `from app.services.task_events import task_event_hub`
task_event_hub = TaskEventHub()


async def drain_task_events(
    task_id: str,
    request: Request,
    timeout: float = 15,
) -> AsyncGenerator[str, None]:
    """
    SSE generator for a single task's event stream.

    Yields `data: <json>\n\n` for each published event, or a heartbeat when
    no event arrives within `timeout` seconds. Stops when the client
    disconnects (checked via request.is_disconnected()).
    """
    q = await task_event_hub.subscribe(task_id)
    logger.info("Task SSE subscribed", task_id=task_id)
    try:
        while True:
            if await request.is_disconnected():
                break
            try:
                event = await asyncio.wait_for(q.get(), timeout=timeout)
                yield f"data: {json.dumps(event)}\n\n"
            except asyncio.TimeoutError:
                yield f"data: {json.dumps({'type': 'heartbeat'})}\n\n"
            except asyncio.CancelledError:
                break
    finally:
        task_event_hub.unsubscribe(task_id, q)
        logger.info("Task SSE unsubscribed", task_id=task_id)
