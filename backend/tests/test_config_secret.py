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
