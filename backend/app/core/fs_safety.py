"""
Filesystem safety helpers — guard against path traversal.

When an API accepts a user-supplied path, it must be verified to resolve
to a real file strictly inside an allowed root directory.
"""

import os
from typing import Optional


def sanitize_upload_filename(raw_name: Optional[str], fallback: str = "subtitle.srt") -> str:
    """Sanitize a client-supplied upload filename.

    Client-supplied filenames are untrusted: they may carry path separators
    ('/' or '\\'), traversal sequences ('..') or NUL bytes, and must never be
    joined onto a server directory as-is.

    Policy:
      - missing/empty name → returns `fallback` (legacy behaviour),
      - a plain basename (no separator, no traversal component, no NUL)
        is returned as-is, stripped,
      - anything else raises ValueError so the caller can answer HTTP 400
        instead of silently rewriting an obviously hostile name.
    """
    if not raw_name:
        return fallback
    stripped = raw_name.strip()
    name = os.path.basename(stripped.replace("\\", "/"))
    if (
        not name
        or name in (".", "..")
        or "\x00" in name
        or name != stripped  # separators / '..' components were removed above
    ):
        raise ValueError(f"Unsafe filename: {raw_name!r}")
    return name


def safe_upload_path(root_dir: str, filename: str) -> str:
    """Join a sanitized bare `filename` onto `root_dir`, refusing any escape.

    Defense in depth for uploads: even if a non-sanitized name slips through,
    the resolved target (symlink-aware via realpath) must be a strict child of
    `root_dir`. Unlike :func:`ensure_within`, the target does NOT need to exist
    yet — it is about to be created. Raises ValueError on violation and returns
    the absolute target path on success.
    """
    root_real = os.path.realpath(root_dir)
    target = os.path.realpath(os.path.join(root_real, filename))
    if not target.startswith(root_real + os.sep):
        raise ValueError(f"Filename escapes the allowed directory: {filename}")
    return target


def resolve_within(allowed_root: str, user_path: str) -> str:
    """Validate that `user_path` resolves strictly inside `allowed_root`.

    Resolves symlinks (realpath) on both sides so that `..` traversal and
    symlink escapes are rejected. Unlike :func:`ensure_within`, the target does
    NOT need to exist yet — the caller may then answer 404 for a missing file
    and 400 for a containment violation separately. Raises ValueError on any
    violation.

    Returns the resolved absolute path on success.
    """
    if not user_path or not user_path.strip():
        raise ValueError("Empty path provided")
    if not allowed_root or not allowed_root.strip():
        raise ValueError("Empty allowed root provided")

    root = os.path.realpath(allowed_root)
    target = os.path.realpath(user_path)

    if target != root and not target.startswith(root + os.sep):
        raise ValueError(f"Path is outside the allowed directory: {user_path}")

    return target


def ensure_within(allowed_root: str, user_path: str) -> str:
    """Validate that `user_path` is a real file strictly inside `allowed_root`.

    Resolves symlinks (realpath) on both sides so that `..` traversal and
    symlink escapes are rejected. Raises ValueError on any violation.

    Returns the resolved absolute path on success.
    """
    target = resolve_within(allowed_root, user_path)
    if not os.path.isfile(target):
        raise ValueError(f"Not a file: {user_path}")

    return target
