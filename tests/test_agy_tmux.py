# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for waking agy on Linux through tmux (L7-L10, L13). No real tmux or agy is used."""
from __future__ import annotations

import os
from pathlib import Path
import signal
import sys
import time
from types import SimpleNamespace
from typing import Any, Callable, Optional
import uuid

import pytest

from wakebit import cli, ops
from wakebit.adapters import _linux_proc, agy_tmux
from wakebit.adapters.agy import (
    SUPPORTED_LOCALES,
    AgyDeliveryAdapter,
    resolve_wake_prompt,
)
from wakebit.adapters.agy_tmux import AgyTmuxDeliveryAdapter, Pane, Screen, TmuxError

RULE = "─" * 100
HINT = "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)"
SOCKET = "wakebit-" + "0" * 16
PANE = Pane(SOCKET, "%0", "1.6.7")
IDENTITY = (4321, 987654)
TID = str(uuid.uuid4())


def _screen(row: str, x: int = 2, *, width: int = 100, mode: bool = False) -> Screen:
    return Screen(mode, x, 2, width, ("", RULE, row, RULE, "? for shortcuts"))


EMPTY = _screen(">")


# ===================================================================== L7: /proc
def _lock_line(n: int, pid: int, dev: str = "08:20", inode: int = 77, kind: str = "FLOCK  ADVISORY  WRITE") -> str:
    return f"{n}: {kind} {pid} {dev}:{inode} 0 EOF\n"


def test_l7_lock_lines_only_count_real_holders() -> None:
    text = (
        _lock_line(1, 100)
        + "1: -> FLOCK  ADVISORY  WRITE 101 08:20:77 0 EOF\n"  # only waiting
        + _lock_line(2, -1)  # OFD lock
        + _lock_line(3, 0)
        + _lock_line(4, 102, kind="POSIX  ADVISORY  WRITE")
        + _lock_line(5, 103, kind="FLOCK  ADVISORY  READ")
        + _lock_line(6, 104, kind="FLOCK  MANDATORY  WRITE")
        + _lock_line(7, 105, inode=78)
        + _lock_line(8, 106, dev="08:21")
        + "garbage\n9: FLOCK ADVISORY WRITE x 08:20:77 0 EOF\n9: FLOCK ADVISORY WRITE 5 08-20-77 0 EOF\n"
    )
    assert _linux_proc.parse_lock_holders(text, major=8, minor=0x20, inode=77) == [100]


@pytest.mark.parametrize(
    "dev, major, minor",
    [("08:20", 8, 0x20), ("8:20", 8, 0x20), ("103:0a", 0x103, 10), ("00:1234", 0, 0x1234)],
)
def test_l7_device_numbers_are_compared_as_hex_integers(dev: str, major: int, minor: int) -> None:
    line = _lock_line(1, 9, dev=dev)
    assert _linux_proc.parse_lock_holders(line, major=major, minor=minor, inode=77) == [9]


def _stat(start: int = 987654, state: str = "S") -> str:
    fields = [state] + ["0"] * 18 + [str(start), "1", "2"]
    return "1 (a b) c) " + " ".join(fields) + "\n"


@pytest.fixture
def fake_proc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Any]:
    root = tmp_path / "proc"
    root.mkdir()
    links: dict[str, str] = {}
    monkeypatch.setattr(_linux_proc, "_file_numbers", lambda p: (8, 0x20, 77))

    def readlink(path: str) -> str:
        if str(path) not in links:
            raise FileNotFoundError(path)
        return links[str(path)]

    monkeypatch.setattr(_linux_proc.os, "readlink", readlink)

    def make(locks: str, procs: dict[int, tuple[str, str]]) -> tuple[Any, str]:
        (root / "locks").write_text(locks, encoding="ascii")
        for pid, (exe, stat_text) in procs.items():
            (root / str(pid)).mkdir(exist_ok=True)
            (root / str(pid) / "stat").write_text(stat_text, encoding="utf-8")
            links[os.path.join(str(root), str(pid), "exe")] = exe
        return _linux_proc.find_lock_holder("x.lock", proc_root=str(root))

    return make


@pytest.mark.parametrize("exe", ["/root/.local/bin/agy", "/opt/agy (deleted)"])
def test_l7_holder_found(fake_proc: Callable[..., Any], exe: str) -> None:
    assert fake_proc(_lock_line(1, 50), {50: (exe, _stat())}) == ((50, 987654), "ok")


