"""
Tests for the idempotent migration that adds `started_at` to an existing
``translation_tasks`` table.

On pre-existing SQLite databases (created before the column was introduced),
``create_all`` does NOT alter existing tables to add new columns, so the boot
recovery query (``TranslationTask.started_at``) would fail with
``no such column: translation_tasks.started_at``. These tests simulate that
scenario (a DB whose ``translation_tasks`` table lacks the column) and verify
the migration adds it, plus that re-running it is idempotent.
"""

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

import app.core.database as core_db


@pytest.fixture
async def legacy_engine(tmp_path, monkeypatch):
    """
    Build a SQLite DB whose ``translation_tasks`` table is the OLD shape
    (no ``started_at`` column) — mimicking a pre-migration production DB.
    Point the module-level ``engine`` at it so ``_migrate_phase5`` runs against
    this DB instead of the global one.
    """
    db_path = tmp_path / "legacy.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", echo=False)
    async with engine.begin() as conn:
        # The migration (via _migrate_phase5) also ALTERs films and
        # library_sources, so those must exist too. translation_tasks is the
        # OLD shape — no started_at column.
        await conn.execute(text("""
            CREATE TABLE films (
                id VARCHAR PRIMARY KEY NOT NULL
            )
        """))
        await conn.execute(text("""
            CREATE TABLE library_sources (
                id VARCHAR PRIMARY KEY NOT NULL
            )
        """))
        await conn.execute(text("""
            CREATE TABLE translation_tasks (
                id VARCHAR PRIMARY KEY NOT NULL,
                film_id VARCHAR NOT NULL,
                task_type VARCHAR DEFAULT 'translation',
                source_filename VARCHAR NOT NULL,
                source_format VARCHAR DEFAULT 'srt',
                source_path VARCHAR DEFAULT '',
                source_language VARCHAR DEFAULT 'en',
                target_filename VARCHAR,
                target_path VARCHAR,
                status VARCHAR DEFAULT 'pending',
                progress_pct INTEGER DEFAULT 0,
                error_message TEXT,
                lore_summary TEXT,
                created_at DATETIME,
                updated_at DATETIME
            )
        """))
    monkeypatch.setattr(core_db, "engine", engine)
    yield engine
    await engine.dispose()


async def _columns(engine, table):
    async with engine.connect() as conn:
        result = await conn.execute(text(f"PRAGMA table_info({table})"))
        return {row[1] for row in result}


async def test_migration_adds_started_at_to_legacy_table(legacy_engine):
    """A legacy table without started_at gets the column after migration."""
    assert "started_at" not in await _columns(legacy_engine, "translation_tasks")

    await core_db._migrate_phase5()

    cols = await _columns(legacy_engine, "translation_tasks")
    assert "started_at" in cols


async def test_migration_is_idempotent(legacy_engine):
    """Re-running the migration on an already-migrated table raises nothing."""
    await core_db._migrate_phase5()
    cols_after_first = await _columns(legacy_engine, "translation_tasks")
    assert "started_at" in cols_after_first

    # Second run must not raise (column already exists).
    await core_db._migrate_phase5()

    cols_after_second = await _columns(legacy_engine, "translation_tasks")
    assert cols_after_second == cols_after_first


async def test_recovery_query_runs_on_legacy_table_after_migration(legacy_engine):
    """After migration, the boot recovery query (status + started_at) succeeds."""
    await core_db._migrate_phase5()

    async with legacy_engine.connect() as conn:
        result = await conn.execute(text(
            "SELECT id FROM translation_tasks "
            "WHERE status = 'pending' AND started_at IS NOT NULL"
        ))
        # Should not raise OperationalError; returns no rows on an empty table.
        assert result.fetchall() == []
