"""
Integration tests for Films API endpoints.
"""

import pytest
import pytest_asyncio


class TestFilmsCRUD:
    """Test create, read, update, delete lifecycle for films."""

    async def test_create_film(self, async_client):
        resp = await async_client.post("/api/films/", json={
            "title": "Inception",
            "year": 2010,
            "director": "Christopher Nolan",
            "source_language": "en",
            "target_language": "fr",
        })
        assert resp.status_code == 201
        data = resp.json()
        assert data["title"] == "Inception"
        assert data["year"] == 2010
        assert data["source_language"] == "en"
        assert data["target_language"] == "fr"
        assert "id" in data
        assert "characters" in data  # empty list by default

    async def test_create_film_minimal(self, async_client):
        """Only title is required, rest get defaults."""
        resp = await async_client.post("/api/films/", json={
            "title": "Minimal Film",
        })
        assert resp.status_code == 201
        data = resp.json()
        assert data["title"] == "Minimal Film"
        assert data["source_language"] == "en"
        assert data["target_language"] == "fr"

    async def test_list_films(self, async_client, sample_film):
        resp = await async_client.get("/api/films/")
        assert resp.status_code == 200
        films = resp.json()
        assert isinstance(films, list)
        assert len(films) >= 1
        titles = [f["title"] for f in films]
        assert "Inception" in titles

    async def test_get_film(self, async_client, sample_film):
        resp = await async_client.get(f"/api/films/{sample_film.id}")
        assert resp.status_code == 200
        data = resp.json()
        assert data["id"] == sample_film.id
        assert data["title"] == "Inception"
        assert data["year"] == 2010

    async def test_get_film_not_found(self, async_client):
        resp = await async_client.get("/api/films/nonexistent-id")
        assert resp.status_code == 404

    async def test_delete_film(self, async_client, sample_film):
        resp = await async_client.delete(f"/api/films/{sample_film.id}")
        assert resp.status_code == 204

        # Verify it's gone
        resp = await async_client.get(f"/api/films/{sample_film.id}")
        assert resp.status_code == 404

    async def test_delete_film_not_found(self, async_client):
        resp = await async_client.delete("/api/films/nonexistent")
        assert resp.status_code == 404

    async def test_delete_film_keeps_external_poster(self, async_client, async_session, tmp_path):
        """delete_film must NOT remove a poster_path outside the app's data/ dir."""
        from app.models.database import Film
        import os
        external = tmp_path / "source_poster.jpg"
        external.write_bytes(b"jpegdata")
        film = Film(title="SourceFilm", poster_path=str(external))
        async_session.add(film)
        await async_session.commit()
        await async_session.refresh(film)

        resp = await async_client.delete(f"/api/films/{film.id}")
        assert resp.status_code == 204
        # The source/media file must remain untouched.
        assert external.exists()

    async def test_delete_film_removes_cached_poster(self, async_client, async_session):
        """delete_film SHOULD remove a poster stored in the app's poster cache."""
        from app.models.database import Film
        from app.services.scanner_service import POSTER_CACHE_DIR
        import os
        os.makedirs(POSTER_CACHE_DIR, exist_ok=True)
        poster = os.path.join(POSTER_CACHE_DIR, "cached-test-film.jpg")
        with open(poster, "wb") as f:
            f.write(b"jpg")
        film = Film(title="CachedFilm", poster_path=poster)
        async_session.add(film)
        await async_session.commit()
        await async_session.refresh(film)

        resp = await async_client.delete(f"/api/films/{film.id}")
        assert resp.status_code == 204
        assert not os.path.exists(poster)

    async def test_get_film_characters(self, async_client, sample_film):
        resp = await async_client.get(f"/api/films/{sample_film.id}/characters")
        assert resp.status_code == 200
        chars = resp.json()
        assert isinstance(chars, list)
        # Initially no characters
        assert chars == []

    async def test_get_film_glossary(self, async_client, sample_film):
        resp = await async_client.get(f"/api/films/{sample_film.id}/glossary")
        assert resp.status_code == 200
        glossary = resp.json()
        assert isinstance(glossary, list)
        assert glossary == []

    async def test_get_film_lore(self, async_client, sample_film):
        resp = await async_client.get(f"/api/films/{sample_film.id}/lore")
        assert resp.status_code == 200
        data = resp.json()
        assert data["lore_summary"] is None
        assert data["task_id"] is None

    async def test_get_film_poster_no_poster(self, async_client, sample_film):
        """When film has no poster_path, return 404."""
        resp = await async_client.get(f"/api/films/{sample_film.id}/poster")
        assert resp.status_code == 404

    async def test_get_film_subtitles_empty(self, async_client, sample_film):
        resp = await async_client.get(f"/api/films/{sample_film.id}/subtitles")
        assert resp.status_code == 200
        subtitles = resp.json()
        assert isinstance(subtitles, list)
        assert subtitles == []  # No uploaded or scanner subtitles