@pytest.mark.parametrize(
    "locks, procs, reason",
    [
        ("", {}, "lock_holder_not_found"),
        (_lock_line(1, 50) + _lock_line(2, 51), {}, "lock_holder_not_found"),
        (_lock_line(1, 50), {}, "lock_holder_not_found"),
        (_lock_line(1, 50), {50: ("/bin/agy", _stat(state="Z"))}, "lock_holder_not_found"),
        (_lock_line(1, 50), {50: ("/bin/bash", _stat())}, "not_agy"),
        (_lock_line(1, 50), {50: ("/bin/not-agy", _stat())}, "not_agy"),
    ],
)
def test_l7_holder_refused(fake_proc: Callable[..., Any], locks: str, procs: Any, reason: str) -> None:
    assert fake_proc(locks, procs) == (None, reason)


def test_l7_missing_lock_file_or_proc_is_not_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _linux_proc.find_lock_holder(tmp_path / "none.lock")[1] == "lock_holder_not_found"
    monkeypatch.setattr(_linux_proc, "_file_numbers", lambda p: (8, 0x20, 77))
    found = _linux_proc.find_lock_holder("x", proc_root=str(tmp_path / "noproc"))
    assert found == (None, "lock_holder_not_found")


# ===================================================================== L7: panes
def _panes(
    monkeypatch: pytest.MonkeyPatch, listing: dict[str, Optional[str]], *, installed: bool = True
) -> None:
    def fake_tmux(socket: str, *args: str, timeout: float = 0) -> str:
        assert args[0] == "list-panes"
        out = listing[socket]
        if out is None:
            raise TmuxError("no server")
        return out

    monkeypatch.setattr(agy_tmux.shutil, "which", lambda name: "/usr/bin/tmux" if installed else None)
    monkeypatch.setattr(agy_tmux, "_sockets_to_search", lambda deadline: list(listing))
    monkeypatch.setattr(agy_tmux, "_tmux", fake_tmux)


@pytest.mark.parametrize(
    "listing, reason",
    [
        ({}, "no_pane"),
        ({"a": "%0 1 1 1.6.7\n"}, "no_pane"),
        ({"a": "%0 4321  \n"}, "unmarked_pane"),
        ({"a": "%0 4321 0 1.6.7\n"}, "unmarked_pane"),
        ({"a": "bad 4321 1 1.6.7\n"}, "no_pane"),
        ({"a": None}, "no_pane"),
        ({"a": "%0 4321 1 1.6.7\n", "b": "%0 4321 1 1.6.7\n"}, "no_pane"),  # two matches
    ],
)
def test_l7_pane_refused(monkeypatch: pytest.MonkeyPatch, listing: Any, reason: str) -> None:
    _panes(monkeypatch, listing)
    assert agy_tmux.find_pane(4321) == (None, reason)


def test_l7_pane_found_past_a_server_that_does_not_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    _panes(monkeypatch, {"a": None, "b": "%1 9 1 1.6.7\n%7 4321 1 1.6.8\n", "c": "%0 5 1 \n"})
    assert agy_tmux.find_pane(4321) == (Pane("b", "%7", "1.6.8"), "ok")


def test_l7_pane_without_tmux(monkeypatch: pytest.MonkeyPatch) -> None:
    _panes(monkeypatch, {}, installed=False)
    assert agy_tmux.find_pane(4321) == (None, "tmux_unavailable")


@pytest.mark.parametrize("error", [TmuxError("unsafe socket folder"), ValueError("bad name")])
def test_l7_unsafe_folder_or_bad_override_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    _panes(monkeypatch, {})

    def fail(deadline: float) -> list[str]:
        raise error

    monkeypatch.setattr(agy_tmux, "_sockets_to_search", fail)
    assert agy_tmux.find_pane(4321) == (None, "tmux_unavailable")


def test_l7_limits_never_use_a_partial_search(monkeypatch: pytest.MonkeyPatch) -> None:
    hit = "%0 4321 1 1.6.7\n"
    _panes(monkeypatch, {"s0": hit, **{f"s{i}": "" for i in range(1, 65)}})
    assert agy_tmux.find_pane(4321) == (None, "no_pane")  # 65 servers

    _panes(monkeypatch, {"s0": hit, "s1": ""})
    for times in ([0.0, 1.0, 99.0], [0.0, 1.0, 2.0, 99.0]):  # before / during the last server
        clock = iter(times)
        monkeypatch.setattr(agy_tmux.time, "monotonic", lambda: next(clock))
        assert agy_tmux.find_pane(4321) == (None, "no_pane")


