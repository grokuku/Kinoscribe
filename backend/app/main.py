"""
Kinoscribe — FastAPI application entry point.
"""

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.requests import Request

from app.core.config import settings
from app.core import auth as auth_module
from app.core.database import init_db
from app.core.logging import setup_logging, get_logger
from app.api.films import router as films_router
from app.api.tasks import router as tasks_router
from app.api.settings import router as settings_router
from app.api.libraries import router as libraries_router
from app.api.events import router as events_router
from app.api.auth import router as auth_router

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup/shutdown lifecycle."""
    # Startup
    setup_logging(debug=settings.debug)
    logger.info("Starting Kinoscribe", debug=settings.debug)
    await init_db()

    # Seed settings from env defaults if first boot
    from app.core.database import async_session
    from app.services.settings_service import settings_service
    ssvc = settings_service
    async with async_session() as session:
        await ssvc.seed_if_empty(session)

    # ── Recover stale tasks ───────────────────────────────────────────
    # If the process was restarted while tasks were running,
    # mark them as failed so the user can retry.
    from app.models.database import TranslationTask, LibrarySource
    from app.models.database import TaskStatusEnum as TSE
    stale_statuses = ("analyzing_context", "translating", "refining", "extracting", "transcribing", "syncing", "rescanning")
    recovered = 0
    async with async_session() as session:
        from sqlalchemy import select as sa_select
        result = await session.execute(
            sa_select(TranslationTask).where(
                TranslationTask.status.in_(stale_statuses)
            )
        )
        for task in result.scalars().all():
            task.status = TSE.failed
            task.error_message = "Task interrupted by server restart"
            recovered += 1
        # Also recover stale library scans
        result2 = await session.execute(
            sa_select(LibrarySource).where(
                LibrarySource.scan_status == "scanning"
            )
        )
        for source in result2.scalars().all():
            source.scan_status = "idle"
            source.scan_error = "Scan interrupted by server restart"
            recovered += 1
        if recovered:
            await session.commit()
            logger.info("Recovered stale tasks/sources", count=recovered)

    # ── Refuse to boot with undecryptable secrets if SECRET_KEY is not persistent ──
    # If encrypted secrets (e.g. SSH passwords) already exist in the DB but
    # SECRET_KEY was auto-generated at boot (not set persistently), the derived
    # Fernet key changes every restart and those values become undecryptable.
    from app.core.crypto import ensure_fernet_persistent
    async with async_session() as session:
        from sqlalchemy import select as sa_select
        enc_result = await session.execute(
            sa_select(LibrarySource).where(
                LibrarySource.ssh_password.like("enc:%")
            )
        )
        ensure_fernet_persistent(enc_result.scalars().first() is not None)

    # ── Migrate cleartext SSH passwords to encrypted ────────────────────
    from app.core.crypto import is_encrypted, encrypt
    async with async_session() as session:
        result = await session.execute(
            sa_select(LibrarySource).where(
                LibrarySource.ssh_password.isnot(None),
                LibrarySource.ssh_password != "",  # type: ignore
            )
        )
        migrated = 0
        for source in result.scalars().all():
            if source.ssh_password and not is_encrypted(source.ssh_password):
                source.ssh_password = encrypt(source.ssh_password)
                migrated += 1
        if migrated:
            await session.commit()
            logger.info("Migrated SSH passwords to encrypted storage", count=migrated)

    logger.info("Database initialized, settings ready")

    # ── Recover pending translation tasks ───────────────────────────────
    # Tasks in 'pending' state were never started (e.g. uploaded but not translated)
    from app.services.task_runner import recover_pending_tasks
    await recover_pending_tasks()

    # ── Auto-mount enabled remote sources ─────────────────────────────────
    from app.services.mount_service import auto_mount_all
    from app.core.config import settings as app_settings
    if getattr(app_settings, 'mount_enabled', True):
        try:
            from app.core.database import async_session
            async with async_session() as session:
                mount_results = await auto_mount_all(session)
                for r in mount_results:
                    if r.get('mounted'):
                        logger.info("Auto-mounted source", source_id=r.get('source_id'), type=r.get('source_type'), mount=r.get('mount_point'))
                    else:
                        logger.warning("Auto-mount failed", source_id=r.get('source_id'), error=r.get('error'))
        except Exception as e:
            logger.warning("Auto-mount failed at startup", error=str(e))

    # Start auto-scan scheduler
    scheduler_task = asyncio.create_task(_auto_scan_scheduler())

    yield

    # Shutdown
    scheduler_task.cancel()
    try:
        await scheduler_task
    except asyncio.CancelledError:
        pass

    # ── Unmount all remote sources ────────────────────────────────────────
    from app.services.mount_service import unmount_all as unmount_all_mounts
    try:
        results = await unmount_all_mounts()
        for r in results:
            logger.info("Unmounted source", path=r.get('path'), unmounted=r.get('unmounted'))
    except Exception as e:
        logger.warning("Unmount on shutdown failed", error=str(e))

    logger.info("Shutting down")


async def _auto_scan_scheduler():
    """Background task that periodically scans all libraries (if enabled)."""
    from app.core.database import async_session
    from app.services.settings_service import settings_service
    from app.services.scanner_service import scanner_service, get_scan_progress
    from app.models.database import Library
    from sqlalchemy import select

    # Wait a bit before first check
    await asyncio.sleep(30)

    while True:
        try:
            async with async_session() as session:
                enabled = await settings_service.get(session, "auto_scan_enabled") or "false"
                interval_hours = float(await settings_service.get(session, "auto_scan_interval_hours") or "24")

            if enabled.lower() == "true":
                # Find all libraries
                async with async_session() as session:
                    result = await session.execute(select(Library))
                    libraries = result.scalars().all()

                for lib in libraries:
                    # Skip if already scanning
                    prog = get_scan_progress(lib.id)
                    if prog and prog.status == "scanning":
                        continue
                    try:
                        await scanner_service.scan_library(lib.id)
                        logger.info("Auto-scanned library", library_id=lib.id, name=lib.name)
                    except Exception as e:
                        logger.error("Auto-scan failed", library_id=lib.id, error=str(e))

            # Sleep until next check
            sleep_seconds = max(interval_hours * 3600, 300)  # Min 5 minutes
            await asyncio.sleep(sleep_seconds)

        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("Auto-scan scheduler error", error=str(e))
            await asyncio.sleep(300)  # Retry in 5 minutes on error


app = FastAPI(
    title="Kinoscribe",
    version="0.5.0",
    lifespan=lifespan,
)

# ─── Middleware ───────────────────────────────────────────────────────────────

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://localhost:5173"],  # Docker + dev frontend
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    """Protect all /api routes except /api/auth/* when auth is enabled.

    Uses the module attribute so tests can monkeypatch `auth.is_auth_enabled`.
    Covers POST/GET, video-stream, poster, and SSE endpoints automatically.
    """
    path = request.url.path
    if (
        auth_module.is_auth_enabled()
        and path.startswith("/api")
        and not path.startswith("/api/auth")
    ):
        try:
            auth_module.get_current_user(request)
        except HTTPException as e:
            return JSONResponse(status_code=e.status_code, content={"detail": e.detail})
    return await call_next(request)


# ─── Routes ─────────────────────────────────────────────────────────────────

app.include_router(auth_router, prefix="/api")
app.include_router(films_router, prefix="/api")
# events_router (global SSE GET /api/tasks/events) must be registered BEFORE
# tasks_router so the static route /api/tasks/events is matched before the
# parameterised route GET /api/tasks/{task_id}. Otherwise get_task(task_id="events")
# would capture the request and return a 404.
app.include_router(events_router, prefix="/api")
app.include_router(tasks_router, prefix="/api")
app.include_router(settings_router, prefix="/api")
app.include_router(libraries_router, prefix="/api")


@app.get("/")
async def root():
    return {
        "message": "Kinoscribe is running",
        "version": "0.5.0",
        "docs": "/docs",
    }


@app.get("/health")
async def health_check():
    return {"status": "healthy"}