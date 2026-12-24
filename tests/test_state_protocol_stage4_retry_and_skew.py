# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stage 4 unit tests for state_file transient OSError retries (P2) and future skew guard (P3)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import errno
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import run_op  # noqa: E402
from agentknock._contract import AGY_BASE_SUBDIR, REGISTRY_DIRNAME  # noqa: E402
from agentknock.core.registry import FileSystemAliasRegistry  # noqa: E402
from agentknock.core.state_file import (  # noqa: E402
    DEFAULT_MAX_FUTURE_SKEW_SEC,
    DEFAULT_STATE_READ_RETRY_DELAYS_SEC,
    DEFAULT_STATE_WRITE_RETRY_DELAYS_SEC,
    StateProtocolError,
    publish_transition,
    read_peer_state,
    touch_state,
)


@pytest.fixture()
def stage4_dirs() -> Any:
    with tempfile.TemporaryDirectory(prefix="ak4_") as td:
        root = Path(td)
        fake_home = root / "h"
        base = fake_home / AGY_BASE_SUBDIR
        brain = base / "brain"
        registry = base / REGISTRY_DIRNAME
        states = base / "states"
        for d in (base, brain, registry, states):
            d.mkdir(parents=True, exist_ok=True)
        yield {
            "root": root,
            "home": fake_home,
            "base": base,
            "brain": brain,
            "registry": registry,
            "states": states,
        }


def _make_oserror(
    msg: str,
    *,
    err_no: int | None = None,
    win_err: int | None = None,
) -> OSError:
    exc = OSError(err_no if err_no is not None else 0, msg)
    if win_err is not None:
        exc.winerror = win_err  # type: ignore[attr-defined]
    if err_no is None:
        exc.errno = None
    return exc


# ---------------------------------------------------------------------------
# P2 Write Retry (`_atomic_write_state` os.replace)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("failures_before_ok", [1, 2, 3])
def test_state_write_retries_transient_oserror_and_reuses_tmp_file(
    stage4_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    failures_before_ok: int,
) -> None:
    """1..3 transient OSErrors on `os.replace` retry with (0.02, 0.05, 0.10) delays and reuse same tmp."""
    dirs = stage4_dirs
    alias = f"w-retry-{failures_before_ok}"
    self_id = "11111111-1111-4111-8111-111111111101"
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)

    orig_replace = os.replace
    orig_write_text = Path.write_text
    sleeps: list[float] = []
    replace_srcs: list[str] = []
    replace_dsts: list[Path] = []
    tmp_write_count = 0

    def _counting_write_text(self_p: Path, data: str, *args: Any, **kwargs: Any) -> int:
        nonlocal tmp_write_count
        if self_p.parent == dirs["states"] and self_p.name.startswith(f".{alias}."):
            tmp_write_count += 1
        return orig_write_text(self_p, data, *args, **kwargs)

    def _flaky_replace(src: Any, dst: Any) -> None:
        dst_p = Path(dst)
        if dst_p.parent == dirs["states"] and dst_p.name == f"{alias}.json":
            replace_srcs.append(Path(src).name)
            replace_dsts.append(dst_p)
            if len(replace_srcs) <= failures_before_ok:
                raise PermissionError(13, "Simulated Windows sharing violation")
        orig_replace(src, dst)

    monkeypatch.setattr(Path, "write_text", _counting_write_text)
    monkeypatch.setattr(os, "replace", _flaky_replace)
    monkeypatch.setattr(time, "sleep", lambda sec: sleeps.append(sec))

    # Existing public signature works without extra args
    res = publish_transition(
        alias,
        self_id,
        "Reception",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        now=now,
    )
    assert res == {"alias": alias, "state": "Reception"}
    assert tmp_write_count == 1
    assert len(replace_srcs) == failures_before_ok + 1
    assert replace_dsts == [dirs["states"] / f"{alias}.json"] * (failures_before_ok + 1)
    assert len(set(replace_srcs)) == 1  # Same temp file reused across os.replace retries
    assert sleeps == list(DEFAULT_STATE_WRITE_RETRY_DELAYS_SEC[:failures_before_ok])
    assert not list(dirs["states"].glob(".*.tmp"))
    assert read_peer_state(alias, state_dir=dirs["states"], now=now)["kind"] == "reception"


