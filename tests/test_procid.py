# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""T1: wakebit.core.procid — process start time / identity helpers (fail closed)."""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

from wakebit.core import procid

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only process identity")


@windows_only
def test_self_identity_is_positive_ints_and_matches() -> None:
    ident = procid.current_process_identity()
    assert ident is not None
    pid, start = ident
    assert pid == os.getpid()
    assert isinstance(start, int) and not isinstance(start, bool) and start > 0
    assert procid.process_matches(pid, start) == (True, "ok")


@windows_only
def test_wrong_start_time_does_not_match() -> None:
    pid, start = procid.current_process_identity()  # type: ignore[misc]
    assert procid.process_matches(pid, start + 1) == (False, "process_mismatch")
    assert procid.process_matches(pid, start - 1) == (False, "process_mismatch")


@windows_only
def test_exited_process_does_not_match() -> None:
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        start = procid.get_process_start_time(proc.pid)
        assert start is not None
        assert procid.process_matches(proc.pid, start) == (True, "ok")
    finally:
        proc.kill()
        proc.wait(timeout=10)
    assert procid.get_process_start_time(proc.pid) is None
    assert procid.process_matches(proc.pid, start) == (False, "process_gone")


@pytest.mark.parametrize("bad_pid", [0, -1, True, False, "1", None, 1.5, 2**40])
def test_invalid_pid_is_rejected_without_raising(bad_pid: object) -> None:
    assert procid.get_process_start_time(bad_pid) is None  # type: ignore[arg-type]
    ok, _why = procid.process_matches(bad_pid, 1)  # type: ignore[arg-type]
    assert ok is False


@pytest.mark.parametrize("bad_start", [0, -5, True, "1", None, 1.5])
def test_invalid_start_time_is_rejected_without_raising(bad_start: object) -> None:
    ok, _why = procid.process_matches(os.getpid(), bad_start)  # type: ignore[arg-type]
    assert ok is False


def test_unsupported_platform_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(procid.sys, "platform", "linux")
    assert procid.is_supported() is False
    assert procid.get_process_start_time(os.getpid()) is None
    assert procid.current_process_identity() is None
    # the platform is judged first, before anything about the pid
    assert procid.process_matches(os.getpid(), 123) == (False, "unsupported_platform")
    assert procid.process_matches(0, 0) == (False, "unsupported_platform")
