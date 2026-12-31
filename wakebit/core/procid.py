# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
wakebit.core.procid — Process identity (pid + start time), OS-specific part only.

Used by `wakebit.core.waitnotice` to tell a live `wait` process from a stale
notice file (a dead process or a reused pid). Everything here fails closed:
an unreadable or unsupported case returns `None` / `False`, never raises.

`core` must not import `adapters`, so this module keeps its own small ctypes
declarations instead of reusing `adapters._win_console_ctypes`.

Windows and Linux are supported. On other platforms `get_process_start_time`
returns `None`, so no notice is ever treated as valid (= the sender keeps using
the existing wake path).

Linux: the start time is field 22 of `/proc/<pid>/stat` (clock ticks since boot),
counted after the LAST ")" because the command name (field 2) may contain spaces
and parentheses. A zombie / dead process counts as not running. Because ticks
restart at every boot, a notice also carries the kernel's `boot_id` (Linux only).
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import re
import sys
from typing import Final, Optional

PROCESS_QUERY_LIMITED_INFORMATION: Final[int] = 0x1000
SYNCHRONIZE: Final[int] = 0x00100000
WAIT_TIMEOUT: Final[int] = 0x00000102

if sys.platform == "win32":

    class _FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    _kernel32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)

    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE

    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD

    _kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
    ]
    _kernel32.GetProcessTimes.restype = wintypes.BOOL


def _filetime_to_u64(ft: "_FILETIME") -> int:  # type: ignore[name-defined]
    return ((int(ft.dwHighDateTime) & 0xFFFFFFFF) << 32) | (
        int(ft.dwLowDateTime) & 0xFFFFFFFF
    )


def _is_valid_pid(pid: object) -> bool:
    return isinstance(pid, int) and not isinstance(pid, bool) and 0 < pid <= 0xFFFFFFFF


_BOOT_ID_RE: Final[re.Pattern[str]] = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)
_BOOT_ID_PATH: Final[str] = "/proc/sys/kernel/random/boot_id"
_MAX_PROC_STAT_BYTES: Final[int] = 8192


def _linux_stat_path(pid: int) -> str:
    return f"/proc/{int(pid)}/stat"


def _read_small(path: str) -> Optional[str]:
    try:
        with open(path, "rb") as fh:
            raw = fh.read(_MAX_PROC_STAT_BYTES + 1)
    except OSError:
        return None
    if len(raw) > _MAX_PROC_STAT_BYTES:
        return None
    try:
        return raw.decode("utf-8", errors="replace")
    except Exception:
        return None


def parse_proc_stat_start_time(text: object) -> Optional[int]:
    """Parse the start time (field 22) out of the text of `/proc/<pid>/stat`.

    OS-independent (testable anywhere). Counts after the last ")". Returns None for
    a zombie (`Z`) or dead (`X`) process and for anything malformed.
    """
    if not isinstance(text, str):
        return None
    close = text.rfind(")")
    if close < 0:
        return None
    rest = text[close + 1 :].split()
    # rest[0] is field 3 (state); field 22 is rest[19].
    if len(rest) < 20:
        return None
    state = rest[0]
    if state in ("Z", "X", "x"):
        return None
    raw = rest[19]
    if not raw.isascii() or not raw.isdigit():
        return None
    value = int(raw)
    return value if value > 0 else None


def get_boot_id() -> Optional[str]:
    """Linux boot id (lower-case UUID) or None (other OS, unreadable, wrong shape)."""
    if not sys.platform.startswith("linux"):
        return None
    text = _read_small(_BOOT_ID_PATH)
    if text is None:
        return None
    value = text.strip()
    return value if _BOOT_ID_RE.fullmatch(value) else None


def is_valid_boot_id(value: object) -> bool:
    return isinstance(value, str) and _BOOT_ID_RE.fullmatch(value) is not None


def is_supported() -> bool:
    """True if this platform can read a process start time (Windows, Linux with /proc)."""
    if sys.platform == "win32":
        return True
    if sys.platform.startswith("linux"):
        return parse_proc_stat_start_time(_read_small(_linux_stat_path(os.getpid())) or "") is not None
    return False


def get_process_start_time(pid: int) -> Optional[int]:
    """Return the start time of the running process `pid`, or None.

    Windows: the creation time as a 64-bit FILETIME integer, read only while the
    process is still running. Any failure, an exited process, an invalid pid, or
    an unsupported platform returns None (fail closed).
    """
    if not _is_valid_pid(pid):
        return None
    if sys.platform.startswith("linux"):
        return parse_proc_stat_start_time(_read_small(_linux_stat_path(pid)) or "")
    if sys.platform != "win32":
        return None
    try:
        handle = _kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, int(pid)
        )
        if not handle:
            return None
        try:
            if _kernel32.WaitForSingleObject(handle, 0) != WAIT_TIMEOUT:
                return None  # already exited
            created = _FILETIME()
            exited = _FILETIME()
            kernel = _FILETIME()
            user = _FILETIME()
            if not _kernel32.GetProcessTimes(
                handle,
                ctypes.byref(created),
                ctypes.byref(exited),
                ctypes.byref(kernel),
                ctypes.byref(user),
            ):
                return None
            value = _filetime_to_u64(created)
            return value if value > 0 else None
        finally:
            _kernel32.CloseHandle(handle)
    except Exception:
        return None


def current_process_identity() -> Optional[tuple[int, int]]:
    """Return `(os.getpid(), start_time)` for this process, or None if unreadable."""
    pid = os.getpid()
    start = get_process_start_time(pid)
    if start is None:
        return None
    return (pid, start)


def process_matches(
    pid: int, start_time: int, boot_id: Optional[str] = None
) -> tuple[bool, str]:
    """Return `(True, "ok")` only if `pid` is running and its start time equals `start_time`.

    `boot_id` is the value stored in the notice (None if it had none). It must equal
    this machine's current boot id (both None counts as equal), so ticks from an
    earlier boot never match.

    Otherwise `(False, reason)` with reason one of:
    `unsupported_platform` (checked first), `process_gone`, `process_mismatch`.
    """
    if not is_supported():
        return (False, "unsupported_platform")
    if not _is_valid_pid(pid):
        return (False, "process_gone")
    if (
        not isinstance(start_time, int)
        or isinstance(start_time, bool)
        or start_time <= 0
    ):
        return (False, "process_mismatch")
    actual = get_process_start_time(pid)
    if actual is None:
        return (False, "process_gone")
    if actual != start_time:
        return (False, "process_mismatch")
    if boot_id != get_boot_id():
        return (False, "process_mismatch")
    return (True, "ok")