def test_state_write_retry_exhausted_raises_original_oserror_and_preserves_prior_state(
    stage4_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After 3 retries fail (4 total attempts), original OSError propagates and prior state stays intact."""
    dirs = stage4_dirs
    alias = "w-exhaust"
    self_id = "11111111-1111-4111-8111-111111111102"
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)

    publish_transition(
        alias,
        self_id,
        "Reception",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        now=now,
    )
    before_bytes = (dirs["states"] / f"{alias}.json").read_bytes()

    orig_replace = os.replace
    sleeps: list[float] = []
    failed_dsts: list[Path] = []

    def _always_sharing_violation(src: Any, dst: Any) -> None:
        dst_p = Path(dst)
        if dst_p.parent == dirs["states"]:
            failed_dsts.append(dst_p)
            raise _make_oserror("sharing violation", err_no=None, win_err=32)
        orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", _always_sharing_violation)

    with pytest.raises(OSError, match="sharing violation") as exc_info:
        touch_state(
            alias,
            self_id,
            state_dir=dirs["states"],
            registry_dir=dirs["registry"],
            now=now + timedelta(seconds=5),
            write_retry_delays_sec=(0.001, 0.002, 0.003),
            sleep_fn=sleeps.append,
        )
    assert getattr(exc_info.value, "winerror", None) == 32
    assert len(failed_dsts) == 4
    assert failed_dsts == [dirs["states"] / f"{alias}.json"] * 4
    assert sleeps == [0.001, 0.002, 0.003]
    assert (dirs["states"] / f"{alias}.json").read_bytes() == before_bytes
    assert not list(dirs["states"].glob(".*.tmp"))


def test_state_write_permanent_error_does_not_retry(
    stage4_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Permanent errors on state file os.replace (after pre-registration) fail immediately with 0 retries."""
    dirs = stage4_dirs
    alias = "w-perm"
    self_id = "11111111-1111-4111-8111-111111111103"
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)

    # Pre-register alias so publish_transition directly hits _atomic_write_state's os.replace
    FileSystemAliasRegistry(registry_dir=dirs["registry"]).register(alias, self_id)
    orig_replace = os.replace
    expected_dst = dirs["states"] / f"{alias}.json"

    for perm_exc in (
        FileNotFoundError(errno.ENOENT, "missing parent dir"),
        _make_oserror("disk full", err_no=getattr(errno, "ENOSPC", 28), win_err=112),
    ):
        sleeps: list[float] = []
        failed_dsts: list[Path] = []

        def _fail_perm(
            src: Any, dst: Any, *, exc: OSError = perm_exc, dsts: list[Path] = failed_dsts
        ) -> None:
            dst_p = Path(dst)
            if dst_p.parent == dirs["states"]:
                dsts.append(dst_p)
                raise exc
            orig_replace(src, dst)

        monkeypatch.setattr(os, "replace", _fail_perm)
        with pytest.raises(OSError) as caught:
            publish_transition(
                alias,
                self_id,
                "Idle",
                state_dir=dirs["states"],
                registry_dir=dirs["registry"],
                brain_dir=dirs["brain"],
                now=now,
                sleep_fn=sleeps.append,
            )
        assert caught.value is perm_exc
        assert failed_dsts == [expected_dst]
        assert sleeps == []


def test_touch_state_permanent_error_does_not_retry(
    stage4_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Permanent errors on touch_state's `_atomic_write_state` fail immediately with 0 retries."""
    dirs = stage4_dirs
    alias = "w-perm-touch"
    self_id = "11111111-1111-4111-8111-111111111105"
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)

    # Pre-register and publish initial working state before hooking os.replace
    publish_transition(
        alias,
        self_id,
        "Reception",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        now=now,
    )
    orig_replace = os.replace
    expected_dst = dirs["states"] / f"{alias}.json"

    for perm_exc in (
        FileNotFoundError(errno.ENOENT, "missing parent dir"),
        _make_oserror("disk full", err_no=getattr(errno, "ENOSPC", 28), win_err=112),
    ):
        sleeps: list[float] = []
        failed_dsts: list[Path] = []

        def _fail_perm(
            src: Any, dst: Any, *, exc: OSError = perm_exc, dsts: list[Path] = failed_dsts
        ) -> None:
            dst_p = Path(dst)
            if dst_p.parent == dirs["states"]:
                dsts.append(dst_p)
                raise exc
            orig_replace(src, dst)

        monkeypatch.setattr(os, "replace", _fail_perm)
        with pytest.raises(OSError) as caught:
            touch_state(
                alias,
                self_id,
                state_dir=dirs["states"],
                registry_dir=dirs["registry"],
                now=now + timedelta(seconds=1),
                sleep_fn=sleeps.append,
            )
        assert caught.value is perm_exc
        assert failed_dsts == [expected_dst]
        assert sleeps == []


