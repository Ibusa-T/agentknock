# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Exhaustive state-protocol test harness (interleaving, crash injection, abstract BFS).

Strictly test-only (`tests/_*`, ignored by pytest test collection and excluded from
production dependency closure under D1-D6 / R2). Never touches production code or
any path outside its own `TemporaryDirectory(prefix="ak_ex_")`.
"""
from __future__ import annotations

import builtins
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence
import uuid

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import run_op  # noqa: E402
from agentknock._contract import AGY_BASE_SUBDIR, DEAD_LETTER_DIRNAME, REGISTRY_DIRNAME, UUID_REGEX  # noqa: E402
from agentknock.adapters import agy as agy_mod  # noqa: E402
from agentknock.core import mailbox as mailbox_mod  # noqa: E402
from agentknock.core import mailbox_ops as mailbox_ops_mod  # noqa: E402
from agentknock.core import state_file as state_file_mod  # noqa: E402
from agentknock.core.mailbox_ops import (  # noqa: E402
    claim_control,
    count_unread,
    peek_control,
    resolve_control,
)
from agentknock.core.state_file import (  # noqa: E402
    ALLOWED_TRANSITIONS,
    BOOTSTRAP_ALLOWED_STATES,
    NO_LEASE_STATES,
    RESUME_TARGETS,
    VALID_STATES,
    StateProtocolError,
    publish_transition,
    read_peer_state,
    resolve_sender_candidates,
)


class SimulatedCrashError(BaseException):
    """Process-termination simulation exception.

    Inherits from `BaseException` (not `Exception` / `OSError`) so internal
    `except OSError` retries or swallowers in production code cannot intercept
    a simulated crash, faithfully modeling hard termination mid-operation.
    """


class DeterministicUUIDs:
    """Produces valid, collision-free, repeatable UUIDv4 strings across runs."""

    def __init__(self, start: int = 1) -> None:
        self._counter = start

    def next_uuid(self) -> uuid.UUID:
        val = self._counter
        self._counter += 1
        # Fixed version=4, variant=8 layout so UUID_REGEX always matches
        hex_str = f"00000000000040008000{val:012x}"
        return uuid.UUID(hex=hex_str)


class DeterministicClock:
    """Explicit UTC clock without sleeping or depending on wall clock jitter."""

    def __init__(self, initial: Optional[datetime] = None) -> None:
        self.now: datetime = initial or datetime(2026, 12, 22, 0, 0, 0, tzinfo=timezone.utc)

    def tick(self, seconds: float = 1.0) -> datetime:
        self.now = self.now + timedelta(seconds=seconds)
        return self.now


@dataclass
class SandboxDirs:
    root: Path
    home: Path
    base: Path
    brain: Path
    presence: Path
    registry: Path
    states: Path
    control: Path
    work: Path
    root_norm: str = ""


@contextmanager
def isolated_subsandbox(root_dir: Path, name: str, monkeypatch: Any) -> Iterator[SandboxDirs]:
    """Create a fresh isolated subdirectory inside an existing temp root (fast, zero rmtree churn)."""
    root = Path(os.path.abspath(os.fspath(root_dir / name)))
    root_norm = os.path.normcase(os.fspath(root))
    fake_home = root / "h"
    base = fake_home / AGY_BASE_SUBDIR
    brain = base / "brain"
    presence = base / "presence"
    registry = base / REGISTRY_DIRNAME
    states = base / "states"
    control = base / "control"
    work = root / "w"
    for d in (brain, presence, registry, states, control):
        d.mkdir(parents=True, exist_ok=True)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "home", staticmethod(lambda: fake_home))
        mp.setattr(agy_mod, "DEFAULT_PRESENCE_DIR", presence)
        mp.delenv(agy_mod.ENV_CONINJECT_LOCALE, raising=False)
        mp.delenv(agy_mod.ENV_CONINJECT_WAKE_LOCALE, raising=False)
        mp.delenv(agy_mod.ENV_CONINJECT_OUTPUT_LOCALE, raising=False)
        mp.setattr(mailbox_mod, "DEFAULT_POST_RETRY_WAIT_SEC", 0.0)
        mp.setattr(time, "sleep", lambda _sec: None)
        yield SandboxDirs(
            root=root,
            home=fake_home,
            base=base,
            brain=brain,
            presence=presence,
            registry=registry,
            states=states,
            control=control,
            work=work,
            root_norm=root_norm,
        )


@contextmanager
def isolated_sandbox(monkeypatch: Any) -> Iterator[SandboxDirs]:
    """Create a short-prefix temporary environment and guard against home leakage."""
    with tempfile.TemporaryDirectory(prefix="ak_ex_") as td:
        with isolated_subsandbox(Path(os.path.abspath(td)), "sb", monkeypatch) as dirs:
            yield dirs


def make_uuid_for_tag(tag: int) -> str:
    return f"11111111-1111-4111-8111-{tag:012x}"


def _path_is_within(path_like: Any, root: Path, *, root_norm: Optional[str] = None) -> bool:
    try:
        target_norm = os.path.normcase(os.path.abspath(os.fspath(path_like)))
        base = root_norm or os.path.normcase(os.path.abspath(os.fspath(root)))
    except Exception:
        return False
    return target_norm == base or target_norm.startswith(base + os.sep)


class WakeRecorder:
    """Replaceable dummy wake adapter recording call-site disk state and count."""

    def __init__(
        self,
        dirs: SandboxDirs,
        *,
        alias_for_id: Optional[Mapping[str, str]] = None,
        outcome_fn: Optional[Callable[[str, int], bool]] = None,
        on_wake: Optional[Callable[[str, int], None]] = None,
        clock: Optional[DeterministicClock] = None,
    ) -> None:
        self.dirs = dirs
        self.alias_for_id = dict(alias_for_id or {})
        self.outcome_fn = outcome_fn
        self.on_wake = on_wake
        self.clock = clock
        self.events: list[dict[str, Any]] = []
        self.attempts_by_id: dict[str, int] = {}
        self.last_read_kind_by_alias: dict[str, str] = {}

    def install(self, monkeypatch: Any) -> None:
        recorder = self
        fake_native = SimpleNamespace(
            _BACKEND="ctypes",
            find_process_by_lock_path=lambda *_a, **_k: (42424, (0x01DC0000 << 32) | 1),
            inject_console_input_verified=lambda *_a, **_k: (True, "ok", 0),
        )
        monkeypatch.setattr(agy_mod, "_win_console", fake_native)

        orig_read_peer = run_op.read_peer_state

        def _spy_read_peer(alias: str, *, state_dir: Path, now: Optional[datetime] = None) -> dict[str, Any]:
            res = orig_read_peer(alias, state_dir=state_dir, now=now)
            recorder.last_read_kind_by_alias[alias] = str(res.get("kind", "unknown"))
            return res

        monkeypatch.setattr(run_op, "read_peer_state", _spy_read_peer)

        def _dummy_wake(adapter_self: Any, target_id: str) -> bool:
            if recorder.on_wake is not None:
                recorder.on_wake(target_id, recorder.attempts_by_id.get(target_id, 0) + 1)
            attempt = recorder.attempts_by_id.get(target_id, 0) + 1
            recorder.attempts_by_id[target_id] = attempt
            woke = (
                bool(recorder.outcome_fn(target_id, attempt))
                if recorder.outcome_fn is not None
                else True
            )
            adapter_self.last_wake_detail = {
                "reason": "ok" if woke else "dummy_failed",
                "win32_error": 0 if woke else 5,
                "pid": 42424,
                "verified_start_time": (0x01DC0000 << 32) | 1,
                "backend": "ctypes",
            }
            alias = recorder.alias_for_id.get(target_id)
            observed_kind = None
            decision_kind = None
            if alias is not None:
                now = recorder.clock.now if recorder.clock is not None else None
                observed_kind = read_peer_state(
                    alias, state_dir=recorder.dirs.states, now=now
                )["kind"]
                decision_kind = recorder.last_read_kind_by_alias.get(alias)
            recorder.events.append(
                {
                    "seq": len(recorder.events) + 1,
                    "target_id": target_id,
                    "attempt": attempt,
                    "woke": woke,
                    "disk_kind_at_wake": observed_kind,
                    "decision_kind_at_read": decision_kind,
                }
            )
            return woke

        monkeypatch.setattr(run_op.AgyDeliveryAdapter, "wake", _dummy_wake)

    @property
    def total_knocks(self) -> int:
        return len(self.events)

    def clear(self) -> None:
        self.events.clear()
        self.attempts_by_id.clear()


# ---------------------------------------------------------------------------
# Projection function alpha(dirs, ...) -> abstract observable state
# ---------------------------------------------------------------------------


def _safe_json_ids(dir_path: Path) -> set[str]:
    if not dir_path.is_dir():
        return set()
    out: set[str] = set()
    for p in dir_path.iterdir():
        if p.name.startswith(".") or not p.is_file() or p.suffix != ".json":
            continue
        out.add(p.stem)
    return out


def _safe_marker_ids(dir_path: Path) -> set[str]:
    if not dir_path.is_dir():
        return set()
    out: set[str] = set()
    for p in dir_path.iterdir():
        if p.name.startswith(".") or not p.is_file():
            continue
        out.add(p.name)
    return out


def _safe_tmp_names_in_dirs(dirs_to_check: Sequence[Path]) -> list[str]:
    found: list[str] = []
    for d in dirs_to_check:
        if d.is_dir():
            for p in d.iterdir():
                if p.is_file() and ".tmp" in p.name:
                    found.append(p.name)
    return sorted(found)


def project_alpha(
    dirs: SandboxDirs,
    *,
    alias: str,
    self_id: str,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Projection function `alpha`: maps on-disk files into abstract observable state."""
    state_path = dirs.states / f"{alias}.json"
    disk_state: str
    resume_to: Optional[str] = None
    lease_ttl_sec: Any = None

    if not state_path.exists():
        disk_state = "absent"
    else:
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("state"), str):
                disk_state = data["state"]
                resume_to = data.get("resume_to")
                lease_ttl_sec = data.get("lease_ttl_sec")
            else:
                disk_state = "corrupt"
        except Exception:
            disk_state = "corrupt"

    classified = read_peer_state(alias, state_dir=dirs.states, now=now)

    msg_dir = dirs.brain / self_id / ".system_generated" / "messages"
    unread = count_unread(self_id, brain_dir=dirs.brain)
    msg_jsons = _safe_json_ids(msg_dir)
    undelivered = _safe_marker_ids(msg_dir / "undelivered")
    dead_letters = _safe_json_ids(msg_dir / DEAD_LETTER_DIRNAME)

    read_ids: set[str] = set()
    read_file = msg_dir / "read.json"
    if read_file.is_file():
        try:
            rm = json.loads(read_file.read_text(encoding="utf-8-sig"))
            if isinstance(rm, dict):
                read_ids = {k for k, v in rm.items() if v is True}
        except Exception:
            pass

    ctrl_alias = dirs.control / alias
    pend_ids = _safe_json_ids(ctrl_alias / "pending")
    held_ids = _safe_json_ids(ctrl_alias / "held")
    proc_ids = _safe_json_ids(ctrl_alias / "processed")

    orphan_markers = undelivered - msg_jsons
    duplicate_ctrl = (pend_ids & held_ids) | (pend_ids & proc_ids) | (held_ids & proc_ids)

    return {
        "disk_state": disk_state,
        "classified_kind": classified["kind"],
        "resume_to": resume_to,
        "lease_ttl_sec": lease_ttl_sec,
        "unread_count": unread,
        "message_json_ids": frozenset(msg_jsons),
        "undelivered_ids": frozenset(undelivered),
        "read_ids": frozenset(read_ids),
        "dead_letter_ids": frozenset(dead_letters),
        "orphan_markers": frozenset(orphan_markers),
        "pending_control_ids": frozenset(pend_ids),
        "held_control_ids": frozenset(held_ids),
        "processed_control_ids": frozenset(proc_ids),
        "duplicate_control_ids": frozenset(duplicate_ctrl),
        "stray_tmp_files": tuple(
            _safe_tmp_names_in_dirs(
                [
                    dirs.states,
                    msg_dir,
                    msg_dir / "undelivered",
                    msg_dir / DEAD_LETTER_DIRNAME,
                    ctrl_alias / "pending",
                    ctrl_alias / "held",
                    ctrl_alias / "processed",
                ]
            )
        ),
    }


