"""
Tests for reference-based subtitle resynchronization.

Unit tests for ``subtitle_sync_service.sync_to_reference``:
  - 1:1 index mapping (same line count) → reference timings applied, text intact
  - two-pointer matching (different counts) → matched lines re-aligned, orphans kept
  - no matches → all lines kept unchanged
  - global-offset bonus → orphan lines shifted uniformly
  - empty inputs and text-preservation guarantees

API tests for ``POST /api/films/{id}/sync-subtitles`` reference mode:
  - success (1:1 and two-pointer) → output file + response contract
  - path outside the allowed roots → 400
  - missing file inside a root → 404
  - missing reference_path → 400
  - retro-compat: query-param call without a body still launches Whisper mode
"""

import os

import pytest

from app.models.database import Film
from app.services.subtitle_service import SubtitleLine
from app.services.subtitle_sync_service import sync_to_reference


# ─── Helpers ───────────────────────────────────────────────────────────────

def line(index: int, start_ms: int, end_ms: int, text: str = "hi") -> SubtitleLine:
    return SubtitleLine(index=index, start_ms=start_ms, end_ms=end_ms, text=text, raw_text=text)


@pytest.fixture
def isolated_dirs(tmp_path, monkeypatch):
    """Point workdir's OUTPUT_BASE / WORK_BASE at tmp dirs to avoid polluting data/."""
    import app.services.workdir as workdir
    out = tmp_path / "output"
    work = tmp_path / "work"
    out.mkdir(exist_ok=True)
    work.mkdir(exist_ok=True)
    monkeypatch.setattr(workdir, "OUTPUT_BASE", str(out))
    monkeypatch.setattr(workdir, "WORK_BASE", str(work))
    return out, work


async def _make_film(async_session, *, video_path=None) -> Film:
    film = Film(title="SyncRef", year=2023, source_language="en", target_language="fr")
    if video_path:
        film.video_path = str(video_path)
    async_session.add(film)
    await async_session.commit()
    await async_session.refresh(film)
    return film


def _write(path: str, content: str) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


# ─── Unit: 1:1 index mapping ───────────────────────────────────────────────

def test_sync_to_reference_one_to_one_mapping():
    target = [
        line(1, 1000, 4000, "Bonjour"),
        line(2, 5000, 8000, "Monde"),
    ]
    reference = [
        line(1, 1000, 3500, "Hello"),
        line(2, 4000, 7000, "World"),
    ]
    result = sync_to_reference(target, reference)

    assert result.strategy == "1:1"
    assert result.entries_count == 2
    assert result.matched_count == 2
    assert result.retained_count == 0
    assert result.offset_count == 0

    # Timings come from the reference…
    assert result[0].start_ms == 1000
    assert result[0].end_ms == 3500
    assert result[1].start_ms == 4000
    assert result[1].end_ms == 7000
    # …while text and index are preserved.
    assert result[0].text == "Bonjour"
    assert result[1].text == "Monde"
    assert [e.index for e in result] == [1, 2]


def test_sync_to_reference_one_to_one_handles_global_shift():
    """Same line count + a constant offset → 1:1 mapping still applies."""
    target = [
        line(1, 30500, 34000, "A"),
        line(2, 35500, 39000, "B"),
    ]
    reference = [
        line(1, 1000, 4500, "ra"),
        line(2, 6000, 9500, "rb"),
    ]
    result = sync_to_reference(target, reference)
    assert result.strategy == "1:1"
    assert result[0].start_ms == 1000
    assert result[1].start_ms == 6000
    assert result[0].text == "A"
    assert result[1].text == "B"


# ─── Unit: two-pointer proximity matching ─────────────────────────────────

def test_sync_to_reference_two_pointer_matches_and_orphans_kept():
    target = [
        line(1, 1000, 4000, "A"),
        line(2, 20000, 23000, "B"),
        line(3, 50000, 53000, "C"),
    ]
    reference = [
        line(1, 900, 3500, "ref-a"),
        line(2, 50000, 52000, "ref-c"),
    ]
    result = sync_to_reference(target, reference)

    assert result.strategy == "two_pointer"
    assert result.matched_count == 2
    assert result.retained_count == 1
    assert result.offset_count == 0
    assert result.offset_ms == 0

    # Matched lines adopt the reference timing.
    assert result[0].start_ms == 900
    assert result[0].end_ms == 3500
    assert result[0].text == "A"
    assert result[2].start_ms == 50000
    assert result[2].end_ms == 52000
    assert result[2].text == "C"
    # Orphan line keeps its original timings and text.
    assert result[1].start_ms == 20000
    assert result[1].end_ms == 23000
    assert result[1].text == "B"
    assert [e.index for e in result] == [1, 2, 3]


def test_sync_to_reference_no_matches_keeps_originals():
    # Different line counts force the two-pointer path; the single reference
    # line is far away, so no target line matches and everything is kept.
    target = [line(1, 100000, 103000, "A"), line(2, 200000, 203000, "B")]
    reference = [line(1, 0, 2000, "R")]
    result = sync_to_reference(target, reference)

    assert result.strategy == "two_pointer"
    assert result.matched_count == 0
    assert result.retained_count == 2
    assert result[0].start_ms == 100000
    assert result[0].end_ms == 103000
    assert result[0].text == "A"
    assert result[1].start_ms == 200000
    assert result[1].text == "B"


