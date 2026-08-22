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


# ─── IPv6 must not raise AttributeError (is_site_local, not is_unique_local) ─

@pytest.mark.parametrize("dest", [
    "2606:4700:4700::1111",  # public IPv6 (Cloudflare)
    "[fec0::1]",             # site-local IPv6
])
def test_ipv6_public_and_site_local_no_attribute_error(dest):
    """_ip_is_unsafe must not raise AttributeError for non-loopback IPv6:
    it uses is_site_local, not the non-existent is_unique_local attribute."""
    # Must not raise.
    net_safety.is_public_destination(dest)


def test_ipv6_site_local_rejected_as_non_public():
    # fec0::/10 is site-local (unsafe) → rejected as non-public.
    assert net_safety.is_public_destination("[fec0::1]") is False


def test_ipv6_public_allowed_without_crash():
    # Public IPv6 is a safe destination, and must not crash with allow_private=False.
    assert net_safety.is_public_destination("2606:4700:4700::1111") is True
    assert net_safety.is_public_destination("2606:4700:4700::1111", allow_private=False) is True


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


# ─── SSRF via redirect: clients must NOT follow redirects ────────────────────

class _FakeRedirectResp:
    """A 3xx response whose Location points at cloud metadata — must not be followed."""
    status = 302
    location = "http://169.254.169.254/latest/meta-data"

    async def text(self):
        return "redirect"

    async def json(self):
        return {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


async def test_llm_chat_does_not_follow_redirect(monkeypatch, resolve_map):
    """OpenAIProvider.chat must pass allow_redirects=False and refuse a 302."""
    from app.services import llm_provider
    captured = {}

    class FakeSession:
        def __init__(self, *a, **k):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        def post(self, url, json=None, headers=None, allow_redirects=False):
            captured["allow_redirects"] = allow_redirects
            return _FakeRedirectResp()

    monkeypatch.setattr(llm_provider.aiohttp, "ClientSession", FakeSession)

    provider = llm_provider.OpenAIProvider(base_url="https://api.openai.com/v1", api_key="test")
    with pytest.raises(RuntimeError):
        await provider.chat([llm_provider.Message("user", "hi")])
    # A redirect to cloud metadata is never followed.
    assert captured.get("allow_redirects") is False


async def test_llm_stream_does_not_follow_redirect(monkeypatch, resolve_map):
    """OpenAIProvider.chat_stream must pass allow_redirects=False and refuse a 302."""
    from app.services import llm_provider
    captured = {}

    class FakeSession:
        def __init__(self, *a, **k):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        def post(self, url, json=None, headers=None, allow_redirects=False):
            captured["allow_redirects"] = allow_redirects
            return _FakeRedirectResp()

    monkeypatch.setattr(llm_provider.aiohttp, "ClientSession", FakeSession)

    provider = llm_provider.OpenAIProvider(base_url="https://api.openai.com/v1", api_key="test")
    with pytest.raises(RuntimeError):
        async for _ in provider.chat_stream([llm_provider.Message("user", "hi")]):
            pass
    assert captured.get("allow_redirects") is False


async def test_openai_connection_does_not_follow_redirect(monkeypatch):
    """settings_service.test_openai_connection must pass allow_redirects=False."""
    from app.services import settings_service
    import aiohttp
    captured = {}

    class FakeSession:
        def __init__(self, *a, **k):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        def get(self, url, headers=None, timeout=None, allow_redirects=False):
            captured["allow_redirects"] = allow_redirects
            return _FakeRedirectResp()

    monkeypatch.setattr(aiohttp, "ClientSession", FakeSession)

    result = await settings_service.settings_service.test_openai_connection(
        base_url="https://api.openai.com/v1", api_key="test"
    )
    assert captured.get("allow_redirects") is False
    assert result.get("ok") is False  # a 3xx is not treated as success


# ─── SSRF on source creation/editing (ssh_host) ───────────────────────────────

@pytest.fixture
async def _sample_library(async_session):
    from app.models.database import Library
    lib = Library(name="Lib")
    async_session.add(lib)
    await async_session.commit()
    await async_session.refresh(lib)
    return lib


async def test_add_source_private_ssh_host_rejected(async_client, _sample_library, monkeypatch):
    """Creating an SSH source with an internal host must be rejected with 400."""
    from app.core import config as config_module
    monkeypatch.setattr(config_module.settings, "mount_enabled", False)
    r = await async_client.post(
        f"/api/libraries/{_sample_library.id}/sources",
        json={"source_type": "ssh", "path": "ssh", "ssh_host": "169.254.169.254", "ssh_remote_path": "/media"},
    )
    assert r.status_code == 400
    assert "Unsafe destination" in r.json()["detail"]


async def test_update_source_private_ssh_host_rejected(async_client, async_session, _sample_library, monkeypatch):
    """Editing an SSH source to an internal host must be rejected with 400."""
    from app.core import config as config_module
    monkeypatch.setattr(config_module.settings, "mount_enabled", False)
    from app.models.database import LibrarySource
    src = LibrarySource(library_id=_sample_library.id, source_type="ssh", path="ssh", ssh_host="host.example.com")
    async_session.add(src)
    await async_session.commit()
    await async_session.refresh(src)
    r = await async_client.put(
        f"/api/libraries/{_sample_library.id}/sources/{src.id}",
        json={"source_type": "ssh", "path": "ssh", "ssh_host": "169.254.169.254", "ssh_remote_path": "/media"},
    )
    assert r.status_code == 400
    assert "Unsafe destination" in r.json()["detail"]


async def test_add_source_public_ssh_host_passes(async_client, _sample_library, monkeypatch):
    """A public SSH host passes the SSRF check and creates the source."""
    from app.core import config as config_module
    monkeypatch.setattr(config_module.settings, "mount_enabled", False)
    r = await async_client.post(
        f"/api/libraries/{_sample_library.id}/sources",
        json={"source_type": "ssh", "path": "ssh", "ssh_host": "8.8.8.8", "ssh_remote_path": "/media"},
    )
    assert r.status_code == 201
    assert r.json()["ssh_host"] == "8.8.8.8"


# ─── Runtime settings: DB toggle is effective (source of truth) ──────────────

async def test_add_source_private_host_allowed_via_db_toggle(
    async_client, _sample_library, async_session, monkeypatch
):
    """network_allow_private enabled via the DB (Setting) takes effect at runtime:
    a private SSH host is accepted even though env says False."""
    from app.core import config as config_module
    monkeypatch.setattr(config_module.settings, "mount_enabled", False)
    from app.models.database import Setting
    # DB toggle is the source of truth (DB > env).
    async_session.add(Setting(key="network_allow_private", value="true"))
    await async_session.commit()

    r = await async_client.post(
        f"/api/libraries/{_sample_library.id}/sources",
        json={"source_type": "ssh", "path": "ssh", "ssh_host": "192.168.1.5", "ssh_remote_path": "/media"},
    )
    assert r.status_code == 201, r.text
    assert r.json()["ssh_host"] == "192.168.1.5"


async def test_add_source_private_host_rejected_when_db_toggle_false(
    async_client, _sample_library, async_session, monkeypatch
):
    """network_allow_private disabled via the DB (Setting) still rejects a private host."""
    from app.core import config as config_module
    monkeypatch.setattr(config_module.settings, "mount_enabled", False)
    from app.models.database import Setting
    async_session.add(Setting(key="network_allow_private", value="false"))
    await async_session.commit()

    r = await async_client.post(
        f"/api/libraries/{_sample_library.id}/sources",
        json={"source_type": "ssh", "path": "ssh", "ssh_host": "192.168.1.5", "ssh_remote_path": "/media"},
    )
    assert r.status_code == 400
    assert "Unsafe destination" in r.json()["detail"]


# ─── SSH strict mode without known_hosts must not 500 on source creation ─────

async def test_add_source_strict_no_known_hosts_no_500(
    async_client, _sample_library, monkeypatch, tmp_path
):
    """Creating an SSH source in strict mode without ~/.ssh/known_hosts must NOT
    500: the source is created (201) with mounted=False and a clean error."""
    import shutil
    from app.core import config as config_module
    from app.services import mount_service

    # Force sshfs present so the mount flow reaches host-key resolution, and
    # keep HOME empty so ~/.ssh/known_hosts does not exist (strict → error).
    monkeypatch.setattr(shutil, "which", lambda name: name == "sshfs")
    monkeypatch.setattr(mount_service, "_ensure_fuse_config", lambda: None)
    # Hermetic: redirect the mount base dir into tmp_path so the real mount flow
    # (mount_base_dir → os.makedirs on /app/data/mounts) never touches a real
    # system path like /app, which is not writable on CI runners.
    monkeypatch.setattr(mount_service, "mount_base_dir", lambda: str(tmp_path))
    monkeypatch.setattr(config_module.settings, "mount_enabled", True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(config_module.settings, "ssh_known_hosts", "strict")

    async def _not_mounted(path):
        return False
    async def _not_alive(path):
        return False
    monkeypatch.setattr(mount_service, "_is_mounted", _not_mounted)
    monkeypatch.setattr(mount_service, "_mount_is_alive", _not_alive)

    r = await async_client.post(
        f"/api/libraries/{_sample_library.id}/sources",
        json={"source_type": "ssh", "path": "ssh", "ssh_host": "8.8.8.8", "ssh_remote_path": "/media"},
    )
    # Source is still created — no HTTP 500 crash.
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["source_type"] == "ssh"
    assert body["mount_status"] == "error"
    assert "known_hosts" in (body.get("mount_error") or "").lower()
