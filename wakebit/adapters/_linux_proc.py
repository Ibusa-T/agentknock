# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
wakebit.adapters._linux_proc — Read-only helpers for `/proc` on Linux.

Finds the one `agy` process that holds the lock `presence/<conversation id>.lock`.
Nothing here writes, signals or attaches to a process. Every unreadable, malformed
or ambiguous case gives `None` plus a short reason, and never raises.

`proc_root` can be replaced so the parsing is testable on any OS.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Final, Optional, Sequence

from wakebit.core import procid

DEFAULT_PROC_ROOT: Final[str] = "/proc"
DEFAULT_LINUX_IMAGES: Final[tuple[str, ...]] = ("agy",)

_DELETED_SUFFIX: Final[str] = " (deleted)"
_MAX_STAT_CHARS: Final[int] = 8192


def parse_lock_holders(text: str, *, major: int, minor: int, inode: int) -> list[int]:
    """Return the pids that HOLD a FLOCK/ADVISORY/WRITE lock on the given file.

    A line looks like `1: FLOCK  ADVISORY  WRITE 123 08:20:4567 0 EOF`. Lines whose
    second field is `->` are processes still waiting for a lock and are skipped.
    Device numbers are hexadecimal and compared as integers, never as text.
    """
    pids: set[int] = set()
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 6 or fields[1] == "->":
            continue
        if fields[1:4] != ["FLOCK", "ADVISORY", "WRITE"]:
            continue
        try:
            pid = int(fields[4])
            raw_major, raw_minor, raw_inode = fields[5].split(":")
            same_file = (int(raw_major, 16), int(raw_minor, 16), int(raw_inode)) == (
                major,
                minor,
                inode,
            )
        except ValueError:
            continue
        if same_file and pid > 0:
            pids.add(pid)
    return sorted(pids)


def _file_numbers(path: str) -> Optional[tuple[int, int, int]]:
    """(major, minor, inode) of a file, or None."""
    major = getattr(os, "major", None)
    minor = getattr(os, "minor", None)
    if major is None or minor is None:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (major(st.st_dev), minor(st.st_dev), st.st_ino)


def read_exe_name(pid: int, *, proc_root: str = DEFAULT_PROC_ROOT) -> Optional[str]:
    """File name of the program a process runs.

    After an update replaced the file, the kernel appends ` (deleted)`; that suffix
    is removed so a running program is still recognised.
    """
    try:
        target = os.readlink(os.path.join(proc_root, str(int(pid)), "exe"))
    except (OSError, ValueError):
        return None
    if target.endswith(_DELETED_SUFFIX):
        target = target[: -len(_DELETED_SUFFIX)]
    return target.rsplit("/", 1)[-1] or None


def read_start_time(pid: int, *, proc_root: str = DEFAULT_PROC_ROOT) -> Optional[int]:
    """Start time (clock ticks since boot) of a live process, or None."""
    try:
        with open(
            os.path.join(proc_root, str(int(pid)), "stat"),
            encoding="utf-8",
            errors="replace",
        ) as fh:
            text = fh.read(_MAX_STAT_CHARS)
    except (OSError, ValueError):
        return None
    return procid.parse_proc_stat_start_time(text)


def find_lock_holder(
    lock_path: str | Path,
    *,
    allowed_images: Optional[Sequence[str]] = DEFAULT_LINUX_IMAGES,
    proc_root: str = DEFAULT_PROC_ROOT,
) -> tuple[Optional[tuple[int, int]], str]:
    """Return `((pid, start_time), "ok")`, or `(None, reason)`.

    Reasons: `lock_holder_not_found` (no holder, several holders, or `/proc` cannot
    show it) and `not_agy` (the holder runs another program).
    """
    numbers = _file_numbers(str(lock_path))
    if numbers is None:
        return None, "lock_holder_not_found"
    try:
        with open(os.path.join(proc_root, "locks"), encoding="ascii", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None, "lock_holder_not_found"
    major, minor, inode = numbers
    pids = parse_lock_holders(text, major=major, minor=minor, inode=inode)
    if len(pids) != 1:
        return None, "lock_holder_not_found"
    pid = pids[0]
    start_time = read_start_time(pid, proc_root=proc_root)
    if start_time is None:
        return None, "lock_holder_not_found"
    if allowed_images is not None:
        if read_exe_name(pid, proc_root=proc_root) not in tuple(allowed_images):
            return None, "not_agy"
    return (pid, start_time), "ok"


def find_process_by_lock_path(
    lock_path: str,
    *,
    allowed_images: Optional[Sequence[str]] = DEFAULT_LINUX_IMAGES,
) -> Optional[tuple[int, int]]:
    """Same result shape as the Windows helper: `(pid, start_time)` or None."""
    return find_lock_holder(lock_path, allowed_images=allowed_images)[0]
