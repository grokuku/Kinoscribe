"""
Persistent task runner — ensures background tasks survive crashes.

Instead of relying on FastAPI's BackgroundTasks (in-memory, lost on crash),
we use asyncio tasks tracked in-process with DB status updates.

Key improvements over BackgroundTasks:
  - Tasks are always recorded in DB as 'pending' before starting
  - On crash/restart, stale tasks are recovered (already in lifespan)
  - 'pending' tasks can be automatically started on boot
  - Progress updates are written to DB for each state transition
"""

import asyncio
from typing import Optional

from app.core.logging import get_logger
from app.services.cancellation import CancellationToken

logger = get_logger(__name__)

# In-process tracking of running tasks
_running_tasks: dict[str, asyncio.Task] = {}

# Per-task cooperative cancellation tokens
_cancel_tokens: dict[str, CancellationToken] = {}


def get_cancellation_token(task_id: str) -> CancellationToken:
    """Return the cooperative cancellation token for a task, creating it if needed."""
    token = _cancel_tokens.get(task_id)
    if token is None:
        token = CancellationToken()
        _cancel_tokens[task_id] = token
    return token


def start_task(task_id: str, coro) -> asyncio.Task:
    """
    Start an asyncio task and track it in-process.

    Args:
        task_id: The TranslationTask ID from the DB.
        coro: The coroutine to run (e.g. _run_translation_workflow(task_id)).
    """
    # Ensure a fresh cancellation token exists for this task run
    _cancel_tokens[task_id] = CancellationToken()

    # Cancel existing task if already running (shouldn't happen, but safety)
    if task_id in _running_tasks and not _running_tasks[task_id].done():
        _running_tasks[task_id].cancel()

    task = asyncio.create_task(coro, name=f"task-{task_id}")
    _running_tasks[task_id] = task

    def _on_done(t: asyncio.Task):
        _running_tasks.pop(task_id, None)
        _cancel_tokens.pop(task_id, None)
        if t.cancelled():
            logger.info("Task cancelled", task_id=task_id)
        elif exc := t.exception():
            logger.error("Task failed with exception", task_id=task_id, error=str(exc))

    task.add_done_callback(_on_done)
    logger.info("Started persistent task", task_id=task_id)
    return task


def cancel_task(task_id: str) -> bool:
    """
    Cancel a running task cooperatively, with asyncio cancel as fallback.

    Requests the task's CancellationToken first so the translation loop can
    persist task.status='cancelled' cleanly. If the task is still running after
    a short grace period, falls back to asyncio.Task.cancel().

    Returns True if a running task was found; False otherwise.
    """
    running = task_id in _running_tasks and not _running_tasks[task_id].done()
    if not running:
        return False

    # Cooperative cancellation first
    token = get_cancellation_token(task_id)
    token.request_cancel()

    async def _cancel_after_grace():
        await asyncio.sleep(0.5)
        # If the cooperative handler has already picked up the cancellation
        # (it's persisting status='cancelled' in the workflow's except block),
        # do NOT force asyncio.Task.cancel() — that would interrupt the commit
        # and leave the task in a non-terminal state.
        if token.is_honored():
            logger.info("Cooperative cancellation honored, skipping fallback cancel", task_id=task_id)
            return
        task = _running_tasks.get(task_id)
        if task and not task.done():
            task.cancel()
            logger.info("Fallback asyncio cancel triggered", task_id=task_id)

    asyncio.create_task(_cancel_after_grace())
    return True


def is_running(task_id: str) -> bool:
    """Check if a task is currently running in-process."""
    return task_id in _running_tasks and not _running_tasks[task_id].done()


def running_count() -> int:
    """Number of currently running tasks."""
    return sum(1 for t in _running_tasks.values() if not t.done())


async def recover_pending_tasks():
    """
    Re-start tasks that were genuinely launched but left in 'pending' state
    after a crash. Called on boot after stale task recovery.

    Only tasks whose `started_at` is set are recovered. Uploads / translate-
    existing create a task in 'pending' with `started_at` NULL and wait for the
    user to call /start — those are NEVER auto-started here (otherwise a never-
    launched upload would spontaneously start at reboot and burn LLM credits).
    """
    from app.core.database import async_session
    from app.models.database import TranslationTask
    from sqlalchemy import select

    async with async_session() as session:
        result = await session.execute(
            select(TranslationTask).where(
                TranslationTask.status == "pending",
                TranslationTask.started_at.isnot(None),
            )
        )
        pending = result.scalars().all()

    if not pending:
        return

    logger.info("Recovering pending tasks", count=len(pending))
    for task in pending:
        try:
            task_type = getattr(task, 'task_type', 'translation') or 'translation'
            if task_type == 'sync':
                from app.api.tasks import _run_sync_workflow
                start_task(task.id, _run_sync_workflow(task.id))
            elif task_type == 'improve':
                from app.api.tasks import _run_improve_workflow
                start_task(task.id, _run_improve_workflow(task.id))
            elif task_type == 'pipeline':
                # B-MAJ-5: handle pipeline task recovery
                from app.api.tasks import _run_pipeline_workflow
                start_task(task.id, _run_pipeline_workflow(task.id))
            else:
                from app.api.tasks import _run_translation_workflow
                start_task(task.id, _run_translation_workflow(task.id))
        except Exception as e:
            logger.error("Failed to recover task", task_id=task.id, error=str(e))