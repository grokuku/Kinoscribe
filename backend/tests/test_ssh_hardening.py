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
import os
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


# ─── Films/install endpoints: strict SSH without known_hosts → clean 4xx, never 500 ──

async def _make_ssh_strict_film(async_session, tmp_path, monkeypatch, video_path="/media/SSH Film/movie.mkv"):
    """Build a film + ssh source under strict mode with no known_hosts file."""
    from app.core import config as config_module
    from app.models.database import Film, Library, LibrarySource

    monkeypatch.setenv("HOME", str(tmp_path))  # empty HOME → no ~/.ssh/known_hosts
    monkeypatch.setattr(config_module.settings, "ssh_known_hosts", "strict")

    lib = Library(name="Lib")
    async_session.add(lib)
    await async_session.commit()
    await async_session.refresh(lib)

    src = LibrarySource(
        library_id=lib.id,
        source_type="ssh",
        path="/media",
        ssh_host="host.example.com",
        ssh_port=22,
        ssh_username="root",
        ssh_remote_path="/media",
        enabled=True,
        mount_point=None,
    )
    async_session.add(src)
    await async_session.commit()

    film = Film(
        title="SSH Film",
        library_id=lib.id,
        path="/media/SSH Film",
        video_path=video_path,
        source_language="en",
        target_language="fr",
    )
    async_session.add(film)
    await async_session.commit()
    await async_session.refresh(film)
    return film


async def test_film_transcribe_ssh_strict_no_known_hosts_returns_400(
    async_client, async_session, tmp_path, monkeypatch
):
    """A films endpoint must NOT 500 when SSH strict mode has no known_hosts file."""
    film = await _make_ssh_strict_film(async_session, tmp_path, monkeypatch)
    resp = await async_client.post(f"/api/films/{film.id}/transcribe")
    assert resp.status_code == 400
    assert "known_hosts" in resp.json()["detail"].lower()


async def test_install_ssh_strict_no_known_hosts_returns_400(
    async_client, async_session, tmp_path, monkeypatch
):
    """POST /tasks/{id}/install must NOT 500 when SSH strict mode lacks known_hosts."""
    from app.models.database import TranslationTask, TaskStatusEnum
    from app.services.workdir import output_dir

    film = await _make_ssh_strict_film(async_session, tmp_path, monkeypatch)

    # A completed task whose output file physically exists (endpoint pre-checks it).
    out_dir = output_dir(film.id)
    os.makedirs(out_dir, exist_ok=True)
    target = os.path.join(out_dir, "out.srt")
    with open(target, "w") as f:
        f.write("1\n00:00:01,000 --> 00:00:02,000\nHello\n")

    task = TranslationTask(
        film_id=film.id,
        task_type="translation",
        source_filename="in.srt",
        source_format="srt",
        source_language="en",
        target_filename="out.srt",
        target_path=target,
        status=TaskStatusEnum.completed,
    )
    async_session.add(task)
    await async_session.commit()
    await async_session.refresh(task)

    resp = await async_client.post(f"/api/tasks/{task.id}/install")
    assert resp.status_code == 400
    assert "known_hosts" in resp.json()["detail"].lower()
