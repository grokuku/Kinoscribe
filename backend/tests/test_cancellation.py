"""
Tests for cooperative cancellation primitives, task_runner cancellation,
the POST /tasks/{task_id}/cancel route, and workflow cancelled-state handling.
"""

import asyncio

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services.cancellation import CancellationToken, TranslationCancelled
from app.services import task_runner
from app.main import app


def _paths() -> set:
    return set(app.openapi()["paths"])


# ─── CancellationToken ─────────────────────────────────────────────────────

async def test_token_request_cancel_sets_flag():
    token = CancellationToken()
    assert not token.is_cancelled()
    token.request_cancel()
    assert token.is_cancelled()


async def test_token_wait_returns_after_cancel():
    token = CancellationToken()
    waiter = asyncio.create_task(token.wait())
    await asyncio.sleep(0)
    assert not waiter.done()
    token.request_cancel()
    await asyncio.wait_for(waiter, timeout=1)
    assert waiter.done()


# ─── task_runner.cancel_task ───────────────────────────────────────────────

def test_cancel_task_returns_false_when_not_running():
    assert task_runner.cancel_task("definitely-not-running") is False


async def test_cancel_task_returns_true_when_running():
    async def _noop():
        await asyncio.sleep(60)

    task_runner.start_task("cancel-run-test", _noop())
    try:
        assert task_runner.cancel_task("cancel-run-test") is True
    finally:
        t = task_runner._running_tasks.get("cancel-run-test")
        if t and not t.done():
            t.cancel()
        await asyncio.sleep(0)


async def test_get_cancellation_token_is_stable_and_requestable():
    token = task_runner.get_cancellation_token("token-test")
    assert task_runner.get_cancellation_token("token-test") is token
    assert not token.is_cancelled()
    token.request_cancel()
    assert token.is_cancelled()
    # Cleanup
    task_runner._cancel_tokens.pop("token-test", None)


# ─── Route registration ────────────────────────────────────────────────────

def test_cancel_route_registered():
    assert "/api/tasks/{task_id}/cancel" in _paths(), \
        "Cancel route must be registered at /api/tasks/{task_id}/cancel"
    methods = app.openapi()["paths"]["/api/tasks/{task_id}/cancel"]
    assert "post" in methods


# ─── Workflow: cancelled state ─────────────────────────────────────────────

class FakeLLM:
    async def chat(self, *args, **kwargs):
        return "{}"


class FakeCtx:
    async def build_character_profiles(self, *args, **kwargs):
        return []
    async def generate_lore_summary(self, *args, **kwargs):
        return "lore"
    async def build_glossary(self, *args, **kwargs):
        return []
    async def build_idiom_glossary(self, *args, **kwargs):
        return []


class FakeSubSvc:
    def parse_file(self, *args, **kwargs):
        from app.services.subtitle_service import ParsedSubtitle
        return ParsedSubtitle(lines=[], format="srt")

    def clean_sdh_from_parsed(self, parsed):
        return parsed


class FakeTxCancelled:
    async def translate_film_subtitles(self, *args, **kwargs):
        raise TranslationCancelled()


async def test_workflow_marks_task_cancelled(async_engine, monkeypatch):
    from app.models.database import Base, Film, TranslationTask
    from app.api.tasks import _run_translation_workflow, _build_services_from_settings
    import app.core.database as core_db

    # Route the workflow's internal DB access to the isolated test engine
    sm = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(core_db, "async_session", sm)

    # Create a film + task in the test DB
    async with sm() as session:
        film = Film(title="Test Film", source_language="en", target_language="fr")
        session.add(film)
        await session.commit()
        await session.refresh(film)
        task = TranslationTask(
            film_id=film.id,
            source_filename="film.en.srt",
            source_path="/nonexistent.srt",
            source_language="en",
        )
        session.add(task)
        await session.commit()
        await session.refresh(task)
        task_id = task.id

    # Make the workflow use fake services that raise TranslationCancelled
    monkeypatch.setattr(
        "app.api.tasks._build_services_from_settings",
        lambda *a, **k: (FakeLLM(), FakeCtx(), FakeTxCancelled(), FakeSubSvc()),
    )

    await _run_translation_workflow(task_id)

    async with sm() as session:
        t = await session.get(TranslationTask, task_id)
        assert t is not None
        assert t.status == "cancelled"
