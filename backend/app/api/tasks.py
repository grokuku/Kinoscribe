"""
Translation task routes: start, monitor, download.
"""

import os
import asyncio
from typing import List, Optional, Union
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Body, Request
from fastapi.responses import StreamingResponse
# Base class of fastapi.UploadFile: with a Union[UploadFile, str] parameter,
# pydantic instantiates the STARLETTE UploadFile, so isinstance checks must
# target the base to recognize real file parts.
from starlette.datastructures import UploadFile as StarletteUploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.services.task_runner import start_task, get_cancellation_token, cancel_task
from app.services.task_events import task_event_hub, drain_task_events
from app.services.cancellation import CancellationToken, TranslationCancelled
from app.core.database import get_session
from app.models.database import Film, TranslationTask, TaskStatusEnum, GlossaryEntry
from app.models.schemas import TaskOut, TaskProgressOut, GlossaryEntryOut
from app.services.llm_provider import OpenAIProvider
from app.services.subtitle_service import SubtitleService
from app.services.context_service import ContextService
from app.services.translation_service import TranslationService
from app.services.settings_service import settings_service

logger = get_logger(__name__)
router = APIRouter(prefix="/tasks", tags=["tasks"])

# Hard cap on uploaded subtitle size. Subtitles are small text files; anything
# beyond this is almost certainly abuse or a mistake, and reading it fully into
# memory would let a single request exhaust the process.
MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB


def _build_services_from_settings(base_url: str, api_key: str, model: str, cps_limit: int, allow_private=None):
    """Create service instances using runtime settings from DB."""
    llm = OpenAIProvider(base_url=base_url, api_key=api_key, model=model, allow_private=allow_private)
    sub_svc = SubtitleService(cps_limit=cps_limit)
    ctx = ContextService(llm)
    tx = TranslationService(llm, ctx, sub_svc)
    return llm, ctx, tx, sub_svc


# ─── Endpoints ──────────────────────────────────────────────────────────────

@router.post("/{film_id}/upload", response_model=TaskOut, status_code=201)
async def upload_subtitle_and_start(
    film_id: str,
    # Union[UploadFile, str]: a multipart part WITHOUT a (non-empty) filename
    # attribute is parsed by Starlette as a plain text field, not an UploadFile,
    # so the strict UploadFile-only signature answered 422 before the
    # "missing filename → subtitle.srt" fallback could ever apply. A bare
    # string part is treated as the file content with the fallback name.
    file: Union[UploadFile, str] = File(...),
    session: AsyncSession = Depends(get_session),
):
    """
    Upload a subtitle file for a film and automatically create a translation task.
    Source language is auto-detected from the filename (e.g. film.en.srt → en).
    A missing client filename falls back to "subtitle.srt".
    """
    from app.services.scanner_service import parse_subtitle_filename

    film = await session.get(Film, film_id)
    if not film:
        raise HTTPException(404, "Film not found")

    # Save uploaded file to work dir
    # CRIT-SEC: `file.filename` is client-controlled and must never be joined
    # onto a server directory as-is ("../../etc/cron.d/x" or "/abs/path" would
    # write arbitrary files). Sanitize to a plain basename and confine the
    # target inside the film's uploads dir; reject anything suspicious.
    # The sanitized original name is kept on disk because the workflow depends
    # on it: language auto-detection, output naming and the pipeline re-copy
    # step all use this exact name.
    from app.core.fs_safety import safe_upload_path, sanitize_upload_filename
    from app.services.workdir import uploads_dir

    try:
        if isinstance(file, StarletteUploadFile):
            filename = sanitize_upload_filename(file.filename)
        else:
            # Text-field part: no client-supplied name at all → fallback.
            filename = sanitize_upload_filename(None)
    except ValueError:
        logger.warning("Rejected subtitle upload: unsafe client filename",
                       film_id=film_id, filename=getattr(file, "filename", None))
        raise HTTPException(400, "Invalid subtitle filename")

    upload_path = uploads_dir(film_id)
    # Defense in depth: the resolved (realpath/symlink-aware) target must stay
    # strictly inside the uploads dir. VALIDATION ONLY — the absolute path it
    # returns is deliberately NOT persisted (see below).
    try:
        safe_upload_path(upload_path, filename)
    except ValueError:
        logger.warning("Rejected subtitle upload: filename escapes uploads dir",
                       film_id=film_id, filename=filename)
        raise HTTPException(400, "Invalid subtitle filename")

    # REGRESSION GUARD: persist the CWD-relative join (data/work/{id}/uploads/…),
    # exactly like every other producer via workdir.py. safe_upload_path returns
    # an absolute realpath which must never leak into task.source_path — the rest
    # of the app (translate-existing copy step, workflows) compares and copies
    # using relative workdir paths; mixing both spellings made translate-existing
    # copy a file onto itself (shutil SameFileError → 500).
    file_path = os.path.join(upload_path, filename)

    # Bounded read: cap memory instead of buffering an arbitrary body.
    if isinstance(file, StarletteUploadFile):
        content = await file.read(MAX_UPLOAD_BYTES + 1)
    else:
        content = file.encode("utf-8", errors="replace")
    if len(content) > MAX_UPLOAD_BYTES:
        logger.warning("Rejected subtitle upload: too large",
                       film_id=film_id, filename=filename, size=len(content))
        raise HTTPException(413,
                            f"Subtitle file too large (max {MAX_UPLOAD_BYTES // (1024 * 1024)} MB)")

    # Atomic write: write to '<target>.tmp' then os.replace() so readers never
    # observe a half-written file. O_NOFOLLOW on the temp file plus an explicit
    # O_NOFOLLOW probe of the target refuses to publish over a symlink planted
    # at the target path (ELOOP → 400); os.replace() swaps the directory entry
    # atomically and can never write *through* a symlink.
    tmp_path = file_path + ".tmp"
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | nofollow)
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        try:
            probe_fd = os.open(file_path, os.O_RDONLY | nofollow)
            os.close(probe_fd)
        except FileNotFoundError:
            pass  # fresh target, nothing planted there
        os.replace(tmp_path, file_path)
    except OSError as e:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        logger.warning("Could not save uploaded subtitle",
                       film_id=film_id, path=file_path, error=str(e))
        raise HTTPException(400, "Could not save uploaded file")

    # Auto-detect source language from filename (sanitized original name)
    sub_info = parse_subtitle_filename(filename)
    # "und" is what parse_subtitle_filename reports for a subtitle name carrying
    # NO language tag: treat it as absence of detection, otherwise it silently
    # overwrites the film's source language with the pseudo-language "und".
    lang = sub_info.get("language")
    source_language = lang if lang not in (None, "", "und") else "en"
    is_sdh = sub_info.get("is_sdh", False)

    logger.info("Subtitle uploaded", film_id=film_id, filename=filename,
                source_language=source_language, sdh=is_sdh, size=len(content))

    # Determine format from extension
    fmt = os.path.splitext(filename)[1].lstrip(".").lower()
    if fmt not in ("srt", "vtt", "ass", "ssa"):
        fmt = "srt"

    # Override film source language if we detected a specific one.
    # (source_language is guaranteed non-"und" here — see normalization above.)
    if film.source_language == "en" and source_language != "en":
        film.source_language = source_language

    # Create translation task
    task = TranslationTask(
        film_id=film_id,
        source_filename=filename,
        source_format=fmt,
        source_path=file_path,
        source_language=source_language,
    )
    session.add(task)
    await session.commit()
    await session.refresh(task)

    # Include film title in response
    out = TaskOut.model_validate(task)
    if film:
        out.film_title = film.title
    return out


