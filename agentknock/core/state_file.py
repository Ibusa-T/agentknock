# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
agentknock core.state_file — Per-alias State File Protocol Subroutines.

Implements the 8-state transition table (T1..T10 + internal T6b), Rewrite
two-phase publishing, atomic `os.replace` writes, fail-closed read
classification, and registry-backed authorization/self-registration.

`state_dir` and `registry_dir` are explicit required parameters; this module
never imports adapters, `_win_console`, or environment-specific paths (R2).
"""
from __future__ import annotations

from datetime import datetime, timezone
import errno
import json
import math
import os
from pathlib import Path
import stat
import time
from typing import Any, Callable, Collection, Final, Optional, Sequence
import uuid

from agentknock.core.mailbox_ops import count_unread, peek_control
from agentknock.core.pathsafe import (
    ensure_within_root,
    is_safe_path_id,
    require_safe_path_id,
)
from agentknock.core.registry import (
    AliasConflictError,
    FileSystemAliasRegistry,
    _parse_iso_utc,
    is_valid_alias,
)

STATE_FILE_VERSION: Final[int] = 1
DEFAULT_REWRITE_TTL_SEC: Final[float] = 10.0
DEFAULT_WORKING_TTL_SEC: Final[float] = 600.0
DEFAULT_MAX_FUTURE_SKEW_SEC: Final[float] = 5.0
DEFAULT_STATE_WRITE_RETRY_DELAYS_SEC: Final[tuple[float, ...]] = (0.02, 0.05, 0.10)
DEFAULT_STATE_READ_RETRY_DELAYS_SEC: Final[tuple[float, ...]] = (0.01, 0.03)
_TRANSIENT_WINERRORS: Final[frozenset[int]] = frozenset({5, 32, 33})
_TRANSIENT_ERRNOS: Final[frozenset[int]] = frozenset(
    code
    for name in ("EACCES", "EPERM", "EBUSY", "EAGAIN", "EWOULDBLOCK")
    if (code := getattr(errno, name, None)) is not None
)

VALID_STATES: Final[tuple[str, ...]] = (
    "Idle",
    "Reception",
    "Elaboration",
    "Run",
    "Send",
    "Check",
    "Rewrite",
    "Hold",
)
WORKING_STATES: Final[frozenset[str]] = frozenset(
    {"Reception", "Elaboration", "Run", "Send", "Check"}
)
RESUME_TARGETS: Final[frozenset[str]] = frozenset({"Elaboration", "Run"})
NO_LEASE_STATES: Final[frozenset[str]] = frozenset({"Idle", "Hold"})
BOOTSTRAP_ALLOWED_STATES: Final[frozenset[str]] = frozenset({"Idle", "Reception"})

STATE_TO_KIND: Final[dict[str, str]] = {
    "Idle": "idle",
    "Reception": "reception",
    "Elaboration": "elaboration",
    "Run": "run",
    "Send": "send",
    "Check": "check",
    "Rewrite": "rewrite",
    "Hold": "hold",
}
KIND_TO_STATE: Final[dict[str, str]] = {v: k for k, v in STATE_TO_KIND.items()}

# Public transitions (from_state, to_state). T6b (Idle -> Elaboration) is
# deliberately excluded here and only executed internally inside T6.
ALLOWED_TRANSITIONS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("Idle", "Reception"),        # T1
        ("Reception", "Elaboration"), # T2
        ("Elaboration", "Run"),       # T3
        ("Run", "Send"),              # T4
        ("Send", "Check"),            # T5
        ("Check", "Idle"),            # T6
        ("Check", "Elaboration"),     # T7
        ("Elaboration", "Hold"),      # T8
        ("Run", "Hold"),              # T8
        ("Hold", "Send"),             # T9
        ("Hold", "Elaboration"),      # T10
        ("Hold", "Run"),              # T10
    }
)


class StateProtocolError(ValueError):
    """Structured state protocol violation carrying spec-defined `error_type`."""

    def __init__(
        self,
        message: str,
        *,
        error_type: str,
        extra: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.extra = dict(extra) if extra else {}


def _is_reparse_or_symlink(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(reparse_flag and (attrs & reparse_flag))


def _check_safe_path(root: Path, target: Path, *, what: str) -> None:
    if _is_reparse_or_symlink(root):
        raise ValueError(f"{what} root must not be a symlink or reparse point")
    ensure_within_root(root, target, what=what)
    cur = root
    for part in target.relative_to(root).parts:
        cur = cur / part
        if _is_reparse_or_symlink(cur):
            raise ValueError(f"{what} must not contain a symlink or reparse point")


def _utc_now(now: Optional[datetime]) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _is_transient_oserror(exc: OSError) -> bool:
    """Return True only for narrow transient sharing/locking OSError causes."""
    if isinstance(exc, (FileNotFoundError, IsADirectoryError, NotADirectoryError)):
        return False
    if isinstance(exc, PermissionError):
        return True
    if getattr(exc, "winerror", None) in _TRANSIENT_WINERRORS:
        return True
    if getattr(exc, "errno", None) in _TRANSIENT_ERRNOS:
        return True
    return False


def _parse_and_classify(
    alias: str,
    *,
    state_dir: Path,
    now: datetime,
    read_retry_delays_sec: Optional[Sequence[float]] = None,
    max_future_skew_sec: Optional[float] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
) -> tuple[str, Optional[int], Optional[dict[str, Any]]]:
    """Read and classify `<state_dir>/<alias>.json` without mutating files.

    Returns `(kind, age_sec, validated_record_or_None)`.
    Retries narrow transient `OSError` failures boundedly; never triggers wake,
    console injection, or writes.
    """
    if not is_valid_alias(alias) or not is_safe_path_id(alias):
        return ("unknown", None, None)

    state_path = state_dir / f"{alias}.json"
    try:
        _check_safe_path(state_dir, state_path, what="state file")
    except (ValueError, OSError):
        return ("unknown", None, None)

    delays = tuple(
        DEFAULT_STATE_READ_RETRY_DELAYS_SEC
        if read_retry_delays_sec is None
        else read_retry_delays_sec
    )
    eff_sleep = time.sleep if sleep_fn is None else sleep_fn

    raw: Optional[bytes] = None
    for attempt in range(len(delays) + 1):
        try:
            if not state_path.is_file():
                return ("unknown", None, None)
            raw = state_path.read_bytes()
            break
        except FileNotFoundError:
            return ("unknown", None, None)
        except OSError as exc:
            if attempt >= len(delays) or not _is_transient_oserror(exc):
                return ("unknown", None, None)
            eff_sleep(delays[attempt])

    if raw is None:
        return ("unknown", None, None)

    try:
        if raw.startswith(b"\xef\xbb\xbf"):
            raw = raw[3:]
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return ("unknown", None, None)

    if not isinstance(data, dict):
        return ("unknown", None, None)
    if data.get("version") != STATE_FILE_VERSION:
        return ("unknown", None, None)
    if data.get("alias") != alias:
        return ("unknown", None, None)

    state_val = data.get("state")
    if not isinstance(state_val, str) or state_val not in STATE_TO_KIND:
        return ("unknown", None, None)

    updated_dt = _parse_iso_utc(data.get("updated_at"))
    if updated_dt is None:
        return ("unknown", None, None)

    lease_ttl = data.get("lease_ttl_sec")
    resume_to = data.get("resume_to")

    if state_val in NO_LEASE_STATES:
        if lease_ttl is not None:
            return ("unknown", None, None)
    else:
        if (
            isinstance(lease_ttl, bool)
            or not isinstance(lease_ttl, (int, float))
            or not math.isfinite(float(lease_ttl))
            or float(lease_ttl) <= 0.0
        ):
            return ("unknown", None, None)

    if state_val == "Hold":
        if resume_to not in RESUME_TARGETS:
            return ("unknown", None, None)
    elif resume_to is not None:
        return ("unknown", None, None)

    eff_max_skew = (
        float(DEFAULT_MAX_FUTURE_SKEW_SEC)
        if max_future_skew_sec is None
        else float(max_future_skew_sec)
    )
    raw_age = (now - updated_dt).total_seconds()
    age_sec = max(0, int(raw_age))

    if lease_ttl is not None:
        if raw_age < -eff_max_skew or raw_age >= float(lease_ttl):
            return ("expired", age_sec, None)

    return (STATE_TO_KIND[state_val], age_sec, data)


def _optional_parse_kwargs(
    *,
    read_retry_delays_sec: Optional[Sequence[float]],
    max_future_skew_sec: Optional[float],
    sleep_fn: Optional[Callable[[float], None]],
) -> dict[str, Any]:
    kw: dict[str, Any] = {}
    if read_retry_delays_sec is not None:
        kw["read_retry_delays_sec"] = read_retry_delays_sec
    if max_future_skew_sec is not None:
        kw["max_future_skew_sec"] = max_future_skew_sec
    if sleep_fn is not None:
        kw["sleep_fn"] = sleep_fn
    return kw


def read_peer_state(
    alias: str,
    *,
    state_dir: Path,
    now: Optional[datetime] = None,
    read_retry_delays_sec: Optional[Sequence[float]] = None,
    max_future_skew_sec: Optional[float] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
) -> dict[str, Any]:
    """Read-only state classifier for another agent's `<alias>.json`.

    Returns `{"kind": <kind>, "age_sec": <int|None>}`. Never leaks UUID/PID/paths
    and never mutates files or triggers wake/injection.
    """
    cur_now = _utc_now(now)
    parse_kw = _optional_parse_kwargs(
        read_retry_delays_sec=read_retry_delays_sec,
        max_future_skew_sec=max_future_skew_sec,
        sleep_fn=sleep_fn,
    )
    kind, age_sec, _record = _parse_and_classify(
        alias,
        state_dir=state_dir,
        now=cur_now,
        **parse_kw,
    )
    return {"kind": kind, "age_sec": age_sec}


def _atomic_write_state(
    *,
    state_dir: Path,
    alias: str,
    state: str,
    updated_at: datetime,
    lease_ttl_sec: Optional[float],
    resume_to: Optional[str],
    retry_delays_sec: Optional[Sequence[float]] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    final_path = state_dir / f"{alias}.json"
    _check_safe_path(state_dir, final_path, what="state file")

    delays = tuple(
        DEFAULT_STATE_WRITE_RETRY_DELAYS_SEC
        if retry_delays_sec is None
        else retry_delays_sec
    )
    eff_sleep = time.sleep if sleep_fn is None else sleep_fn

    record: dict[str, Any] = {
        "version": STATE_FILE_VERSION,
        "alias": alias,
        "state": state,
        "updated_at": _format_utc(updated_at),
        "lease_ttl_sec": lease_ttl_sec,
        "resume_to": resume_to,
    }
    tmp_path = state_dir / f".{alias}.{uuid.uuid4().hex}.tmp"
    try:
        tmp_path.write_text(
            json.dumps(record, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        for attempt in range(len(delays) + 1):
            try:
                os.replace(tmp_path, final_path)
                break
            except OSError as exc:
                if attempt >= len(delays) or not _is_transient_oserror(exc):
                    raise
                eff_sleep(delays[attempt])
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def check_alias_ownership(
    *,
    alias: str,
    self_id: str,
    registry_dir: Path,
    now: Optional[datetime] = None,
) -> bool:
    """Validate ownership read-only. Returns True if self-registration is needed."""
    cur_now = _utc_now(now)
    if not is_valid_alias(alias) or not is_safe_path_id(alias):
        raise ValueError(f"Invalid alias: {alias!r}")
    require_safe_path_id(self_id, what="self_id")

    entry_path = registry_dir / f"{alias}.json"
    _check_safe_path(registry_dir, entry_path, what="registry entry")

    reg = FileSystemAliasRegistry(registry_dir=registry_dir)
    if not entry_path.is_file() or reg._load_entry(entry_path, cur_now) is None:
        return True
    try:
        reg.check_registration_conflict(alias, self_id, now=cur_now)
    except AliasConflictError as exc:
        raise StateProtocolError(
            f"Alias {alias!r} is actively registered to another conversation",
            error_type="alias_conflict",
        ) from exc
    return False


_check_alias_ownership = check_alias_ownership


def _ensure_registered(
    *,
    alias: str,
    self_id: str,
    registry_dir: Path,
    role: str,
) -> None:
    FileSystemAliasRegistry(registry_dir=registry_dir).register(
        alias, self_id, role=role
    )


def _lease_for_state(
    state: str,
    *,
    rewrite_ttl_sec: float,
    working_ttl_sec: float,
) -> Optional[float]:
    if state in NO_LEASE_STATES:
        return None
    if state == "Rewrite":
        return float(rewrite_ttl_sec)
    return float(working_ttl_sec)


def _validate_transition(
    *,
    cur_kind: str,
    cur_record: Optional[dict[str, Any]],
    to: str,
    resume_to: Optional[str],
) -> tuple[bool, Optional[str]]:
    """Validate transition and return `(needs_rewrite, effective_resume_to)`."""
    if to not in VALID_STATES or to == "Rewrite":
        raise StateProtocolError(
            f"Invalid target state: {to!r}",
            error_type="invalid_transition",
        )

    if cur_kind in ("unknown", "expired"):
        if to not in BOOTSTRAP_ALLOWED_STATES:
            raise StateProtocolError(
                f"Cannot initialize or recover directly into state {to!r} from {cur_kind}",
                error_type="invalid_transition",
            )
        if resume_to is not None:
            raise ValueError("resume_to must be None for Idle/Reception")
        return (False, None)

    cur_state = KIND_TO_STATE.get(cur_kind)
    if cur_state is None or (cur_state, to) not in ALLOWED_TRANSITIONS:
        raise StateProtocolError(
            f"Transition {cur_state!r} -> {to!r} is not allowed",
            error_type="invalid_transition",
        )

    if to == "Hold":
        eff_resume = resume_to if resume_to is not None else cur_state
        if eff_resume not in RESUME_TARGETS or eff_resume != cur_state:
            raise StateProtocolError(
                f"Invalid resume_to {resume_to!r} for Hold from {cur_state!r}",
                error_type="invalid_transition",
            )
        return (True, eff_resume)

    if resume_to is not None:
        raise ValueError("resume_to is only valid when transitioning to Hold")

    if cur_state == "Hold" and to in RESUME_TARGETS:
        recorded_resume = cur_record.get("resume_to") if cur_record else None
        if recorded_resume != to:
            raise StateProtocolError(
                f"Hold must resume to {recorded_resume!r}, not {to!r}",
                error_type="invalid_transition",
            )

    return (True, None)


def publish_transition(
    alias: str,
    self_id: str,
    to: str,
    *,
    state_dir: Path,
    registry_dir: Path,
    brain_dir: Optional[Path] = None,
    control_dir: Optional[Path] = None,
    resume_to: Optional[str] = None,
    role: str = "",
    rewrite_ttl_sec: float = DEFAULT_REWRITE_TTL_SEC,
    working_ttl_sec: float = DEFAULT_WORKING_TTL_SEC,
    unread_counter: Optional[Callable[[str, Path], int]] = None,
    now: Optional[datetime] = None,
    write_retry_delays_sec: Optional[Sequence[float]] = None,
    read_retry_delays_sec: Optional[Sequence[float]] = None,
    max_future_skew_sec: Optional[float] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
) -> dict[str, Any]:
    """Validate and atomically publish a state transition under §1 and §2 rules."""
    if rewrite_ttl_sec <= 0 or working_ttl_sec <= 0:
        raise ValueError("TTL values must be positive")

    cur_now = _utc_now(now)
    # 1. Read-only ownership check (alias_conflict takes top priority; no writes yet)
    needs_register = _check_alias_ownership(
        alias=alias,
        self_id=self_id,
        registry_dir=registry_dir,
        now=cur_now,
    )

    # 2. Read current state & validate transition before any side effects
    parse_kw = _optional_parse_kwargs(
        read_retry_delays_sec=read_retry_delays_sec,
        max_future_skew_sec=max_future_skew_sec,
        sleep_fn=sleep_fn,
    )
    cur_kind, _age_sec, cur_record = _parse_and_classify(
        alias,
        state_dir=state_dir,
        now=cur_now,
        **parse_kw,
    )
    needs_rewrite, eff_resume = _validate_transition(
        cur_kind=cur_kind,
        cur_record=cur_record,
        to=to,
        resume_to=resume_to,
    )

    is_t6 = (KIND_TO_STATE.get(cur_kind) == "Check") and (to == "Idle")
    if is_t6 and unread_counter is None and brain_dir is None:
        raise ValueError("brain_dir is required for Check -> Idle transition")

    # 3. Register self only after ownership + transition checks succeed
    if needs_register:
        _ensure_registered(
            alias=alias,
            self_id=self_id,
            registry_dir=registry_dir,
            role=role,
        )

    # 4. Atomic state publication
    write_kw: dict[str, Any] = {}
    if write_retry_delays_sec is not None:
        write_kw["retry_delays_sec"] = write_retry_delays_sec
    if sleep_fn is not None:
        write_kw["sleep_fn"] = sleep_fn

    if needs_rewrite:
        _atomic_write_state(
            state_dir=state_dir,
            alias=alias,
            state="Rewrite",
            updated_at=cur_now,
            lease_ttl_sec=float(rewrite_ttl_sec),
            resume_to=None,
            **write_kw,
        )

    _atomic_write_state(
        state_dir=state_dir,
        alias=alias,
        state=to,
        updated_at=cur_now,
        lease_ttl_sec=_lease_for_state(
            to, rewrite_ttl_sec=rewrite_ttl_sec, working_ttl_sec=working_ttl_sec
        ),
        resume_to=eff_resume,
        **write_kw,
    )

    if not is_t6:
        return {"alias": alias, "state": to}

    # T6 (§1): re-read unread mailbox and (when control_dir is given) pending control after publishing Idle;
    # if unread > 0 or pending/incomplete control exists, execute T6b.
    try:
        if unread_counter is not None:
            unread = int(unread_counter(self_id, brain_dir))  # type: ignore[arg-type]
        else:
            assert brain_dir is not None
            unread = int(count_unread(self_id, brain_dir=brain_dir))
    except (OSError, ValueError) as exc:
        raise StateProtocolError(
            f"Unread count check failed after publishing Idle: {exc}",
            error_type="unread_check_failed",
            extra={"state": "Idle"},
        ) from exc

    pending_ctrl = 0
    ctrl_incomplete = False
    if control_dir is not None:
        try:
            ctrl_peek = peek_control(alias, control_dir=control_dir)
        except (OSError, ValueError) as exc:
            raise StateProtocolError(
                f"Control check failed after publishing Idle: {exc}",
                error_type="control_check_failed",
                extra={"state": "Idle"},
            ) from exc
        pending_ctrl = int(ctrl_peek.get("pending_count", 0))
        ctrl_incomplete = bool(
            int(ctrl_peek.get("unreadable", 0)) > 0 or ctrl_peek.get("truncated", False)
        )

    if unread <= 0 and pending_ctrl <= 0 and not ctrl_incomplete:
        return {"alias": alias, "state": "Idle", "unread": 0}

    # T6b (internal only): Rewrite -> Elaboration
    t6b_now = _utc_now(now)
    _atomic_write_state(
        state_dir=state_dir,
        alias=alias,
        state="Rewrite",
        updated_at=t6b_now,
        lease_ttl_sec=float(rewrite_ttl_sec),
        resume_to=None,
        **write_kw,
    )
    _atomic_write_state(
        state_dir=state_dir,
        alias=alias,
        state="Elaboration",
        updated_at=t6b_now,
        lease_ttl_sec=float(working_ttl_sec),
        resume_to=None,
        **write_kw,
    )
    out: dict[str, Any] = {"alias": alias, "state": "Elaboration", "unread": unread}
    if pending_ctrl > 0:
        out["pending_control"] = pending_ctrl
    if ctrl_incomplete:
        out["control_incomplete"] = True
    return out


def touch_state(
    alias: str,
    self_id: str,
    *,
    state_dir: Path,
    registry_dir: Path,
    role: str = "",
    working_ttl_sec: float = DEFAULT_WORKING_TTL_SEC,
    now: Optional[datetime] = None,
    write_retry_delays_sec: Optional[Sequence[float]] = None,
    read_retry_delays_sec: Optional[Sequence[float]] = None,
    max_future_skew_sec: Optional[float] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
) -> dict[str, Any]:
    """Refresh `updated_at` for an active working state without altering `state`."""
    if working_ttl_sec <= 0:
        raise ValueError("working_ttl_sec must be positive")

    cur_now = _utc_now(now)
    # 1. Read-only ownership check (alias_conflict takes top priority; no writes yet)
    needs_register = _check_alias_ownership(
        alias=alias,
        self_id=self_id,
        registry_dir=registry_dir,
        now=cur_now,
    )

    # 2. Validate touch eligibility before any side effects
    parse_kw = _optional_parse_kwargs(
        read_retry_delays_sec=read_retry_delays_sec,
        max_future_skew_sec=max_future_skew_sec,
        sleep_fn=sleep_fn,
    )
    cur_kind, _age_sec, cur_record = _parse_and_classify(
        alias,
        state_dir=state_dir,
        now=cur_now,
        **parse_kw,
    )
    cur_state = KIND_TO_STATE.get(cur_kind)
    if cur_state not in WORKING_STATES or cur_record is None:
        raise StateProtocolError(
            f"touch is only valid for active working states; current kind is {cur_kind!r}",
            error_type="invalid_transition",
        )

    # 3. Register self only after validation succeeds
    if needs_register:
        _ensure_registered(
            alias=alias,
            self_id=self_id,
            registry_dir=registry_dir,
            role=role,
        )

    existing_ttl = cur_record.get("lease_ttl_sec")
    eff_ttl = (
        float(existing_ttl)
        if isinstance(existing_ttl, (int, float))
        and not isinstance(existing_ttl, bool)
        and math.isfinite(float(existing_ttl))
        else float(working_ttl_sec)
    )

    # 4. Atomic state timestamp update
    write_kw: dict[str, Any] = {}
    if write_retry_delays_sec is not None:
        write_kw["retry_delays_sec"] = write_retry_delays_sec
    if sleep_fn is not None:
        write_kw["sleep_fn"] = sleep_fn

    _atomic_write_state(
        state_dir=state_dir,
        alias=alias,
        state=cur_state,
        updated_at=cur_now,
        lease_ttl_sec=eff_ttl,
        resume_to=None,
        **write_kw,
    )
    return {"alias": alias, "state": cur_state}


def resolve_sender_candidates(
    sender_ids: Collection[str],
    *,
    registry_dir: Path,
    max_scan: int = 500,
    now: Optional[datetime] = None,
) -> dict[str, list[str]]:
    """Read-only R1 lookup mapping active registry `conversation_id` -> sorted aliases."""
    targets = {sid for sid in sender_ids if isinstance(sid, str) and is_safe_path_id(sid)}
    if not targets or max_scan <= 0:
        return {}
    try:
        if not registry_dir.is_dir():
            return {}
    except OSError:
        return {}

    cur_now = _utc_now(now)
    reg = FileSystemAliasRegistry(registry_dir=registry_dir)
    matches: dict[str, list[str]] = {}
    scanned = 0

    try:
        with os.scandir(registry_dir) as it:
            for dir_entry in it:
                if dir_entry.name.startswith(".") or not dir_entry.name.endswith(".json"):
                    continue
                entry_path = Path(dir_entry.path)
                if _is_reparse_or_symlink(entry_path):
                    continue
                try:
                    if not dir_entry.is_file(follow_symlinks=False):
                        continue
                except OSError:
                    continue

                if scanned >= max_scan:
                    break
                scanned += 1

                if not is_valid_alias(entry_path.stem):
                    continue
                entry_data = reg._load_entry(entry_path, cur_now)
                if entry_data is None:
                    continue
                cid = entry_data["conversation_id"]
                if cid in targets:
                    matches.setdefault(cid, []).append(entry_data["alias"])
    except OSError:
        return {}

    return {cid: sorted(set(aliases)) for cid, aliases in matches.items()}
