# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests T1-T8 for Windows extended-length path normalization in `core.pathsafe` (T9 = existing suite)."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from agentknock.core.mailbox import Mailbox
from agentknock.core.pathsafe import ensure_within_root, require_safe_path_id

_WIN_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only extended prefix behavior")


def _create_junction(link_path: Path, target_path: Path) -> None:
    """Create a directory symlink or NTFS junction without requiring admin privileges."""
    try:
        link_path.symlink_to(target_path, target_is_directory=True)
        return
    except OSError:
        pass

    try:
        import _winapi  # type: ignore[import-not-found]

        create_junc = getattr(_winapi, "CreateJunction", None)
        if callable(create_junc):
            create_junc(str(target_path), str(link_path))
            return
    except OSError:
        pass

    try:
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_path)],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            return
    except OSError:
        pass

    pytest.skip("Directory symlink / NTFS junction creation is blocked in this environment")


@_WIN_ONLY
def test_t1_child_extended_prefix_accepted_and_returns_original(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T1: Child resolved with `\\\\?\\C:\\` or `\\\\?\\UNC\\` matches normal root and returns original `path`."""
    root = Path(r"C:\work\brain")
    child = root / "alice" / ".system_generated" / "messages"
    prefixed_child_input = Path(r"\\?\C:\work\brain\alice\.system_generated\messages")
    unc_root = Path(r"\\filesrv\share\brain")
    unc_child = unc_root / "alice"

    mapping = {
        str(root): root,
        str(child): Path(r"\\?\C:\work\brain\alice\.system_generated\messages"),
        str(prefixed_child_input): prefixed_child_input,
        str(unc_root): unc_root,
        str(unc_child): Path(r"\\?\UNC\filesrv\share\brain\alice"),
    }

    def _fake_resolve(self: Path, strict: bool = False) -> Path:
        return mapping.get(str(self), self)

    monkeypatch.setattr(Path, "resolve", _fake_resolve)

    returned = ensure_within_root(root, child, what="messages dir")
    assert returned == child
    assert os.fspath(returned) == os.fspath(child)
    assert not os.fspath(returned).startswith("\\\\?\\")

    # Also verify exact input preservation (catches PM6 returning normalized resolved path)
    returned_prefixed = ensure_within_root(root, prefixed_child_input, what="prefixed dir")
    assert os.fspath(returned_prefixed) == os.fspath(prefixed_child_input)

    returned_unc = ensure_within_root(unc_root, unc_child, what="unc dir")
    assert os.fspath(returned_unc) == os.fspath(unc_child)


@_WIN_ONLY
def test_t2_root_extended_prefix_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    """T2: Root resolved with `\\\\?\\C:\\` accepts child resolved without extended prefix."""
    root = Path(r"C:\work\brain")
    child = root / "bob" / ".system_generated" / "messages"

    mapping = {
        str(root): Path(r"\\?\C:\work\brain"),
        str(child): child,
    }

    def _fake_resolve(self: Path, strict: bool = False) -> Path:
        return mapping.get(str(self), self)

    monkeypatch.setattr(Path, "resolve", _fake_resolve)

    returned = ensure_within_root(root, child, what="messages dir")
    assert os.fspath(returned) == os.fspath(child)


@_WIN_ONLY
@pytest.mark.parametrize(
    ("root_str", "outside_resolved"),
    [
        (r"C:\work\brain", r"\\?\D:\other"),
        (r"C:\work\brain", r"\\?\UNC\evil\share\x"),
        (r"C:\work\brain", r"\\?\UNC\C\work\brain\x"),
        (r"C:\work\brain", r"\\?\Volume{00000000-0000-0000-0000-000000000000}\work\brain\x"),
        (r"V:\work\brain", r"\\?\Volume{00000000-0000-0000-0000-000000000000}\work\brain\x"),
        (r"C:\work\brain", r"\\?\C:\work\brain2\x"),
        (r"C:\work\brain", r"\\?\d:\work\brain\x"),
    ],
)
def test_t3_outside_extended_prefixes_rejected(
    monkeypatch: pytest.MonkeyPatch, root_str: str, outside_resolved: str
) -> None:
    """T3: Paths outside root in extended, UNC, Volume GUID, lookalike, or other-drive forms raise ValueError."""
    root = Path(root_str)
    candidate = root / "probe"

    mapping = {
        str(root): root,
        str(candidate): Path(outside_resolved),
    }

    def _fake_resolve(self: Path, strict: bool = False) -> Path:
        return mapping.get(str(self), self)

    monkeypatch.setattr(Path, "resolve", _fake_resolve)

    with pytest.raises(ValueError, match="escapes root directory"):
        ensure_within_root(root, candidate, what="probe path")


@_WIN_ONLY
def test_t4_dotdot_and_absolute_escapes_rejected(tmp_path: Path) -> None:
    """T4: Traversal via `..` and direct outside absolute paths raise ValueError."""
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    with pytest.raises(ValueError, match="escapes root directory"):
        ensure_within_root(root, root / ".." / "outside" / "x", what="dotdot")
    with pytest.raises(ValueError, match="escapes root directory"):
        ensure_within_root(root, outside / "x", what="absolute")


@_WIN_ONLY
def test_t5_junction_to_outside_rejected(tmp_path: Path) -> None:
    """T5: Directory junction inside root pointing outside root is rejected via `resolve()`."""
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("outside", encoding="utf-8")

    junc = root / "junc"
    _create_junction(junc, outside)
    try:
        with pytest.raises(ValueError, match="escapes root directory"):
            ensure_within_root(root, junc / "secret.txt", what="junction escape")
    finally:
        if os.path.lexists(junc):
            if junc.is_symlink():
                junc.unlink()
            else:
                junc.rmdir()


@_WIN_ONLY
def test_t6_junction_within_root_accepted(tmp_path: Path) -> None:
    """T6: Directory junction inside root pointing to a subdirectory within root is accepted."""
    root = tmp_path / "root"
    root.mkdir()
    real_sub = root / "real_sub"
    real_sub.mkdir()

    junc = root / "alias_sub"
    _create_junction(junc, real_sub)
    try:
        candidate = junc / "msg.json"
        assert ensure_within_root(root, candidate, what="internal junction") == candidate
    finally:
        if os.path.lexists(junc):
            if junc.is_symlink():
                junc.unlink()
            else:
                junc.rmdir()


@_WIN_ONLY
def test_t7_concurrent_fresh_inbox_race_200_iterations(tmp_path: Path) -> None:
    """T7: Concurrent poster creating inbox while 3 readers call `get_messages_dir` has 0 errors across 200 runs."""
    errors: list[tuple[int, str, str]] = []
    for i in range(200):
        root = tmp_path / f"r{i}"
        root.mkdir()
        mb = Mailbox(root_dir=root, retry_wait_sec=0.0)
        bar = threading.Barrier(4)
        done = threading.Event()

        def _poster() -> None:
            bar.wait(timeout=5.0)
            try:
                mb.post("alice", "hello", sender="bob")
            except BaseException as exc:  # noqa: BLE001
                errors.append((i, "post", f"{type(exc).__name__}: {exc}"))
            finally:
                done.set()

        def _reader() -> None:
            bar.wait(timeout=5.0)
            while not done.is_set():
                try:
                    mb.get_messages_dir("alice")
                except BaseException as exc:  # noqa: BLE001
                    errors.append((i, "read", f"{type(exc).__name__}: {exc}"))
                    return

        threads = [threading.Thread(target=_poster)] + [
            threading.Thread(target=_reader) for _ in range(3)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

    assert errors == []


def test_t8_require_safe_path_id_boundaries() -> None:
    """T8: `require_safe_path_id` preserves length and character-set boundaries."""
    valid_128 = "a" * 128
    assert require_safe_path_id(valid_128, what="id") == valid_128

    for invalid in ("a" * 129, "..", "a/b", "a\\b", "a\x00b", "a\nb", "", 123, None):
        with pytest.raises(ValueError):
            require_safe_path_id(invalid, what="id")


@_WIN_ONLY
def test_t1b_lowercase_unc_and_drive_case_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    """T1b (PM9): Accept lowercase `\\\\?\\unc\\` and mixed-case drive `\\\\?\\c:\\WORK\\BRAIN\\`."""
    root = Path(r"C:\work\brain")
    child = root / "alice"
    unc_root = Path(r"\\filesrv\share\brain")
    unc_child = unc_root / "alice"

    mapping = {
        str(root): root,
        str(child): Path(r"\\?\c:\WORK\BRAIN\alice"),
        str(unc_root): unc_root,
        str(unc_child): Path(r"\\?\unc\filesrv\share\brain\alice"),
    }

    def _fake_resolve(self: Path, strict: bool = False) -> Path:
        return mapping.get(str(self), self)

    monkeypatch.setattr(Path, "resolve", _fake_resolve)

    assert ensure_within_root(unc_root, unc_child, what="lowercase unc dir") == unc_child
    assert ensure_within_root(root, child, what="casefolded drive dir") == child


@_WIN_ONLY
@pytest.mark.parametrize(
    "outside_resolved",
    [
        r"\\.\C:\work\brain\x",
        r"\\?\C:work\brain\x",
        r"\\?\1:\work\brain\x",
        "\\\\?\\\u00e9:\\work\\brain\\x",
        "\\\\?\\",
        r"\\?\C",
        r"\\?\C:",
    ],
)
def test_t3b_additional_invalid_and_device_prefixes_rejected(
    monkeypatch: pytest.MonkeyPatch, outside_resolved: str
) -> None:
    """T3b (PM10-PM14): Reject device namespace, drive-relative, invalid drive, and short `\\\\?\\` forms with ValueError."""
    root = Path(r"C:\work\brain")
    candidate = root / "probe"

    mapping = {
        str(root): root,
        str(candidate): Path(outside_resolved),
    }

    def _fake_resolve(self: Path, strict: bool = False) -> Path:
        return mapping.get(str(self), self)

    monkeypatch.setattr(Path, "resolve", _fake_resolve)

    with pytest.raises(ValueError, match="escapes root directory"):
        ensure_within_root(root, candidate, what="probe path")


@_WIN_ONLY
def test_t10_normalize_win_extended_prefix_unit() -> None:
    """T10 (PM9-PM15): Direct unit contract for `_normalize_win_extended_prefix`."""
    from agentknock.core.pathsafe import _normalize_win_extended_prefix

    # Normalized standard drive and UNC (upper/lower) prefixes
    assert _normalize_win_extended_prefix(Path(r"\\?\C:\work\x")) == Path(r"C:\work\x")
    assert _normalize_win_extended_prefix(Path(r"\\?\UNC\srv\share\x")) == Path(r"\\srv\share\x")
    assert _normalize_win_extended_prefix(Path(r"\\?\unc\srv\share\x")) == Path(r"\\srv\share\x")

    # Preserved unchanged: non-drive/device/short/invalid-drive/plain paths
    preserved = [
        Path(r"\\?\Volume{00000000-0000-0000-0000-000000000000}\x"),
        Path(r"\\?\1:\x"),
        Path("\\\\?\\\u00e9:\\x"),
        Path(r"\\?\C:work\x"),
        Path(r"\\.\C:\work\x"),
        Path(r"\\?\GLOBALROOT\x"),
        Path("\\\\?\\"),
        Path(r"\\?\C"),
        Path(r"\\?\C:"),
        Path(r"C:\work\x"),
    ]
    for p in preserved:
        assert _normalize_win_extended_prefix(p) == p


def test_t11_normalize_noop_when_non_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """T11 (PM12): `_normalize_win_extended_prefix` returns input unchanged when `os.name != 'nt'`."""
    from agentknock.core.pathsafe import _normalize_win_extended_prefix

    sample = Path(r"\\?\C:\x")
    monkeypatch.setattr(os, "name", "posix")
    result = _normalize_win_extended_prefix(sample)
    assert result is sample
    assert result == sample
