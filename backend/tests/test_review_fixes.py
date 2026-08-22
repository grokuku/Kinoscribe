"""
Tests for the review-wave-5 minor corrections:

a) films.stream_film_video re-raises the HTTPException from _ensure_local_video
   instead of swallowing it into a misleading 404.
b) films.enrich_film_metadata writes the poster atomically (.tmp + os.replace)
   and only sets film.poster_path on success.
c) install_service._get_filesystem_for_film only connects an SSH source when
   the film path actually lives under that source's remote root.
"""

import os

import pytest


# ─── (a) stream_film_video preserves error codes ─────────────────────────

async def test_stream_video_preserves_502_from_ensure_local(
    async_client, async_session, monkeypatch
):
    from fastapi import HTTPException
    from app.models.database import Film
    import app.api.films as films_mod

    film = Film(title="X", video_path="/tmp/movie.mkv")
    async_session.add(film)
    await async_session.commit()
    await async_session.refresh(film)

    async def _boom(film, session):
        raise HTTPException(status_code=502, detail="SSH connection failed")

    monkeypatch.setattr(films_mod, "_ensure_local_video", _boom)

    resp = await async_client.get(f"/api/films/{film.id}/video-stream")
    assert resp.status_code == 502
    assert "SSH connection failed" in resp.json()["detail"]


async def test_stream_video_preserves_400_from_ensure_local(
    async_client, async_session, monkeypatch
):
    from fastapi import HTTPException
    from app.models.database import Film
    import app.api.films as films_mod

    film = Film(title="X", video_path="/tmp/movie.mkv")
    async_session.add(film)
    await async_session.commit()
    await async_session.refresh(film)

    async def _boom(film, session):
        raise HTTPException(status_code=400, detail="No video available")

    monkeypatch.setattr(films_mod, "_ensure_local_video", _boom)

    resp = await async_client.get(f"/api/films/{film.id}/video-stream")
    assert resp.status_code == 400


# ─── (b) enrich_film_metadata atomic poster write ────────────────────────

class _FakeResp:
    def __init__(self, data=b"poster-bytes"):
        self._data = data
    def read(self):
        return self._data
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


class _MetaResult:
    def __init__(self, poster_url):
        self.poster_url = poster_url
        self.title = None
        self.year = None
        self.director = None
        self.plot = None
        self.imdb_id = None
        self.rating = None
        self.genres = None
        self.cast = []
        self.source = "mock"


def _cache_dir():
    return os.path.join(os.path.dirname(__file__), "..", "app", "api", "..", "..", "data", "posters")


def _allow_poster_url(monkeypatch):
    """Bypass the SSRF host-resolution guard (it resolves real DNS and can hit
    an unrelated ipaddress quirk in this Python). We only test the atomic write."""
    import app.core.net_safety as net_safety
    monkeypatch.setattr(net_safety, "assert_safe_destination", lambda url, allow_private=False: url)


async def test_enrich_poster_written_atomically_and_path_set(
    async_client, async_session, monkeypatch
):
    import urllib.request
    from app.models.database import Film
    import app.services.metadata_service as ms

    film = Film(title="T", source_language="en", target_language="fr")
    async_session.add(film)
    await async_session.commit()
    await async_session.refresh(film)

    async def _fake_enrich(**kw):
        return _MetaResult("https://example.com/poster.jpg")
    monkeypatch.setattr(ms, "enrich_film_metadata", _fake_enrich)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _FakeResp(b"poster-bytes"))
    _allow_poster_url(monkeypatch)
    cache_dir = _cache_dir()
    os.makedirs(cache_dir, exist_ok=True)
    target = os.path.normpath(os.path.join(cache_dir, f"{film.id}.jpg"))
    try:
        resp = await async_client.post(f"/api/films/{film.id}/enrich")
        assert resp.status_code == 200

        await async_session.refresh(film)
        assert os.path.normpath(film.poster_path) == target
        assert os.path.isfile(target)
        with open(target, "rb") as f:
            assert f.read() == b"poster-bytes"
        # The temp file must not linger.
        assert not os.path.exists(target + ".tmp")
    finally:
        for p in (target, target + ".tmp"):
            if os.path.exists(p):
                os.remove(p)