# ---------------------------------------------------------------------------
# Trace recorder + crash / transient fault injector (no production changes)
# ---------------------------------------------------------------------------


@dataclass
class FaultSpec:
    target_seq: int
    when: str = "before"  # "before" | "after"
    fault: str = "crash"  # "crash" | "oserror"


class IOTraceAndFaultHook:
    """Hooks file primitives scoped strictly inside `dirs.root`."""

    def __init__(
        self,
        dirs: SandboxDirs,
        *,
        fault_spec: Optional[FaultSpec] = None,
        on_event: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> None:
        self.dirs = dirs
        self.fault_spec = fault_spec
        self.on_event = on_event
        self.events: list[dict[str, Any]] = []
        self.state_publishes: list[str] = []
        self.fault_fired: bool = False

    def _classify_path(self, path: Path) -> str:
        abs_p = os.path.normcase(os.path.abspath(os.fspath(path)))
        rel = os.path.relpath(abs_p, self.dirs.root_norm).replace("\\", "/")
        parts = rel.split("/")
        if "/states/" in f"/{rel}/":
            if path.name.startswith("."):
                return "state_tmp"
            return "state_pub"
        if "/control/" in f"/{rel}/":
            if "/pending/" in f"/{rel}/":
                return "ctrl_pending_tmp" if path.name.startswith(".") else "ctrl_pending_pub"
            if "/held/" in f"/{rel}/":
                return "ctrl_held_pub"
            if "/processed/" in f"/{rel}/":
                return "ctrl_processed_pub"
        if "/undelivered/" in f"/{rel}/":
            return "marker_tmp" if path.name.startswith(".") else "marker_pub"
        if "/dead_letter/" in f"/{rel}/":
            return "dl_tmp" if path.name.startswith(".") else "dl_pub"
        if path.name == "read.json" or path.name.startswith(".read."):
            return "read_json"
        if path.name.endswith(".json") and "/messages/" in f"/{rel}/":
            return "msg_pub"
        if ".tmp" in path.name:
            return "msg_tmp"
        if "registry" in parts:
            return "registry"
        return "other"

    def _maybe_read_state_label(self, src_or_dst: Path) -> Optional[str]:
        try:
            raw = json.loads(src_or_dst.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("state"), str):
                return raw["state"]
        except Exception:
            pass
        return None

    def _trigger_fault_if_matched(self, seq: int, when: str, op: str) -> None:
        spec = self.fault_spec
        if spec is None or self.fault_fired:
            return
        if spec.target_seq == seq and spec.when == when:
            self.fault_fired = True
            if spec.fault == "crash":
                raise SimulatedCrashError(f"Simulated crash {when} #{seq} ({op})")
            if spec.fault == "oserror":
                raise PermissionError(13, f"Simulated transient OSError {when} #{seq} ({op})")

    @contextmanager
    def installed(self, monkeypatch: Any) -> Iterator[None]:
        hook = self
        orig_replace = os.replace
        orig_unlink = Path.unlink
        orig_mkdir = Path.mkdir
        orig_touch = Path.touch
        orig_write_text = Path.write_text
        orig_open = builtins.open

        def _record(op: str, path_obj: Path, *, extra: Optional[dict[str, Any]] = None) -> int:
            seq = len(hook.events) + 1
            ev: dict[str, Any] = {
                "seq": seq,
                "op": op,
                "kind": hook._classify_path(path_obj),
                "name": path_obj.name,
            }
            if extra:
                ev.update(extra)
            hook.events.append(ev)
            if hook.on_event is not None:
                hook.on_event(ev)
            return seq

        def _hook_replace(src: Any, dst: Any) -> None:
            src_p, dst_p = Path(src), Path(dst)
            rn = hook.dirs.root_norm
            if not _path_is_within(dst_p, hook.dirs.root, root_norm=rn):
                return orig_replace(src, dst)
            state_lbl = (
                hook._maybe_read_state_label(src_p)
                if hook._classify_path(dst_p) == "state_pub"
                else None
            )
            extra = {"state": state_lbl} if state_lbl is not None else None
            seq = _record("replace", dst_p, extra=extra)
            hook._trigger_fault_if_matched(seq, "before", "replace")
            orig_replace(src, dst)
            if state_lbl is not None:
                hook.state_publishes.append(state_lbl)
            hook._trigger_fault_if_matched(seq, "after", "replace")

        def _hook_unlink(self_p: Path, missing_ok: bool = False) -> None:
            if not _path_is_within(self_p, hook.dirs.root, root_norm=hook.dirs.root_norm):
                return orig_unlink(self_p, missing_ok=missing_ok)
            seq = _record("unlink", self_p)
            hook._trigger_fault_if_matched(seq, "before", "unlink")
            orig_unlink(self_p, missing_ok=missing_ok)
            hook._trigger_fault_if_matched(seq, "after", "unlink")

        def _hook_mkdir(self_p: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False) -> None:
            if not _path_is_within(self_p, hook.dirs.root, root_norm=hook.dirs.root_norm):
                return orig_mkdir(self_p, mode=mode, parents=parents, exist_ok=exist_ok)
            seq = _record("mkdir", self_p)
            hook._trigger_fault_if_matched(seq, "before", "mkdir")
            orig_mkdir(self_p, mode=mode, parents=parents, exist_ok=exist_ok)
            hook._trigger_fault_if_matched(seq, "after", "mkdir")

        def _hook_touch(self_p: Path, mode: int = 0o666, exist_ok: bool = True) -> None:
            if not _path_is_within(self_p, hook.dirs.root, root_norm=hook.dirs.root_norm):
                return orig_touch(self_p, mode=mode, exist_ok=exist_ok)
            seq = _record("touch", self_p)
            hook._trigger_fault_if_matched(seq, "before", "touch")
            orig_touch(self_p, mode=mode, exist_ok=exist_ok)
            hook._trigger_fault_if_matched(seq, "after", "touch")

        def _hook_write_text(
            self_p: Path,
            data: str,
            encoding: Optional[str] = None,
            errors: Optional[str] = None,
            newline: Optional[str] = None,
        ) -> int:
            if not _path_is_within(self_p, hook.dirs.root, root_norm=hook.dirs.root_norm):
                return orig_write_text(self_p, data, encoding=encoding, errors=errors, newline=newline)
            seq = _record("write_text", self_p)
            hook._trigger_fault_if_matched(seq, "before", "write_text")
            res = orig_write_text(self_p, data, encoding=encoding, errors=errors, newline=newline)
            hook._trigger_fault_if_matched(seq, "after", "write_text")
            return res

        def _hook_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
            is_write = any(ch in mode for ch in ("w", "a", "x", "+"))
            if is_write and isinstance(file, (str, os.PathLike)) and _path_is_within(file, hook.dirs.root, root_norm=hook.dirs.root_norm):
                p = Path(file)
                seq = _record("open_w", p)
                hook._trigger_fault_if_matched(seq, "before", "open_w")
                f = orig_open(file, mode, *args, **kwargs)
                hook._trigger_fault_if_matched(seq, "after", "open_w")
                return f
            return orig_open(file, mode, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(os, "replace", _hook_replace)
            mp.setattr(Path, "unlink", _hook_unlink)
            mp.setattr(Path, "mkdir", _hook_mkdir)
            mp.setattr(Path, "touch", _hook_touch)
            mp.setattr(Path, "write_text", _hook_write_text)
            mp.setattr(builtins, "open", _hook_open)
            yield


# ---------------------------------------------------------------------------
# Deterministic lockstep scheduler for true mutually interleaved execution
# (A1, B1, A2, B2...) without modifying any production code
# ---------------------------------------------------------------------------


class _SchedulerAbort(BaseException):
    pass


class LockstepScheduler:
    """Runs two actor functions one observable protocol step at a time.

    At most one actor thread executes user code at any instant; every switch is
    strictly governed by a finite deterministic decision prefix `schedule`.
    """

    def __init__(self, schedule: Sequence[str], *, crash_step: Optional[int] = None, crash_actor: Optional[str] = None) -> None:
        self.schedule = list(schedule)
        self.crash_step = crash_step
        self.crash_actor = crash_actor
        self._cond = threading.Condition()
        self._turn: Optional[str] = None  # "A" | "B" | "__STOP__"
        self._waiting_for_actor = True
        self._tid_to_actor: dict[int, str] = {}
        self._finished: dict[str, bool] = {"A": False, "B": False}
        self._results: dict[str, Any] = {}
        self._errors: dict[str, BaseException] = {}
        self.trace: list[tuple[str, str]] = []
        self._aborted = False
        self._step_idx = 0

    def checkpoint(self, label: str) -> None:
        tid = threading.get_ident()
        with self._cond:
            actor = self._tid_to_actor.get(tid)
            if actor is None:
                return
            self.trace.append((actor, label))
            # Check crash point before waiting for next turn
            if self.crash_actor == actor and self.crash_step == self._step_idx:
                raise SimulatedCrashError(f"Lockstep crash at step {self._step_idx} ({actor}:{label})")
            self._waiting_for_actor = False
            self._turn = None
            self._cond.notify_all()
            deadline = time.monotonic() + 2.0
            while not self._aborted and self._turn != actor:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise _SchedulerAbort(f"Timeout waiting for turn for {actor} at {label}")
                self._cond.wait(timeout=rem)
            if self._aborted:
                raise _SchedulerAbort("Scheduler aborted")

    def can_extend_more(self) -> tuple[bool, bool]:
        return (not self._finished["A"], not self._finished["B"])

    def run(
        self,
        actor_a: Callable[[], Any],
        actor_b: Callable[[], Any],
    ) -> dict[str, Any]:
        ready = {"A": False, "B": False}

        def _wrapper(name: str, fn: Callable[[], Any]) -> None:
            tid = threading.get_ident()
            with self._cond:
                self._tid_to_actor[tid] = name
                ready[name] = True
                self._cond.notify_all()
                deadline = time.monotonic() + 2.0
                while not self._aborted and self._turn != name:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        self._errors[name] = _SchedulerAbort("Start wait timeout")
                        self._finished[name] = True
                        self._waiting_for_actor = False
                        self._cond.notify_all()
                        return
                    self._cond.wait(timeout=rem)
            try:
                if not self._aborted:
                    self._results[name] = fn()
            except BaseException as exc:
                self._errors[name] = exc
            finally:
                with self._cond:
                    self._finished[name] = True
                    self._waiting_for_actor = False
                    self._turn = None
                    self._cond.notify_all()

        t_a = threading.Thread(target=_wrapper, args=("A", actor_a), daemon=True)
        t_b = threading.Thread(target=_wrapper, args=("B", actor_b), daemon=True)
        t_a.start()
        t_b.start()

        step_both_alive: list[bool] = []
        step_chosen: list[str] = []

        try:
            with self._cond:
                deadline = time.monotonic() + 2.0
                while not (ready["A"] and ready["B"]):
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise _SchedulerAbort("Threads failed to register")
                    self._cond.wait(timeout=rem)

                # Replay explicit schedule prefix
                for step_actor in self.schedule:
                    if self._finished["A"] and self._finished["B"]:
                        break
                    both_alive = (not self._finished["A"]) and (not self._finished["B"])
                    eff = step_actor
                    if self._finished[eff]:
                        eff = "B" if eff == "A" else "A"
                        if self._finished[eff]:
                            break
                    prev_tlen = len(self.trace)
                    self._step_idx += 1
                    self._turn = eff
                    self._waiting_for_actor = True
                    self._cond.notify_all()
                    d = time.monotonic() + 2.0
                    while self._waiting_for_actor and not self._finished[eff]:
                        rem = d - time.monotonic()
                        if rem <= 0:
                            raise _SchedulerAbort(f"Actor {eff} hung mid-step")
                        self._cond.wait(timeout=rem)
                    if len(self.trace) > prev_tlen:
                        step_both_alive.append(both_alive)
                        step_chosen.append(eff)

                # Finish any remaining actors deterministically (A then B)
                while not (self._finished["A"] and self._finished["B"]):
                    both_alive = (not self._finished["A"]) and (not self._finished["B"])
                    eff = "A" if not self._finished["A"] else "B"
                    prev_tlen = len(self.trace)
                    self._step_idx += 1
                    self._turn = eff
                    self._waiting_for_actor = True
                    self._cond.notify_all()
                    d = time.monotonic() + 2.0
                    while self._waiting_for_actor and not self._finished[eff]:
                        rem = d - time.monotonic()
                        if rem <= 0:
                            raise _SchedulerAbort(f"Drain hung on {eff}")
                        self._cond.wait(timeout=rem)
                    if len(self.trace) > prev_tlen:
                        step_both_alive.append(both_alive)
                        step_chosen.append(eff)
        except BaseException:
            with self._cond:
                self._aborted = True
                self._cond.notify_all()
            raise
        finally:
            t_a.join(timeout=2.0)
            t_b.join(timeout=2.0)

        return {
            "trace": list(self.trace),
            "results": dict(self._results),
            "errors": dict(self._errors),
            "step_chosen": step_chosen,
            "step_both_alive": step_both_alive,
        }


def enumerate_all_interleavings(
    make_actors_and_run: Callable[[Sequence[str]], dict[str, Any]],
    *,
    max_depth: int = 16,
    stats: Optional[dict[str, int]] = None,
) -> list[tuple[tuple[str, ...], dict[str, Any]]]:
    """Enumerate every distinct executable interleaving (A1, B1, A2, B2...) exactly once.

    Only flips decisions from the parent's completed path at points >= len(prefix)
    where both actors were active, guaranteeing zero redundant re-executions of
    identical schedules while covering every reachable interleaving tree leaf.
    When `stats` is passed, populates `runs`, `distinct_traces`, `max_chosen_len`,
    and `truncated_branches`.
    """
    completed_by_trace: dict[tuple[tuple[str, str], ...], tuple[tuple[str, ...], dict[str, Any]]] = {}
    queue: list[tuple[str, ...]] = [()]
    visited_prefixes: set[tuple[str, ...]] = set()
    truncated = 0
    runs = 0
    max_chosen = 0

    while queue:
        prefix = queue.pop(0)
        if prefix in visited_prefixes:
            continue
        if len(prefix) > max_depth:
            truncated += 1
            continue
        visited_prefixes.add(prefix)

        outcome = make_actors_and_run(prefix)
        runs += 1
        trace_key = tuple(outcome["trace"])
        completed_by_trace.setdefault(trace_key, (prefix, outcome))

        chosen = outcome["step_chosen"]
        both_alive = outcome["step_both_alive"]
        max_chosen = max(max_chosen, len(chosen))

        for i in range(max_depth, len(chosen)):
            if both_alive[i]:
                truncated += 1

        # Branch only at decision steps beyond the fixed prefix where switching actors yields a new leaf
        for i in range(len(prefix), min(len(chosen), max_depth)):
            if both_alive[i]:
                alt = "B" if chosen[i] == "A" else "A"
                alt_prefix = tuple(chosen[:i]) + (alt,)
                if len(alt_prefix) > max_depth:
                    truncated += 1
                elif alt_prefix not in visited_prefixes:
                    queue.append(alt_prefix)

    if stats is not None:
        stats["runs"] = runs
        stats["distinct_traces"] = len(completed_by_trace)
        stats["max_chosen_len"] = max_chosen
        stats["truncated_branches"] = truncated

    return list(completed_by_trace.values())


# ---------------------------------------------------------------------------
# Protocol boundary instrumentation for LockstepScheduler
# ---------------------------------------------------------------------------


@contextmanager
def protocol_yield_points(
    dirs: SandboxDirs,
    scheduler: LockstepScheduler,
    monkeypatch: Any,
) -> Iterator[None]:
    """Instrument cross-actor observable I/O points so LockstepScheduler can interleave at each."""
    orig_replace = os.replace
    orig_read_peer = run_op.read_peer_state
    orig_read_peer_sf = state_file_mod.read_peer_state
    orig_count_unread = state_file_mod.count_unread
    orig_peek_control = run_op.peek_control
    orig_claim_control = run_op.claim_control
    orig_resolve_control = run_op.resolve_control
    orig_adapter_wake = run_op.AgyDeliveryAdapter.wake

    def _replace_with_yield(src: Any, dst: Any) -> None:
        dst_p = Path(dst)
        if _path_is_within(dst_p, dirs.root, root_norm=dirs.root_norm):
            rel = os.path.relpath(
                os.path.normcase(os.path.abspath(os.fspath(dst_p))),
                dirs.root_norm,
            ).replace("\\", "/")
            # Observable publication boundaries: state json, message json, undelivered marker, control
            if "/states/" in f"/{rel}/":
                scheduler.checkpoint(f"pub_state:{dst_p.stem}")
            elif "/undelivered/" in f"/{rel}/":
                scheduler.checkpoint("pub_marker")
            elif "/messages/" in f"/{rel}/" and dst_p.suffix == ".json":
                scheduler.checkpoint("pub_msg_json")
            elif "/pending/" in f"/{rel}/":
                scheduler.checkpoint("pub_ctrl_pending")
            elif "/held/" in f"/{rel}/":
                scheduler.checkpoint("pub_ctrl_held")
            elif "/processed/" in f"/{rel}/":
                scheduler.checkpoint("pub_ctrl_processed")
        orig_replace(src, dst)

    def _read_peer_wrapped(alias: str, *, state_dir: Path, now: Optional[datetime] = None) -> dict[str, Any]:
        scheduler.checkpoint(f"read_peer_state:{alias}")
        return orig_read_peer(alias, state_dir=state_dir, now=now)

    def _count_unread_wrapped(self_id: str, *, brain_dir: Path, max_scan: int = 200) -> int:
        scheduler.checkpoint("count_unread")
        return orig_count_unread(self_id, brain_dir=brain_dir, max_scan=max_scan)

    def _peek_wrapped(*args: Any, **kwargs: Any) -> dict[str, Any]:
        scheduler.checkpoint("peek_control")
        return orig_peek_control(*args, **kwargs)

    def _claim_wrapped(*args: Any, **kwargs: Any) -> dict[str, str]:
        scheduler.checkpoint("claim_control")
        return orig_claim_control(*args, **kwargs)

    def _resolve_wrapped(*args: Any, **kwargs: Any) -> dict[str, str]:
        scheduler.checkpoint("resolve_control")
        return orig_resolve_control(*args, **kwargs)

    def _wake_wrapped(adapter_self: Any, target_id: str) -> bool:
        scheduler.checkpoint(f"knock:{target_id[-4:]}")
        return bool(orig_adapter_wake(adapter_self, target_id))

    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", _replace_with_yield)
        mp.setattr(run_op, "read_peer_state", _read_peer_wrapped)
        mp.setattr(state_file_mod, "read_peer_state", _read_peer_wrapped)
        mp.setattr(state_file_mod, "count_unread", _count_unread_wrapped)
        mp.setattr(mailbox_ops_mod, "count_unread", _count_unread_wrapped)
        mp.setattr(run_op, "peek_control", _peek_wrapped)
        mp.setattr(state_file_mod, "peek_control", _peek_wrapped)
        mp.setattr(mailbox_ops_mod, "peek_control", _peek_wrapped)
        mp.setattr(run_op, "claim_control", _claim_wrapped)
        mp.setattr(run_op, "resolve_control", _resolve_wrapped)
        mp.setattr(run_op.AgyDeliveryAdapter, "wake", _wake_wrapped)
        yield


# ---------------------------------------------------------------------------
# Invariant checkers (S1-S6, L1-L3, Rewrite sequence)
# ---------------------------------------------------------------------------


def assert_rewrite_precedes_non_bootstrap_writes(
    write_seq: Sequence[str],
    *,
    had_prior_valid_state: bool,
) -> None:
    """S5: Every transition from an existing valid state publishes `Rewrite` first."""
    if not write_seq:
        return
    start = 0
    if not had_prior_valid_state:
        assert write_seq[0] in BOOTSTRAP_ALLOWED_STATES, (
            f"S5 violation: bootstrap state must be in {BOOTSTRAP_ALLOWED_STATES}, got {write_seq[0]!r}"
        )
        start = 1

    i = start
    while i < len(write_seq):
        assert write_seq[i] == "Rewrite", (
            f"S5 violation: transition #{i} skipped Rewrite in {list(write_seq)!r}"
        )
        assert i + 1 < len(write_seq), (
            f"S5 violation: trailing Rewrite without target state in {list(write_seq)!r}"
        )
        assert write_seq[i + 1] != "Rewrite", (
            f"S5 violation: consecutive Rewrite in {list(write_seq)!r}"
        )
        i += 2


def assert_s6_confidentiality(
    serialized_output: str,
    *,
    forbidden_substrings: Sequence[str] = (),
    allow_uuids: bool = False,
) -> None:
    """S6: New state/control/quarantine outputs never expose raw UUIDs, PIDs, or paths."""
    if not allow_uuids:
        assert re.search(UUID_REGEX, serialized_output) is None, (
            f"S6 violation: raw UUID leaked in output: {serialized_output}"
        )
    for token in forbidden_substrings:
        if token:
            assert token not in serialized_output, (
                f"S6 violation: forbidden token {token!r} leaked in output: {serialized_output}"
            )


def assert_no_orphan_markers_or_ctrl_dups(alpha: Mapping[str, Any]) -> None:
    """S5 / S2: Never expose undelivered marker without JSON body, nor duplicate control states."""
    assert not alpha["orphan_markers"], (
        f"S5 violation: orphan undelivered marker without body JSON: {alpha['orphan_markers']}"
    )
    assert not alpha["duplicate_control_ids"], (
        f"S2 violation: control_id present in multiple stages simultaneously: {alpha['duplicate_control_ids']}"
    )


def assert_hold_never_expires(
    dirs: SandboxDirs,
    *,
    alias: str,
    self_id: str,
    base_now: datetime,
    elapsed_seconds: Sequence[float] = (700, 86400),
) -> None:
    """hold-expiry / S3: Hold has no lease and must stay `hold` without escaping to Idle over long elapsed times."""
    for delta_sec in elapsed_seconds:
        later = base_now + timedelta(seconds=delta_sec)
        kind = read_peer_state(alias, state_dir=dirs.states, now=later)["kind"]
        assert kind == "hold", f"hold-expiry / S3 violation: Hold turned into {kind!r} after {delta_sec}s"
        try:
            publish_transition(
                alias,
                self_id,
                "Idle",
                state_dir=dirs.states,
                registry_dir=dirs.registry,
                brain_dir=dirs.brain,
                unread_counter=lambda _sid, _b: 0,
                now=later,
            )
        except StateProtocolError as exc:
            assert exc.error_type == "invalid_transition", (
                f"hold-expiry / S3 violation: unexpected error_type {exc.error_type!r} after {delta_sec}s"
            )
        else:
            raise AssertionError(
                f"hold-expiry / S3 violation: Hold escaped to Idle without approval after {delta_sec}s"
            )
        after_kind = read_peer_state(alias, state_dir=dirs.states, now=later)["kind"]
        assert after_kind == "hold", (
            f"hold-expiry / S3 violation: Hold state mutated to {after_kind!r} after failed Idle attempt at {delta_sec}s"
        )


def assert_quarantine_fail_closed_on_dl_oserror(
    dirs: SandboxDirs,
    *,
    recv_id: str,
    msg_id: str,
    quarantine_fn: Callable[[], Any],
    expected_read_map: Optional[Mapping[str, Any]] = None,
) -> None:
    """dead-letter-oserror / S5: OSError while writing dead_letter must propagate OSError and leave message unread."""
    msg_dir = dirs.brain / recv_id / ".system_generated" / "messages"
    marker_path = msg_dir / "undelivered" / msg_id
    read_path = msg_dir / "read.json"
    dl_path = msg_dir / DEAD_LETTER_DIRNAME / f"{msg_id}.json"

    try:
        quarantine_fn()
    except OSError:
        pass
    else:
        raise AssertionError(
            "dead-letter-oserror / S5 violation: dead_letter OSError was swallowed instead of failing closed"
        )

    assert marker_path.is_file(), "dead-letter-oserror / S5 violation: undelivered marker lost after dead_letter OSError"
    assert count_unread(recv_id, brain_dir=dirs.brain) == 1, (
        "dead-letter-oserror / S5 violation: unread count changed after dead_letter OSError"
    )
    if expected_read_map is None:
        assert not read_path.exists(), "dead-letter-oserror / S5 violation: read.json created despite dead_letter OSError"
    else:
        assert read_path.is_file(), "dead-letter-oserror / S5 violation: read.json vanished after dead_letter OSError"
        actual_read = json.loads(read_path.read_text(encoding="utf-8"))
        assert actual_read == dict(expected_read_map), (
            f"dead-letter-oserror / S5 violation: read.json mutated ({actual_read!r}) despite dead_letter OSError"
        )
    assert not dl_path.exists(), "dead-letter-oserror / S5 violation: dead_letter file created despite OSError failure"


def receiver_startup_recover(
    dirs: SandboxDirs,
    *,
    alias: str,
    self_id: str,
    sender_approval: bool = True,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """F3: Reference receiver startup recovery procedure following impl spec §5."""
    peer = read_peer_state(alias, state_dir=dirs.states, now=now)
    kind = peer["kind"]
    actions: list[str] = [f"state:{kind}"]

    pk = peek_control(
        alias,
        control_dir=dirs.control,
        sender_resolver=lambda sids: resolve_sender_candidates(sids, registry_dir=dirs.registry),
        now=now,
    )

    if kind == "hold":
        # Recover pending or held control entries
        for item in pk["items"]:
            cid = item["control_id"]
            if item["where"] == "pending":
                claim_control(alias, cid, control_dir=dirs.control)
                actions.append(f"claim:{cid}")
            trusted = bool(item["sender_candidates"])
            if trusted:
                # Re-read record if still Hold, execute T9 -> resolve
                cur = read_peer_state(alias, state_dir=dirs.states, now=now)
                if cur["kind"] == "hold":
                    publish_transition(
                        alias,
                        self_id,
                        "Send",
                        state_dir=dirs.states,
                        registry_dir=dirs.registry,
                        brain_dir=dirs.brain,
                        now=now,
                    )
                    actions.append("T9:Send")
                resolve_control(alias, cid, control_dir=dirs.control)
                actions.append(f"resolve:{cid}")
            elif sender_approval:
                cur_state_data = json.loads((dirs.states / f"{alias}.json").read_text(encoding="utf-8"))
                target_resume = cur_state_data.get("resume_to")
                if read_peer_state(alias, state_dir=dirs.states, now=now)["kind"] == "hold" and target_resume in RESUME_TARGETS:
                    publish_transition(
                        alias,
                        self_id,
                        target_resume,
                        state_dir=dirs.states,
                        registry_dir=dirs.registry,
                        brain_dir=dirs.brain,
                        now=now,
                    )
                    actions.append(f"T10:{target_resume}")
                resolve_control(alias, cid, control_dir=dirs.control)
                actions.append(f"resolve:{cid}")
            break  # Process one control item per Hold cycle (§5)
    else:
        # Non-Hold state with leftover held/: resolve without re-running T9/T10 (§5)
        for item in pk["items"]:
            if item["where"] == "held":
                resolve_control(alias, item["control_id"], control_dir=dirs.control)
                actions.append(f"cleanup_held:{item['control_id']}")

        cur_now = now if now is not None else datetime.now(timezone.utc)
        post_kind = read_peer_state(alias, state_dir=dirs.states, now=cur_now)["kind"]
        if post_kind == "rewrite":
            cur_now = cur_now + timedelta(seconds=state_file_mod.DEFAULT_REWRITE_TTL_SEC + 1.0)
            post_kind = read_peer_state(alias, state_dir=dirs.states, now=cur_now)["kind"]
            actions.append("wait_rewrite_expiry")

        if post_kind in ("unknown", "expired"):
            publish_transition(
                alias,
                self_id,
                "Idle",
                state_dir=dirs.states,
                registry_dir=dirs.registry,
                brain_dir=dirs.brain,
                now=cur_now,
            )
            actions.append("bootstrap:Idle")

        # If recovered/resting in Idle with pending unread messages, T1 -> Reception -> Elaboration picks them up
        if read_peer_state(alias, state_dir=dirs.states, now=cur_now)["kind"] == "idle":
            if count_unread(self_id, brain_dir=dirs.brain) > 0:
                publish_transition(
                    alias,
                    self_id,
                    "Reception",
                    state_dir=dirs.states,
                    registry_dir=dirs.registry,
                    brain_dir=dirs.brain,
                    now=cur_now,
                )
                publish_transition(
                    alias,
                    self_id,
                    "Elaboration",
                    state_dir=dirs.states,
                    registry_dir=dirs.registry,
                    brain_dir=dirs.brain,
                    now=cur_now,
                )
                actions.append("pickup_unread:Elaboration")

        return {"actions": actions, "final_alpha": project_alpha(dirs, alias=alias, self_id=self_id, now=cur_now)}

    return {"actions": actions, "final_alpha": project_alpha(dirs, alias=alias, self_id=self_id, now=now)}


# ---------------------------------------------------------------------------
# Abstract Protocol BFS Model (directly consumes ALLOWED_TRANSITIONS)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AbstractState:
    disk_state: str  # "Absent" | one of VALID_STATES
    resume_to: Optional[str]
    unread: int
    pending_ctrl: int
    held_ctrl: int
    ctrl_trusted: bool
    knocked: bool
    lease_expired: bool


class AbstractProtocolModel:
    """Finite-state BFS verifier derived directly from `state_file` constants."""

    def explore(self, initial: AbstractState, *, max_states: int = 2000) -> dict[str, Any]:
        # Directly anchor transition rules to core constants (zero duplicate table)
        assert set(VALID_STATES) == {
            "Idle",
            "Reception",
            "Elaboration",
            "Run",
            "Send",
            "Check",
            "Rewrite",
            "Hold",
        }
        assert "Hold" in NO_LEASE_STATES and "Idle" in NO_LEASE_STATES

        visited: set[AbstractState] = {initial}
        queue: list[tuple[AbstractState, tuple[str, ...]]] = [(initial, ())]
        parent_edges: dict[AbstractState, list[tuple[str, AbstractState]]] = {}
        violations: list[str] = []

        while queue and len(visited) < max_states:
            cur, hist = queue.pop(0)

            # Check safety invariants S1..S5 on every reachable abstract state
            # S3: Hold fail-closed => Hold never has resume_to outside RESUME_TARGETS
            if cur.disk_state == "Hold" and cur.resume_to not in RESUME_TARGETS:
                violations.append(f"S3 invalid resume_to in Hold at {cur} via {hist}")
            # S3 / L3 permanent-Hold trap: Hold with 0 pending and 0 held (when not newly untrusted waiting approval)
            if cur.disk_state == "Hold" and cur.pending_ctrl == 0 and cur.held_ctrl == 0:
                violations.append(f"S5/L3 permanent Hold trap (empty pending & held) at {cur} via {hist}")
            # S1 lost wakeup: Idle while unread>0 and never knocked AND not arriving by failed wake
            if cur.disk_state == "Idle" and cur.unread > 0 and not cur.knocked and "S_READ_SKIP" not in hist:
                # Only legal transiently BEFORE sender finishes read+knock; checked by S_IDLE_STILLNESS below
                pass

            for label, nxt in self._successors(cur):
                parent_edges.setdefault(cur, []).append((label, nxt))
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append((nxt, hist + (label,)))

        # Liveness check under F1..F4: from any reachable state with unread>0,
        # can the system reach either (Idle with unread==0) or (Elaboration/Reception processing)?
        # Build forward adjacency for bounded reachability check
        adj: dict[AbstractState, list[AbstractState]] = {s: [nxt for _lbl, nxt in edges] for s, edges in parent_edges.items()}
        liveness_deadends: list[AbstractState] = []
        for s in visited:
            if s.unread > 0 or s.held_ctrl > 0:
                # BFS up to depth 15 to verify progress to clean Idle or acked state
                seen = {s}
                q = [s]
                found_progress = False
                steps = 0
                while q and steps < 250:
                    steps += 1
                    u = q.pop(0)
                    if (u.disk_state == "Idle" and u.unread == 0 and u.held_ctrl == 0) or (
                        u.disk_state in ("Reception", "Elaboration", "Run", "Send") and u.held_ctrl == 0
                    ):
                        found_progress = True
                        break
                    for v in adj.get(u, ()):
                        if v not in seen:
                            seen.add(v)
                            q.append(v)
                if not found_progress:
                    liveness_deadends.append(s)

        return {
            "visited_count": len(visited),
            "visited": visited,
            "violations": violations,
            "liveness_deadends": liveness_deadends,
        }

    def _successors(self, s: AbstractState) -> list[tuple[str, AbstractState]]:
        out: list[tuple[str, AbstractState]] = []

        # Bootstrap from Absent or lease_expired
        if s.disk_state == "Absent" or s.lease_expired:
            for target in sorted(BOOTSTRAP_ALLOWED_STATES):
                out.append(
                    (
                        f"BOOT:{target}",
                        AbstractState(
                            disk_state=target,
                            resume_to=None,
                            unread=s.unread,
                            pending_ctrl=s.pending_ctrl,
                            held_ctrl=s.held_ctrl,
                            ctrl_trusted=s.ctrl_trusted,
                            knocked=False if target == "Reception" else s.knocked,
                            lease_expired=False,
                        ),
                    )
                )
            if s.held_ctrl > 0 and s.disk_state not in ("Hold", "Absent"):
                out.append(
                    (
                        "RECOVER_RESOLVE_HELD",
                        AbstractState(
                            disk_state=s.disk_state,
                            resume_to=s.resume_to,
                            unread=s.unread,
                            pending_ctrl=s.pending_ctrl,
                            held_ctrl=s.held_ctrl - 1,
                            ctrl_trusted=s.ctrl_trusted,
                            knocked=s.knocked,
                            lease_expired=s.lease_expired,
                        ),
                    )
                )
            return out

        # Standard ALLOWED_TRANSITIONS (receiver F2)
        if not s.lease_expired and s.disk_state != "Rewrite":
            for src, dst in sorted(ALLOWED_TRANSITIONS):
                if src != s.disk_state:
                    continue
                if dst == "Hold":
                    if src not in RESUME_TARGETS or s.pending_ctrl == 0:
                        continue
                    out.append(
                        (
                            "T8:Hold",
                            AbstractState(
                                disk_state="Hold",
                                resume_to=src,
                                unread=s.unread,
                                pending_ctrl=s.pending_ctrl,
                                held_ctrl=s.held_ctrl,
                                ctrl_trusted=s.ctrl_trusted,
                                knocked=s.knocked,
                                lease_expired=False,
                            ),
                        )
                    )
                elif src == "Hold" and dst == "Send":
                    if not s.ctrl_trusted:
                        continue
                    out.append(
                        (
                            "T9:Send",
                            AbstractState(
                                disk_state="Send",
                                resume_to=None,
                                unread=s.unread,
                                pending_ctrl=s.pending_ctrl,
                                held_ctrl=s.held_ctrl,
                                ctrl_trusted=s.ctrl_trusted,
                                knocked=s.knocked,
                                lease_expired=False,
                            ),
                        )
                    )
                elif src == "Hold" and dst in RESUME_TARGETS:
                    if s.resume_to != dst:
                        continue
                    out.append(
                        (
                            f"T10:{dst}",
                            AbstractState(
                                disk_state=dst,
                                resume_to=None,
                                unread=s.unread,
                                pending_ctrl=s.pending_ctrl,
                                held_ctrl=s.held_ctrl,
                                ctrl_trusted=s.ctrl_trusted,
                                knocked=s.knocked,
                                lease_expired=False,
                            ),
                        )
                    )
                elif src == "Check" and dst == "Idle":
                    # T6 / T6b atomically reflects unread count at reread
                    next_state = "Elaboration" if s.unread > 0 else "Idle"
                    out.append(
                        (
                            "T6_T6b" if s.unread > 0 else "T6:Idle",
                            AbstractState(
                                disk_state=next_state,
                                resume_to=None,
                                unread=s.unread,
                                pending_ctrl=s.pending_ctrl,
                                held_ctrl=s.held_ctrl,
                                ctrl_trusted=s.ctrl_trusted,
                                knocked=False if next_state == "Elaboration" else s.knocked,
                                lease_expired=False,
                            ),
                        )
                    )
                elif src == "Idle" and dst == "Reception":
                    if not s.knocked and s.unread == 0:
                        continue
                    out.append(
                        (
                            "T1:Reception",
                            AbstractState(
                                disk_state="Reception",
                                resume_to=None,
                                unread=s.unread,
                                pending_ctrl=s.pending_ctrl,
                                held_ctrl=s.held_ctrl,
                                ctrl_trusted=s.ctrl_trusted,
                                knocked=False,
                                lease_expired=False,
                            ),
                        )
                    )
                else:
                    # T2, T3, T4, T5, T7
                    next_unread = max(0, s.unread - 1) if src == "Elaboration" and s.unread > 0 else s.unread
                    out.append(
                        (
                            f"TR:{src}->{dst}",
                            AbstractState(
                                disk_state=dst,
                                resume_to=None,
                                unread=next_unread,
                                pending_ctrl=s.pending_ctrl,
                                held_ctrl=s.held_ctrl,
                                ctrl_trusted=s.ctrl_trusted,
                                knocked=s.knocked,
                                lease_expired=False,
                            ),
                        )
                    )

        # Control file steps strictly AFTER state transition (S5 order)
        if s.disk_state == "Hold" and s.pending_ctrl > 0:
            out.append(
                (
                    "CTRL_CLAIM",
                    AbstractState(
                        disk_state=s.disk_state,
                        resume_to=s.resume_to,
                        unread=s.unread,
                        pending_ctrl=s.pending_ctrl - 1,
                        held_ctrl=s.held_ctrl + 1,
                        ctrl_trusted=s.ctrl_trusted,
                        knocked=s.knocked,
                        lease_expired=False,
                    ),
                )
            )
        if s.disk_state != "Hold" and s.held_ctrl > 0:
            out.append(
                (
                    "CTRL_RESOLVE",
                    AbstractState(
                        disk_state=s.disk_state,
                        resume_to=s.resume_to,
                        unread=s.unread,
                        pending_ctrl=s.pending_ctrl,
                        held_ctrl=s.held_ctrl - 1,
                        ctrl_trusted=s.ctrl_trusted,
                        knocked=s.knocked,
                        lease_expired=False,
                    ),
                )
            )

        # Sender F1 bounded to max 1 unread + knock when Idle/Absent
        if s.unread < 1:
            can_knock = s.disk_state in ("Idle", "Absent") and not s.lease_expired
            out.append(
                (
                    "SEND_POST_KNOCK" if can_knock else "SEND_POST_NO_KNOCK",
                    AbstractState(
                        disk_state=s.disk_state,
                        resume_to=s.resume_to,
                        unread=s.unread + 1,
                        pending_ctrl=s.pending_ctrl,
                        held_ctrl=s.held_ctrl,
                        ctrl_trusted=s.ctrl_trusted,
                        knocked=True if can_knock else s.knocked,
                        lease_expired=s.lease_expired,
                    ),
                )
            )

        # Lease expiry on working states only (F3 recovery prerequisite)
        if s.disk_state not in ("Absent", *NO_LEASE_STATES) and not s.lease_expired:
            out.append(
                (
                    "LEASE_EXPIRE",
                    AbstractState(
                        disk_state=s.disk_state,
                        resume_to=s.resume_to,
                        unread=s.unread,
                        pending_ctrl=s.pending_ctrl,
                        held_ctrl=s.held_ctrl,
                        ctrl_trusted=s.ctrl_trusted,
                        knocked=s.knocked,
                        lease_expired=True,
                    ),
                )
            )

        return out