@router.post("/{film_id}/translate-existing", response_model=TaskOut, status_code=201)
async def translate_existing_subtitle(
    film_id: str,
    data: dict,
    session: AsyncSession = Depends(get_session),
):
    """
    Start a task from an existing subtitle file (found by scan or upload).
    Body: { "subtitle_path": "/path/to/film.en.srt", "source_language": "en" (optional), "task_type": "translation"|"improve"|"sync" (optional) }
    """
    from app.services.scanner_service import parse_subtitle_filename

    film = await session.get(Film, film_id)
    if not film:
        raise HTTPException(404, "Film not found")
    logger.info("translate-existing: start", film_id=film_id, task_type=data.get("task_type"), has_subtitle_path=bool(data.get("subtitle_path")))

    subtitle_path = data.get("subtitle_path", "")
    task_type = data.get("task_type", "translation")
    logger.info("translate-existing: params", subtitle_path=subtitle_path, task_type=task_type)

    # Pipeline doesn't need subtitle_path initially
    if task_type != "pipeline":
        if not subtitle_path:
            raise HTTPException(400, "subtitle_path is required")

        if not os.path.isfile(subtitle_path):
            raise HTTPException(400, f"Subtitle file not found: {subtitle_path}")

        # ── Path traversal protection ────────────────────────────────
        # ensure_within resolves symlinks on BOTH sides (realpath), so it also
        # catches symlink indirection that a plain abspath().startswith()
        # prefix check silently accepts. Roots mirror the legacy allow-list.
        from app.core.fs_safety import ensure_within
        from app.services.workdir import WORK_BASE, OUTPUT_BASE, uploads_dir

        allowed_roots = [
            WORK_BASE,                        # data/work/** (uploads, subs, whisper…)
            OUTPUT_BASE,                      # data/output/**
            os.path.join("data", "uploads"),  # legacy compat
        ]
        if film.path and os.path.isdir(film.path):
            allowed_roots.append(film.path)

        resolved = None
        for root in allowed_roots:
            try:
                resolved = ensure_within(root, subtitle_path)
                break
            except ValueError:
                continue
        if resolved is None:
            logger.warning("translate-existing: path traversal blocked",
                           subtitle_path=subtitle_path, allowed_roots=allowed_roots)
            raise HTTPException(400, "Access denied: file path is outside allowed directories")
        subtitle_path = resolved
        logger.info("translate-existing: path check ok", resolved=resolved)

        # Auto-detect source language
        filename = os.path.basename(subtitle_path)
        sub_info = parse_subtitle_filename(filename)
        # "und" = no language tag in the filename → treat as undetected (same
        # rule as the upload route): a bare "movie.srt" must not become "und".
        requested_lang = data.get("source_language")
        detected_lang = sub_info.get("language")
        lang = requested_lang if requested_lang not in (None, "", "und") else (detected_lang or "")
        source_language = lang if lang not in (None, "", "und") else "en"

        # Copy to work dir uploads/ for consistency. Compare RESOLVED locations,
        # not raw strings: subtitle_path (realpath'd by ensure_within) and the
        # relative dest_path can denote the same file — copy2 onto itself would
        # raise SameFileError → 500.
        import shutil
        upload_dir = uploads_dir(film_id)
        dest_path = os.path.join(upload_dir, filename)
        if os.path.realpath(subtitle_path) != os.path.realpath(dest_path):
            shutil.copy2(subtitle_path, dest_path)
        subtitle_path = dest_path

        fmt = os.path.splitext(filename)[1].lstrip(".").lower()
        if fmt not in ("srt", "vtt", "ass", "ssa"):
            fmt = "srt"
    else:
        # Pipeline: source will be determined by the workflow
        filename = ""
        source_language = data.get("source_language") or film.source_language or "en"
        subtitle_path = ""
        dest_path = ""  # B-CRIT-1: ensure dest_path is defined for pipeline tasks
        fmt = "srt"

    task = TranslationTask(
        film_id=film_id,
        task_type=task_type,
        source_filename=filename,
        source_format=fmt,
        source_path=dest_path,
        source_language=source_language,
    )
    session.add(task)
    await session.commit()
    await session.refresh(task)

    logger.info("Task from existing subtitle", film_id=film_id, task_type=task_type, path=subtitle_path, lang=source_language)

    out = TaskOut.model_validate(task)
    if film:
        out.film_title = film.title
    return out


@router.post("/{task_id}/start", response_model=TaskProgressOut)
async def start_translation(
    task_id: str,
    body: dict = Body(default={}),
    session: AsyncSession = Depends(get_session),
):
    """Kick off the workflow for a task (translation, improve, sync, pipeline).
    Optional body for pipeline: {"pipeline_steps": {"extract": true, "transcribe": true, ...}}
    """
    task = await session.get(TranslationTask, task_id)
    if not task:
        raise HTTPException(404, "Task not found")

    if task.status not in ("pending", "failed"):
        raise HTTPException(409, f"Task is already {task.status}")

    # Mark the task as genuinely launched (used to avoid auto-recovering
    # uploads the user never started). Kept even across retries of a failed task.
    task.started_at = datetime.now(timezone.utc)

    # Dispatch based on task type
    if task.task_type == "sync":
        task.status = "syncing"
        await session.commit()
        start_task(task_id, _run_sync_workflow(task_id))
    elif task.task_type == "improve":
        task.status = "analyzing_context"
        await session.commit()
        start_task(task_id, _run_improve_workflow(task_id))
    elif task.task_type == "pipeline":
        task.status = "extracting"
        await session.commit()
        steps = body.get("pipeline_steps", {})
        start_task(task_id, _run_pipeline_workflow(task_id, steps))
    else:
        # Default: translation workflow
        task.status = TaskStatusEnum.analyzing_context
        await session.commit()
        start_task(task_id, _run_translation_workflow(task_id))

    logger.info("Task started", task_id=task_id, task_type=task.task_type)
    return task


