"""
SSRF mitigation tests — net_safety helpers and API enforcement.
"""

import socket

import pytest

from app.core import net_safety


def _sockaddr(ip):
    """Build a getaddrinfo-style sockaddr tuple for an IPv4/IPv6 address."""
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    if family == socket.AF_INET6:
        return (family, socket.SOCK_STREAM, 6, "", (ip, 22, 0, 0))
    return (family, socket.SOCK_STREAM, 6, "", (ip, 22))


@pytest.fixture
def resolve_map(monkeypatch):
    """Map hostnames to IPs for DNS resolution (avoid real network)."""
    mapping = {
        "localhost": ["127.0.0.1"],
        "api.openai.com": ["104.18.6.58"],
        "mix.example.com": ["8.8.8.8", "10.0.0.1"],
        "metadata.google.internal": ["169.254.169.254"],
    }
    real = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host in mapping:
            return [_sockaddr(ip) for ip in mapping[host]]
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    return mapping


# ─── is_public_destination: reject unsafe ────────────────────────────────────

@pytest.mark.parametrize("dest", [
    "127.0.0.1",
    "localhost",
    "192.168.1.5",
    "169.254.169.254",
    "::1",
    "http://169.254.169.254/latest/meta-data",
    "http://10.0.0.5",
    "http://100.64.0.1/",   # CGNAT
    "mix.example.com",      # resolves to a mix incl. private → unsafe
])
def test_rejects_private(resolve_map, dest):
    assert net_safety.is_public_destination(dest) is False


@pytest.mark.parametrize("dest", ["8.8.8.8", "api.openai.com"])
def test_accepts_public(resolve_map, dest):
    assert net_safety.is_public_destination(dest) is True


@pytest.mark.parametrize("dest", ["127.0.0.1", "192.168.1.5", "169.254.169.254"])
def test_accepts_private_when_allowed(dest):
    assert net_safety.is_public_destination(dest, allow_private=True) is True


def test_assert_safe_destination_raises_on_metadata(resolve_map):
    with pytest.raises(ValueError):
        net_safety.assert_safe_destination("http://169.254.169.254/latest/meta-data")


def test_assert_safe_destination_ok_for_public(resolve_map):
    assert net_safety.assert_safe_destination("https://api.openai.com/v1") == "api.openai.com"


def test_unsupported_scheme_rejected():
    with pytest.raises(ValueError):
        net_safety.is_public_destination("file:///etc/passwd")


def test_metadata_hostname_aliases_rejected(resolve_map):
    assert net_safety.is_public_destination("metadata.google.internal") is False


# ─── API-level: /test-ssh ────────────────────────────────────────────────────

async def test_ssh_rejects_private_host(async_client):
    r = await async_client.post("/api/libraries/test-ssh", json={"host": "169.254.169.254", "port": 22})
    assert r.status_code == 400
    assert "Unsafe destination" in r.json()["detail"]


async def test_ssh_public_host_reaches_service(async_client, monkeypatch):
    """A public host passes the SSRF check and reaches the SSH test service."""
    from app.services import scanner_service
    captured = {}

    async def fake_test_ssh_connection(**kwargs):
        captured.update(kwargs)
        return {"connected": True, "host": kwargs["host"], "username": kwargs["username"]}

    monkeypatch.setattr(scanner_service, "test_ssh_connection", fake_test_ssh_connection)

    r = await async_client.post(
        "/api/libraries/test-ssh",
        json={"host": "8.8.8.8", "port": 22, "username": "root"},
    )
    assert r.status_code == 200
    assert captured["host"] == "8.8.8.8"
    assert r.json()["connected"] is True


# ─── API-level: /settings/openai-models ──────────────────────────────────────

async def test_openai_models_private_base_url_rejected(async_client):
    r = await async_client.post(
        "/api/settings/openai-models",
        json={"base_url": "http://169.254.169.254/latest/meta-data", "api_key": ""},
    )
    assert r.status_code == 400
    assert "Unsafe destination" in r.json()["detail"]