def test_state_write_custom_retry_delays_and_sleep_injection(
    stage4_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Injected `write_retry_delays_sec` and `sleep_fn` drive `touch_state` & `publish_transition`."""
    dirs = stage4_dirs
    alias = "w-inject"
    self_id = "11111111-1111-4111-8111-111111111104"
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)

    publish_transition(
        alias,
        self_id,
        "Reception",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        now=now,
    )

    orig_replace = os.replace
    failed_dsts: list[Path] = []
    sleeps: list[float] = []

    def _fail_twice(src: Any, dst: Any) -> None:
        dst_p = Path(dst)
        if dst_p.parent == dirs["states"] and len(failed_dsts) < 2:
            failed_dsts.append(dst_p)
            raise _make_oserror("busy", err_no=getattr(errno, "EBUSY", 16), win_err=33)
        orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", _fail_twice)
    res = touch_state(
        alias,
        self_id,
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        now=now + timedelta(seconds=1),
        write_retry_delays_sec=(0.0, 0.25),
        sleep_fn=sleeps.append,
    )
    assert res == {"alias": alias, "state": "Reception"}
    assert failed_dsts == [dirs["states"] / f"{alias}.json"] * 2
    assert sleeps == [0.0, 0.25]


# ---------------------------------------------------------------------------
# P2 Read Retry (`_parse_and_classify`)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("failures_before_ok", [1, 2])
def test_state_read_retries_transient_oserror_and_succeeds(
    stage4_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    failures_before_ok: int,
) -> None:
    """1..2 transient OSErrors on `read_bytes` retry with (0.01, 0.03) delays and return actual kind."""
    dirs = stage4_dirs
    alias = f"r-retry-{failures_before_ok}"
    self_id = "22222222-2222-4222-8222-222222222201"
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)

    publish_transition(
        alias,
        self_id,
        "Reception",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        now=now,
    )

    orig_read_bytes = Path.read_bytes
    target_path = (dirs["states"] / f"{alias}.json").resolve()
    reads = 0
    sleeps: list[float] = []

    def _flaky_read(self_p: Path) -> bytes:
        nonlocal reads
        if self_p.resolve(strict=False) == target_path:
            reads += 1
            if reads <= failures_before_ok:
                raise _make_oserror("lock violation", err_no=None, win_err=32)
        return orig_read_bytes(self_p)

    monkeypatch.setattr(Path, "read_bytes", _flaky_read)
    monkeypatch.setattr(time, "sleep", lambda sec: sleeps.append(sec))

    peer = read_peer_state(alias, state_dir=dirs["states"], now=now)
    assert peer["kind"] == "reception"
    assert reads == failures_before_ok + 1
    assert sleeps == list(DEFAULT_STATE_READ_RETRY_DELAYS_SEC[:failures_before_ok])


def test_state_read_exhausted_returns_unknown_and_json_or_missing_skips_retry(
    stage4_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exhausted transient read errors return `unknown`; JSON/UTF-8/missing never retry."""
    dirs = stage4_dirs
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)

    # 1. Exhausted retries (3 failures -> unknown after 2 delays)
    alias = "r-exhaust"
    self_id = "22222222-2222-4222-8222-222222222202"
    publish_transition(
        alias, self_id, "Idle", state_dir=dirs["states"], registry_dir=dirs["registry"], now=now
    )
    target_path = (dirs["states"] / f"{alias}.json").resolve()
    reads = 0
    sleeps: list[float] = []

    def _always_denied(self_p: Path) -> bytes:
        nonlocal reads
        if self_p.resolve(strict=False) == target_path:
            reads += 1
            raise PermissionError(13, "denied")
        return Path.read_bytes(self_p)

    monkeypatch.setattr(Path, "read_bytes", _always_denied)
    peer = read_peer_state(
        alias, state_dir=dirs["states"], now=now, sleep_fn=sleeps.append
    )
    assert peer == {"kind": "unknown", "age_sec": None}
    assert reads == 3
    assert sleeps == list(DEFAULT_STATE_READ_RETRY_DELAYS_SEC)
    monkeypatch.undo()

    # 2. Corrupt JSON / invalid UTF-8 / missing file -> 0 retries
    for bad_alias, payload_bytes in [
        ("r-bad-json", b"{corrupt"),
        ("r-bad-utf8", b"\xff\xfe"),
    ]:
        bad_file = (dirs["states"] / f"{bad_alias}.json").resolve()
        bad_file.write_bytes(payload_bytes)
        bad_reads = 0
        bad_sleeps: list[float] = []
        orig_rb = Path.read_bytes

        def _spy_rb(self_p: Path, *, _target: Path = bad_file, _orig: Any = orig_rb) -> bytes:
            nonlocal bad_reads
            if self_p.resolve(strict=False) == _target:
                bad_reads += 1
            return _orig(self_p)

        monkeypatch.setattr(Path, "read_bytes", _spy_rb)
        assert read_peer_state(
            bad_alias, state_dir=dirs["states"], now=now, sleep_fn=bad_sleeps.append
        ) == {"kind": "unknown", "age_sec": None}
        assert bad_reads == 1
        assert bad_sleeps == []
        monkeypatch.undo()

    missing_sleeps: list[float] = []
    assert read_peer_state(
        "r-missing", state_dir=dirs["states"], now=now, sleep_fn=missing_sleeps.append
    ) == {"kind": "unknown", "age_sec": None}
    assert missing_sleeps == []


