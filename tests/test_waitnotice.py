# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""T2-T6: wakebit.core.waitnotice — write / remove / check a wait notice (fail closed)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sys
import uuid

import pytest

from wakebit.core import procid, waitnotice
from wakebit.core.waitnotice import (
    EXPIRY_GRACE_SEC,
    NOTICE_FILENAME,
    announce_waiting,
    check_wait_notice,
    notice_path,
)

NOW = datetime(2026, 12, 31, 10, 0, 0, tzinfo=timezone.utc)
IDENT = (4242, 133_800_000_000_000_000)
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only process identity")


def _always(pid: int, start: int) -> tuple[bool, str]:
    return (True, "ok")


def _never(pid: int, start: int) -> tuple[bool, str]:
    return (False, "process_gone")


@pytest.fixture()
def env(tmp_path: Path) -> tuple[Path, str, Path]:
    brain = tmp_path / "brain"
    tid = str(uuid.uuid4())
    (brain / tid / ".system_generated").mkdir(parents=True)
    return brain, tid, notice_path(tid, brain_dir=brain)


def _write(brain: Path, tid: str, timeout: float = 100.0, now: datetime = NOW):
    handle, why = announce_waiting(tid, brain_dir=brain, timeout_sec=timeout, identity=IDENT, now=now)
    assert why == "ok" and handle is not None
    return handle


def _mutate(path: Path, **changes: object) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    for key, value in changes.items():
        if value is KeyError:
            data.pop(key, None)
        else:
            data[key] = value
    path.write_text(json.dumps(data), encoding="utf-8")


def _check(brain: Path, tid: str, *, now: datetime = NOW, pc=_always) -> dict:
    return check_wait_notice(tid, brain_dir=brain, now=now, process_check=pc)


