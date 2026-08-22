"""
Application configuration loaded from environment / .env file.
Uses pydantic-settings for validation and type coercion.
"""

import logging
import secrets

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings

logger = logging.getLogger(__name__)

# Known insecure SECRET_KEY values that must never be used outside debug mode.
_KNOWN_INSECURE_SECRETS = {
    "change-me-in-production-use-a-long-random-string",
    "change-me-in-production",
}


class Settings(BaseSettings):
    # ─── App ───────────────────────────────────────────
    app_name: str = "Kinoscribe"
    debug: bool = False

    # ─── Security ─────────────────────────────────────
    # Empty by default → a random key is generated and logged at startup.
    # A strong key must be provided in production.
    secret_key: str = ""
    # True when SECRET_KEY was absent at boot and a random key was generated.
    # Used to refuse starting with undecryptable encrypted secrets (e.g. SSH
    # passwords stored in the DB) when the key is not persisted across boots.
    _secret_key_was_empty: bool = False
    # SSH host key verification: 'strict' (default, verify), 'auto' (use known_hosts if present else accept-all), 'none' (accept all), or path to a known_hosts file
    ssh_known_hosts: str = "strict"

    # Allow outbound network requests to private / internal destinations
    # (RFC1918, loopback, link-local, CGNAT, …). Defaults to False (SSRF-safe).
    # Enable only if you deliberately talk to internal LLM / metadata servers.
    network_allow_private: bool = False

    # ─── Authentication (session cookie) ──────────────
    auth_enabled: bool = True
    auth_username: str = "admin"
    auth_password: str = ""
    auth_password_hash: str = ""  # sha256 hex of password (optional, takes precedence)
    auth_session_ttl: int = 604800  # seconds — 7 days by default
    # Set the `Secure` flag on the session cookie. Safe to enable behind HTTPS.
    # Default off so plain-HTTP local deployments (LAN, Docker, dev) keep working.
    auth_cookie_secure: bool = False

    # ─── Database ──────────────────────────────────────
    database_url: str = "sqlite+aiosqlite:///./data/subtitle_translator.db"

    # ─── LLM / OpenAI-compatible ───────────────────────
    openai_base_url: str = "https://api.openai.com/v1"
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    # Optional refine-pass model (empty = reuse openai_model)
    openai_refine_model: str = ""

    # ─── Translation defaults ──────────────────────────
    default_source_language: str = "en"
    default_target_language: str = "fr"

    # ─── Subtitle constraints ──────────────────────────
    cps_limit: int = 25
    sliding_window_size: int = 20

    # ─── TMDB ──────────────────────────────────────────
    tmdb_api_key: str = ""

    # ─── Mount (SSHFS/CIFS) ──────────────────────────────
    mount_base_dir: str = ""  # empty = auto (data/mounts)
    mount_enabled: bool = True  # Global toggle: disable to skip all mounting

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "extra": "ignore",
    }

    @model_validator(mode="after")
    def _validate_secret_key(self) -> "Settings":
        """Ensure a strong SECRET_KEY is used.

        - Empty → generate a random one and warn (sessions lost on restart).
        - Known insecure default → refuse to boot in production (debug off).
        - Known insecure default + debug → allow with a warning.
        """
        if not self.secret_key:
            self.secret_key = secrets.token_urlsafe(48)
            self._secret_key_was_empty = True
            logger.warning(
                "SECRET_KEY not set — generated a random one. "
                "Sessions will be invalidated on restart. "
                "Set SECRET_KEY to a long random string in production."
            )
        elif self.secret_key in _KNOWN_INSECURE_SECRETS:
            if self.debug:
                logger.warning(
                    "SECRET_KEY is a known insecure default (debug mode enabled). "
                    "Do NOT use this in production."
                )
            else:
                raise ValueError(
                    "SECRET_KEY is set to a known insecure default. "
                    "Provide a strong random SECRET_KEY (e.g. `python -c \"import secrets; "
                    "print(secrets.token_urlsafe(48))\"`)."
                )
        return self


# Singleton — import this everywhere
settings = Settings()
