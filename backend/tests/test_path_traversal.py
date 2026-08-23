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


# ─── install_translation error mapping ───────────────────────────────────────

def _output_root(film_id: str, tmp_path):
    """Point workdir's OUTPUT_BASE at a tmp dir and return the film's output dir."""
    import app.services.workdir as workdir
    out_base = tmp_path / "output"
    out_base.mkdir(exist_ok=True)
    workdir.OUTPUT_BASE = str(out_base)
    return os.path.join(str(out_base), film_id)


def _write_srt(path: str, text: str = "1\n00:00:00,000 --> 00:00:01,000\nHi\n") -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    return path


async def _make_installable_film(async_session, tmp_path, monkeypatch):
    """Film with a local source dir + an SRT in its (tmp) output dir.

    Returns (film, source_dir, srt_path).
    """
    from app.models.database import Film
    source_dir = tmp_path / "source"
    source_dir.mkdir(exist_ok=True)
    video = source_dir / "Movie.Name.mkv"
    video.write_text("not a real video")

    film = Film(
        title="T", year=2020, source_language="en", target_language="fr",
        path=str(source_dir), video_path=str(video),
    )
    async_session.add(film)
    await async_session.commit()
    await async_session.refresh(film)

    out_dir = _output_root(film.id, tmp_path)
    srt_path = _write_srt(os.path.join(out_dir, "Movie.Name.fr.2026-01-01_00-00.srt"))
    return film, source_dir, srt_path


async def test_install_translation_success(async_client, async_session, tmp_path, monkeypatch):
    film, source_dir, srt_path = await _make_installable_film(async_session, tmp_path, monkeypatch)

    r = await async_client.post(
        f"/api/films/{film.id}/translations/install",
        json={"path": srt_path},
    )
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "installed"
    assert data["backup"] is None

    dest = os.path.join(str(source_dir), "Movie.Name.fre.srt")
    assert data["destination"] == dest
    assert os.path.isfile(dest)
    with open(dest) as f:
        assert "Hi" in f.read()


async def test_install_translation_missing_file_is_404(async_client, async_session, tmp_path, monkeypatch):
    film, source_dir, srt_path = await _make_installable_film(async_session, tmp_path, monkeypatch)
    missing = os.path.join(os.path.dirname(srt_path), "Does.Not.Exist.srt")

    r = await async_client.post(
        f"/api/films/{film.id}/translations/install",
        json={"path": missing},
    )
    assert r.status_code == 404
    assert "not found" in r.json()["detail"].lower()


async def test_install_translation_missing_source_dir_is_409(async_client, async_session, tmp_path, monkeypatch):
    # Film path points to a directory that does not exist (mount down / never mounted).
    from app.models.database import Film
    film, source_dir, srt_path = await _make_installable_film(async_session, tmp_path, monkeypatch)
    film.path = str(tmp_path / "not-mounted")  # does not exist
    await async_session.commit()

    r = await async_client.post(
        f"/api/films/{film.id}/translations/install",
        json={"path": srt_path},
    )
    assert r.status_code == 409
    assert "source directory" in r.json()["detail"].lower()


async def test_install_translation_copy_failure_is_502_not_500(async_client, async_session, tmp_path, monkeypatch):
    # Simulate a dead SSHFS mount / read-only source: the copy raises OSError.
    import shutil
    film, source_dir, srt_path = await _make_installable_film(async_session, tmp_path, monkeypatch)

    def _boom(*a, **k):
        raise OSError("Transport endpoint is not connected")
    monkeypatch.setattr(shutil, "copy2", _boom)

    r = await async_client.post(
        f"/api/films/{film.id}/translations/install",
        json={"path": srt_path},
    )
    assert r.status_code == 502
    assert "mount" in r.json()["detail"].lower()


async def test_install_translation_source_lookup_failure_is_502_not_500(async_client, async_session, tmp_path, monkeypatch):
    # An unexpected error while locating the source dir (e.g. SSH connect error)
    # must surface as a clean 502, never a bare 500.
    import app.services.install_service as install_service
    film, source_dir, srt_path = await _make_installable_film(async_session, tmp_path, monkeypatch)

    async def _boom(film, session):
        raise RuntimeError("SSH connection refused")
    monkeypatch.setattr(install_service, "find_film_source_dir", _boom)

    r = await async_client.post(
        f"/api/films/{film.id}/translations/install",
        json={"path": srt_path},
    )
    assert r.status_code == 502
    assert "unavailable" in r.json()["detail"].lower()