@router.get("/", response_model=List[TaskOut])
async def list_tasks(
    limit: int = 50,
    status: Optional[str] = None,
    film_id: Optional[str] = None,
    session: AsyncSession = Depends(get_session),
):
    """
    List translation tasks, ordered by created_at DESC.

    Supports optional filters and pagination:
    - limit: max number of tasks (default 50)
    - status: filter by task status (e.g. "pending", "completed", "failed")
    - film_id: filter by film ID
    """
    query = (
        select(
            TranslationTask,
            Film.title.label("film_title"),
        )
        .join(Film, TranslationTask.film_id == Film.id, isouter=True)
        .order_by(TranslationTask.created_at.desc())
    )

    if status is not None:
        query = query.where(TranslationTask.status == status)
    if film_id is not None:
        query = query.where(TranslationTask.film_id == film_id)

    query = query.limit(limit)

    result = await session.execute(query)
    rows = result.all()

    tasks_out: List[TaskOut] = []
    for task, film_title in rows:
        out = TaskOut.model_validate(task)
        out.film_title = film_title
        tasks_out.append(out)

    return tasks_out


@router.get("/{task_id}", response_model=TaskOut)
async def get_task(
    task_id: str,
    session: AsyncSession = Depends(get_session),
):
    """Get full task details."""
    task = await session.get(TranslationTask, task_id)
    if not task:
        raise HTTPException(404, "Task not found")

    # Fetch film title for convenience
    film = await session.get(Film, task.film_id)
    out = TaskOut.model_validate(task)
    if film:
        out.film_title = film.title
    return out


@router.get("/{task_id}/progress", response_model=TaskProgressOut)
async def get_task_progress(
    task_id: str,
    session: AsyncSession = Depends(get_session),
):
    """Lightweight endpoint for progress polling."""
    task = await session.get(TranslationTask, task_id)
    if not task:
        raise HTTPException(404, "Task not found")
    return task


@router.post("/{task_id}/cancel")
async def cancel_translation(
    task_id: str,
    session: AsyncSession = Depends(get_session),
):
    """
    Cancel a running task.

    Requests cooperative cancellation (CancellationToken) so the translation
    loop can persist task.status='cancelled' cleanly. Falls back to
    asyncio.Task.cancel() after a short grace period. Returns a snapshot of
    the task with its (possibly still transient) status.
    """
    task = await session.get(TranslationTask, task_id)
    if not task:
        raise HTTPException(404, "Task not found")

    running = cancel_task(task_id)
    if not running:
        # Not running in-process — but still allow marking a non-terminal task cancelled
        if task.status not in ("completed", "cancelled", "failed"):
            task.status = "cancelled"
            await session.commit()
        return {
            "status": "cancelled" if task.status in ("cancelled", "completed", "failed") else "cancelling",
            "task_id": task_id,
        }

    # Cooperative cancellation requested; task will commit 'cancelled' soon
    return {"status": "cancelling", "task_id": task_id}


