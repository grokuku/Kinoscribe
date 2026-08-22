"""
Upload safety tests — client-supplied filenames on POST /api/tasks/{film_id}/upload
must never allow writing outside the film's uploads directory.

Regression coverage for the critical arbitrary-file-write found in
upload_subtitle_and_start (file.filename joined onto uploads dir unchecked).
"""

import os

import pytest

from app.core.fs_safety import safe_upload_path, sanitize_upload_filename
from app.models.database import TranslationTask
from app.services.workdir import clean_all_for_film

SRT_BYTES = b"1\n00:00:01,000 --> 00:00:02,000\nHello\n"


# ─── Unit tests: fs_safety helpers ──────────────────────────────────────────

class TestSanitizeUploadFilename:
    def test_plain_name_passes_through(self):
        assert sanitize_upload_filename("mon_film.en.srt") == "mon_film.en.srt"

    def test_missing_name_uses_fallback(self):
        assert sanitize_upload_filename(None) == "subtitle.srt"
        assert sanitize_upload_filename("") == "subtitle.srt"

    def test_traversal_rejected(self):
        with pytest.raises(ValueError):
            sanitize_upload_filename("../../../etc/cron.d/evil.srt")

    def test_absolute_path_rejected(self):
        with pytest.raises(ValueError):
            sanitize_upload_filename("/app/app/main.py")

    def test_windows_separators_rejected(self):
        with pytest.raises(ValueError):
            sanitize_upload_filename("..\\..\\evil.srt")

    def test_unusable_names_rejected(self):
        for bad in (".", "..", "../../", "/", "sub/dir/movie.srt"):
            with pytest.raises(ValueError):
                sanitize_upload_filename(bad)

    def test_nul_byte_rejected(self):
        with pytest.raises(ValueError):
            sanitize_upload_filename("evil\x00.srt")


class TestSafeUploadPath:
    def test_bare_basename_stays_inside_root(self, tmp_path):
        target = safe_upload_path(str(tmp_path), "movie.en.srt")
        assert target == os.path.join(os.path.realpath(str(tmp_path)), "movie.en.srt")

    def test_traversal_name_rejected(self, tmp_path):
        with pytest.raises(ValueError):
            safe_upload_path(str(tmp_path), "../../../evil.srt")

    def test_absolute_target_rejected(self, tmp_path):
        with pytest.raises(ValueError):
            safe_upload_path(str(tmp_path), "/etc/passwd")

    def test_root_itself_rejected(self, tmp_path):
        with pytest.raises(ValueError):
            safe_upload_path(str(tmp_path), ".")


# ─── API-level tests ────────────────────────────────────────────────────────

def _uploads_dir_for(film_id: str) -> str:
    """Absolute uploads dir for a film, matching app/services/workdir.py."""
    return os.path.abspath(os.path.join("data", "work", film_id, "uploads"))


async def _create_film(async_client) -> str:
    resp = await async_client.post("/api/films/", json={"title": "Upload Safety"})
    assert resp.status_code == 201
    return resp.json()["id"]


async def _upload(async_client, film_id: str, filename):
    return await async_client.post(
        f"/api/tasks/{film_id}/upload",
        files={"file": (filename, SRT_BYTES, "application/x-subrip")},
    )


def _assert_nothing_written(film_id: str):
    """No file may exist in the film's uploads dir after a rejection
    (the dir itself may legitimately not be created at all)."""
    uploads = _uploads_dir_for(film_id)
    assert not os.path.isdir(uploads) or os.listdir(uploads) == []


class TestUploadEndpointSafety:
    async def test_traversal_filename_rejected_and_no_escape_write(self, async_client):
        """'../../../etc/cron.d/evil.srt' → 400, nothing written outside uploads."""
        film_id = await _create_film(async_client)
        try:
            uploads = _uploads_dir_for(film_id)
            # Where the pre-fix vulnerable code would have written this payload.
            escape_target = os.path.abspath(
                os.path.join(uploads, "../../../etc/cron.d/evil.srt"))
            assert not escape_target.startswith(uploads + os.sep)  # indeed outside
            existed_before = os.path.exists(escape_target)

            resp = await _upload(async_client, film_id,
                                 "../../../etc/cron.d/evil.srt")

            assert resp.status_code == 400
            if not existed_before:
                assert not os.path.exists(escape_target)
            # No partial/sanitized copy either — rejected before any write.
            _assert_nothing_written(film_id)
        finally:
            clean_all_for_film(film_id)

    async def test_absolute_path_filename_rejected_and_source_untouched(self, async_client):
        """'/app/app/main.py' → 400, the absolute target is never touched."""
        film_id = await _create_film(async_client)
        try:
            marker = "/app/app/main.py"
            before = None
            if os.path.isfile(marker):
                with open(marker, "rb") as f:
                    before = f.read()

            resp = await _upload(async_client, film_id, "/app/app/main.py")

            assert resp.status_code == 400
            if before is None:
                assert not os.path.isfile(marker)
            else:
                with open(marker, "rb") as f:
                    assert f.read() == before
            _assert_nothing_written(film_id)
        finally:
            clean_all_for_film(film_id)

    async def test_unusable_and_disguised_names_rejected(self, async_client):
        """'.', '..', backslash traversal and sub-dir names are all refused."""
        film_id = await _create_film(async_client)
        try:
            for bad in (".", "..", "../../", "..\\..\\..\\x", "sub/dir/movie.srt",
                        "   "):
                resp = await _upload(async_client, film_id, bad)
                assert resp.status_code == 400, bad
            _assert_nothing_written(film_id)
        finally:
            clean_all_for_film(film_id)