# ----------------------------------------------------------------- T2 announce_waiting
def test_t2_announce_writes_expected_content(env) -> None:
    brain, tid, path = env
    handle = _write(brain, tid, timeout=100.0)
    assert path.name == NOTICE_FILENAME and path.is_file()
    raw = path.read_bytes()
    assert len(raw) <= 4096 and not raw.startswith(b"\xef\xbb\xbf")
    data = json.loads(raw.decode("utf-8"))
    expected_keys = {"version", "target_id", "owner", "pid", "start_time", "started_at", "expires_at"}
    if procid.get_boot_id() is not None:
        expected_keys.add("boot_id")  # Linux only
    assert set(data) == expected_keys
    assert data["version"] == 1 and data["target_id"] == tid
    assert re.fullmatch(r"[0-9a-f]{32}", data["owner"])
    assert (data["pid"], data["start_time"]) == IDENT
    assert data["started_at"] == "2026-12-31T10:00:00Z"
    assert data["expires_at"] == (NOW + timedelta(seconds=100 + EXPIRY_GRACE_SEC)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert handle.path == path and handle.owner == data["owner"]
    assert [p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")] == []


def test_t2_expiry_rounds_up_to_whole_second(env) -> None:
    brain, tid, path = env
    _write(brain, tid, timeout=0.2)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["expires_at"] == "2026-12-31T10:00:11Z"


def test_t2_no_sender_controlled_text_in_notice(env) -> None:
    brain, tid, path = env
    _write(brain, tid)
    text = path.read_text(encoding="utf-8")
    assert str(brain) not in text and "title" not in text and "topic" not in text and "sender" not in text


def test_t2_missing_target_dir_is_not_created(tmp_path: Path) -> None:
    brain = tmp_path / "brain"
    brain.mkdir()
    tid = str(uuid.uuid4())
    handle, why = announce_waiting(tid, brain_dir=brain, timeout_sec=10, identity=IDENT, now=NOW)
    assert (handle, why) == (None, "no_target_dir")
    assert list(brain.iterdir()) == []


@pytest.mark.parametrize("bad", ["../x", "a/b", "", "a b", "x\n", "x" * 129, None, 123])
def test_t2_invalid_target_id(tmp_path: Path, bad: object) -> None:
    handle, why = announce_waiting(bad, brain_dir=tmp_path, timeout_sec=10, identity=IDENT, now=NOW)  # type: ignore[arg-type]
    assert (handle, why) == (None, "invalid_target_id")


@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf"), True, "10", None])
def test_t2_invalid_timeout(env, bad: object) -> None:
    brain, tid, path = env
    handle, why = announce_waiting(tid, brain_dir=brain, timeout_sec=bad, identity=IDENT, now=NOW)  # type: ignore[arg-type]
    assert (handle, why) == (None, "invalid_timeout") and not path.exists()


def test_t2_unsupported_platform_when_identity_unreadable(env, monkeypatch: pytest.MonkeyPatch) -> None:
    brain, tid, path = env
    monkeypatch.setattr(procid, "current_process_identity", lambda: None)
    handle, why = announce_waiting(tid, brain_dir=brain, timeout_sec=10, now=NOW)
    assert (handle, why) == (None, "unsupported_platform") and not path.exists()


def test_t2_write_failure_returns_reason_and_leaves_no_tmp(env, monkeypatch: pytest.MonkeyPatch) -> None:
    brain, tid, path = env

    def boom(src: str, dst: str) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(waitnotice.os, "replace", boom)
    handle, why = announce_waiting(tid, brain_dir=brain, timeout_sec=10, identity=IDENT, now=NOW)
    assert (handle, why) == (None, "write_failed")
    assert not path.exists() and list(path.parent.iterdir()) == []


def test_t2_symlinked_target_dir_is_refused(tmp_path: Path) -> None:
    brain = tmp_path / "brain"
    brain.mkdir()
    real = tmp_path / "elsewhere"
    (real / ".system_generated").mkdir(parents=True)
    tid = str(uuid.uuid4())
    try:
        os.symlink(real, brain / tid, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlinks here")
    handle, why = announce_waiting(tid, brain_dir=brain, timeout_sec=10, identity=IDENT, now=NOW)
    assert (handle, why) == (None, "unsafe_path")
    assert list((real / ".system_generated").iterdir()) == []


# ----------------------------------------------------------------- T3 close
def test_t3_close_removes_own_notice_and_is_idempotent(env) -> None:
    brain, tid, path = env
    handle = _write(brain, tid)
    handle.close()
    assert not path.exists()
    handle.close()  # second call is harmless


def test_t3_close_keeps_someone_elses_notice(env) -> None:
    brain, tid, path = env
    first = _write(brain, tid)
    second = _write(brain, tid)
    assert first.owner != second.owner
    first.close()
    assert path.is_file()
    assert json.loads(path.read_text(encoding="utf-8"))["owner"] == second.owner
    second.close()
    assert not path.exists()


def test_t3_close_does_not_touch_broken_or_missing_files(env) -> None:
    brain, tid, path = env
    handle = _write(brain, tid)
    path.write_text("not json", encoding="utf-8")
    handle.close()
    assert path.read_text(encoding="utf-8") == "not json"
    gone = _write(brain, tid)
    path.unlink()
    gone.close()  # no exception


def test_t3_close_does_not_touch_anything_reached_through_a_link(env, monkeypatch: pytest.MonkeyPatch) -> None:
    brain, tid, path = env
    handle = _write(brain, tid)
    monkeypatch.setattr(waitnotice, "_is_reparse_or_symlink", lambda p: p.name == ".system_generated")
    handle.close()
    assert path.is_file()  # left alone: the directory above it is a "link"


def test_t3_close_does_not_follow_a_symlink_notice(env, tmp_path: Path) -> None:
    brain, tid, path = env
    handle = _write(brain, tid)
    outside = tmp_path / "outside.json"
    outside.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    path.unlink()
    try:
        os.symlink(outside, path)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlinks here")
    handle.close()
    assert outside.is_file()


def test_t2_announce_refuses_a_linked_notice_file(env, monkeypatch: pytest.MonkeyPatch) -> None:
    brain, tid, path = env
    monkeypatch.setattr(waitnotice, "_is_reparse_or_symlink", lambda p: p.name == NOTICE_FILENAME)
    handle, why = announce_waiting(tid, brain_dir=brain, timeout_sec=10, identity=IDENT, now=NOW)
    assert (handle, why) == (None, "unsafe_path") and not path.exists()


def test_t2_announce_refuses_a_linked_parent_dir(env, monkeypatch: pytest.MonkeyPatch) -> None:
    brain, tid, path = env
    monkeypatch.setattr(waitnotice, "_is_reparse_or_symlink", lambda p: p.name == ".system_generated")
    handle, why = announce_waiting(tid, brain_dir=brain, timeout_sec=10, identity=IDENT, now=NOW)
    assert (handle, why) == (None, "unsafe_path") and not path.exists()


def test_t3_close_never_raises_even_if_unlink_fails(env, monkeypatch: pytest.MonkeyPatch) -> None:
    brain, tid, path = env
    handle = _write(brain, tid)
    monkeypatch.setattr(Path, "unlink", lambda self, *a, **k: (_ for _ in ()).throw(PermissionError("x")))
    handle.close()


# ----------------------------------------------------------------- T4 / T5 check
def test_t5_active_when_everything_matches(env) -> None:
    brain, tid, path = env
    _write(brain, tid)
    assert _check(brain, tid) == {"active": True, "reason": "ok"}


def test_t5_bom_is_tolerated(env) -> None:
    brain, tid, path = env
    _write(brain, tid)
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    assert _check(brain, tid)["active"] is True


def test_t4_missing_and_dir_absent(tmp_path: Path, env) -> None:
    brain, tid, path = env
    assert _check(brain, tid) == {"active": False, "reason": "missing"}
    assert _check(brain, str(uuid.uuid4()))["reason"] == "missing"
    assert list(brain.iterdir()) == [brain / tid]  # checking creates nothing


@pytest.mark.parametrize("bad", ["../x", "a/b", "", "x\n", None, 5])
def test_t4_invalid_target_id(env, bad: object) -> None:
    brain, tid, path = env
    assert check_wait_notice(bad, brain_dir=brain, now=NOW, process_check=_always) == {  # type: ignore[arg-type]
        "active": False,
        "reason": "invalid_target_id",
    }


@pytest.mark.parametrize(
    "content",
    [b"", b"not json", b"[]", b'"x"', b"123", b"\xff\xfe", b"{" * 10, b"null"],
)
def test_t4_malformed_json(env, content: bytes) -> None:
    brain, tid, path = env
    path.write_bytes(content)
    r = _check(brain, tid)
    assert r["active"] is False and r["reason"] == "malformed"


def test_t4_oversized_file(env) -> None:
    brain, tid, path = env
    _write(brain, tid)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["pad"] = "x" * 5000
    path.write_text(json.dumps(data), encoding="utf-8")
    assert _check(brain, tid) == {"active": False, "reason": "malformed"}


def test_t4_notice_path_is_a_directory(env) -> None:
    brain, tid, path = env
    path.mkdir()
    assert _check(brain, tid) == {"active": False, "reason": "malformed"}


@pytest.mark.parametrize(
    "changes",
    [
        {"version": 2},
        {"version": True},
        {"version": "1"},
        {"version": KeyError},
        {"pid": True},
        {"pid": 0},
        {"pid": -3},
        {"pid": "4242"},
        {"pid": KeyError},
        {"start_time": 0},
        {"start_time": True},
        {"start_time": 1.5},
        {"start_time": KeyError},
        {"owner": "short"},
        {"owner": "G" * 32},
        {"owner": "A" * 32},
        {"owner": 7},
        {"owner": KeyError},
        {"target_id": 5},
        {"target_id": KeyError},
        {"started_at": "yesterday"},
        {"started_at": KeyError},
        {"expires_at": None},
        {"expires_at": KeyError},
    ],
)
def test_t4_malformed_fields(env, changes: dict) -> None:
    brain, tid, path = env
    _write(brain, tid)
    _mutate(path, **changes)
    assert _check(brain, tid) == {"active": False, "reason": "malformed"}


def test_t4_wrong_target(env) -> None:
    brain, tid, path = env
    _write(brain, tid)
    _mutate(path, target_id=str(uuid.uuid4()))
    assert _check(brain, tid) == {"active": False, "reason": "wrong_target"}


def test_t4_expired(env) -> None:
    brain, tid, path = env
    _write(brain, tid, timeout=100)
    assert _check(brain, tid, now=NOW + timedelta(seconds=109))["active"] is True
    assert _check(brain, tid, now=NOW + timedelta(seconds=110)) == {"active": False, "reason": "expired"}
    assert _check(brain, tid, now=NOW + timedelta(days=1))["reason"] == "expired"


def test_t4_future_started_at(env) -> None:
    brain, tid, path = env
    _write(brain, tid, timeout=100)
    assert _check(brain, tid, now=NOW - timedelta(seconds=5))["active"] is True
    assert _check(brain, tid, now=NOW - timedelta(seconds=6)) == {"active": False, "reason": "future_timestamp"}


def test_t4_absurdly_far_expiry(env) -> None:
    brain, tid, path = env
    _write(brain, tid)
    _mutate(path, expires_at=(NOW + timedelta(days=3650)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert _check(brain, tid) == {"active": False, "reason": "future_timestamp"}
    _mutate(path, expires_at=(NOW + timedelta(seconds=7215)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert _check(brain, tid)["active"] is True
    _mutate(path, expires_at=(NOW + timedelta(seconds=7216)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert _check(brain, tid)["reason"] == "future_timestamp"


def test_t4_process_gone_via_injected_check(env) -> None:
    brain, tid, path = env
    _write(brain, tid)
    seen: list[tuple[int, int]] = []

    def pc(pid: int, start: int) -> tuple[bool, str]:
        seen.append((pid, start))
        return (False, "process_gone")

    assert _check(brain, tid, pc=pc) == {"active": False, "reason": "process_gone"}
    assert seen == [IDENT]


@pytest.mark.parametrize("why", ["process_gone", "process_mismatch", "unsupported_platform"])
def test_t4_process_reasons_pass_through(env, why: str) -> None:
    brain, tid, path = env
    _write(brain, tid)
    r = _check(brain, tid, pc=lambda pid, start: (False, why))
    assert r == {"active": False, "reason": why}


def test_t4_unknown_process_reason_becomes_process_gone(env) -> None:
    brain, tid, path = env
    _write(brain, tid)
    assert _check(brain, tid, pc=lambda pid, start: (False, "weird")) == {"active": False, "reason": "process_gone"}
    assert _check(brain, tid, pc=lambda pid, start: (None, "ok"))["active"] is False  # type: ignore[return-value]


def test_t4_process_check_exception_means_not_active(env) -> None:
    brain, tid, path = env
    _write(brain, tid)

    def boom(pid: int, start: int) -> tuple[bool, str]:
        raise RuntimeError("x")

    r = _check(brain, tid, pc=boom)
    assert r["active"] is False


def test_t4_unsupported_platform_without_injected_check(env, monkeypatch: pytest.MonkeyPatch) -> None:
    brain, tid, path = env
    _write(brain, tid)
    monkeypatch.setattr(procid, "is_supported", lambda: False)
    assert check_wait_notice(tid, brain_dir=brain, now=NOW) == {"active": False, "reason": "unsupported_platform"}
    # the platform is judged before the pid, even for a pid that cannot exist
    _mutate(path, pid=0x7FFFFFF0)
    assert check_wait_notice(tid, brain_dir=brain, now=NOW) == {"active": False, "reason": "unsupported_platform"}


@windows_only
def test_t4_default_check_detects_gone_and_reused_pid(env) -> None:
    brain, tid, path = env
    pid, start = procid.current_process_identity()  # type: ignore[misc]
    handle, why = announce_waiting(tid, brain_dir=brain, timeout_sec=60, identity=(pid, start))
    assert why == "ok"
    assert check_wait_notice(tid, brain_dir=brain) == {"active": True, "reason": "ok"}
    _mutate(path, start_time=start + 12345)
    assert check_wait_notice(tid, brain_dir=brain) == {"active": False, "reason": "process_mismatch"}
    _mutate(path, start_time=start, pid=0x7FFFFFF0)
    assert check_wait_notice(tid, brain_dir=brain) == {"active": False, "reason": "process_gone"}
    handle.close()


@windows_only
def test_t5_real_process_roundtrip(env) -> None:
    brain, tid, path = env
    handle, why = announce_waiting(tid, brain_dir=brain, timeout_sec=60)
    assert why == "ok" and handle is not None
    assert check_wait_notice(tid, brain_dir=brain)["active"] is True
    handle.close()
    assert check_wait_notice(tid, brain_dir=brain) == {"active": False, "reason": "missing"}


def test_t4_symlink_notice_file_is_unsafe(env, tmp_path: Path) -> None:
    brain, tid, path = env
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    try:
        os.symlink(outside, path)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlinks here")
    assert _check(brain, tid) == {"active": False, "reason": "unsafe_path"}


def test_t4_symlinked_target_dir_is_unsafe(tmp_path: Path) -> None:
    brain = tmp_path / "brain"
    brain.mkdir()
    real = tmp_path / "elsewhere"
    (real / ".system_generated").mkdir(parents=True)
    tid = str(uuid.uuid4())
    (real / ".system_generated" / NOTICE_FILENAME).write_text("{}", encoding="utf-8")
    try:
        os.symlink(real, brain / tid, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlinks here")
    assert _check(brain, tid) == {"active": False, "reason": "unsafe_path"}


def test_t4_reparse_point_attribute_is_unsafe(env, monkeypatch: pytest.MonkeyPatch) -> None:
    brain, tid, path = env
    _write(brain, tid)
    monkeypatch.setattr(waitnotice, "_is_reparse_or_symlink", lambda p: p.name == ".system_generated")
    assert _check(brain, tid) == {"active": False, "reason": "unsafe_path"}


def test_t4_check_never_raises_on_unexpected_error(env, monkeypatch: pytest.MonkeyPatch) -> None:
    brain, tid, path = env
    _write(brain, tid)

    def boom(*a: object, **k: object) -> object:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(waitnotice, "_read_notice_file", boom)
    r = _check(brain, tid)
    assert r["active"] is False


# ----------------------------------------------------------------- T6 later writer wins
def test_t6_second_writer_replaces_first(env) -> None:
    brain, tid, path = env
    first = _write(brain, tid)
    second = _write(brain, tid)
    assert json.loads(path.read_text(encoding="utf-8"))["owner"] == second.owner
    assert _check(brain, tid)["active"] is True
    first.close()
    assert _check(brain, tid)["active"] is True  # the later notice survives
    second.close()
    assert _check(brain, tid)["reason"] == "missing"


# ---- junctions (Windows reparse points; no administrator right needed) ----
def _make_junction(link: Path, target: Path) -> None:
    import subprocess
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
    if r.returncode != 0:
        pytest.skip(f"cannot create a junction here: {r.stdout!r} {r.stderr!r}")


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows-only")
def test_junction_target_dir_is_refused_on_announce(tmp_path: Path) -> None:
    brain = tmp_path / "brain"
    brain.mkdir()
    real = tmp_path / "elsewhere"
    (real / ".system_generated").mkdir(parents=True)
    tid = str(uuid.uuid4())
    _make_junction(brain / tid, real)
    handle, why = announce_waiting(tid, brain_dir=brain, timeout_sec=10, identity=IDENT, now=NOW)
    assert (handle, why) == (None, "unsafe_path")
    assert list((real / ".system_generated").iterdir()) == []


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows-only")
def test_junction_target_dir_is_unsafe_on_check(tmp_path: Path) -> None:
    brain = tmp_path / "brain"
    brain.mkdir()
    real = tmp_path / "elsewhere"
    (real / ".system_generated").mkdir(parents=True)
    tid = str(uuid.uuid4())
    (real / ".system_generated" / NOTICE_FILENAME).write_text("{}", encoding="utf-8")
    _make_junction(brain / tid, real)
    assert _check(brain, tid) == {"active": False, "reason": "unsafe_path"}


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows-only")
def test_close_does_not_delete_through_a_junction(tmp_path: Path) -> None:
    brain = tmp_path / "brain"
    tid = str(uuid.uuid4())
    (brain / tid / ".system_generated").mkdir(parents=True)
    handle, why = announce_waiting(tid, brain_dir=brain, timeout_sec=10, identity=IDENT, now=NOW)
    assert why == "ok"
    # swap the target dir for a junction to a copy that holds the same notice
    real = tmp_path / "elsewhere"
    shutil.copytree(brain / tid, real)
    shutil.rmtree(brain / tid)
    _make_junction(brain / tid, real)
    handle.close()
    assert (real / ".system_generated" / NOTICE_FILENAME).is_file()


# ---------------------------------------------------------------- Linux additions (L5, L6)
GOOD_BOOT = "0f8fad5b-d9cb-469f-a165-70867728950e"


def test_l5_boot_id_is_written_when_the_os_has_one(env, monkeypatch: pytest.MonkeyPatch) -> None:
    brain, tid, path = env
    monkeypatch.setattr(procid, "get_boot_id", lambda: GOOD_BOOT)
    _write(brain, tid)
    assert json.loads(path.read_text(encoding="utf-8"))["boot_id"] == GOOD_BOOT


def test_l5_no_boot_id_key_when_the_os_has_none(env, monkeypatch: pytest.MonkeyPatch) -> None:
    brain, tid, path = env
    monkeypatch.setattr(procid, "get_boot_id", lambda: None)
    _write(brain, tid)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "boot_id" not in data
    assert list(data) == ["version", "target_id", "owner", "pid", "start_time", "started_at", "expires_at"]


def test_l5_unknown_extra_fields_are_not_rejected(env) -> None:
    brain, tid, path = env
    _write(brain, tid)
    _mutate(path, brand_new_field="x", another={"a": 1})
    assert _check(brain, tid) == {"active": True, "reason": "ok"}


@pytest.mark.parametrize("bad", [1, True, [], {}, "", "NOT-A-UUID", "0F8FAD5B-D9CB-469F-A165-70867728950E", "x" * 64])
def test_l5_bad_boot_id_is_malformed(env, bad: object) -> None:
    brain, tid, path = env
    _write(brain, tid)
    _mutate(path, boot_id=bad)
    assert _check(brain, tid) == {"active": False, "reason": "malformed"}


def test_l5_boot_id_is_checked_by_the_default_process_check(env, monkeypatch: pytest.MonkeyPatch) -> None:
    brain, tid, path = env
    monkeypatch.setattr(procid, "get_boot_id", lambda: GOOD_BOOT)
    _write(brain, tid)
    seen: list[tuple] = []

    def fake(pid: int, start: int, boot_id=None):
        seen.append((pid, start, boot_id))
        return (True, "ok")

    monkeypatch.setattr(procid, "process_matches", fake)
    assert check_wait_notice(tid, brain_dir=brain, now=NOW) == {"active": True, "reason": "ok"}
    assert seen == [(IDENT[0], IDENT[1], GOOD_BOOT)]


def test_l6_notice_owned_by_someone_else_is_unsafe(env, monkeypatch: pytest.MonkeyPatch) -> None:
    brain, tid, path = env
    _write(brain, tid)
    me = os.lstat(path).st_uid
    monkeypatch.setattr(os, "geteuid", lambda: me + 1, raising=False)
    assert _check(brain, tid) == {"active": False, "reason": "unsafe_path"}


def test_l6_notice_owned_by_this_user_is_accepted(env, monkeypatch: pytest.MonkeyPatch) -> None:
    brain, tid, path = env
    _write(brain, tid)
    me = os.lstat(path).st_uid
    monkeypatch.setattr(os, "geteuid", lambda: me, raising=False)
    assert _check(brain, tid) == {"active": True, "reason": "ok"}


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux-only")
def test_l5_linux_real_roundtrip(env) -> None:
    brain, tid, path = env
    handle, why = announce_waiting(tid, brain_dir=brain, timeout_sec=30)
    assert why == "ok" and handle is not None
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert check_wait_notice(tid, brain_dir=brain) == {"active": True, "reason": "ok"}
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["boot_id"] == procid.get_boot_id()
    data["boot_id"] = "00000000-0000-4000-8000-000000000000"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert check_wait_notice(tid, brain_dir=brain) == {"active": False, "reason": "process_mismatch"}
    handle.close()