# ---------------------------------------------------------------------------
# P3 Future `updated_at` skew guard & NO_LEASE_STATES (Hold / Idle) immunity
# ---------------------------------------------------------------------------


def _write_raw_state(
    state_dir: Path,
    alias: str,
    *,
    state: str,
    updated_at: datetime,
    lease_ttl_sec: float | None,
    resume_to: str | None = None,
) -> None:
    (state_dir / f"{alias}.json").write_text(
        json.dumps(
            {
                "version": 1,
                "alias": alias,
                "state": state,
                "updated_at": updated_at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "lease_ttl_sec": lease_ttl_sec,
                "resume_to": resume_to,
            }
        ),
        encoding="utf-8",
    )


def test_future_updated_at_boundary_and_hold_idle_immunity(
    stage4_dirs: dict[str, Path],
) -> None:
    """Exactly +5.0s future updated_at stays valid; +5.1s becomes expired only for leased states."""
    dirs = stage4_dirs
    assert DEFAULT_MAX_FUTURE_SKEW_SEC == 5.0
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)

    # Boundary 5.0s vs 5.1s on leased states (Run and Rewrite)
    for st_name, ttl, expected_kind in [
        ("Run", 600.0, "run"),
        ("Rewrite", 10.0, "rewrite"),
    ]:
        ok_alias = f"skew-ok-{st_name.lower()}"
        _write_raw_state(
            dirs["states"],
            ok_alias,
            state=st_name,
            updated_at=now + timedelta(seconds=5.0),
            lease_ttl_sec=ttl,
        )
        assert read_peer_state(ok_alias, state_dir=dirs["states"], now=now) == {
            "kind": expected_kind,
            "age_sec": 0,
        }

        bad_alias = f"skew-over-{st_name.lower()}"
        _write_raw_state(
            dirs["states"],
            bad_alias,
            state=st_name,
            updated_at=now + timedelta(seconds=5.1),
            lease_ttl_sec=ttl,
        )
        assert read_peer_state(bad_alias, state_dir=dirs["states"], now=now) == {
            "kind": "expired",
            "age_sec": 0,
        }

    # Hold and Idle (NO_LEASE_STATES) are immune to future updated_at -> Hold cannot escape via S3!
    self_id = "33333333-3333-4333-8333-333333333301"
    for alias, st_name, res_to, expected_kind in [
        ("skew-idle", "Idle", None, "idle"),
        ("skew-hold", "Hold", "Run", "hold"),
    ]:
        _write_raw_state(
            dirs["states"],
            alias,
            state=st_name,
            updated_at=now + timedelta(hours=1),
            lease_ttl_sec=None,
            resume_to=res_to,
        )
        assert read_peer_state(alias, state_dir=dirs["states"], now=now)["kind"] == expected_kind

    with pytest.raises(StateProtocolError) as exc_info:
        publish_transition(
            "skew-hold",
            self_id,
            "Idle",
            state_dir=dirs["states"],
            registry_dir=dirs["registry"],
            brain_dir=dirs["brain"],
            unread_counter=lambda _s, _b: 0,
            now=now,
        )
    assert exc_info.value.error_type == "invalid_transition"
    assert read_peer_state("skew-hold", state_dir=dirs["states"], now=now)["kind"] == "hold"

    # Leased Run with >5s future timestamp relative to wall-clock classifies as expired via run_op.run_state(get)
    wall_future = datetime.now(timezone.utc) + timedelta(hours=1)
    _write_raw_state(
        dirs["states"],
        "skew-wall-run",
        state="Run",
        updated_at=wall_future,
        lease_ttl_sec=600.0,
    )
    _write_raw_state(
        dirs["states"],
        "skew-wall-hold",
        state="Hold",
        updated_at=wall_future,
        lease_ttl_sec=None,
        resume_to="Run",
    )
    out_get = run_op.run_state(
        {"action": "state", "op": "get", "aliases": ["skew-wall-run", "skew-wall-hold"]},
        state_dir=dirs["states"],
    )
    assert out_get["ok"] is True
    assert [r["kind"] for r in out_get["results"]] == ["expired", "hold"]


