"""
SECRET_KEY enforcement tests.

Because `app.core.config.settings` is a singleton instantiated at import time,
these tests build *fresh* Settings instances with explicit environment control.
"""

import pytest

from app.core.config import Settings, _KNOWN_INSECURE_SECRETS


def test_known_insecure_secret_fails_in_prod(monkeypatch):
    monkeypatch.setenv("DEBUG", "false")
    monkeypatch.setenv("SECRET_KEY", "change-me-in-production")
    with pytest.raises(ValueError):
        Settings(_env_file=None)


def test_known_long_insecure_secret_fails_in_prod(monkeypatch):
    monkeypatch.setenv("DEBUG", "false")
    monkeypatch.setenv("SECRET_KEY", "change-me-in-production-use-a-long-random-string")
    with pytest.raises(ValueError):
        Settings(_env_file=None)


def test_empty_secret_generates_random(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "")
    monkeypatch.setenv("DEBUG", "false")
    s = Settings(_env_file=None)
    assert s.secret_key
    assert s.secret_key not in _KNOWN_INSECURE_SECRETS
    # token_urlsafe(48) yields 64 characters
    assert len(s.secret_key) >= 32


def test_known_secret_allowed_in_debug(monkeypatch):
    monkeypatch.setenv("DEBUG", "true")
    monkeypatch.setenv("SECRET_KEY", "change-me-in-production")
    s = Settings(_env_file=None)
    assert s.secret_key == "change-me-in-production"


def test_strong_custom_secret_accepted_in_prod(monkeypatch):
    monkeypatch.setenv("DEBUG", "false")
    monkeypatch.setenv("SECRET_KEY", "a-very-strong-and-long-random-secret-0123456789abcdef")
    s = Settings(_env_file=None)
    assert s.secret_key == "a-very-strong-and-long-random-secret-0123456789abcdef"


def test_empty_secret_marks_not_persisted(monkeypatch):
    """An empty SECRET_KEY is flagged so startup can refuse undecryptable secrets."""
    monkeypatch.setenv("SECRET_KEY", "")
    monkeypatch.setenv("DEBUG", "false")
    s = Settings(_env_file=None)
    assert s._secret_key_was_empty is True


def test_provided_secret_marks_persisted(monkeypatch):
    """A provided SECRET_KEY is not flagged as auto-generated."""
    monkeypatch.setenv("SECRET_KEY", "a-strong-provided-secret-0123456789abcdef")
    monkeypatch.setenv("DEBUG", "false")
    s = Settings(_env_file=None)
    assert s._secret_key_was_empty is False


# ─── ensure_fernet_persistent ────────────────────────────────────────────────

def test_ensure_fernet_persistent_raises_when_encrypted_and_not_persisted(monkeypatch):
    """Encrypted secrets in the DB + auto-generated key → explicit error at startup."""
    from app.core import config as config_module
    from app.core.crypto import ensure_fernet_persistent
    monkeypatch.setattr(config_module.settings, "_secret_key_was_empty", True)
    with pytest.raises(RuntimeError):
        ensure_fernet_persistent(has_encrypted_secrets=True)


def test_ensure_fernet_persistent_ok_when_key_persisted(monkeypatch):
    """Persisted SECRET_KEY → no error even with encrypted secrets."""
    from app.core import config as config_module
    from app.core.crypto import ensure_fernet_persistent
    monkeypatch.setattr(config_module.settings, "_secret_key_was_empty", False)
    ensure_fernet_persistent(has_encrypted_secrets=True)  # must not raise


def test_ensure_fernet_persistent_ok_when_no_encrypted_secrets(monkeypatch):
    """No encrypted secrets → no error even with an auto-generated key."""
    from app.core import config as config_module
    from app.core.crypto import ensure_fernet_persistent
    monkeypatch.setattr(config_module.settings, "_secret_key_was_empty", True)
    ensure_fernet_persistent(has_encrypted_secrets=False)  # must not raise