async def test_enrich_poster_failure_leaves_no_path(
    async_client, async_session, monkeypatch
):
    import urllib.request
    from app.models.database import Film
    import app.services.metadata_service as ms

    film = Film(title="T", source_language="en", target_language="fr")
    async_session.add(film)
    await async_session.commit()
    await async_session.refresh(film)

    async def _fake_enrich(**kw):
        return _MetaResult("https://example.com/poster.jpg")
    monkeypatch.setattr(ms, "enrich_film_metadata", _fake_enrich)
    _allow_poster_url(monkeypatch)

    def _boom(*a, **k):
        raise RuntimeError("network down")
    monkeypatch.setattr(urllib.request, "urlopen", _boom)

    cache_dir = _cache_dir()
    os.makedirs(cache_dir, exist_ok=True)
    target = os.path.join(cache_dir, f"{film.id}.jpg")
    try:
        resp = await async_client.post(f"/api/films/{film.id}/enrich")
        # Failure to fetch the poster must not be a 500 — metadata still enriched.
        assert resp.status_code == 200

        await async_session.refresh(film)
        assert film.poster_path is None
        assert not os.path.exists(target)
        assert not os.path.exists(target + ".tmp")
    finally:
        for p in (target, target + ".tmp"):
            if os.path.exists(p):
                os.remove(p)


# ─── (c) install_service SSH source filtering ─────────────────────────────

async def test_get_filesystem_skips_ssh_source_not_under_remote(async_session):
    from app.models.database import Film, Library, LibrarySource
    from app.services.install_service import _get_filesystem_for_film

    lib = Library(name="L")
    async_session.add(lib)
    await async_session.commit()
    await async_session.refresh(lib)

    src = LibrarySource(
        library_id=lib.id,
        source_type="ssh",
        path="/remote",
        ssh_remote_path="/remote",
        ssh_host="host.example.com",
        enabled=True,
        mount_point=None,
    )
    async_session.add(src)
    await async_session.commit()

    # Film path is NOT under the source's remote root → must NOT be targeted.
    film = Film(title="F", library_id=lib.id, path="/elsewhere/Film")
    async_session.add(film)
    await async_session.commit()
    await async_session.refresh(film)

    fs, source_info = await _get_filesystem_for_film(film, async_session)
    assert fs is None
    assert source_info == film.path


async def test_get_filesystem_targets_ssh_source_under_remote(async_session, monkeypatch):
    from app.models.database import Film, Library, LibrarySource
    import app.services.install_service as install_service

    lib = Library(name="L")
    async_session.add(lib)
    await async_session.commit()
    await async_session.refresh(lib)

    src = LibrarySource(
        library_id=lib.id,
        source_type="ssh",
        path="/remote",
        ssh_remote_path="/remote",
        ssh_host="host.example.com",
        enabled=True,
        mount_point=None,
    )
    async_session.add(src)
    await async_session.commit()

    film = Film(title="F", library_id=lib.id, path="/remote/Film")
    async_session.add(film)
    await async_session.commit()
    await async_session.refresh(film)

    class FakeSSH:
        def __init__(self, *a, **k):
            self.connected = False
        async def connect(self):
            self.connected = True
        async def disconnect(self):
            pass

    monkeypatch.setattr(install_service, "SSHFilesystem", FakeSSH)

    fs, source_info = await install_service._get_filesystem_for_film(film, async_session)
    assert isinstance(fs, FakeSSH)
    assert fs.connected is True
    assert source_info == src


async def test_get_filesystem_segment_boundary_not_under_remote(async_session):
    """A sibling path that merely shares a prefix must NOT be targeted:
    source root /remote must not match /remote2/... (segment boundary)."""
    from app.models.database import Film, Library, LibrarySource
    from app.services.install_service import _get_filesystem_for_film

    lib = Library(name="L")
    async_session.add(lib)
    await async_session.commit()
    await async_session.refresh(lib)

    src = LibrarySource(
        library_id=lib.id,
        source_type="ssh",
        path="/remote",
        ssh_remote_path="/remote",
        ssh_host="host.example.com",
        enabled=True,
        mount_point=None,
    )
    async_session.add(src)
    await async_session.commit()

    # /remote2 shares the prefix /remote but is NOT under the source root.
    film = Film(title="F", library_id=lib.id, path="/remote2/Film")
    async_session.add(film)
    await async_session.commit()
    await async_session.refresh(film)

    fs, source_info = await _get_filesystem_for_film(film, async_session)
    assert fs is None
    assert source_info == film.path