@pytest.mark.parametrize("name", ["a", "_x", "wakebit-1", "a.b-c_d", "x" * 64])
def test_l9_socket_override_accepts(name: str) -> None:
    assert agy_tmux.socket_override({"WAKEBIT_TMUX_SOCKET": name}) == name


@pytest.mark.parametrize("name", ["a/b", "a b", "-a", ".", "..", ".a", "x" * 65, "a\n", "日本"])
def test_l9_socket_override_refuses(name: str) -> None:
    with pytest.raises(ValueError):
        agy_tmux.socket_override({"WAKEBIT_TMUX_SOCKET": name})


def test_l9_socket_override_unset() -> None:
    assert agy_tmux.socket_override({}) is None
    assert agy_tmux.socket_override({"WAKEBIT_TMUX_SOCKET": ""}) is None


needs_unix = pytest.mark.skipif(not hasattr(os, "getuid"), reason="needs Unix sockets and owners")


@needs_unix
def test_l7_only_live_own_launch_sockets_are_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil
    import socket
    import tempfile

    base = Path(tempfile.mkdtemp(prefix="wb"))  # socket paths must stay short
    servers = []
    later = time.monotonic() + 60
    try:
        monkeypatch.setenv("TMUX_TMPDIR", str(base))
        monkeypatch.delenv("WAKEBIT_TMUX_SOCKET", raising=False)
        assert agy_tmux._sockets_to_search(later) == []  # no folder yet
        folder = base / f"tmux-{os.getuid()}"
        folder.mkdir(mode=0o700)
        live, dead, link, plain = ("wakebit-" + c * 16 for c in "abcd")
        for name in (live, dead, "default", "wakebit-short"):
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.bind(str(folder / name))
            if name == dead:
                s.close()
            else:
                s.listen(1)
                servers.append(s)
        (folder / link).symlink_to(folder / live)
        (folder / plain).write_text("")
        assert agy_tmux._sockets_to_search(later) == [live]
        assert agy_tmux._sockets_to_search(time.monotonic() - 1) == []  # out of time

        monkeypatch.setenv("WAKEBIT_TMUX_SOCKET", "default")
        assert agy_tmux._sockets_to_search(later) == ["default"]
        monkeypatch.setenv("WAKEBIT_TMUX_SOCKET", link)
        assert agy_tmux._sockets_to_search(later) == []
        monkeypatch.delenv("WAKEBIT_TMUX_SOCKET")

        agy_tmux._remove_dead_socket(dead)
        agy_tmux._remove_dead_socket(live)
        agy_tmux._remove_dead_socket(plain)
        assert not (folder / dead).exists()
        assert (folder / live).exists() and (folder / plain).exists()

        folder.chmod(0o770)
        with pytest.raises(TmuxError):
            agy_tmux._sockets_to_search(later)
        folder.chmod(0o700)
        folder.rename(base / "real")
        folder.symlink_to(base / "real")
        with pytest.raises(TmuxError):
            agy_tmux._sockets_to_search(later)
    finally:
        for s in servers:
            s.close()
        shutil.rmtree(base, ignore_errors=True)


# ===================================================================== L8: screen
@pytest.mark.parametrize("row", [">", HINT])
def test_l8_empty_prompt(row: str) -> None:
    assert agy_tmux.is_empty_prompt(_screen(row))


@pytest.mark.parametrize(
    "screen",
    [
        _screen(">", 3),
        _screen("> half written", 14),
        _screen("> half written", 2),
        _screen(HINT, 3),
        _screen(HINT + ".", 2),
        _screen(HINT[:-1], 2),
        _screen("  No, exit", 2),
        _screen(">", mode=True),
        Screen(False, 2, 2, 100, ("", "text", ">", RULE)),
        Screen(False, 2, 2, 100, ("", RULE, ">", "text")),
        Screen(False, 2, 2, 100, ("", RULE, ">")),
        Screen(False, 2, 0, 100, (">", RULE)),
        Screen(False, 2, 9, 100, (RULE, ">", RULE)),
        Screen(False, 2, 2, 100, ("", "", ">", "")),
    ],
)
def test_l8_everything_else_is_not_empty(screen: Screen) -> None:
    assert not agy_tmux.is_empty_prompt(screen)


@pytest.mark.parametrize("text, width", [("abc", 3), ("日本。", 6), ("한국", 4), ("é", 1), ("e\u0301", 1)])
def test_l8_text_width(text: str, width: int) -> None:
    assert agy_tmux.text_width(text) == width