class TestTasksAPI:
    """Tests for the tasks endpoints."""

    async def test_list_tasks_empty(self, async_client):
        resp = await async_client.get("/api/tasks/")
        assert resp.status_code == 200
        tasks = resp.json()
        assert tasks == []

    async def test_get_task_not_found(self, async_client):
        resp = await async_client.get("/api/tasks/nonexistent")
        assert resp.status_code == 404

    async def test_upload_subtitle_film_not_found(self, async_client):
        """Uploading to a non-existent film returns 404."""
        resp = await async_client.post(
            "/api/tasks/nonexistent/upload",
            files={"file": ("test.srt", b"1\n00:00:01,000 --> 00:00:02,000\nHello\n")},
        )
        assert resp.status_code == 404

    async def test_translate_existing_film_not_found(self, async_client):
        resp = await async_client.post(
            "/api/tasks/nonexistent/translate-existing",
            json={"subtitle_path": "/some/file.srt"},
        )
        assert resp.status_code == 404

    async def test_sync_subtitles_blocks_path_traversal(self, async_client, async_session, tmp_path):
        """sync-subtitles must reject a subtitle_path escaping allowed dirs."""
        from app.models.database import Film
        import os
        video = tmp_path / "movie.mkv"
        video.write_bytes(b"video")
        film = Film(title="SyncFilm", video_path=str(video))
        async_session.add(film)
        await async_session.commit()
        await async_session.refresh(film)

        resp = await async_client.post(
            f"/api/films/{film.id}/sync-subtitles",
            params={"subtitle_path": "../../../etc/passwd"},
        )
        assert resp.status_code == 400
        assert "Access denied" in resp.json()["detail"]

    async def test_sync_subtitles_accepts_work_path(self, async_client, async_session, tmp_path):
        """sync-subtitles accepts a valid subtitle file inside the work dir."""
        from app.models.database import Film
        from app.services.workdir import uploads_dir
        import os
        video = tmp_path / "movie.mkv"
        video.write_bytes(b"video")
        film = Film(title="SyncFilm2", video_path=str(video))
        async_session.add(film)
        await async_session.commit()
        await async_session.refresh(film)

        up = uploads_dir(film.id)
        os.makedirs(up, exist_ok=True)
        sub = os.path.join(up, "movie.srt")
        with open(sub, "w", encoding="utf-8") as f:
            f.write("1\n00:00:01,000 --> 00:00:02,000\nHi\n")

        resp = await async_client.post(
            f"/api/films/{film.id}/sync-subtitles",
            params={"subtitle_path": sub},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "syncing"

    async def test_sync_subtitles_accepts_legacy_data_uploads(self, async_client, async_session, tmp_path):
        """sync-subtitles accepts a subtitle inside the legacy data/uploads root."""
        from app.models.database import Film
        import os
        video = tmp_path / "movie.mkv"
        video.write_bytes(b"video")
        film = Film(title="SyncFilm3", video_path=str(video))
        async_session.add(film)
        await async_session.commit()
        await async_session.refresh(film)

        legacy = os.path.join("data", "uploads", film.id)
        os.makedirs(legacy, exist_ok=True)
        sub = os.path.join(legacy, "movie.srt")
        with open(sub, "w", encoding="utf-8") as f:
            f.write("1\n00:00:01,000 --> 00:00:02,000\nHi\n")

        resp = await async_client.post(
            f"/api/films/{film.id}/sync-subtitles",
            params={"subtitle_path": sub},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "syncing"

    async def test_translate_existing_und_requested_uses_detected_lang(self, async_client, async_session):
        """When source_language is 'und', a detected filename language must win."""
        from app.models.database import Film
        from app.services.workdir import uploads_dir
        import os
        film = Film(title="LangFilm")
        async_session.add(film)
        await async_session.commit()
        await async_session.refresh(film)

        up = uploads_dir(film.id)
        os.makedirs(up, exist_ok=True)
        sub = os.path.join(up, "movie.fre.srt")
        with open(sub, "w", encoding="utf-8") as f:
            f.write("1\n00:00:01,000 --> 00:00:02,000\nBonjour\n")

        resp = await async_client.post(
            f"/api/tasks/{film.id}/translate-existing",
            json={"subtitle_path": sub, "source_language": "und"},
        )
        assert resp.status_code == 201
        # 'und' must not override the detected 'fre'.
        from sqlalchemy import select
        from app.models.database import TranslationTask
        result = await async_session.execute(
            select(TranslationTask).where(TranslationTask.film_id == film.id)
        )
        task = result.scalars().first()
        assert task is not None
        assert task.source_language == "fre"
