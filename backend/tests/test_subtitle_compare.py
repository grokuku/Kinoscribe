"""
Tests for side-by-side subtitle comparison support.

Covers:
  - GET  /api/films/{id}/subtitles/compare  → merged upload + work + output list
    (with filename-language detection)
  - POST /api/films/{id}/subtitles/content  → structured content for a file in
    ANY of the three roots (uploads / work / output)
  - GET  /api/films/{id}/subtitles/content  → GET variant
  - 400 for a path outside every allowed root
  - 404 for a missing file inside a root
  - 404 for a missing film
"""

import os

import pytest

from app.models.database import Film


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


async def _make_film(async_session) -> Film:
    film = Film(title="Compare", year=2022, source_language="en", target_language="fr")
    async_session.add(film)
    await async_session.commit()
    await async_session.refresh(film)
    return film


def _write(path: str, content: str) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


SRT = """1
00:00:01,000 --> 00:00:04,500
Hello world

2
00:00:05,000 --> 00:00:08,200
Second line
"""


# ─── List comparison subtitles ─────────────────────────────────────────────

async def test_compare_list_merges_three_sources(async_client, async_session, isolated_dirs):
    from app.services.workdir import uploads_dir, extracted_subs_dir, whisper_dir, output_dir
    film = await _make_film(async_session)

    _write(os.path.join(uploads_dir(film.id), "movie.en.srt"), SRT)
    _write(os.path.join(extracted_subs_dir(film.id), "extracted.fr.srt"), SRT)
    _write(os.path.join(whisper_dir(film.id), "whisper.und.srt"), SRT)
    _write(os.path.join(output_dir(film.id), "Movie.Name.fr.srt"), SRT)

    resp = await async_client.get(f"/api/films/{film.id}/subtitles/compare")
    assert resp.status_code == 200
    items = resp.json()

    assert len(items) == 4
    assert {i["source"] for i in items} == {"upload", "work", "output"}

    by_name = {i["label"]: i for i in items}
    assert by_name["movie.en.srt"]["source"] == "upload"
    assert by_name["movie.en.srt"]["lang"] == "en"
    assert by_name["extracted.fr.srt"]["source"] == "work"
    assert by_name["extracted.fr.srt"]["lang"] == "fr"
    assert by_name["whisper.und.srt"]["source"] == "work"
    assert by_name["whisper.und.srt"]["lang"] == "und"
    assert by_name["Movie.Name.fr.srt"]["source"] == "output"
    assert by_name["Movie.Name.fr.srt"]["lang"] == "fr"

    # Paths must be absolute and directly usable by the content endpoint.
    for item in items:
        assert os.path.isabs(item["path"])
        assert os.path.isfile(item["path"])


async def test_compare_list_empty(async_client, async_session, isolated_dirs):
    film = await _make_film(async_session)
    resp = await async_client.get(f"/api/films/{film.id}/subtitles/compare")
    assert resp.status_code == 200
    assert resp.json() == []


async def test_compare_list_film_not_found(async_client):
    resp = await async_client.get("/api/films/nonexistent/subtitles/compare")
    assert resp.status_code == 404


# ─── Generic content reader ────────────────────────────────────────────────

async def test_content_read_from_each_root(async_client, async_session, isolated_dirs):
    from app.services.workdir import uploads_dir, extracted_subs_dir, output_dir
    film = await _make_film(async_session)

    up = _write(os.path.join(uploads_dir(film.id), "movie.en.srt"), SRT)
    wk = _write(os.path.join(extracted_subs_dir(film.id), "extracted.fr.srt"), SRT)
    out = _write(os.path.join(output_dir(film.id), "Movie.Name.fr.srt"), SRT)

    for path in (up, wk, out):
        resp = await async_client.post(
            f"/api/films/{film.id}/subtitles/content",
            json={"path": path},
        )
        assert resp.status_code == 200, path
        data = resp.json()
        assert data["filename"]
        assert data["line_count"] == 2
        assert data["lines"][0]["text"] == "Hello world"
        assert data["lines"][1]["text"] == "Second line"
        # Structured numeric timestamps (ms) so the frontend can align by time.
        assert data["lines"][0]["start"] == 1000
        assert data["lines"][0]["end"] == 4500
        assert data["lines"][1]["start"] == 5000
        assert data["lines"][1]["end"] == 8200


async def test_content_get_variant(async_client, async_session, isolated_dirs):
    from app.services.workdir import output_dir
    film = await _make_film(async_session)
    out = _write(os.path.join(output_dir(film.id), "Movie.Name.fr.srt"), SRT)

    resp = await async_client.get(
        f"/api/films/{film.id}/subtitles/content",
        params={"path": out},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["line_count"] == 2
    assert data["lines"][0]["start"] == 1000


async def test_content_rejects_path_outside_roots(async_client, async_session, isolated_dirs, tmp_path):
    film = await _make_film(async_session)
    evil = tmp_path / "secret.srt"
    evil.write_text(SRT, encoding="utf-8")

    resp = await async_client.post(
        f"/api/films/{film.id}/subtitles/content",
        json={"path": str(evil)},
    )
    assert resp.status_code == 400
    assert "outside allowed directories" in resp.json()["detail"]


async def test_content_missing_file_is_404(async_client, async_session, isolated_dirs):
    from app.services.workdir import output_dir
    film = await _make_film(async_session)
    missing = os.path.join(output_dir(film.id), "Does.Not.Exist.srt")

    resp = await async_client.post(
        f"/api/films/{film.id}/subtitles/content",
        json={"path": missing},
    )
    assert resp.status_code == 404
    assert "not found" in resp.json()["detail"].lower()


async def test_content_film_not_found(async_client):
    resp = await async_client.post(
        "/api/films/nonexistent/subtitles/content",
        json={"path": "/tmp/some.srt"},
    )
    assert resp.status_code == 404
