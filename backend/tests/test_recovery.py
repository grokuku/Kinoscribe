"""
Tests for task lifecycle: distinguishing *created* tasks (uploaded, never
launched) from *launched* tasks, so auto-recovery at boot never starts a task
the user never started (LLM cost surprise), while genuinely-launched pending
tasks are still resumed.
"""

from datetime import datetime, timezone

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.core.database as core_db
from app.services import task_runner


@pytest.fixture
def test_sessionmaker(async_engine, monkeypatch):
    """Route the background runner's internal DB access to the isolated test DB."""
    sm = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(core_db, "async_session", sm)
    return sm


async def _make_film_and_task(sm, status="pending", started=False):
    from app.models.database import Film, TranslationTask
    async with sm() as session:
        film = Film(title="Recovery Test", source_language="en", target_language="fr")
        session.add(film)
        await session.commit()
        await session.refresh(film)
        task = TranslationTask(
            film_id=film.id,
            source_filename="movie.en.srt",
            source_path="/nonexistent.srt",
            source_language="en",
            status=status,
        )
        if started:
            task.started_at = datetime.now(timezone.utc)
        session.add(task)
        await session.commit()
        await session.refresh(task)
        return task.id


async def test_recover_skips_never_launched_task(test_sessionmaker, monkeypatch):
    """A pending task that was only created (never /started) must NOT be resumed."""
    task_id = await _make_film_and_task(test_sessionmaker, status="pending", started=False)

    started = []
    monkeypatch.setattr(task_runner, "start_task", lambda tid, coro: started.append(tid))

    await task_runner.recover_pending_tasks()

    assert task_id not in started


async def test_recover_resumes_launched_task(test_sessionmaker, monkeypatch):
    """A pending task that was genuinely launched (started_at set) IS resumed."""
    task_id = await _make_film_and_task(test_sessionmaker, status="pending", started=True)

    started = []
    def _record_start(tid, coro):
        started.append(tid)
        coro.close()  # discard the un-started coroutine cleanly
    monkeypatch.setattr(task_runner, "start_task", _record_start)

    await task_runner.recover_pending_tasks()

    assert task_id in started


async def test_recover_skips_failed_and_completed(test_sessionmaker, monkeypatch):
    """Only 'pending' tasks are eligible — failed/completed are never resumed."""
    failed_id = await _make_film_and_task(test_sessionmaker, status="failed", started=True)
    completed_id = await _make_film_and_task(test_sessionmaker, status="completed", started=True)

    started = []
    monkeypatch.setattr(task_runner, "start_task", lambda tid, coro: started.append(tid))

    await task_runner.recover_pending_tasks()

    assert failed_id not in started
    assert completed_id not in started


async def test_start_sets_started_at(async_client, async_session, monkeypatch):
    """POST /tasks/{id}/start marks the task as genuinely launched (started_at)."""
    from app.models.database import Film, TranslationTask
    import app.api.tasks as api_tasks

    # Avoid actually launching the workflow (close the un-started coroutine).
    def _noop_start(*args, **kwargs):
        for arg in args:
            if hasattr(arg, "close"):
                arg.close()
    monkeypatch.setattr(api_tasks, "start_task", _noop_start)

    film = Film(title="Start Test", source_language="en", target_language="fr")
    async_session.add(film)
    await async_session.commit()
    await async_session.refresh(film)

    task = TranslationTask(
        film_id=film.id,
        source_filename="movie.en.srt",
        source_path="/nonexistent.srt",
        source_language="en",
        status="pending",
    )
    async_session.add(task)
    await async_session.commit()
    await async_session.refresh(task)

    r = await async_client.post(f"/api/tasks/{task.id}/start", json={})
    assert r.status_code == 200

    await async_session.refresh(task)
    assert task.started_at is not None
    assert task.status != "pending"
