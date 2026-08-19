"""
Cooperative task cancellation primitives.

CancellationToken is an asyncio.Event-based flag used to request cooperative
cancellation of a running translation. The translation loop checks it between
windows / batches, so cancellation is prompt and no orphaned DB state remains.

TranslationCancelled is the sentinel exception raised when a translation is
cancelled, allowing workflows to mark the task 'cancelled' before propagating.
"""

import asyncio


class CancellationToken:
    """A thread-safe cooperative cancellation flag backed by asyncio.Event."""

    def __init__(self) -> None:
        self._event = asyncio.Event()
        self._honored = False

    def request_cancel(self) -> None:
        """Signal that the associated work should stop."""
        self._event.set()

    def is_cancelled(self) -> bool:
        """Whether a cancellation has been requested."""
        return self._event.is_set()

    def mark_honored(self) -> None:
        """Record that the workflow has entered its cancellation handler.

        Lets the task_runner fallback know the cooperative cancellation is
        being processed, so it should NOT force asyncio.Task.cancel() and risk
        interrupting the DB commit that persists status='cancelled'.
        """
        self._honored = True

    def is_honored(self) -> bool:
        """Whether the cancellation request has been picked up by the workflow."""
        return self._honored

    async def wait(self) -> None:
        """Block until cancellation is requested."""
        await self._event.wait()


class TranslationCancelled(Exception):
    """Raised when a translation is cancelled mid-flight.

    Carried through the workflows so they can persist task.status='cancelled'
    and publish a terminal SSE event before the exception propagates.
    """
