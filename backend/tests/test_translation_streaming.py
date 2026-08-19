"""
Tests for streaming translation:
- incremental parsing of complete line objects from a truncated buffer
- _translate_batch_stream pushes line events and matches _translate_batch
- cancellation during streaming raises TranslationCancelled and marks task cancelled
"""

import pytest

from app.services.translation_service import TranslationService
from app.services.cancellation import CancellationToken, TranslationCancelled
from app.services.subtitle_service import SubtitleLine, ParsedSubtitle


def _line(index: int, text: str, start: int = 1000, end: int = 3000) -> SubtitleLine:
    return SubtitleLine(
        index=index, start_ms=start, end_ms=end, text=text, raw_text=text,
    )


def _tx(llm) -> TranslationService:
    return TranslationService(llm, None, None)


# ─── _iter_complete_line_objects ──────────────────────────────────────────

def test_iter_ignores_incomplete_and_extracts_complete():
    buf = '{"lines":[{"index":1,"text":"one"}, {"index":2,"text":"t'
    assert list(TranslationService._iter_complete_line_objects(buf)) == [(1, "one")]


def test_iter_completes_after_more_chunks():
    buf = '{"lines":[{"index":1,"text":"one"}, {"index":2,"text":"t'
    buf2 = buf + 'wo"}]}'
    assert list(TranslationService._iter_complete_line_objects(buf2)) == [(1, "one"), (2, "two")]


def test_iter_handles_escaped_quotes():
    buf = '{"lines":[{"index":3,"text":"say \\"hi\\" now"}]}'
    assert list(TranslationService._iter_complete_line_objects(buf)) == [(3, 'say "hi" now')]


def test_iter_empty_buffer():
    assert list(TranslationService._iter_complete_line_objects("")) == []
    assert list(TranslationService._iter_complete_line_objects('{"lines":[')) == []


# ─── _translate_batch_stream ───────────────────────────────────────────────

class FakeLLM:
    """Provider whose chat() returns the full JSON and chat_stream() fragments it."""

    def __init__(self, full_json: str, chunks):
        self.full_json = full_json
        self.chunks = chunks

    async def chat(self, messages, format_json=False, temperature=0.3, think=False):
        return self.full_json

    async def chat_stream(self, messages, temperature=0.3, think=None):
        for c in self.chunks:
            yield c


async def test_stream_emits_lines_in_order_and_matches_batch():
    full = '{"lines":[{"index":1,"text":"Bonjour monde"},{"index":2,"text":"Au revoir"}]}'
    chunks = [
        '{"lines":[{"index":1,"t',
        'ext":"Bonjour monde"},',
        '{"index":2,"text":"Au revoir"}]}',
    ]
    llm = FakeLLM(full, chunks)
    tx = _tx(llm)

    batch = [_line(1, "Hello world"), _line(2, "Bye")]
    events = []
    result = await tx._translate_batch_stream(
        batch=batch,
        context_window=[],
        target_language="fr",
        char_context="",
        glossary_context="",
        lore_summary="",
        source_language="en",
        temperature=0.3,
        event_sink=events.append,
    )

    # Line events pushed in order, with text once each line object completes
    line_events = [e for e in events if e["type"] == "line"]
    assert [e["index"] for e in line_events] == [1, 2]
    assert line_events[0]["text"] == "Bonjour monde"
    assert line_events[1]["text"] == "Au revoir"
    assert line_events[0]["start"] == 1000
    assert line_events[0]["end"] == 3000

    # Result is consistent with the authority _translate_batch path
    expected = await tx._translate_batch(
        batch=batch,
        context_window=[],
        target_language="fr",
        char_context="",
        glossary_context="",
        lore_summary="",
        source_language="en",
        temperature=0.3,
    )
    assert [(l.index, l.text) for l in result] == [(l.index, l.text) for l in expected]


# ─── Cancellation during stream ────────────────────────────────────────────

async def test_cancellation_during_stream_sets_task_cancelled(async_session):
    from app.models.database import Film, TranslationTask

    film = Film(title="Cancel Film", source_language="en", target_language="fr")
    async_session.add(film)
    await async_session.commit()
    await async_session.refresh(film)
    task = TranslationTask(
        film_id=film.id,
        source_filename="c.srt",
        source_path="/x.srt",
        source_language="en",
    )
    async_session.add(task)
    await async_session.commit()
    await async_session.refresh(task)

    token = CancellationToken()
    events = []

    class CancellingLLM:
        async def chat_stream(self, messages, temperature=0.3, think=None):
            yield '{"lines":[{"index":0,"text":"Salut"}'
            token.request_cancel()
            yield ']}'

    tx = _tx(CancellingLLM())
    parsed = ParsedSubtitle(lines=[_line(0, "hello")], format="srt")

    with pytest.raises(TranslationCancelled):
        await tx.translate_film_subtitles(
            task, film, parsed,
            db_session=async_session,
            event_sink=events.append,
            cancellation_token=token,
        )

    await async_session.refresh(task)
    assert task.status == "cancelled"
    # m1: the 'cancelled' event is published exactly once by the caller workflow's
    # except block in tasks.py, not by the service itself — avoid duplication.
    assert {"type": "cancelled"} not in events
