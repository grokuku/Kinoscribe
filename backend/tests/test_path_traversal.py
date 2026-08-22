"""
Path traversal tests — the fs_safety guard and the films API endpoints.
"""

import os

import pytest

from app.core.fs_safety import ensure_within
from app.models.database import Film


def test_reject_parent_traversal(tmp_path):
    root = tmp_path / "output"
    root.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret")

    with pytest.raises(ValueError):
        ensure_within(str(root), str(secret))

    with pytest.raises(ValueError):
        ensure_within(str(root), os.path.join(str(root), "..", "secret.txt"))


def test_reject_symlink_escape(tmp_path):
    root = tmp_path / "output"
    root.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret")
    link = root / "evil.srt"
    try:
        os.symlink(str(secret), str(link))
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not supported on this platform")

    with pytest.raises(ValueError):
        ensure_within(str(root), str(link))


def test_allow_output_file(tmp_path):
    root = tmp_path / "output"
    root.mkdir()
    f = root / "movie.fr.srt"
    f.write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n")

    assert ensure_within(str(root), str(f)) == str(f)


def test_reject_empty_path(tmp_path):
    root = tmp_path / "output"
    root.mkdir()
    with pytest.raises(ValueError):
        ensure_within(str(root), "")
    with pytest.raises(ValueError):
        ensure_within(str(root), "   ")


def test_reject_directory(tmp_path):
    root = tmp_path / "output"
    root.mkdir()
    with pytest.raises(ValueError):
        ensure_within(str(root), str(root))


# ─── API-level traversal guard ──────────────────────────────────────────────

async def _make_film(async_session):
    film = Film(title="T", year=2020, source_language="en", target_language="fr")
    async_session.add(film)
    await async_session.commit()
    await async_session.refresh(film)
    return film


async def test_read_translation_rejects_traversal(async_client, async_session, tmp_path):
    film = await _make_film(async_session)

    # A file OUTSIDE the film's output/work directories.
    evil = tmp_path / "secret.srt"
    evil.write_text("1\n00:00:00,000 --> 00:00:01,000\nNope\n")

    r = await async_client.post(
        f"/api/films/{film.id}/translations/content",
        json={"path": str(evil)},
    )
    assert r.status_code == 400


async def test_install_translation_rejects_traversal(async_client, async_session, tmp_path):
    film = await _make_film(async_session)
    evil = tmp_path / "evil.srt"
    evil.write_text("1\n00:00:00,000 --> 00:00:01,000\nNope\n")
    film.video_path = "/tmp/nonexistent.mp4"

    r = await async_client.post(
        f"/api/films/{film.id}/translations/install",
        json={"path": str(evil)},
    )
    assert r.status_code == 400
