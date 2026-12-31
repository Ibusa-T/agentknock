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
    monkeypatch.setattr(procid.sys, "platform", "darwin")
    assert procid.is_supported() is False
    assert procid.get_process_start_time(os.getpid()) is None
    assert procid.current_process_identity() is None
    # the platform is judged first, before anything about the pid
    assert procid.process_matches(os.getpid(), 123) == (False, "unsupported_platform")
    assert procid.process_matches(0, 0) == (False, "unsupported_platform")


# ------------------------------------------------------------------ Linux additions (L1-L4)
def _stat_line(*, comm: str = "agy", state: str = "S", start: object = 987654) -> str:
    # fields 3.. : state ppid pgrp session tty tpgid flags minflt cminflt majflt cmajflt
    #              utime stime cutime cstime priority nice threads itrealvalue starttime ...
    tail = [state, "1", "1", "1", "0", "-1", "4194560", "1", "0", "0", "0", "0", "0", "0", "0",
            "20", "0", "1", "0", str(start), "1000", "2000"]
    return f"123 ({comm}) " + " ".join(tail) + "\n"


def test_l1_parse_plain_line() -> None:
    assert procid.parse_proc_stat_start_time(_stat_line(start=987654)) == 987654


@pytest.mark.parametrize("comm", ["a b", "evil) S 1 2 3", "x (y) z", "((", "))", "a)b(c"])
def test_l1_parse_command_name_with_spaces_and_parentheses(comm: str) -> None:
    assert procid.parse_proc_stat_start_time(_stat_line(comm=comm, start=4242)) == 4242


@pytest.mark.parametrize("state", ["Z", "X", "x"])
def test_l1_parse_zombie_and_dead_are_not_running(state: str) -> None:
    assert procid.parse_proc_stat_start_time(_stat_line(state=state)) is None


@pytest.mark.parametrize("state", ["R", "S", "D", "T", "t", "I"])
def test_l1_parse_live_states(state: str) -> None:
    assert procid.parse_proc_stat_start_time(_stat_line(state=state)) == 987654


@pytest.mark.parametrize(
    "text",
    ["", "no parens at all", "1 (x)", "1 (x) S 1 2 3", _stat_line(start="abc"), _stat_line(start="-5"),
     _stat_line(start="0"), _stat_line(start="\uff11\uff12\uff13"), _stat_line(start="1.5"), None, 5, b"1 (x) S", ["1"]],
)
def test_l1_parse_malformed_returns_none(text: object) -> None:
    assert procid.parse_proc_stat_start_time(text) is None


def test_l1_parse_uses_the_last_close_paren_even_if_the_name_has_a_fake_field_22() -> None:
    fake_name = "x) S " + " ".join(["9"] * 19) + " 111 ("
    line = _stat_line(comm=fake_name, start=222)
    assert procid.parse_proc_stat_start_time(line) == 222


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux-only")
def test_l2_linux_real_process() -> None:
    ident = procid.current_process_identity()
    assert ident is not None and ident[0] == os.getpid() and ident[1] > 0
    assert procid.process_matches(ident[0], ident[1], procid.get_boot_id()) == (True, "ok")
    assert procid.process_matches(ident[0], ident[1] + 1, procid.get_boot_id()) == (False, "process_mismatch")
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert procid.get_process_start_time(proc.pid) is not None
    finally:
        proc.kill()
        proc.wait(timeout=10)
    assert procid.get_process_start_time(proc.pid) is None


def test_l2_linux_branch_reads_proc_stat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(procid.sys, "platform", "linux")
    paths: list[str] = []

    def fake_read(path: str):
        paths.append(path)
        return _stat_line(start=777)

    monkeypatch.setattr(procid, "_read_small", fake_read)
    assert procid.get_process_start_time(31337) == 777
    assert paths == ["/proc/31337/stat"]
    monkeypatch.setattr(procid, "_read_small", lambda path: None)
    assert procid.get_process_start_time(31337) is None


@pytest.mark.parametrize("bad_pid", [0, -1, True, "1", None, 1.5, 2**40])
def test_l2_linux_branch_rejects_bad_pid(bad_pid: object, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(procid.sys, "platform", "linux")
    monkeypatch.setattr(procid, "_read_small", lambda path: pytest.fail("must not read"))
    assert procid.get_process_start_time(bad_pid) is None  # type: ignore[arg-type]


GOOD = "0f8fad5b-d9cb-469f-a165-70867728950e"


@pytest.mark.parametrize(
    "content, expected",
    [(GOOD + "\n", GOOD), (GOOD, GOOD), ("", None), ("junk", None), (GOOD.upper(), None),
     (GOOD + "x", None), (None, None)],
)
def test_l3_boot_id_shape(content, expected, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(procid.sys, "platform", "linux")
    monkeypatch.setattr(procid, "_read_small", lambda path: content)
    assert procid.get_boot_id() == expected


def test_l3_boot_id_is_none_off_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(procid.sys, "platform", "win32")
    monkeypatch.setattr(procid, "_read_small", lambda path: GOOD)
    assert procid.get_boot_id() is None


def _fake_linux(monkeypatch: pytest.MonkeyPatch, *, start: object, boot: object) -> None:
    monkeypatch.setattr(procid, "is_supported", lambda: True)
    monkeypatch.setattr(procid, "get_process_start_time", lambda pid: start)
    monkeypatch.setattr(procid, "get_boot_id", lambda: boot)


def test_l4_boot_id_same_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_linux(monkeypatch, start=500, boot=GOOD)
    assert procid.process_matches(77, 500, GOOD) == (True, "ok")


def test_l4_boot_id_different_is_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_linux(monkeypatch, start=500, boot=GOOD)
    other = "00000000-0000-4000-8000-000000000000"
    assert procid.process_matches(77, 500, other) == (False, "process_mismatch")


def test_l4_one_side_missing_is_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_linux(monkeypatch, start=500, boot=GOOD)
    assert procid.process_matches(77, 500) == (False, "process_mismatch")  # notice from another OS
    _fake_linux(monkeypatch, start=500, boot=None)
    assert procid.process_matches(77, 500, GOOD) == (False, "process_mismatch")


def test_l4_both_none_matches_as_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_linux(monkeypatch, start=500, boot=None)
    assert procid.process_matches(77, 500) == (True, "ok")
    assert procid.process_matches(77, 500, None) == (True, "ok")


def test_l4_earlier_checks_still_come_first(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_linux(monkeypatch, start=None, boot=GOOD)
    assert procid.process_matches(77, 500, "different") == (False, "process_gone")
    monkeypatch.setattr(procid, "is_supported", lambda: False)
    assert procid.process_matches(77, 500, GOOD) == (False, "unsupported_platform")
