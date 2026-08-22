"""
Runtime security-settings resolution — single source of truth (DB > env).

Security toggles exposed in the UI (table `Setting`) must take effect at
runtime, not just via env vars. This module resolves a security key by
checking the database first, falling back to the env `app_settings`.

Priority:
    DB value (present and non-empty)  >  env app_settings

Usage guidance for sync vs async contexts:
  - Async callers that already hold an `AsyncSession` should pass `session=...`
    so the DB is queried directly (authoritative).
  - Async callers without a session, or purely synchronous call sites, fall
    back to the env value (synchronisable, no DB round-trip). They may still
    be threaded an explicit value resolved upstream (e.g. a known_hosts mode
    resolved at an API layer that holds a session).
"""

from app.core.config import settings as env_settings


def sync_env_value(key: str, default: str) -> str:
    """Resolve a key from env `app_settings` synchronously (no DB access)."""
    value = getattr(env_settings, key, None)
    if value is None:
        return default
    # Coerce bool/int to a comparable str for callers that stringify.
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


async def get_setting(key: str, default: str = "", session=None) -> str:
    """Resolve a setting: DB value if present/non-empty, else env app_settings.

    Args:
        key:      setting key (e.g. 'network_allow_private').
        default:  fallback used when both DB and env are empty.
        session:  optional AsyncSession. When provided the DB is consulted
                  (authoritative). When omitted the env value is returned
                  synchronously (no session → no DB round-trip).
    """
    if session is not None:
        from app.services.settings_service import settings_service
        db_value = await settings_service.get(session, key)
        if db_value is not None and db_value.strip():
            return db_value
    return sync_env_value(key, default)


async def get_network_allow_private(session=None) -> bool:
    """Resolve `network_allow_private` (DB first, then env)."""
    value = await get_setting(
        "network_allow_private",
        sync_env_value("network_allow_private", "false"),
        session=session,
    )
    return str(value).strip().lower() in ("true", "1", "yes")


async def get_ssh_known_hosts(session=None) -> str:
    """Resolve `ssh_known_hosts` (DB first, then env).

    Returns the normalized mode / known_hosts path value consumed by
    ``app.core.ssh.resolve_ssh_options``.
    """
    return await get_setting(
        "ssh_known_hosts",
        sync_env_value("ssh_known_hosts", "strict"),
        session=session,
    )
