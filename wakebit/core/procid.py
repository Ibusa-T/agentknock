# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
wakebit.core.procid — Process identity (pid + start time), OS-specific part only.

Used by `wakebit.core.waitnotice` to tell a live `wait` process from a stale
notice file (a dead process or a reused pid). Everything here fails closed:
an unreadable or unsupported case returns `None` / `False`, never raises.

`core` must not import `adapters`, so this module keeps its own small ctypes
declarations instead of reusing `adapters._win_console_ctypes`.

Only Windows is supported for now. On other platforms `get_process_start_time`
returns `None`, so no notice is ever treated as valid (= the sender keeps using
the existing wake path). To add Linux, replace only `get_process_start_time`
(e.g. field 22 of `/proc/<pid>/stat`).
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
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


def is_supported() -> bool:
    """True if this platform can read a process start time (currently Windows only)."""
    return sys.platform == "win32"


def get_process_start_time(pid: int) -> Optional[int]:
    """Return the start time of the running process `pid`, or None.

    Windows: the creation time as a 64-bit FILETIME integer, read only while the
    process is still running. Any failure, an exited process, an invalid pid, or
    an unsupported platform returns None (fail closed).
    """
    if not _is_valid_pid(pid):
        return None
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


def process_matches(pid: int, start_time: int) -> tuple[bool, str]:
    """Return `(True, "ok")` only if `pid` is running and its start time equals `start_time`.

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
    return (True, "ok")
