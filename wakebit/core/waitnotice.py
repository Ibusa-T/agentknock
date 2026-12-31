# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
wakebit.core.waitnotice — "wait notice": a short-lived file a running `wakebit wait` leaves.

While `wakebit wait --announce` runs, it keeps a small JSON file (pid, process start
time, expiry, owner token). A sender can check it and skip typing into the console
of a conversation that is already waiting for mail. Everything fails closed: any
missing / stale / broken / linked notice is reported as "not active" and the sender
falls back to its existing behaviour. The notice never contains sender-controlled
text, titles, topics, message bodies or paths.

This module never raises on read/check paths and never imports adapters (core layer).
The notice location is decided in exactly one place: `notice_path()`.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import stat
from typing import Any, Callable, Final, Optional
import uuid

from wakebit.core import procid
from wakebit.core.pathsafe import ensure_within_root, is_safe_path_id, require_safe_path_id
from wakebit.core.registry import _parse_iso_utc

NOTICE_VERSION: Final[int] = 1
NOTICE_FILENAME: Final[str] = "wait_notice.json"
EXPIRY_GRACE_SEC: Final[float] = 10.0
MAX_NOTICE_BYTES: Final[int] = 4096
MAX_FUTURE_SKEW_SEC: Final[float] = 5.0
# `wait` accepts at most 7200 s; allow grace + skew on top.
MAX_EXPIRES_AHEAD_SEC: Final[float] = 7200.0 + EXPIRY_GRACE_SEC + MAX_FUTURE_SKEW_SEC

_OWNER_RE: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{32}")
_PROCESS_REASONS: Final[frozenset[str]] = frozenset(
    {"process_gone", "process_mismatch", "unsupported_platform"}
)


def notice_path(
    target_id: str,
    *,
    brain_dir: Path,
    presence_dir: Optional[Path] = None,
) -> Path:
    """Return the notice file path. The ONLY place that decides the location.

    Candidate B (current): `<brain_dir>/<target_id>/.system_generated/wait_notice.json`.
    Candidate A (undecided, pending a real-machine check): `<presence_dir>/<target_id>.wait.json`.
    `presence_dir` is accepted now so that switching to A touches only this function.
    """
    require_safe_path_id(target_id, what="target_id")
    return brain_dir / target_id / ".system_generated" / NOTICE_FILENAME


