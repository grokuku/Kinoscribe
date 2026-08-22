"""
SSH host-key verification helper — shared by mount_service (sshfs) and
scanner_service (asyncssh) to avoid duplicating the known_hosts logic.

The `ssh_known_hosts` setting has four possible values:
  - "strict" (default): verify host keys against ~/.ssh/known_hosts; if the
    file is missing, fail explicitly (no silent accept-all).
  - "auto": use ~/.ssh/known_hosts if present, otherwise fall back to
    accept-all (legacy behaviour).
  - "none": explicit accept-all (StrictHostKeyChecking=no). Only for trusted,
    isolated environments.
  - <path>: use the given known_hosts file (StrictHostKeyChecking=yes).

Returns a dict consumed by the two backends:
  - mount_service builds sshfs `-o` arguments from it.
  - scanner_service builds an asyncssh known_hosts policy from it.
"""

import os

from app.core.config import settings


def resolve_ssh_options(mode=None):
    """Resolve SSH host-key options from the current config.

    Args:
        mode: optional explicit `ssh_known_hosts` value (e.g. resolved from the
            DB by an async caller). When omitted, falls back to env
            `app_settings.ssh_known_hosts`. This keeps DB > env priority while
            staying usable in purely synchronous contexts (no session).

    Returns:
        dict with:
          mode                       — normalized mode ("strict" | "auto" | "none" | <path>)
          strict_host_key_checking   — bool
          user_known_hosts_file      — path to known_hosts file or None
          known_hosts_file           — same as user_known_hosts_file (alias for asyncssh)
          error                      — None unless an explicit failure occurred
    """
    raw = (mode if mode is not None else settings.ssh_known_hosts or "strict").strip()
    mode = raw.lower()

    default_kh = os.path.expanduser("~/.ssh/known_hosts")

    strict = True
    known_hosts_file = None

    if mode == "none":
        strict = False
    elif mode == "auto":
        if os.path.isfile(default_kh):
            known_hosts_file = default_kh
        else:
            # Legacy fallback: accept all if no system known_hosts.
            strict = False
    elif mode == "strict":
        if os.path.isfile(default_kh):
            known_hosts_file = default_kh
        else:
            raise ValueError(
                "SSH_KNOWN_HOSTS=strict but no ~/.ssh/known_hosts file found. "
                "Add the remote host keys (ssh-keyscan) or set SSH_KNOWN_HOSTS "
                "to 'none' (accept-all) or a known_hosts file path."
            )
    else:
        # Anything else is treated as an explicit known_hosts file path.
        if os.path.isfile(raw):
            known_hosts_file = raw
        else:
            raise ValueError(f"SSH known_hosts file not found: {raw}")

    return {
        "mode": mode,
        "strict_host_key_checking": strict,
        "user_known_hosts_file": known_hosts_file,
        "known_hosts_file": known_hosts_file,
    }


def sshfs_host_key_args(options: dict) -> list:
    """Build the sshfs `-o` argument list for host-key verification.

    When host-key checking is disabled (mode "none"), inject
    StrictHostKeyChecking=no + UserKnownHostsFile=/dev/null. Otherwise use
    StrictHostKeyChecking=yes and, when a known_hosts file is configured, point
    UserKnownHostsFile at it.
    """
    args = []
    if options["strict_host_key_checking"]:
        args.append("-o StrictHostKeyChecking=yes")
        if options["user_known_hosts_file"]:
            args.append(f"-o UserKnownHostsFile={options['user_known_hosts_file']}")
    else:
        args.append("-o StrictHostKeyChecking=no")
        args.append("-o UserKnownHostsFile=/dev/null")
    return args


def asyncssh_known_hosts(options: dict):
    """Build an asyncssh known_hosts policy/object from resolved options.

    Returns None to accept all host keys (mode "none", or "auto" without a
    file), otherwise an imported known_hosts object.
    """
    kh_file = options.get("known_hosts_file") or options.get("user_known_hosts_file")
    if not kh_file or not options["strict_host_key_checking"]:
        return None
    import asyncssh
    return asyncssh.import_known_hosts(kh_file)