def test_sync_to_reference_global_offset_applied_to_orphans():
    target = [
        line(1, 1500, 4000, "A"),
        line(2, 5500, 8000, "B"),
        line(3, 12500, 15500, "orphan"),
        line(4, 20500, 23500, "C"),
    ]
    reference = [
        line(1, 1000, 3500, "ra"),
        line(2, 5000, 7500, "rb"),
        line(3, 20000, 23000, "rc"),
    ]
    result = sync_to_reference(target, reference)

    assert result.strategy == "two_pointer"
    assert result.matched_count == 3
    assert result.offset_count == 1
    assert result.retained_count == 0
    assert result.offset_ms == 500

    # Matched lines take the reference timing.
    assert result[0].start_ms == 1000
    assert result[1].start_ms == 5000
    assert result[3].start_ms == 20000
    # The orphan is pulled back into sync by the uniform -500 ms offset.
    assert result[2].start_ms == 12000
    assert result[2].end_ms == 15000
    assert result[2].text == "orphan"


# ─── Unit: edge cases ─────────────────────────────────────────────────────

def test_sync_to_reference_empty_target():
    result = sync_to_reference([], [line(1, 0, 1000, "R")])
    assert result.entries_count == 0
    assert result.matched_count == 0


def test_sync_to_reference_empty_reference_keeps_everything():
    target = [line(1, 1000, 4000, "A"), line(2, 5000, 8000, "B")]
    result = sync_to_reference(target, [])
    assert result.entries_count == 2
    assert result.matched_count == 0
    assert result.retained_count == 2
    assert result[0].start_ms == 1000
    assert result[1].text == "B"


# ─── API: reference mode success ──────────────────────────────────────────

TARGET_SRT = """1
00:00:01,500 --> 00:00:04,000
Bonjour le monde

2
00:00:05,500 --> 00:00:08,000
Deuxième ligne
"""

REFERENCE_SRT = """1
00:00:01,000 --> 00:00:03,500
Hello world

2
00:00:05,000 --> 00:00:07,500
Second line
"""


