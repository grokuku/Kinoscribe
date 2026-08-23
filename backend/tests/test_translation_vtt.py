"""
Tests for GET /api/films/{film_id}/translations/vtt — WebVTT preview endpoint.

Covers:
  - SRT → WebVTT conversion (WEBVTT header, comma → dot timestamps)
  - files already in WebVTT served as-is
  - paths outside the film's output/work roots → 400
  - missing files → 404
  - missing film → 404
"""

import os
import re

import pytest

from app.models.database import Film


SRT_CONTENT = """1
00:00:01,000 --> 00:00:04,500
[COBB]: What is the most resilient parasite?

2
00:00:05,000 --> 00:00:08,200
An idea. A single idea from the human mind.
"""


async def _make_film(async_session) -> Film:
    film = Film(title="VTT Preview", year=2021, source_language="en", target_language="fr")
    async_session.add(film)
    await async_session.commit()
    await async_session.refresh(film)
    return film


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


def _write(path: str, content: str) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


async def test_srt_converted_to_webvtt(async_client, async_session, isolated_dirs):
    from app.services.workdir import output_dir
    film = await _make_film(async_session)
    path = _write(os.path.join(output_dir(film.id), "Movie.Name.fr.2026-01-01_10-00.srt"), SRT_CONTENT)

    resp = await async_client.get(f"/api/films/{film.id}/translations/vtt", params={"path": path})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/vtt")
    assert "charset" in resp.headers["content-type"].lower()
    assert resp.headers["cache-control"] == "no-cache"

    body = resp.text
    assert body.startswith("WEBVTT")
    assert "00:00:01.000 --> 00:00:04.500" in body
    assert "00:00:05.000 --> 00:00:08.200" in body
    # No comma-style timestamps left after conversion.
    assert not re.search(r"\d{1,2}:\d{2}:\d{2},\d{3}", body)
    # Subtitle text is preserved verbatim.
    assert "[COBB]: What is the most resilient parasite?" in body
    assert "An idea. A single idea from the human mind." in body


async def test_srt_with_bom_converted_to_webvtt(async_client, async_session, isolated_dirs):
    from app.services.workdir import output_dir
    film = await _make_film(async_session)
    path = _write(
        os.path.join(output_dir(film.id), "Movie.Name.fr.srt"),
        "\ufeff1\n00:00:01,000 --> 00:00:02,000\nHi\n",
    )

    resp = await async_client.get(f"/api/films/{film.id}/translations/vtt", params={"path": path})
    assert resp.status_code == 200
    body = resp.text
    assert body.startswith("WEBVTT")
    assert "00:00:01.000 --> 00:00:02.000" in body


async def test_vtt_file_served_as_is(async_client, async_session, isolated_dirs):
    from app.services.workdir import output_dir
    film = await _make_film(async_session)
    vtt_content = "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello WebVTT\n"
    path = _write(os.path.join(output_dir(film.id), "Movie.Name.fr.vtt"), vtt_content)

    resp = await async_client.get(f"/api/films/{film.id}/translations/vtt", params={"path": path})
    assert resp.status_code == 200
    assert resp.text == vtt_content


async def test_srt_with_webvtt_header_served_as_is(async_client, async_session, isolated_dirs):
    from app.services.workdir import output_dir
    film = await _make_film(async_session)
    content = "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello\n"
    # .srt extension but already carries the WEBVTT header → served unchanged.
    path = _write(os.path.join(output_dir(film.id), "Movie.Name.fr.srt"), content)

    resp = await async_client.get(f"/api/films/{film.id}/translations/vtt", params={"path": path})
    assert resp.status_code == 200
    assert resp.text == content


async def test_vtt_accepts_work_dir_file(async_client, async_session, isolated_dirs):
    from app.services.workdir import work_dir
    film = await _make_film(async_session)
    path = _write(os.path.join(work_dir(film.id), "subs", "movie.srt"), SRT_CONTENT)

    resp = await async_client.get(f"/api/films/{film.id}/translations/vtt", params={"path": path})
    assert resp.status_code == 200
    assert resp.text.startswith("WEBVTT")
    assert "00:00:01.000 --> 00:00:04.500" in resp.text


async def test_vtt_rejects_path_outside_roots(async_client, async_session, isolated_dirs, tmp_path):
    film = await _make_film(async_session)
    evil = tmp_path / "secret.srt"
    evil.write_text(SRT_CONTENT, encoding="utf-8")

    resp = await async_client.get(f"/api/films/{film.id}/translations/vtt", params={"path": str(evil)})
    assert resp.status_code == 400


async def test_vtt_missing_file_is_404(async_client, async_session, isolated_dirs):
    from app.services.workdir import output_dir
    film = await _make_film(async_session)
    missing = os.path.join(output_dir(film.id), "Does.Not.Exist.srt")

    resp = await async_client.get(f"/api/films/{film.id}/translations/vtt", params={"path": missing})
    assert resp.status_code == 404


async def test_vtt_film_not_found_is_404(async_client):
    resp = await async_client.get(
        "/api/films/nonexistent/translations/vtt",
        params={"path": "/tmp/some.srt"},
    )
    assert resp.status_code == 404