# ---------------------------------------------------------------------------
# Fail-closed parse regression tests (deep recursion, huge int, NUL, BOM, empty)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case_name", "raw_bytes"),
    [
        ("deeply-nested-json", b"[" * 200000 + b"]" * 200000),
        ("huge-int-version", b'{"version": ' + b"9" * 200000 + b"}"),
        ("nul-and-invalid-utf8", b'{"version": 1}\x00\xff'),
        ("bom-only", b"\xef\xbb\xbf"),
        ("empty-file", b""),
    ],
)
def test_state_parse_fail_closed_on_malformed_or_hostile_bytes(
    stage4_dirs: dict[str, Path],
    case_name: str,
    raw_bytes: bytes,
) -> None:
    """Hostile/corrupt state payloads fail closed to `unknown` without leaking parser errors."""
    dirs = stage4_dirs
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
    self_id = "44444444-4444-4444-8444-444444444401"
    alias = f"bad-{case_name}"
    state_file = dirs["states"] / f"{alias}.json"
    state_file.write_bytes(raw_bytes)

    sleeps: list[float] = []
    peer = read_peer_state(
        alias, state_dir=dirs["states"], now=now, sleep_fn=sleeps.append
    )
    assert peer == {"kind": "unknown", "age_sec": None}
    assert sleeps == []

    # Non-bootstrap transition rejects fail-closed without crashing or overwriting
    with pytest.raises(StateProtocolError) as exc_info:
        publish_transition(
            alias,
            self_id,
            "Run",
            state_dir=dirs["states"],
            registry_dir=dirs["registry"],
            now=now,
            sleep_fn=sleeps.append,
        )
    assert exc_info.value.error_type == "invalid_transition"
    assert state_file.read_bytes() == raw_bytes

    # Bootstrap transition recovers cleanly into Idle
    res = publish_transition(
        alias,
        self_id,
        "Idle",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        brain_dir=dirs["brain"],
        unread_counter=lambda _s, _b: 0,
        now=now,
        sleep_fn=sleeps.append,
    )
    assert res == {"alias": alias, "state": "Idle"}
    assert read_peer_state(alias, state_dir=dirs["states"], now=now)["kind"] == "idle"
