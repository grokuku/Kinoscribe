"""
Filesystem safety helpers — guard against path traversal.

When an API accepts a user-supplied path, it must be verified to resolve
to a real file strictly inside an allowed root directory.
"""

import os
from typing import Optional


def ensure_within(allowed_root: str, user_path: str) -> str:
    """Validate that `user_path` is a real file strictly inside `allowed_root`.

    Resolves symlinks (realpath) on both sides so that `..` traversal and
    symlink escapes are rejected. Raises ValueError on any violation.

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

    if not os.path.isfile(target):
        raise ValueError(f"Not a file: {user_path}")

    return target