@router.get("/{task_id}/events")
async def get_task_events(
    task_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Per-task SSE stream of live translation events (lines/status/cancelled)."""
    task = await session.get(TranslationTask, task_id)
    if not task:
        raise HTTPException(404, "Task not found")
    return StreamingResponse(
        drain_task_events(task_id, request),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # Disable nginx buffering
        },
    )


@router.get("/{task_id}/glossary", response_model=List[GlossaryEntryOut])
async def get_task_glossary(
    task_id: str,
    session: AsyncSession = Depends(get_session),
):
    """Get the glossary built for this task's film."""
    task = await session.get(TranslationTask, task_id)
    if not task:
        raise HTTPException(404, "Task not found")
    result = await session.execute(
        select(GlossaryEntry).where(GlossaryEntry.film_id == task.film_id)
    )
    return result.scalars().all()


@router.get("/{task_id}/download")
async def download_translated_subtitle(
    task_id: str,
    session: AsyncSession = Depends(get_session),
):
    """Download the translated subtitle file."""
    from fastapi.responses import FileResponse

    task = await session.get(TranslationTask, task_id)
    if not task:
        raise HTTPException(404, "Task not found")
    if task.status != TaskStatusEnum.completed:
        raise HTTPException(409, "Translation not yet completed")
    if not task.target_path or not os.path.exists(task.target_path):
        raise HTTPException(404, "Output file not found")

    return FileResponse(
        path=task.target_path,
        filename=task.target_filename or "translated.srt",
        media_type="application/octet-stream",
    )


@router.delete("/{task_id}")
async def delete_task(
    task_id: str,
    session: AsyncSession = Depends(get_session),
):
    """Delete a translation task.

    Optionally removes associated files (draft_path, target_path) if they exist.
    """
    task = await session.get(TranslationTask, task_id)
    if not task:
        raise HTTPException(404, "Task not found")

    # Remove associated files if they exist
    if task.source_path and os.path.exists(task.source_path):
        try:
            os.remove(task.source_path)
            logger.info("Deleted source file", task_id=task_id, path=task.source_path)
        except OSError as e:
            logger.warning("Could not delete source file", task_id=task_id, path=task.source_path, error=str(e))

    if task.target_path and os.path.exists(task.target_path):
        try:
            os.remove(task.target_path)
            logger.info("Deleted target file", task_id=task_id, path=task.target_path)
        except OSError as e:
            logger.warning("Could not delete target file", task_id=task_id, path=task.target_path, error=str(e))

    if task.draft_path and os.path.exists(task.draft_path):
        try:
            os.remove(task.draft_path)
            logger.info("Deleted draft file", task_id=task_id, path=task.draft_path)
        except OSError as e:
            logger.warning("Could not delete draft file", task_id=task_id, path=task.draft_path, error=str(e))

    await session.delete(task)
    await session.commit()

    logger.info("Task deleted", task_id=task_id)
    return {"status": "deleted"}


@router.get("/{task_id}/content")
async def get_task_content(
    task_id: str,
    session: AsyncSession = Depends(get_session),
):
    """
    Retrieve the translated content of a task.

    If target_path exists, reads the SRT file and returns its content.
    Bonus: parses the SRT and returns structured JSON with index, start, end, text.

    If the subtitle file cannot be parsed (e.g. partial/empty draft during translation),
    falls back to returning the raw text content without structured line data.
    """
    task = await session.get(TranslationTask, task_id)
    if not task:
        raise HTTPException(404, "Task not found")

    is_completed = task.status == TaskStatusEnum.completed

    # Determine which file to read:
    # - If completed, read target_path
    # - If still running/has draft, read draft_path
    # - Fallback: target_path if it exists
    content_path: Optional[str] = None
    if is_completed and task.target_path and os.path.exists(task.target_path):
        content_path = task.target_path
    elif task.draft_path and os.path.exists(task.draft_path):
        content_path = task.draft_path
    elif task.target_path and os.path.exists(task.target_path):
        content_path = task.target_path

    if not content_path:
        # If task is pending/failed with no output, return empty
        if not is_completed:
            return {
                "task_id": task_id,
                "filename": task.source_filename,
                "raw_text": "",
                "lines": [],
                "line_count": 0,
                "total_lines": task.total_lines or 0,
                "translated_lines": task.translated_lines or 0,
            }
        raise HTTPException(404, "Output file not found — task may not be completed yet")

    # Read raw text from file first (fallback if parsing fails)
    raw_text = ""
    try:
        with open(content_path, "r", encoding="utf-8", errors="replace") as f:
            raw_text = f.read()
    except Exception as e:
        logger.warning(
            "Could not read raw subtitle file",
            task_id=task_id,
            path=content_path,
            error=str(e),
        )

    # Try to parse the subtitle file into structured lines
    from app.services.subtitle_service import SubtitleService
    svc = SubtitleService()

    try:
        parsed = svc.parse_file(content_path)
    except Exception as e:
        # Parsing failed (e.g. empty/truncated draft file during translation).
        # Return raw text content gracefully instead of a 500.
        logger.warning(
            "Failed to parse subtitle file, returning raw text",
            task_id=task_id,
            path=content_path,
            error=str(e),
        )
        display_filename = task.target_filename or os.path.basename(content_path)
        return {
            "task_id": task_id,
            "filename": display_filename,
            "raw_text": raw_text,
            "lines": [],
            "line_count": 0,
            "total_lines": task.total_lines or 0,
            "translated_lines": task.translated_lines or 0,
            "draft": not is_completed,
            "parse_error": str(e)[:200],
        }

    # Build structured response from parsed lines
    lines = []
    raw_text_parts = []
    for line in parsed.lines:
        if not line.is_empty:
            lines.append({
                "index": line.index,
                "start": line.start_ms,
                "end": line.end_ms,
                "text": line.text,
            })
            raw_text_parts.append(line.text)
        else:
            lines.append({
                "index": line.index,
                "start": "",
                "end": "",
                "text": "",
            })

    # Use raw text from file if parsing produced fewer parts (empty lines were skipped)
    if not raw_text_parts and raw_text:
        raw_text_parts = [raw_text]

    display_filename = task.target_filename or os.path.basename(content_path)

    return {
        "task_id": task_id,
        "filename": display_filename,
        "raw_text": "\n\n".join(raw_text_parts),
        "lines": lines,
        "line_count": len([l for l in lines if l["text"]]),
        "total_lines": task.total_lines or 0,
        "translated_lines": task.translated_lines or 0,
        "draft": not is_completed,  # flag indicating this is a partial preview
    }


@router.post("/{task_id}/install")
async def install_subtitle_to_source(
    task_id: str,
    session: AsyncSession = Depends(get_session),
):
    """
    Install the translated subtitle file next to the video in the source directory.

    For local films: copies to the film's directory.
    For SSH films: uploads via SFTP.
    The film's source directory is NEVER modified by any other Kinoscribe operation.
    """
    from app.services.install_service import install_subtitle_to_source as do_install

    task = await session.get(TranslationTask, task_id)
    if not task:
        raise HTTPException(404, "Task not found")
    if task.status != TaskStatusEnum.completed:
        raise HTTPException(409, "Translation not yet completed")
    if not task.target_path or not os.path.exists(task.target_path):
        raise HTTPException(404, "Output file not found")

    film = await session.get(Film, task.film_id)
    if not film:
        raise HTTPException(404, "Film not found")
    if not film.path and not film.video_path:
        raise HTTPException(400, "No source directory or video path for this film")

    try:
        dest_path = await do_install(film, task_id, session)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    except Exception as e:
        logger.error("Install failed", task_id=task_id, error=str(e))
        raise HTTPException(500, f"Install failed: {str(e)[:200]}")

    return {
        "status": "installed",
        "task_id": task_id,
        "destination": dest_path,
    }


# ─── Background workflow ────────────────────────────────────────────────────

async def _run_translation_workflow(task_id: str):
    """
    Full translation pipeline, running in the background.
    Reads ALL configuration from the DB settings table.
    """
    from app.core.database import async_session

    async with async_session() as session:
        event_sink = lambda ev: task_event_hub.publish(task_id, ev)
        token = get_cancellation_token(task_id)

        # Ensure settings exist
        await settings_service.seed_if_empty(session)

        # Read runtime config from DB
        base_url = await settings_service.get(session, "openai_base_url")
        api_key = await settings_service.get(session, "openai_api_key")
        model = await settings_service.get(session, "openai_model")
        refine_model_raw = await settings_service.get(session, "openai_refine_model")
        cps_limit = await settings_service.get_int(session, "cps_limit")
        window_size = await settings_service.get_int(session, "sliding_window_size")
        batch_size = await settings_service.get_int(session, "batch_size")
        temperature = await settings_service.get_float(session, "llm_temperature")
        auto_clean_sdh = await settings_service.get_bool(session, "auto_clean_sdh")

        # Use refine model if configured, otherwise same as draft model
        refine_model = refine_model_raw.strip() if refine_model_raw and refine_model_raw.strip() else None

        # Build services with runtime settings
        from app.core.runtime_settings import get_network_allow_private
        allow_private = await get_network_allow_private(session=session)
        llm, ctx, tx, sub_svc = _build_services_from_settings(base_url, api_key, model, cps_limit, allow_private=allow_private)

        task = await session.get(TranslationTask, task_id)
        if not task:
            logger.error("Task disappeared", task_id=task_id)
            return

        film = await session.get(Film, task.film_id)
        if not film:
            task.status = TaskStatusEnum.failed
            task.error_message = "Film not found"
            await session.commit()
            return

        try:
            # ── Phase 1: Parse subtitles ────────────────────────────
            parsed = sub_svc.parse_file(task.source_path)
            logger.info("Subtitles parsed", task_id=task_id, lines=len(parsed.lines))

            # Clean SDH tags if enabled (before context analysis & translation)
            if auto_clean_sdh:
                parsed = sub_svc.clean_sdh_from_parsed(parsed)
                logger.info("SDH tags cleaned for translation", task_id=task_id)

            # ── Phase 2: Context analysis ───────────────────────────
            task.status = TaskStatusEnum.analyzing_context
            await session.commit()

            # Build character profiles
            from app.models.database import Character
            characters = await ctx.build_character_profiles(film, parsed, sub_svc)
            # B-MAJ-1: clean existing characters before re-adding (avoid duplicates on re-translation)
            existing_chars = await session.execute(
                select(Character).where(Character.film_id == film.id)
            )
            for c in existing_chars.scalars().all():
                await session.delete(c)
            for c in characters:
                session.add(c)
            film.characters = characters
            await session.commit()

            # Generate lore summary
            lore = await ctx.generate_lore_summary(parsed, characters)
            task.lore_summary = lore
            await session.commit()

            # Build glossary
            glossary_data = await ctx.build_glossary(parsed, film.target_language)

            # ── Idiom detection ───────────────────────────────────
            idiom_data = await ctx.build_idiom_glossary(
                parsed, film.target_language,
                source_language=task.source_language or film.source_language or "en",
            )
            # Merge idiom entries into glossary (avoid duplicates by source_term)
            existing_terms = {e.get("source", "").lower() for e in glossary_data}
            for entry in idiom_data:
                if entry.get("source", "").lower() not in existing_terms:
                    glossary_data.append(entry)
                    existing_terms.add(entry["source"].lower())

            # B-MAJ-2: clean existing glossary entries before re-adding (avoid duplicates on re-translation)
            existing_glossary = await session.execute(
                select(GlossaryEntry).where(GlossaryEntry.film_id == film.id)
            )
            for eg in existing_glossary.scalars().all():
                await session.delete(eg)
            for entry in glossary_data:
                g = GlossaryEntry(
                    film_id=film.id,
                    source_term=entry.get("source", ""),
                    target_term=entry.get("target", ""),
                    notes=entry.get("notes", ""),
                )
                session.add(g)
            await session.commit()
            await session.refresh(film)

            # ── Multi-language reference tracks ───────────────────
            ref_tracks = None
            try:
                from app.api.films import _list_film_subtitles_raw
                from app.services.scanner_service import parse_subtitle_filename

                raw_subs = await _list_film_subtitles_raw(film.id, session)
                source_lang_code = (task.source_language or film.source_language or "en").lower()

                # Filter: non-source, non-SDH subtitle tracks
                candidate_tracks = []
                for sub_info in raw_subs:
                    lang = (sub_info.get("language") or "").lower()
                    if not lang or lang == source_lang_code:
                        continue
                    # Skip tracks that look like SDH (often have "sdh" in filename)
                    filename_lower = sub_info.get("filename", "").lower()
                    if "sdh" in filename_lower or "hi" in filename_lower:
                        continue
                    candidate_tracks.append((lang, sub_info["path"]))

                if candidate_tracks:
                    # Parse up to 2 reference tracks
                    ref_tracks = {}
                    for lang, track_path in candidate_tracks[:2]:
                        try:
                            ref_parsed = sub_svc.parse_file(track_path)
                            idx_map = {}
                            for line in ref_parsed.lines:
                                if not line.is_empty:
                                    idx_map[line.index] = line.text
                            if idx_map:
                                ref_tracks[lang] = idx_map
                                logger.info("Reference track loaded",
                                           film_id=film.id, lang=lang, lines=len(idx_map))
                        except Exception as e:
                            logger.warning("Failed to parse reference track",
                                         film_id=film.id, lang=lang, path=track_path, error=str(e))
            except Exception as e:
                logger.warning("Reference track discovery failed", film_id=film.id, error=str(e))

            # ── Phase 3: Translation ────────────────────────────────
            task.status = TaskStatusEnum.translating
            # Set live feed tracking fields
            task.total_lines = len(parsed.lines)
            task.translated_lines = 0
            from app.services.workdir import film_work_dir
            task.draft_path = os.path.join(film_work_dir(film.id), "draft.srt")
            await session.commit()

            # Pass runtime settings to translation
            translated_lines = await tx.translate_film_subtitles(
                task, film, parsed,
                window_size=window_size,
                batch_size=batch_size,
                temperature=temperature,
                think=False,
                db_session=session,
                ref_tracks=ref_tracks,
                event_sink=event_sink,
                cancellation_token=token,
            )

            # ── Phase 4: Refine pass (optional) ─────────────────────
            if refine_model:
                task.status = TaskStatusEnum.refining
                await session.commit()
                logger.info(
                    "Starting refine pass",
                    task_id=task_id,
                    model=refine_model,
                    think=False,
                )
                refine_llm = OpenAIProvider(base_url=base_url, api_key=api_key, model=refine_model, allow_private=allow_private)
                refine_ctx = ContextService(refine_llm)
                refine_tx = TranslationService(refine_llm, refine_ctx, sub_svc)
                translated_lines = await refine_tx.refine_translation(
                    task, film, translated_lines, parsed,
                    batch_size=batch_size,
                    temperature=temperature,
                    think=False,
                    db_session=session,
                    event_sink=event_sink,
                    cancellation_token=token,
                )

            # ── Phase 5: Write output (versioned) ────────────────
            from app.services.workdir import output_dir as get_output_dir
            out_dir = get_output_dir(film.id)
            base_name = os.path.splitext(task.source_filename)[0]
            ts = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M-%S")
            output_path = os.path.join(out_dir, f"{base_name}.{film.target_language}.{ts}.srt")

            sub_svc.write_srt(translated_lines, output_path)
            task.target_filename = f"{base_name}.{film.target_language}.{ts}.srt"
            task.target_path = output_path

            task.status = TaskStatusEnum.completed
            task.progress_pct = 100
            await session.commit()

            logger.info(
                "Translation workflow complete",
                task_id=task_id,
                output=output_path,
                lines=len(translated_lines),
                ref_langs=list(ref_tracks.keys()) if ref_tracks else None,
            )

        except (TranslationCancelled, asyncio.CancelledError):
            # Task was cancelled — persist cancelled state and notify
            logger.info("Translation workflow cancelled", task_id=task_id)
            token.mark_honored()  # tell runner not to force-asyncio-cancel mid-commit
            task = await session.get(TranslationTask, task_id)
            if task:
                task.status = "cancelled"
                await session.commit()
            task_event_hub.publish(task_id, {"type": "cancelled"})

        except Exception as e:
            logger.error("Translation workflow failed", task_id=task_id, error=str(e))
            task = await session.get(TranslationTask, task_id)
            if task:
                task.status = TaskStatusEnum.failed
                task.error_message = str(e)
                await session.commit()


# ─── Improve workflow ─────────────────────────────────────────────────────────

async def _run_improve_workflow(task_id: str):
    """
    Improve an existing target-language subtitle.
    Uses context analysis + LLM to re-translate while preserving timings.
    """
    from app.core.database import async_session

    async with async_session() as session:
        event_sink = lambda ev: task_event_hub.publish(task_id, ev)
        token = get_cancellation_token(task_id)

        await settings_service.seed_if_empty(session)

        base_url = await settings_service.get(session, "openai_base_url")
        api_key = await settings_service.get(session, "openai_api_key")
        model = await settings_service.get(session, "openai_model")
        refine_model_raw = await settings_service.get(session, "openai_refine_model")
        cps_limit = await settings_service.get_int(session, "cps_limit")
        window_size = await settings_service.get_int(session, "sliding_window_size")
        batch_size = await settings_service.get_int(session, "batch_size")
        temperature = await settings_service.get_float(session, "llm_temperature")

        # Use refine model for improvement pass
        refine_model = refine_model_raw.strip() if refine_model_raw and refine_model_raw.strip() else model

        from app.core.runtime_settings import get_network_allow_private
        allow_private = await get_network_allow_private(session=session)
        llm = OpenAIProvider(base_url=base_url, api_key=api_key, model=refine_model, allow_private=allow_private)
        ctx = ContextService(llm)
        sub_svc = SubtitleService(cps_limit=cps_limit)
        tx = TranslationService(llm, ctx, sub_svc)

        task = await session.get(TranslationTask, task_id)
        if not task:
            logger.error("Task disappeared", task_id=task_id)
            return

        film = await session.get(Film, task.film_id)
        if not film:
            task.status = TaskStatusEnum.failed
            task.error_message = "Film not found"
            await session.commit()
            return

        try:
            # Parse existing subtitle
            parsed = sub_svc.parse_file(task.source_path)
            logger.info("Subtitles parsed for improvement", task_id=task_id, lines=len(parsed.lines))

            # Build context
            task.status = TaskStatusEnum.analyzing_context
            await session.commit()

            characters = await ctx.build_character_profiles(film, parsed, sub_svc)
            from app.models.database import Character, GlossaryEntry
            existing_chars = await session.execute(
                select(Character).where(Character.film_id == film.id)
            )
            for c in existing_chars.scalars().all():
                await session.delete(c)
            for c in characters:
                session.add(c)
            await session.commit()

            lore = await ctx.generate_lore_summary(parsed, characters)
            task.lore_summary = lore
            film.lore_summary = lore
            await session.commit()

            # Build idiom glossary for this film
            idiom_data = await ctx.build_idiom_glossary(
                parsed, film.target_language,
                source_language=task.source_language or film.source_language or "en",
            )
            existing_terms = set()
            existing_glossary = await session.execute(
                select(GlossaryEntry).where(GlossaryEntry.film_id == film.id)
            )
            for eg in existing_glossary.scalars().all():
                existing_terms.add(eg.source_term.lower())
            for entry in idiom_data:
                if entry.get("source", "").lower() not in existing_terms:
                    g = GlossaryEntry(
                        film_id=film.id,
                        source_term=entry["source"],
                        target_term=entry.get("target", ""),
                        notes=entry.get("notes", "expression idiomatique"),
                    )
                    session.add(g)
                    existing_terms.add(entry["source"].lower())
            await session.commit()
            await session.refresh(film)

            # ── Multi-language reference tracks ───────────────────
            ref_tracks = None
            try:
                from app.api.films import _list_film_subtitles_raw
                raw_subs = await _list_film_subtitles_raw(film.id, session)
                source_lang_code = (task.source_language or film.source_language or "en").lower()
                candidate_tracks = []
                for sub_info in raw_subs:
                    lang = (sub_info.get("language") or "").lower()
                    if not lang or lang == source_lang_code:
                        continue
                    filename_lower = sub_info.get("filename", "").lower()
                    if "sdh" in filename_lower or "hi" in filename_lower:
                        continue
                    candidate_tracks.append((lang, sub_info["path"]))
                if candidate_tracks:
                    ref_tracks = {}
                    for lang, track_path in candidate_tracks[:2]:
                        try:
                            ref_parsed = sub_svc.parse_file(track_path)
                            idx_map = {l.index: l.text for l in ref_parsed.lines if not l.is_empty}
                            if idx_map:
                                ref_tracks[lang] = idx_map
                        except Exception:
                            pass
            except Exception:
                pass

            # Translate (improve mode uses the source subtitle as both source and reference)
            task.status = TaskStatusEnum.translating
            # Set live feed tracking fields
            task.total_lines = len(parsed.lines)
            task.translated_lines = 0
            from app.services.workdir import film_work_dir
            task.draft_path = os.path.join(film_work_dir(film.id), "draft.srt")
            await session.commit()

            translated_lines = await tx.translate_film_subtitles(
                task, film, parsed,
                window_size=window_size,
                batch_size=batch_size,
                temperature=temperature,
                think=False,
                db_session=session,
                ref_tracks=ref_tracks,
                event_sink=event_sink,
                cancellation_token=token,
            )

            # Write output (versioned)
            from app.services.workdir import output_dir as get_output_dir
            out_dir = get_output_dir(film.id)
            base_name = os.path.splitext(task.source_filename)[0]
            ts = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M-%S")
            output_path = os.path.join(out_dir, f"{base_name}.improved.{film.target_language}.{ts}.srt")

            sub_svc.write_srt(translated_lines, output_path)
            task.target_filename = f"{base_name}.improved.{film.target_language}.srt"
            task.target_path = output_path

            task.status = TaskStatusEnum.completed
            task.progress_pct = 100
            await session.commit()

            logger.info("Improve workflow complete", task_id=task_id, output=output_path)

        except (TranslationCancelled, asyncio.CancelledError):
            logger.info("Improve workflow cancelled", task_id=task_id)
            token.mark_honored()  # runner must not force-asyncio-cancel mid-commit
            task = await session.get(TranslationTask, task_id)
            if task:
                task.status = "cancelled"
                await session.commit()
            task_event_hub.publish(task_id, {"type": "cancelled"})

        except Exception as e:
            logger.error("Improve workflow failed", task_id=task_id, error=str(e))
            task = await session.get(TranslationTask, task_id)
            if task:
                task.status = TaskStatusEnum.failed
                task.error_message = str(e)
                await session.commit()


# ─── Pipeline workflow (all-in-one) ───────────────────────────────────────

async def _run_pipeline_workflow(task_id: str, steps: dict = None):
    """
    Full pipeline: extract embedded subs → whisper transcribe → analyze →
    translate → install.

    Args:
        steps: Optional dict controlling which steps to run.
               Keys: extract, transcribe, analyze, translate, install
               Default: all True
    """
    if steps is None:
        steps = {}
    run = lambda k: steps.get(k, True)  # Default to True if not specified
    from app.core.database import async_session

    async with async_session() as session:
        event_sink = lambda ev: task_event_hub.publish(task_id, ev)
        token = get_cancellation_token(task_id)

        await settings_service.seed_if_empty(session)

        base_url = await settings_service.get(session, "openai_base_url")
        api_key = await settings_service.get(session, "openai_api_key")
        model = await settings_service.get(session, "openai_model")
        refine_model_raw = await settings_service.get(session, "openai_refine_model")
        cps_limit = await settings_service.get_int(session, "cps_limit")
        window_size = await settings_service.get_int(session, "sliding_window_size")
        batch_size = await settings_service.get_int(session, "batch_size")
        temperature = await settings_service.get_float(session, "llm_temperature")
        auto_clean_sdh = await settings_service.get_bool(session, "auto_clean_sdh")
        refine_model = (refine_model_raw or "").strip() or None

        from app.core.runtime_settings import get_network_allow_private
        allow_private = await get_network_allow_private(session=session)
        llm, ctx, tx, sub_svc = _build_services_from_settings(base_url, api_key, model, cps_limit, allow_private=allow_private)

        task = await session.get(TranslationTask, task_id)
        if not task:
            return

        film = await session.get(Film, task.film_id)
        if not film:
            task.status = TaskStatusEnum.failed
            task.error_message = "Film not found"
            await session.commit()
            return

        try:
            # Ensure video is accessible locally
            from app.api.films import _ensure_local_video
            video_path = await _ensure_local_video(film, session)
            logger.info("Pipeline: video ready", film_id=film.id, path=video_path)

            # ── Step 1: Extract embedded subtitles ──────────────────
            if run('extract'):
                task.status = "extracting"
                task.progress_pct = 5
                await session.commit()

                from app.services.media_service import extract_all_subtitles, check_ffmpeg_available
                if check_ffmpeg_available():
                    results = extract_all_subtitles(video_path, film.id, text_only=True)
                    extracted_count = len(results)
                    logger.info("Pipeline: subs extracted", count=extracted_count)
                else:
                    extracted_count = 0
                    logger.warning("Pipeline: ffmpeg not available, skipping extraction")

            task.progress_pct = 10
            await session.commit()

            # ── Step 2: Whisper or existing subs ─────────────────────
            task.status = "transcribing"
            task.progress_pct = 15
            await session.commit()

            from app.services.workdir import whisper_dir, uploads_dir

            # Read Whisper settings
            ws_model = await settings_service.get(session, "whisper_model") or "medium"
            ws_x = await settings_service.get_bool(session, "whisperx_enabled")

            # Check for existing subtitle files (scan, extracted, workdir)
            from app.api.films import _list_film_subtitles_raw
            raw_subs = await _list_film_subtitles_raw(film.id, session)
            source_lang_code = (task.source_language or film.source_language or "en").lower()
            source_subs = [s for s in raw_subs if (s.get("language") or "").lower() == source_lang_code]

            if source_subs:
                # Use existing subtitle as source
                source_path = source_subs[0]["path"]
                task.source_path = source_path
                task.source_filename = source_subs[0].get("filename", os.path.basename(source_path))
            elif run('transcribe'):
                # Transcribe with Whisper
                whisper_path = whisper_dir(film.id)
                from app.services.whisper_service import transcribe_video as do_transcribe
                result = await do_transcribe(
                    video_path, film.id,
                    language=source_lang_code, model_size=ws_model,
                    use_whisperx=ws_x,
                )
                result_path = result["output_path"] if result else None
                if result_path and os.path.isfile(result_path):
                    task.source_path = result_path
                    task.source_filename = os.path.basename(result_path)
                    logger.info("Pipeline: Whisper transcription done", path=result_path)
                else:
                    raise RuntimeError("Whisper transcription failed — no output")
            else:
                logger.warning("Pipeline: no source subs and transcription disabled, aborting")
                raise RuntimeError("Aucun sous-titre source trouvé et la transcription est désactivée")

            await session.commit()
            task.progress_pct = 25

            # Copy source to uploads for consistency
            up_dir = uploads_dir(film.id)
            dest = os.path.join(up_dir, task.source_filename)
            if task.source_path != dest:
                import shutil
                shutil.copy2(task.source_path, dest)
                task.source_path = dest
            await session.commit()

            # ── Step 3: Parse (always needed) ─────────────────────
            parsed = sub_svc.parse_file(task.source_path)
            if auto_clean_sdh:
                parsed = sub_svc.clean_sdh_from_parsed(parsed)

            # ── Step 3b: Context analysis (optional) ───────────────
            if run('analyze'):
                task.status = TaskStatusEnum.analyzing_context
                task.progress_pct = 30
                await session.commit()

                from app.models.database import Character
                characters = await ctx.build_character_profiles(film, parsed, sub_svc)
                # B-MAJ-3: clean existing characters before re-adding (avoid duplicates on re-run)
                existing_chars = await session.execute(
                    select(Character).where(Character.film_id == film.id)
                )
                for c in existing_chars.scalars().all():
                    await session.delete(c)
                for c in characters:
                    session.add(c)
                film.characters = characters
                await session.commit()

                lore = await ctx.generate_lore_summary(parsed, characters)
                task.lore_summary = lore
                await session.commit()

                glossary_data = await ctx.build_glossary(parsed, film.target_language)
                idiom_data = await ctx.build_idiom_glossary(parsed, film.target_language,
                    source_language=source_lang_code)
                existing_terms = {e.get("source", "").lower() for e in glossary_data}
                for entry in idiom_data:
                    if entry.get("source", "").lower() not in existing_terms:
                        glossary_data.append(entry)
                # B-MAJ-2: clean existing glossary entries before re-adding
                existing_glossary = await session.execute(
                    select(GlossaryEntry).where(GlossaryEntry.film_id == film.id)
                )
                for eg in existing_glossary.scalars().all():
                    await session.delete(eg)
                for entry in glossary_data:
                    session.add(GlossaryEntry(
                        film_id=film.id,
                        source_term=entry.get("source", ""),
                        target_term=entry.get("target", ""),
                        notes=entry.get("notes", ""),
                    ))
                await session.commit()
                await session.refresh(film)
            else:
                logger.info("Pipeline: skipping context analysis")

            task.progress_pct = 45
            await session.commit()

            # ── Step 4: Translation ─────────────────────────────────
            if run('translate'):
                task.status = TaskStatusEnum.translating
                # Set live feed tracking fields
                task.total_lines = len(parsed.lines)
                task.translated_lines = 0
                from app.services.workdir import film_work_dir
                task.draft_path = os.path.join(film_work_dir(film.id), "draft.srt")
                await session.commit()

                ref_tracks = None
                try:
                    raw_all = await _list_film_subtitles_raw(film.id, session)
                    candidates = []
                    for s in raw_all:
                        lang = (s.get("language") or "").lower()
                        fn = s.get("filename", "").lower()
                        if lang and lang != source_lang_code and "sdh" not in fn and "hi" not in fn:
                            candidates.append((lang, s["path"]))
                    if candidates:
                        ref_tracks = {}
                        for lang, tp in candidates[:2]:
                            try:
                                rp = sub_svc.parse_file(tp)
                                ref_tracks[lang] = {l.index: l.text for l in rp.lines if not l.is_empty}
                            except Exception:
                                pass
                except Exception:
                    pass

                translated_lines = await tx.translate_film_subtitles(
                    task, film, parsed,
                    window_size=window_size, batch_size=batch_size,
                    temperature=temperature, think=False,
                    db_session=session, ref_tracks=ref_tracks,
                    event_sink=event_sink, cancellation_token=token,
                )

                task.progress_pct = 70
                await session.commit()

                # ── Step 5: Refine ────────────────────────────────
                if refine_model:
                    task.status = TaskStatusEnum.refining
                    await session.commit()
                    refine_llm = OpenAIProvider(base_url=base_url, api_key=api_key, model=refine_model, allow_private=allow_private)
                    refine_ctx = ContextService(refine_llm)
                    refine_tx = TranslationService(refine_llm, refine_ctx, sub_svc)
                    translated_lines = await refine_tx.refine_translation(
                        task, film, translated_lines, parsed,
                        batch_size=batch_size, temperature=temperature,
                        think=False, db_session=session,
                        event_sink=event_sink, cancellation_token=token,
                    )

                task.progress_pct = 80
                await session.commit()

                # ── Step 6: Write output ──────────────────────────
                from app.services.workdir import output_dir as get_output_dir
                out_dir = get_output_dir(film.id)
                base_name = os.path.splitext(task.source_filename)[0]
                ts = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M-%S")
                output_path = os.path.join(out_dir, f"{base_name}.{film.target_language}.pipeline.{ts}.srt")

                sub_svc.write_srt(translated_lines, output_path)
                task.target_filename = f"{base_name}.{film.target_language}.pipeline.{ts}.srt"
                task.target_path = output_path
                task.progress_pct = 95
                await session.commit()

                # ── Step 7: Install to source ─────────────────────
                if run('install'):
                    task.status = "installing"
                    await session.commit()

                    try:
                        from app.services.install_service import find_film_source_dir
                        target_dir, err = await find_film_source_dir(film, session)
                        if target_dir:
                            if not film.video_path:
                                raise ValueError("Film has no video_path — cannot determine install location")
                            video_basename = os.path.splitext(os.path.basename(film.video_path))[0]
                            ISO3 = {"fr": "fre", "en": "eng", "es": "spa", "de": "ger",
                                    "it": "ita", "pt": "por", "ja": "jpn", "ko": "kor", "zh": "chi"}
                            lang3 = ISO3.get(film.target_language, film.target_language)
                            dest_name = f"{video_basename}.{lang3}.srt"
                            dest_path = os.path.join(target_dir, dest_name)
                            import shutil
                            shutil.copy2(output_path, dest_path)
                            logger.info("Pipeline: installed", dest=dest_path)
                    except Exception as e:
                        logger.warning("Pipeline: install failed", error=str(e))
            else:
                logger.info("Pipeline: skipping translation")
                output_path = None

            task.status = TaskStatusEnum.completed
            task.progress_pct = 100
            await session.commit()

            logger.info("Pipeline workflow complete", task_id=task_id,
                       output=output_path or "(no translation)")

        except (TranslationCancelled, asyncio.CancelledError):
            logger.info("Pipeline workflow cancelled", task_id=task_id)
            token.mark_honored()  # runner must not force-asyncio-cancel mid-commit
            task = await session.get(TranslationTask, task_id)
            if task:
                task.status = "cancelled"
                await session.commit()
            task_event_hub.publish(task_id, {"type": "cancelled"})

        except Exception as e:
            logger.error("Pipeline workflow failed", task_id=task_id, error=str(e))
            task = await session.get(TranslationTask, task_id)
            if task:
                task.status = TaskStatusEnum.failed
                task.error_message = str(e)
                await session.commit()


# ─── Sync (Whisper) workflow ────────────────────────────────────────────────

async def _run_sync_workflow(task_id: str):
    """
    Re-sync an existing subtitle using Whisper.
    Adjusts timings to better match the audio.
    """
    from app.core.database import async_session
    from app.services.whisper_service import sync_with_whisper
    from app.services.media_service import extract_audio_track
    from app.services.workdir import audio_dir, whisper_dir

    async with async_session() as session:
        task = await session.get(TranslationTask, task_id)
        if not task:
            logger.error("Task disappeared", task_id=task_id)
            return

        film = await session.get(Film, task.film_id)
        if not film:
            task.status = TaskStatusEnum.failed
            task.error_message = "Film not found"
            await session.commit()
            return

        try:
            # Extract audio if not already present
            audio_files = os.listdir(audio_dir(film.id)) if os.path.isdir(audio_dir(film.id)) else []
            audio_path = None
            for f in audio_files:
                if f.endswith('.wav'):
                    audio_path = os.path.join(audio_dir(film.id), f)
                    break

            if not audio_path:
                if not film.video_path or not os.path.isfile(film.video_path):
                    task.status = TaskStatusEnum.failed
                    task.error_message = "No video file found for audio extraction"
                    await session.commit()
                    return
                task.status = TaskStatusEnum.extracting
                task.progress_pct = 10
                await session.commit()
                # B-CRIT-4a: pass film.id as film_id and source_language as language
                audio_lang = task.source_language or 'und'
                audio_path = await asyncio.to_thread(
                    extract_audio_track, film.video_path, film.id, None, audio_lang
                )

            task.status = TaskStatusEnum.syncing
            task.progress_pct = 30
            await session.commit()

            # Run Whisper sync
            whisper_model = await settings_service.get(session, "whisper_model") or "medium"
            # B-CRIT-4d: read whisperx_enabled setting and pass it to sync_with_whisper
            whisperx_enabled = await settings_service.get_bool(session, "whisperx_enabled")

            result = await sync_with_whisper(
                audio_path,
                task.source_path,
                film.id,
                model_size=whisper_model,
                use_whisperx=whisperx_enabled,
            )

            # Write output
            from app.services.workdir import output_dir as get_output_dir
            # B-CRIT-4b: initialize output_path to None to avoid NameError
            output_path = None
            # Result contains the synced subtitle path
            result_path = result.get("output_path") if isinstance(result, dict) else None
            if result_path and os.path.isfile(result_path):
                out_dir = get_output_dir(film.id)
                base_name = os.path.splitext(task.source_filename)[0]
                output_path = os.path.join(out_dir, f"{base_name}.synced.{film.target_language}.srt")

                import shutil
                shutil.copy2(result_path, output_path)
                task.target_filename = f"{base_name}.synced.{film.target_language}.srt"
                task.target_path = output_path

            task.status = TaskStatusEnum.completed
            task.progress_pct = 100
            await session.commit()

            logger.info("Sync workflow complete", task_id=task_id, output=output_path)

        except Exception as e:
            logger.error("Sync workflow failed", task_id=task_id, error=str(e))
            task = await session.get(TranslationTask, task_id)
            if task:
                task.status = TaskStatusEnum.failed
                task.error_message = str(e)
                await session.commit()