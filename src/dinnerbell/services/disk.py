# SPDX-License-Identifier: AGPL-3.0-or-later
"""The data volume's free space (#516), for /healthz, Admin > Health, and startup errors."""

from __future__ import annotations

from pathlib import Path
from shutil import disk_usage

MB = 1024 * 1024
LOW_SPACE = 100 * MB
"""Less free space than this on the data volume makes /healthz report "degraded". Not zero:
SQLite's writes can fail while about 1 MB still shows free, and a small test write can still
work then, so neither is a check. This leaves room for the database's log and a few backups, and
time to act."""


def free_space(folder: Path) -> int | None:
    """The bytes Dinnerbell may still write in ``folder``, or in its nearest parent that exists,
    or None if the system won't say. One system call, so /healthz can ask every time."""
    for candidate in (folder, *folder.parents):
        try:
            return disk_usage(candidate).free
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return None
    return None


def space_words(free: int | None) -> str:
    """Such as "84 MB" or "1.5 GB", or "an unknown amount of space"."""
    if free is None:
        return "an unknown amount of space"
    if free < MB:
        return "less than 1 MB"
    return f"{free // MB} MB" if free < 1024 * MB else f"{free / (1024 * MB):.1f} GB"