class TestUploadHappyPath:
    async def test_normal_upload_creates_task_readable_by_workflow(
        self, async_client, async_session
    ):
        """A plain 'mon_film.srt' upload works end-to-end: 201, file stored
        inside uploads, task created pointing at that exact file, and the
        file parses (workflow phase 1)."""
        film_id = await _create_film(async_client)
        try:
            resp = await _upload(async_client, film_id, "mon_film.en.srt")
            assert resp.status_code == 201
            data = resp.json()
            assert data["status"] == "pending"
            assert data["source_filename"] == "mon_film.en.srt"

            saved = os.path.join(
                os.path.realpath(_uploads_dir_for(film_id)), "mon_film.en.srt")
            assert os.path.isfile(saved)
            with open(saved, "rb") as f:
                assert f.read() == SRT_BYTES

            task = await async_session.get(TranslationTask, data["id"])
            assert task is not None
            assert os.path.realpath(task.source_path) == saved  # workflow uses THIS file
            assert task.source_language == "en"
            assert task.source_format == "srt"

            from app.services.subtitle_service import SubtitleService
            parsed = SubtitleService().parse_file(task.source_path)
            assert "Hello" in [line.text for line in parsed.lines]
        finally:
            clean_all_for_film(film_id)

    async def test_missing_filename_falls_back_to_subtitle_srt(self, async_client, async_session):
        """Multipart part without a usable filename → fallback 'subtitle.srt'.

        Restored regression test (it had been deleted instead of fixed).
        Root cause of the original failure — fixed in CODE: Starlette parses a
        multipart part lacking a non-empty `filename` attribute as a plain text
        FIELD, so the route's strict `UploadFile = File(...)` signature answered
        422 before the fallback could ever apply. The route now accepts
        Union[UploadFile, str] and treats a bare-string part as file content
        named with the fallback.
        """
        film_id = await _create_film(async_client)
        try:
            resp = await async_client.post(
                f"/api/tasks/{film_id}/upload",
                # filename=None → httpx omits the filename attribute entirely.
                files={"file": (None, SRT_BYTES, "application/x-subrip")},
            )
            assert resp.status_code == 201, resp.text
            data = resp.json()
            assert data["source_filename"] == "subtitle.srt"

            saved = os.path.join(
                os.path.realpath(_uploads_dir_for(film_id)), "subtitle.srt")
            assert os.path.isfile(saved)
            with open(saved, "rb") as f:
                assert f.read() == SRT_BYTES

            task = await async_session.get(TranslationTask, data["id"])
            assert task is not None
            assert task.source_filename == "subtitle.srt"
            # No language tag in the fallback name → "und" must be treated as
            # undetected, i.e. default to "en" (never persist "und").
            assert task.source_language == "en"

            # Atomic publish: exactly one file on disk, no leftover *.tmp.
            uploads_real = os.path.realpath(_uploads_dir_for(film_id))
            assert sorted(os.listdir(uploads_real)) == ["subtitle.srt"]
        finally:
            clean_all_for_film(film_id)

    async def test_reupload_same_name_overwrites_in_place(self, async_client):
        """Re-uploading the same sanitized name replaces the previous file."""
        film_id = await _create_film(async_client)
        try:
            first = await _upload(async_client, film_id, "movie.srt")
            assert first.status_code == 201
            second = await async_client.post(
                f"/api/tasks/{film_id}/upload",
                files={"file": ("movie.srt", b"1\n00:00:01,000 --> 00:00:02,000\nNew\n",
                                "application/x-subrip")},
            )
            assert second.status_code == 201

            saved = os.path.join(
                os.path.realpath(_uploads_dir_for(film_id)), "movie.srt")
            with open(saved, "rb") as f:
                assert b"New" in f.read()
        finally:
            clean_all_for_film(film_id)

    async def test_whitespace_only_filename_rejected(self, async_client):
        """A blank client filename carries no usable name → rejected (strict
        policy); the 'subtitle.srt' fallback only applies to a truly absent
        filename (part without filename attribute), which arrives as a text
        field — see test_missing_filename_falls_back_to_subtitle_srt."""
        film_id = await _create_film(async_client)
        try:
            resp = await _upload(async_client, film_id, "   ")
            assert resp.status_code == 400
            _assert_nothing_written(film_id)
        finally:
            clean_all_for_film(film_id)


# ─── Regression: persisted source_path must stay CWD-relative ───────────────