async def test_sync_to_reference_endpoint_one_to_one(async_client, async_session, isolated_dirs):
    from app.services.workdir import uploads_dir
    film = await _make_film(async_session)
    up = uploads_dir(film.id)
    target = _write(os.path.join(up, "movie.fr.srt"), TARGET_SRT)
    reference = _write(os.path.join(up, "movie.en.srt"), REFERENCE_SRT)

    resp = await async_client.post(
        f"/api/films/{film.id}/sync-subtitles",
        json={"subtitle_path": target, "reference_path": reference},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["mode"] == "reference"
    assert data["strategy"] == "1:1"
    assert data["entries_count"] == 2
    assert data["matched_count"] == 2
    assert data["retained_count"] == 0
    assert os.path.isfile(data["output_path"])
    assert os.path.dirname(data["output_path"]) == str(isolated_dirs[1] / film.id)

    with open(data["output_path"], encoding="utf-8") as f:
        content = f.read()
    # Target text preserved…
    assert "Bonjour le monde" in content
    assert "Deuxième ligne" in content
    # …with reference timings applied.
    assert "00:00:01,000 --> 00:00:03,500" in content
    assert "00:00:05,000 --> 00:00:07,500" in content
    # Reference text must NOT leak into the output.
    assert "Hello world" not in content


async def test_sync_to_reference_endpoint_two_pointer(async_client, async_session, isolated_dirs):
    from app.services.workdir import uploads_dir
    film = await _make_film(async_session)
    up = uploads_dir(film.id)
    target = _write(os.path.join(up, "desync.fr.srt"), """1
00:00:01,000 --> 00:00:04,000
Ligne une

2
00:00:30,000 --> 00:00:33,000
Ligne orpheline

3
00:01:50,000 --> 00:01:53,000
Ligne trois
""")
    reference = _write(os.path.join(up, "valid.en.srt"), """1
00:00:01,100 --> 00:00:03,900
Line one

2
00:01:50,100 --> 00:01:52,900
Line three
""")

    resp = await async_client.post(
        f"/api/films/{film.id}/sync-subtitles",
        json={"subtitle_path": target, "reference_path": reference},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["mode"] == "reference"
    assert data["strategy"] == "two_pointer"
    assert data["entries_count"] == 3
    assert data["matched_count"] == 2
    assert data["retained_count"] == 1
    assert os.path.isfile(data["output_path"])

    with open(data["output_path"], encoding="utf-8") as f:
        content = f.read()
    # Orphan line kept with original timing + text.
    assert "00:00:30,000 --> 00:00:33,000" in content
    assert "Ligne orpheline" in content
    # Matched lines adopt reference timings but keep target text.
    assert "00:00:01,100 --> 00:00:03,900" in content
    assert "Ligne une" in content


async def test_sync_to_reference_endpoint_avoids_overwrite(async_client, async_session, isolated_dirs):
    """A second sync of the same file must not overwrite the first output."""
    from app.services.workdir import uploads_dir
    film = await _make_film(async_session)
    up = uploads_dir(film.id)
    target = _write(os.path.join(up, "movie.fr.srt"), TARGET_SRT)
    reference = _write(os.path.join(up, "movie.en.srt"), REFERENCE_SRT)

    first = await async_client.post(
        f"/api/films/{film.id}/sync-subtitles",
        json={"subtitle_path": target, "reference_path": reference},
    )
    second = await async_client.post(
        f"/api/films/{film.id}/sync-subtitles",
        json={"subtitle_path": target, "reference_path": reference},
    )
    assert first.status_code == 200 and second.status_code == 200
    first_path = first.json()["output_path"]
    second_path = second.json()["output_path"]
    assert first_path != second_path
    assert os.path.isfile(first_path)
    assert os.path.isfile(second_path)


# ─── API: validation errors ───────────────────────────────────────────────

async def test_sync_to_reference_rejects_path_outside_roots(
    async_client, async_session, isolated_dirs, tmp_path
):
    film = await _make_film(async_session)
    evil = tmp_path / "secret.srt"
    evil.write_text(TARGET_SRT, encoding="utf-8")

    resp = await async_client.post(
        f"/api/films/{film.id}/sync-subtitles",
        json={"subtitle_path": str(evil), "reference_path": str(evil)},
    )
    assert resp.status_code == 400
    assert "outside allowed directories" in resp.json()["detail"]


async def test_sync_to_reference_missing_file_is_404(async_client, async_session, isolated_dirs):
    from app.services.workdir import uploads_dir
    film = await _make_film(async_session)
    up = uploads_dir(film.id)
    target = _write(os.path.join(up, "movie.fr.srt"), TARGET_SRT)
    missing = os.path.join(up, "no.such.reference.srt")

    resp = await async_client.post(
        f"/api/films/{film.id}/sync-subtitles",
        json={"subtitle_path": target, "reference_path": missing},
    )
    assert resp.status_code == 404
    assert "not found" in resp.json()["detail"].lower()


async def test_sync_to_reference_requires_reference_path(async_client, async_session, isolated_dirs):
    from app.services.workdir import uploads_dir
    film = await _make_film(async_session)
    up = uploads_dir(film.id)
    target = _write(os.path.join(up, "movie.fr.srt"), TARGET_SRT)

    resp = await async_client.post(
        f"/api/films/{film.id}/sync-subtitles",
        json={"subtitle_path": target},
    )
    assert resp.status_code == 400
    assert "reference_path" in resp.json()["detail"]


async def test_sync_to_reference_missing_target_path_is_400(async_client, async_session, isolated_dirs):
    from app.services.workdir import uploads_dir
    film = await _make_film(async_session)
    up = uploads_dir(film.id)
    reference = _write(os.path.join(up, "movie.en.srt"), REFERENCE_SRT)

    resp = await async_client.post(
        f"/api/films/{film.id}/sync-subtitles",
        json={"reference_path": reference},
    )
    assert resp.status_code == 400
    assert "subtitle_path" in resp.json()["detail"]


# ─── API: retro-compat — Whisper mode without a body ──────────────────────

async def test_sync_subtitles_whisper_mode_retrocompat(
    async_client, async_session, tmp_path, monkeypatch
):
    """Calling sync-subtitles with only a query param still launches Whisper."""
    import asyncio
    import app.services.whisper_service as whisper_service
    import app.services.settings_service as settings_module
    from app.services.workdir import uploads_dir

    video = tmp_path / "movie.mkv"
    video.write_bytes(b"video")
    film = await _make_film(async_session, video_path=video)

    up = uploads_dir(film.id)
    sub = _write(os.path.join(up, "movie.srt"), "1\n00:00:01,000 --> 00:00:02,000\nHi\n")

    calls = []

    async def _fake_sync(video_path=None, subtitle_path=None, film_id=None, model_size=None, use_whisperx=None):
        calls.append((video_path, subtitle_path, film_id, model_size, use_whisperx))
        return {"output_path": "/tmp/out.srt", "entries_count": 1}

    async def _fake_get(session, key):
        return ""

    async def _fake_get_bool(session, key):
        return False

    monkeypatch.setattr(whisper_service, "sync_with_whisper", _fake_sync)
    monkeypatch.setattr(settings_module.settings_service, "get", _fake_get)
    monkeypatch.setattr(settings_module.settings_service, "get_bool", _fake_get_bool)

    resp = await async_client.post(
        f"/api/films/{film.id}/sync-subtitles",
        params={"subtitle_path": sub},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "syncing"

    # Let the background task run and reach the (mocked) Whisper sync.
    for _ in range(20):
        if calls:
            break
        await asyncio.sleep(0.01)
    assert len(calls) == 1
    video_arg, sub_arg, film_arg, model_arg, whisperx_arg = calls[0]
    assert video_arg == str(video)
    assert os.path.realpath(sub_arg) == os.path.realpath(sub)
    assert film_arg == film.id
    assert whisperx_arg is False