# --------------------------------------------------------------------------- helpers
def _is_reparse_or_symlink(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(reparse_flag and (attrs & reparse_flag))


def _links_along_path(root: Path, target: Path) -> bool:
    """True if any component of `target` below `root` is a symlink / reparse point."""
    cur = root
    for part in target.relative_to(root).parts:
        cur = cur / part
        if _is_reparse_or_symlink(cur):
            return True
    return False


def _fmt_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_now(now: Optional[datetime]) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _is_pos_int(value: object) -> bool:
    return type(value) is int and value > 0


def _read_notice_file(path: Path) -> tuple[Optional[dict[str, Any]], str]:
    """Read a notice safely. Returns (data, "ok") or (None, reason)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "unreadable"
    if not stat.S_ISREG(st.st_mode):
        return None, "malformed"
    geteuid = getattr(os, "geteuid", None)
    if geteuid is not None and st.st_uid != geteuid():
        return None, "unsafe_path"  # not written by this user
    if st.st_size > MAX_NOTICE_BYTES:
        return None, "malformed"
    try:
        with open(path, "rb") as fh:
            raw = fh.read(MAX_NOTICE_BYTES + 1)
    except OSError:
        return None, "unreadable"
    if len(raw) > MAX_NOTICE_BYTES:
        return None, "malformed"
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, "malformed"
    if not isinstance(data, dict):
        return None, "malformed"
    return data, "ok"


# --------------------------------------------------------------------------- writer
class WaitNoticeHandle:
    """Handle to a notice written by this process. `close()` removes only its own notice."""

    def __init__(self, path: Path, owner: str, brain_dir: Optional[Path] = None) -> None:
        self.path = path
        self.owner = owner
        self._brain_dir = brain_dir
        self._closed = False

    def close(self) -> None:
        """Remove the notice if (and only if) its owner is this handle. Never raises.

        Refuses to touch anything reached through a symlink / reparse point.
        """
        if self._closed:
            return
        self._closed = True
        try:
            if self._brain_dir is not None:
                if _links_along_path(self._brain_dir, self.path):
                    return
            elif _is_reparse_or_symlink(self.path):
                return
            data, _why = _read_notice_file(self.path)
            if data is None or data.get("owner") != self.owner:
                return
            self.path.unlink()
        except Exception:
            return


def announce_waiting(
    target_id: str,
    *,
    brain_dir: Path,
    timeout_sec: float,
    presence_dir: Optional[Path] = None,
    identity: Optional[tuple[int, int]] = None,
    now: Optional[datetime] = None,
) -> tuple[Optional[WaitNoticeHandle], str]:
    """Write a notice for the current process. Returns `(handle, "ok")` or `(None, reason)`.

    Never raises. Does not create the target's directories (so a mistyped id leaves
    no junk behind). `identity` is for tests; it defaults to this process.
    """
    try:
        if not is_safe_path_id(target_id):
            return None, "invalid_target_id"
        if (
            isinstance(timeout_sec, bool)
            or not isinstance(timeout_sec, (int, float))
            or not math.isfinite(float(timeout_sec))
            or float(timeout_sec) <= 0
        ):
            return None, "invalid_timeout"

        ident = identity if identity is not None else procid.current_process_identity()
        if ident is None:
            return None, "unsupported_platform"
        pid, start_time = ident
        if not _is_pos_int(pid) or not _is_pos_int(start_time):
            return None, "unsupported_platform"

        path = notice_path(target_id, brain_dir=brain_dir, presence_dir=presence_dir)
        if _links_along_path(brain_dir, path):
            return None, "unsafe_path"
        try:
            ensure_within_root(brain_dir, path, what="wait notice")
        except Exception:
            return None, "unsafe_path"
        parent = path.parent
        if not parent.is_dir():
            return None, "no_target_dir"

        started = _utc_now(now)
        expires_ts = math.ceil(started.timestamp() + float(timeout_sec) + EXPIRY_GRACE_SEC)
        expires = datetime.fromtimestamp(expires_ts, tz=timezone.utc)
        owner = uuid.uuid4().hex
        payload = {
            "version": NOTICE_VERSION,
            "target_id": target_id,
            "owner": owner,
            "pid": int(pid),
            "start_time": int(start_time),
            "started_at": _fmt_utc(started),
            "expires_at": _fmt_utc(expires),
        }
        boot_id = procid.get_boot_id()
        if boot_id is not None:
            payload["boot_id"] = boot_id
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")

        tmp = parent / f".wait_notice.{owner}.tmp"
        try:
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
            os.replace(str(tmp), str(path))
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass
            return None, "write_failed"
        return WaitNoticeHandle(path, owner, brain_dir), "ok"
    except Exception:
        return None, "write_failed"


# --------------------------------------------------------------------------- reader
def check_wait_notice(
    target_id: str,
    *,
    brain_dir: Path,
    presence_dir: Optional[Path] = None,
    now: Optional[datetime] = None,
    process_check: Optional[Callable[[int, int], tuple[bool, str]]] = None,
) -> dict[str, Any]:
    """Return `{"active": bool, "reason": str}`. Never raises; any doubt means not active.

    Checks, in order: safe id, no links / inside root, file exists, readable and small,
    well-formed fields, same target, not from the far future, not expired, then the
    process (pid + start time) must still be the one that wrote the notice.
    `process_check(pid, start_time) -> (bool, reason)` replaces the process check
    (default `procid.process_matches`; it reports `unsupported_platform` first).
    """
    try:
        if not is_safe_path_id(target_id):
            return {"active": False, "reason": "invalid_target_id"}

        path = notice_path(target_id, brain_dir=brain_dir, presence_dir=presence_dir)
        try:
            ensure_within_root(brain_dir, path, what="wait notice")
            if _links_along_path(brain_dir, path):
                return {"active": False, "reason": "unsafe_path"}
        except ValueError:
            return {"active": False, "reason": "unsafe_path"}

        data, why = _read_notice_file(path)
        if data is None:
            return {"active": False, "reason": why}

        pid = data.get("pid")
        start_time = data.get("start_time")
        owner = data.get("owner")
        if (
            type(data.get("version")) is not int
            or data.get("version") != NOTICE_VERSION
            or not isinstance(data.get("target_id"), str)
            or not _is_pos_int(pid)
            or not _is_pos_int(start_time)
            or not isinstance(owner, str)
            or _OWNER_RE.fullmatch(owner) is None
        ):
            return {"active": False, "reason": "malformed"}
        notice_boot_id = data.get("boot_id")
        if notice_boot_id is not None and not procid.is_valid_boot_id(notice_boot_id):
            return {"active": False, "reason": "malformed"}
        started = _parse_iso_utc(data.get("started_at"))
        expires = _parse_iso_utc(data.get("expires_at"))
        if started is None or expires is None:
            return {"active": False, "reason": "malformed"}

        if data["target_id"] != target_id:
            return {"active": False, "reason": "wrong_target"}

        current = _utc_now(now)
        if started > current + timedelta(seconds=MAX_FUTURE_SKEW_SEC):
            return {"active": False, "reason": "future_timestamp"}
        if expires > current + timedelta(seconds=MAX_EXPIRES_AHEAD_SEC):
            return {"active": False, "reason": "future_timestamp"}
        if expires <= current:
            return {"active": False, "reason": "expired"}

        if process_check is not None:
            matched, why = process_check(int(pid), int(start_time))
        else:
            matched, why = procid.process_matches(
                int(pid), int(start_time), notice_boot_id
            )
        if matched is True:
            return {"active": True, "reason": "ok"}
        if why not in _PROCESS_REASONS:
            why = "process_gone"
        return {"active": False, "reason": why}
    except Exception:
        return {"active": False, "reason": "unreadable"}