class TestUploadThenTranslateExisting:
    async def test_uploaded_source_path_feeds_translate_existing_without_500(
        self, async_client, async_session
    ):
        """The CWD-relative source_path persisted by /upload must work VERBATIM
        as translate-existing's subtitle_path (201, no 500).

        Regression: safe_upload_path's absolute realpath once leaked into
        task.source_path while translate-existing compared it against its own
        RELATIVE dest_path — shutil.copy2 then copied the file onto itself
        (SameFileError → 500). With the relative join restored, both spellings
        are coherent again and no copy is attempted for an uploaded file.
        """
        film_id = await _create_film(async_client)
        try:
            up = await _upload(async_client, film_id, "mon_film.en.srt")
            assert up.status_code == 201
            task_id = up.json()["id"]

            # TaskOut does not expose source_path; read the persisted value.
            task = await async_session.get(TranslationTask, task_id)
            assert task is not None
            source_path = task.source_path

            # Stored relative to CWD like every other producer (workdir.py).
            assert not os.path.isabs(source_path), source_path
            assert source_path.replace(os.sep, "/").endswith(
                f"data/work/{film_id}/uploads/mon_film.en.srt")

            resp = await async_client.post(
                f"/api/tasks/{film_id}/translate-existing",
                json={"subtitle_path": source_path},
            )
            assert resp.status_code == 201, resp.text
        finally:
            clean_all_for_film(film_id)

    async def test_translate_existing_rejects_path_outside_allowed_roots(
        self, async_client, tmp_path
    ):
        """ensure_within-based guard: a real file outside work/output/film dirs
        is refused with 400 (symlinks resolved on both sides)."""
        film_id = await _create_film(async_client)
        try:
            evil = tmp_path / "secret.srt"
            evil.write_text("1\n00:00:01,000 --> 00:00:02,000\nNope\n")
            resp = await async_client.post(
                f"/api/tasks/{film_id}/translate-existing",
                json={"subtitle_path": str(evil)},
            )
            assert resp.status_code == 400
        finally:
            clean_all_for_film(film_id)


# ─── Hardening: size cap, atomic publish, symlink defense ──────────────────

class TestUploadHardening:
    def test_max_upload_bytes_default_is_10mb(self):
        from app.api.tasks import MAX_UPLOAD_BYTES
        assert MAX_UPLOAD_BYTES == 10 * 1024 * 1024

    async def test_oversized_upload_rejected_413_and_nothing_written(
        self, async_client, monkeypatch
    ):
        """Bodies larger than MAX_UPLOAD_BYTES are refused with 413 BEFORE any
        byte reaches disk. The limit is monkeypatched small to keep the test
        fast; the default value is pinned by test_max_upload_bytes_default_is_10mb."""
        from app.api import tasks as tasks_module
        monkeypatch.setattr(tasks_module, "MAX_UPLOAD_BYTES", 32)

        film_id = await _create_film(async_client)
        try:
            big = b"1\n00:00:01,000 --> 00:00:02,000\n" + b"x" * 32
            assert len(big) > 32
            resp = await async_client.post(
                f"/api/tasks/{film_id}/upload",
                files={"file": ("big.srt", big, "application/x-subrip")},
            )
            assert resp.status_code == 413
            _assert_nothing_written(film_id)  # not even a partial/.tmp file
        finally:
            clean_all_for_film(film_id)

    async def test_upload_at_exact_limit_is_accepted(self, async_client, monkeypatch):
        """Boundary: exactly MAX_UPLOAD_BYTES passes (only strictly larger is 413)."""
        from app.api import tasks as tasks_module
        monkeypatch.setattr(tasks_module, "MAX_UPLOAD_BYTES", 32)

        film_id = await _create_film(async_client)
        try:
            prefix = b"1\n00:00:01,000 --> 00:00:02,000\n"
            payload = prefix + b"x" * (32 - len(prefix))
            assert len(payload) == 32
            resp = await async_client.post(
                f"/api/tasks/{film_id}/upload",
                files={"file": ("exact.srt", payload, "application/x-subrip")},
            )
            assert resp.status_code == 201, resp.text
        finally:
            clean_all_for_film(film_id)

    async def test_symlink_planted_at_target_rejected_eloop(self, async_client):
        """F: a symlink planted at the exact target path must yield 400 via the
        O_NOFOLLOW/ELOOP OSError branch, and must never be written through."""
        film_id = await _create_film(async_client)
        try:
            uploads = _uploads_dir_for(film_id)
            os.makedirs(uploads, exist_ok=True)
            target = os.path.join(uploads, "movie.srt")
            try:
                # Self-referencing loop: realpath() resolves it to itself (still
                # 'inside' the root), so validation passes and the refusal comes
                # specifically from the O_NOFOLLOW open (ELOOP).
                os.symlink("movie.srt", target)
            except (OSError, NotImplementedError):
                pytest.skip("symlinks not supported on this platform")

            resp = await _upload(async_client, film_id, "movie.srt")
            assert resp.status_code == 400

            # The plant is untouched (no write-through, no blind replace before
            # detection) and no temp residue was left behind.
            assert os.path.islink(target)
            assert sorted(os.listdir(uploads)) == ["movie.srt"]
        finally:
            clean_all_for_film(film_id)
