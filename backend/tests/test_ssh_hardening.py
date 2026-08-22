"""
SSH hardening tests — host-key verification modes.

Covers:
  - _mount_sshfs builds StrictHostKeyChecking=yes (no /dev/null) in strict mode
    and StrictHostKeyChecking=no + UserKnownHostsFile=/dev/null in "none" mode.
  - SSHFilesystem.connect raises clearly in strict mode when no known_hosts file.
  - SSHFilesystem.connect passes known_hosts=None in "none" mode.

All tests mock the subprocess/asyncssh calls — no real network.
"""

import asyncio
import shutil
from types import SimpleNamespace

import pytest

from app.core import config as config_module
from app.core.ssh import resolve_ssh_options, sshfs_host_key_args
from app.services import mount_service
from app.services.scanner_service import SSHFilesystem


def _fake_source():
    return SimpleNamespace(
        id="src1",
        source_type="ssh",
        ssh_host="host.example.com",
        ssh_port=22,
        ssh_username="root",
        ssh_remote_path="/media",
        path="/media",
        ssh_auth_type=None,
        ssh_private_key_path=None,
        ssh_password=None,
    )


@pytest.fixture
def _mount_mocks(monkeypatch):
    """Mock the external bits _mount_sshfs needs."""
    monkeypatch.setattr(shutil, "which", lambda name: name == "sshfs")
    monkeypatch.setattr(mount_service, "_ensure_fuse_config", lambda: None)

    async def _not_mounted(path):
        return False

    async def _alive(path):
        return True

    monkeypatch.setattr(mount_service, "_is_mounted", _not_mounted)
    monkeypatch.setattr(mount_service, "_mount_is_alive", _alive)

    captured = {"cmd": None}

    class FakeProc:
        returncode = 0
        stdout = b""
        stderr = b""

        async def communicate(self):
            return (self.stdout, self.stderr)
    async def fake_create_subprocess_exec(*cmd, **kw):
        captured["cmd"] = list(cmd)
        return FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    return captured


# ─── resolve_ssh_options ──────────────────────────────────────────────────────

def _make_strict_home(monkeypatch, tmp_path):
    """Point HOME at tmp_path with a ~/.ssh/known_hosts present."""
    kh_dir = tmp_path / ".ssh"
    kh_dir.mkdir(exist_ok=True)
    kh = kh_dir / "known_hosts"
    kh.write_text("dummy key")
    monkeypatch.setenv("HOME", str(tmp_path))
    return kh


def test_resolve_strict_uses_known_hosts(monkeypatch, tmp_path):
    _make_strict_home(monkeypatch, tmp_path)
    monkeypatch.setattr(config_module.settings, "ssh_known_hosts", "strict")
    opts = resolve_ssh_options()
    assert opts["strict_host_key_checking"] is True
    assert opts["known_hosts_file"] is not None


def test_resolve_strict_missing_file_raises(monkeypatch, tmp_path):
    # Point HOME at an empty dir so ~/.ssh/known_hosts does not exist.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(config_module.settings, "ssh_known_hosts", "strict")
    with pytest.raises(ValueError):
        resolve_ssh_options()


def test_resolve_none_accept_all(monkeypatch):
    monkeypatch.setattr(config_module.settings, "ssh_known_hosts", "none")
    opts = resolve_ssh_options()
    assert opts["strict_host_key_checking"] is False


def test_sshfs_args_strict(monkeypatch, tmp_path):
    kh = _make_strict_home(monkeypatch, tmp_path)
    monkeypatch.setattr(config_module.settings, "ssh_known_hosts", "strict")
    args = sshfs_host_key_args(resolve_ssh_options())
    assert any("StrictHostKeyChecking=yes" in a for a in args)
    assert not any("UserKnownHostsFile=/dev/null" in a for a in args)
    assert any(f"UserKnownHostsFile={kh}" in a for a in args)


def test_sshfs_args_none(monkeypatch):
    monkeypatch.setattr(config_module.settings, "ssh_known_hosts", "none")
    args = sshfs_host_key_args(resolve_ssh_options())
    assert any("StrictHostKeyChecking=no" in a for a in args)
    assert any("UserKnownHostsFile=/dev/null" in a for a in args)


# ─── _mount_sshfs command construction ───────────────────────────────────────

async def test_mount_sshfs_strict_no_dev_null(monkeypatch, tmp_path, _mount_mocks):
    _make_strict_home(monkeypatch, tmp_path)
    monkeypatch.setattr(config_module.settings, "ssh_known_hosts", "strict")

    source = _fake_source()
    result = await mount_service._mount_sshfs(source, str(tmp_path / "mp"))
    assert result["mounted"] is True

    cmd = " ".join(_mount_mocks["cmd"])
    assert "StrictHostKeyChecking=yes" in cmd
    assert "UserKnownHostsFile=/dev/null" not in cmd


async def test_mount_sshfs_none_accept_all(monkeypatch, tmp_path, _mount_mocks):
    monkeypatch.setattr(config_module.settings, "ssh_known_hosts", "none")

    source = _fake_source()
    result = await mount_service._mount_sshfs(source, str(tmp_path / "mp"))
    assert result["mounted"] is True

    cmd = " ".join(_mount_mocks["cmd"])
    assert "StrictHostKeyChecking=no" in cmd
    assert "UserKnownHostsFile=/dev/null" in cmd


# ─── SSHFilesystem.connect known_hosts policy ────────────────────────────────

async def test_connect_strict_missing_file_raises(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(config_module.settings, "ssh_known_hosts", "strict")

    ssh = SSHFilesystem(host="host.example.com")
    with pytest.raises(ValueError):
        await ssh.connect()


async def test_connect_none_known_hosts_is_none(monkeypatch):
    monkeypatch.setattr(config_module.settings, "ssh_known_hosts", "none")

    captured = {}

    class FakeConn:
        async def start_sftp_client(self):
            return object()
        def close(self): pass

    async def fake_connect(**kwargs):
        captured["kwargs"] = kwargs
        return FakeConn()

    monkeypatch.setattr("asyncssh.connect", fake_connect)

    ssh = SSHFilesystem(host="host.example.com")
    await ssh.connect()
    assert captured["kwargs"]["known_hosts"] is None