def test_l8_read_screen_parses_one_call(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []

    def fake(socket: str, *args: str, timeout: float = 0) -> str:
        calls.append(args)
        return f"0 2 1 80\n{RULE}\n>   \n{RULE}\n"

    monkeypatch.setattr(agy_tmux, "_tmux", fake)
    screen = agy_tmux.read_screen(PANE)
    assert (screen.cursor_x, screen.cursor_y, screen.width) == (2, 1, 80)
    assert agy_tmux.is_empty_prompt(screen)
    assert len(calls) == 1

    monkeypatch.setattr(agy_tmux, "_tmux", lambda *a, **k: "0 2 x 80\n")
    with pytest.raises(TmuxError):
        agy_tmux.read_screen(PANE)


# ===================================================================== L7/L8/L8a: wake
class FakeAgy:
    """A pane that behaves like the agy input line."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, width: int = 200) -> None:
        self.text = ""
        self.width = width
        self.keys: list[tuple[str, ...]] = []
        self.on_type: Callable[[str], Optional[Screen]] = lambda text: None
        self.override: Optional[Screen] = None
        self.clear_works = True
        self.identities = [IDENTITY]
        monkeypatch.setattr(
            agy_tmux._linux_proc, "find_lock_holder", lambda path, **k: (self._identity(), "ok")
        )
        monkeypatch.setattr(agy_tmux._linux_proc, "read_start_time", lambda pid, **k: IDENTITY[1])
        monkeypatch.setattr(agy_tmux._linux_proc, "read_exe_name", lambda pid, **k: "agy")
        monkeypatch.setattr(agy_tmux, "find_pane", lambda pid: (PANE, "ok"))
        monkeypatch.setattr(agy_tmux, "read_screen", lambda pane: self.screen())
        monkeypatch.setattr(agy_tmux, "_tmux", self.tmux)
        monkeypatch.setattr(agy_tmux, "_TYPED_WAIT_SEC", 0.02)
        monkeypatch.setattr(agy_tmux, "_POLL_SEC", 0.001)

    def _identity(self) -> tuple[int, int]:
        return self.identities.pop(0) if len(self.identities) > 1 else self.identities[0]

    def screen(self) -> Screen:
        if self.override is not None:
            return self.override
        row = f"> {self.text}" if self.text else ">"
        return _screen(row, 2 + agy_tmux.text_width(self.text), width=self.width)

    def tmux(self, socket: str, *args: str, timeout: float = 0) -> str:
        assert socket == SOCKET and args[:3] == ("send-keys", "-t", "%0")
        self.keys.append(args[3:])
        if args[3] == "-l":
            self.text += args[-1]
            self.override = self.on_type(args[-1])
        elif args[3] == "C-u" and self.clear_works:
            self.text, self.override = "", None
        return ""


@pytest.mark.parametrize("locale", SUPPORTED_LOCALES)
def test_l8_wake_types_only_the_fixed_text_then_enter(
    monkeypatch: pytest.MonkeyPatch, locale: str
) -> None:
    for name in ("CONINJECT_LOCALE", "CONINJECT_WAKE_LOCALE", "CONINJECT_OUTPUT_LOCALE"):
        monkeypatch.delenv(name, raising=False)
    agy = FakeAgy(monkeypatch)
    adapter = AgyTmuxDeliveryAdapter(wake_locale=locale, output_locale=locale)
    assert adapter.wake(TID) is True
    prompt = resolve_wake_prompt(wake_locale=locale, output_locale=locale)
    assert agy.keys == [("-l", "--", prompt), ("Enter",)]
    assert adapter.last_wake_detail == {
        "reason": "ok",
        "backend": "tmux",
        "pid": IDENTITY[0],
        "verified_start_time": IDENTITY[1],
    }


@pytest.mark.parametrize(
    "screen, reason",
    [
        (_screen("> my own words", 14), "not_empty_prompt"),
        (_screen("  1. Yes, allow", 2), "not_empty_prompt"),
        (_screen(">", mode=True), "pane_in_mode"),
    ],
)
def test_l8_no_key_is_sent_unless_the_prompt_is_empty(
    monkeypatch: pytest.MonkeyPatch, screen: Screen, reason: str
) -> None:
    agy = FakeAgy(monkeypatch)
    agy.override = screen
    adapter = AgyTmuxDeliveryAdapter(respect_user_typing=False)
    assert adapter.wake(TID) is False
    assert adapter.last_wake_detail["reason"] == reason
    assert agy.keys == []


def test_l8_narrow_pane_boundary_with_full_width_text(monkeypatch: pytest.MonkeyPatch) -> None:
    prompt = resolve_wake_prompt(wake_locale="ja", output_locale="ja")
    need = 2 + agy_tmux.text_width(prompt) + 1
    assert need > 2 + len(prompt) + 1  # columns, not characters
    agy = FakeAgy(monkeypatch, width=need - 1)
    adapter = AgyTmuxDeliveryAdapter(wake_locale="ja", output_locale="ja")
    assert adapter.wake(TID) is False
    assert adapter.last_wake_detail["reason"] == "pane_too_narrow"
    assert agy.keys == []
    agy.width = need
    assert adapter.wake(TID) is True


def test_l7_process_replaced_before_typing(monkeypatch: pytest.MonkeyPatch) -> None:
    agy = FakeAgy(monkeypatch)
    agy.identities = [IDENTITY, (4321, 111)]
    adapter = AgyTmuxDeliveryAdapter()
    assert adapter.wake(TID) is False
    assert adapter.last_wake_detail["reason"] == "identity_changed"
    assert agy.keys == []


@pytest.mark.parametrize("clear_works", [True, False])
@pytest.mark.parametrize(
    "after, reason",
    [
        (lambda t: _screen("  1. Yes, allow", 2), "not_empty_prompt"),
        (lambda t: _screen(f"> {t}!", 3 + agy_tmux.text_width(t)), "not_empty_prompt"),
        (lambda t: _screen(f"> {t}", 2), "not_empty_prompt"),
        (lambda t: _screen(f"> {t}", 2 + agy_tmux.text_width(t), mode=True), "pane_in_mode"),
    ],
)
def test_l8a_enter_is_withheld_when_the_screen_changed(
    monkeypatch: pytest.MonkeyPatch, after: Any, reason: str, clear_works: bool
) -> None:
    agy = FakeAgy(monkeypatch)
    agy.on_type = after
    agy.clear_works = clear_works
    adapter = AgyTmuxDeliveryAdapter()
    assert adapter.wake(TID) is False
    assert adapter.last_wake_detail["reason"] == reason
    assert adapter.last_wake_detail["input_cleared"] is clear_works
    assert ("Enter",) not in agy.keys
    assert agy.keys[-1] == ("C-u",)


def test_l8a_enter_is_withheld_when_the_process_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    agy = FakeAgy(monkeypatch)
    monkeypatch.setattr(agy_tmux._linux_proc, "read_start_time", lambda pid, **k: 1)
    adapter = AgyTmuxDeliveryAdapter()
    assert adapter.wake(TID) is False
    assert adapter.last_wake_detail["reason"] == "identity_changed"
    assert ("Enter",) not in agy.keys


def test_wake_rejects_bad_ids_and_passes_reasons_on(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = AgyTmuxDeliveryAdapter()
    for bad in ("", "../x", None, 5):
        assert adapter.wake(bad) is False  # type: ignore[arg-type]
        assert adapter.last_wake_detail["reason"] == "invalid_conversation_id"
    monkeypatch.setattr(agy_tmux._linux_proc, "find_lock_holder", lambda p, **k: (None, "not_agy"))
    assert adapter.wake(TID) is False
    assert adapter.last_wake_detail["reason"] == "not_agy"
    monkeypatch.setattr(agy_tmux._linux_proc, "find_lock_holder", lambda p, **k: (IDENTITY, "ok"))
    monkeypatch.setattr(agy_tmux, "find_pane", lambda pid: (None, "unmarked_pane"))
    assert adapter.wake(TID) is False
    assert adapter.last_wake_detail["reason"] == "unmarked_pane"


def test_l9b_same_keyword_arguments_and_contract_as_the_windows_adapter() -> None:
    kwargs = dict(wake_locale="ja", output_locale="en", respect_user_typing=True)
    linux, windows = AgyTmuxDeliveryAdapter(**kwargs), AgyDeliveryAdapter(**kwargs)
    assert linux.capabilities == windows.capabilities
    assert linux.consumes_marker_on_wake is windows.consumes_marker_on_wake is False


# ===================================================================== tmux calls
def test_tmux_is_called_with_a_list_and_without_the_users_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def fake_run(argv: Any, **kwargs: Any) -> Any:
        seen.update(kwargs, argv=argv)
        return SimpleNamespace(returncode=0, stdout="日本".encode(), stderr=b"")

    monkeypatch.setenv("TMUX", "/tmp/tmux-0/default,1,0")
    monkeypatch.setattr(agy_tmux.subprocess, "run", fake_run)
    assert agy_tmux._tmux("s", "list-panes") == "日本"
    assert seen["argv"] == ["tmux", "-u", "-L", "s", "list-panes"]
    assert not seen.get("shell") and seen["timeout"] > 0
    assert "TMUX" not in seen["env"]


@pytest.mark.parametrize("arg, out", [("a;", "a\\;"), (";", "\\;"), ("a;b", "a;b"), ("a\\;", "a\\\\;"), ("", "")])
def test_trailing_semicolon_is_escaped_for_tmux(arg: str, out: str) -> None:
    assert agy_tmux._escape_tmux_arg(arg) == out


# ===================================================================== L9: launch
class FakeSys:
    """`sys` as seen by `launch`: a Linux terminal, with the real current stderr."""

    platform = "linux"

    def __init__(self) -> None:
        self.stdin = self.stdout = SimpleNamespace(isatty=lambda: True)

    @property
    def stderr(self) -> Any:
        return sys.stderr


class LaunchRecorder:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[list[str]] = []
        self.attach: list[list[str]] = []
        self.fail_on: Optional[str] = None
        self.pane_output = "%0\n"
        self.attach_code = 0
        self.version = "1.6.7"
        self.which = {"tmux": "/usr/bin/tmux", "agy": "/usr/bin/agy"}
        self.attach_env: dict[str, str] = {}
        self.handlers: dict[int, Any] = {}
        self.signal_during: Optional[str] = None
        self.signal_sent = signal.SIGTERM
        monkeypatch.setattr(agy_tmux, "sys", FakeSys())
        monkeypatch.setattr(agy_tmux.os.path, "abspath", lambda p: p)
        monkeypatch.setattr(agy_tmux.shutil, "which", lambda n: self.which.get(n))
        monkeypatch.setattr(agy_tmux, "_read_agy_version", lambda path: self.version)
        monkeypatch.setattr(agy_tmux, "_tmux", self._tmux)
        monkeypatch.setattr(agy_tmux.subprocess, "call", self._call)
        monkeypatch.setattr(agy_tmux, "_remove_dead_socket", lambda name: None)
        monkeypatch.setattr(signal, "SIGHUP", signal.SIGTERM, raising=False)
        monkeypatch.setattr(agy_tmux.signal, "signal", self._signal)
        monkeypatch.delenv("WAKEBIT_TMUX_SOCKET", raising=False)
        monkeypatch.setenv("TMUX", "x")

    def _signal(self, sig: int, handler: Any) -> None:
        self.handlers[sig] = handler

    def _tmux(self, socket: str, *args: str, timeout: float = 0) -> str:
        self.calls.append([socket, *args])
        if self.signal_during is not None and self.signal_during in args:
            self.handlers[self.signal_sent](self.signal_sent, None)
        if self.fail_on is not None and self.fail_on in args:
            raise TmuxError("boom")
        return self.pane_output if "new-session" in args else ""

    def _call(self, argv: list[str], *, env: dict[str, str]) -> int:
        self.attach.append(argv)
        self.attach_env = env
        self.calls.append(["ATTACH"])
        return self.attach_code


@pytest.fixture
def launch(monkeypatch: pytest.MonkeyPatch) -> LaunchRecorder:
    return LaunchRecorder(monkeypatch)


def test_l9_launch_order_and_arguments(launch: LaunchRecorder) -> None:
    assert agy_tmux.launch_agy(["-p", "a b;", "$HOME"]) == 0
    new = launch.calls[0]
    assert new[1:3] == ["-f", "/dev/null"]
    assert new[new.index("--") + 1 :] == ["env", "/usr/bin/agy", "-p", "a b\\;", "$HOME"]
    assert agy_tmux._LAUNCH_SOCKET_RE.fullmatch(new[0])

    attach_at = launch.calls.index(["ATTACH"])
    before = [arg for call in launch.calls[:attach_at] for arg in call]
    assert "destroy-unattached" not in before  # it would end the session at once
    assert ["set-option", "-p", "-t", "%0", "@wakebit", "1"] in [c[1:] for c in launch.calls]
    assert ["set-option", "-p", "-t", "%0", "@wakebit_agy_version", "1.6.7"] in [
        c[1:] for c in launch.calls
    ]
    attach = launch.attach[0]
    assert attach[:4] == ["tmux", "-u", "-L", new[0]]
    assert attach[4] == "attach-session" and attach[7] == ";"
    assert attach[8] == "set-option" and attach[-2:] == ["destroy-unattached", "on"]
    assert "TMUX" not in launch.attach_env
    assert launch.calls[-1][1] == "kill-session"


def test_l9_every_launch_has_its_own_server(launch: LaunchRecorder) -> None:
    agy_tmux.launch_agy([])
    agy_tmux.launch_agy([])
    sockets = {call[0] for call in launch.calls if call != ["ATTACH"]}
    assert len(sockets) == 2


def test_l9_override_socket(launch: LaunchRecorder, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WAKEBIT_TMUX_SOCKET", "mine")
    assert agy_tmux.launch_agy([]) == 0
    assert launch.calls[0][0] == "mine"
    launch.calls.clear()
    monkeypatch.setenv("WAKEBIT_TMUX_SOCKET", "../x")
    assert agy_tmux.launch_agy([]) != 0
    assert launch.calls == []


@pytest.mark.parametrize("fail_on", ["new-session", "prefix", "@wakebit", None])
def test_l9_failure_removes_the_session(
    launch: LaunchRecorder, capsys: pytest.CaptureFixture[str], fail_on: Optional[str]
) -> None:
    launch.fail_on = fail_on
    if fail_on is None:
        launch.attach_code = 1
    assert agy_tmux.launch_agy([]) != 0
    assert launch.calls[-1][1] == "kill-session"
    assert bool(launch.attach) is (fail_on is None)
    assert "wakebit launch:" in capsys.readouterr().err


def test_l9_bad_pane_id_and_interruption_remove_the_session(
    launch: LaunchRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    launch.pane_output = "oops\n"
    assert agy_tmux.launch_agy([]) != 0
    assert launch.calls[-1][1] == "kill-session"

    launch.pane_output = "%0\n"

    def interrupted(*args: Any, **kwargs: Any) -> int:
        raise SystemExit(129)

    monkeypatch.setattr(agy_tmux.subprocess, "call", interrupted)
    with pytest.raises(SystemExit):
        agy_tmux.launch_agy([])
    assert launch.calls[-1][1] == "kill-session"


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize("step", ["new-session", "prefix", "@wakebit"])
def test_l9_stopped_during_setup_finishes_the_step_then_cleans_up(
    launch: LaunchRecorder, step: str, sig: signal.Signals
) -> None:
    launch.signal_during = step
    launch.signal_sent = sig
    with pytest.raises(SystemExit):
        agy_tmux.launch_agy([])
    assert launch.attach == []
    assert launch.calls[-1][1] == "kill-session"
    assert launch.handlers[sig] is None  # the previous handler is back


def test_l9_kill_session_failure_does_not_hide_the_result(launch: LaunchRecorder) -> None:
    launch.fail_on = "kill-session"
    assert agy_tmux.launch_agy([]) == 0


@pytest.mark.parametrize("missing", ["tmux", "agy"])
def test_l9_missing_program(
    launch: LaunchRecorder, capsys: pytest.CaptureFixture[str], missing: str
) -> None:
    del launch.which[missing]
    assert agy_tmux.launch_agy([]) != 0
    assert missing in capsys.readouterr().err
    assert launch.calls == []


def test_l9_not_a_terminal_or_not_linux(launch: LaunchRecorder) -> None:
    agy_tmux.sys.stdin = SimpleNamespace(isatty=lambda: False)
    assert agy_tmux.launch_agy([]) != 0
    agy_tmux.sys.stdin = SimpleNamespace(isatty=lambda: True)
    agy_tmux.sys.platform = "win32"
    assert agy_tmux.launch_agy([]) != 0
    assert launch.calls == []


def test_l9_path_with_equals_sign_is_refused(launch: LaunchRecorder) -> None:
    launch.which["agy"] = "/opt/a=b/agy"
    assert agy_tmux.launch_agy([]) != 0
    assert launch.calls == []


@pytest.mark.parametrize("version, noted", [("1.6.7", False), ("1.7.0", True), ("", False)])
def test_l9_newer_agy_prints_one_note(
    launch: LaunchRecorder, capsys: pytest.CaptureFixture[str], version: str, noted: bool
) -> None:
    launch.version = version
    assert agy_tmux.launch_agy([]) == 0
    assert ("note:" in capsys.readouterr().err) is noted
    recorded = any("@wakebit_agy_version" in call for call in launch.calls)
    assert recorded is bool(version)


def test_l9_cli_passes_arguments_through(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    monkeypatch.setattr(cli, "launch_agy", lambda args: seen.append(list(args)) or 3)
    assert cli.main(["launch", "agy", "-c", "--model", "x"]) == 3
    assert cli.main(["launch", "agy"]) == 3
    assert cli.main(["launch", "agy", "--help"]) == 3  # agy's own help, not ours
    assert seen == [["-c", "--model", "x"], [], ["--help"]]
    with pytest.raises(SystemExit):
        cli.main(["launch", "bash"])


# ===================================================================== L10: versions
@pytest.mark.parametrize(
    "text, trusted",
    [("1.6.7", True), ("1.6.8", True), ("1.10.0", True), ("2.0.0", True), ("1.3.3", False),
     ("1.6.6", False), ("1.7.0-beta", False), ("", False), ("1.6", False)],
)
def test_l10_version_rule(monkeypatch: pytest.MonkeyPatch, text: str, trusted: bool) -> None:
    monkeypatch.setattr(agy_tmux._linux_proc, "find_lock_holder", lambda p, **k: (IDENTITY, "ok"))
    monkeypatch.setattr(agy_tmux, "find_pane", lambda pid: (Pane(SOCKET, "%0", text), "ok"))
    assert agy_tmux.wait_notice_trusted(TID) is trusted


def test_l10_listed_version_is_not_trusted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agy_tmux, "WAIT_NOTICE_UNTRUSTED_AGY_VERSIONS", frozenset({(1, 7, 0)}))
    assert not agy_tmux.is_trusted_agy_version((1, 7, 0))
    assert agy_tmux.is_trusted_agy_version((1, 7, 1))


def test_l10_agy_not_from_launch_is_trusted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agy_tmux._linux_proc, "find_lock_holder", lambda p, **k: (IDENTITY, "ok"))
    monkeypatch.setattr(agy_tmux, "find_pane", lambda pid: (None, "no_pane"))
    assert agy_tmux.wait_notice_trusted(TID) is True


@pytest.mark.parametrize("platform, trusted, expected", [
    ("linux", True, "skipped_wait_active"), ("linux", False, None), ("win32", False, "skipped_wait_active"),
])
def test_l10_ops_uses_the_rule_only_on_linux(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, platform: str, trusted: bool, expected: Any
) -> None:
    monkeypatch.setattr(ops, "check_wait_notice", lambda *a, **k: {"active": True, "reason": "ok"})
    monkeypatch.setattr(ops, "wait_notice_trusted", lambda *a, **k: trusted)
    monkeypatch.setattr(ops.sys, "platform", platform)
    assert ops._wait_notice_row_if_active(TID, base_dir=tmp_path) == expected


@pytest.mark.parametrize("listed, expected", [("1.6.7\n", False), ("\n1.6.8\n", True), ("x\n", False)])
def test_l10_newer_running_agy_is_reported(
    monkeypatch: pytest.MonkeyPatch, listed: str, expected: bool
) -> None:
    _panes(monkeypatch, {"a": None, "b": listed})
    assert agy_tmux.has_unverified_agy_version() is expected


# ===================================================================== L13: wiring
@pytest.mark.parametrize("platform, cls", [
    ("linux", AgyTmuxDeliveryAdapter), ("win32", AgyDeliveryAdapter), ("darwin", AgyDeliveryAdapter),
])
def test_l13_adapter_for_this_os(monkeypatch: pytest.MonkeyPatch, platform: str, cls: type) -> None:
    monkeypatch.setattr(ops.sys, "platform", platform)
    payload = {"wake_locale": "ja", "respect_user_typing": False}
    assert type(ops._build_delivery_adapter(payload)) is cls


@pytest.mark.parametrize("platform, cls", [
    ("linux", AgyTmuxDeliveryAdapter), ("win32", AgyDeliveryAdapter),
])
def test_l13_watch_daemon_uses_the_same_choice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, platform: str, cls: type
) -> None:
    monkeypatch.setattr(ops, "create_agy_adapter", lambda **kw: (platform, cls(**kw))[1])
    daemon = cli.WatchDaemon(target=TID, mailbox_dir=tmp_path, notifier_mode="polling", wake_locale="ja")
    assert type(daemon.adapter) is cls
    assert daemon.adapter.wake_locale == "ja"


def test_l13_status_uses_proc_on_linux(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / f"{TID}.lock").write_text("")
    monkeypatch.setattr(ops.sys, "platform", "linux")
    monkeypatch.setattr(ops._linux_proc, "find_process_by_lock_path", lambda path: IDENTITY)
    status = ops.check_target_status(TID, presence_dir=tmp_path)
    assert (status["alive"], status["pid"], status["start_time"]) == (True, *IDENTITY)
