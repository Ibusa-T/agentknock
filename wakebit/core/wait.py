# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
wakebit.core.wait — Read-only unread message inspection & blocking wait.

Provides `list_unread` and `wait_for_unread` for passive / self-wake consumers
(e.g. Claude Code background tasks) without modifying mailbox state, markers,
or `read.json`, and without exposing message content or filesystem paths.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import stat
import time
from typing import Any, Final, Mapping, Optional, Sequence

from wakebit.core.mailbox import sanitize_title
from wakebit.core.pathsafe import (
    ensure_within_root,
    is_safe_path_id,
    require_safe_path_id,
)

DEFAULT_WAIT_TIMEOUT_SEC: Final[float] = 1500.0
MAX_WAIT_TIMEOUT_SEC: Final[float] = 7200.0
DEFAULT_WAIT_INTERVAL_SEC: Final[float] = 2.0
COALESCE_WAIT_SEC: Final[float] = 0.5
DEFAULT_WAIT_SCAN_LIMIT: Final[int] = 1000
DEFAULT_WAIT_MAX_ENTRIES: Final[int] = 20000
DEFAULT_WAIT_RESULT_LIMIT: Final[int] = 20


class WaitUsageError(ValueError):
    """Raised when `wait` receives invalid user-supplied parameters."""


def _is_reparse_or_symlink(path: Path) -> bool:
    """Return True if path is a symlink or Windows reparse point."""
    if path.is_symlink():
        return True
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(reparse_flag and (attrs & reparse_flag))


def _reject_links_along_path(root: Path, target: Path, *, what: str) -> None:
    """Fail closed if any path segment under `root` is a symlink or reparse point."""
    rel_parts = target.relative_to(root).parts
    cur = root
    for part in rel_parts:
        cur = cur / part
        if _is_reparse_or_symlink(cur):
            raise ValueError(f"{what} must not contain a symlink or reparse point")


def _validate_ignore_ids(ignore_ids: Optional[Sequence[str]]) -> frozenset[str]:
    if ignore_ids is None:
        return frozenset()
    if isinstance(ignore_ids, (str, bytes)):
        raise WaitUsageError("ignore_ids must be a sequence of safe IDs")
    cleaned: set[str] = set()
    for mid in ignore_ids:
        try:
            require_safe_path_id(mid, what="ignore_id")
        except ValueError as exc:
            raise WaitUsageError(str(exc)) from exc
        cleaned.add(mid)
    return frozenset(cleaned)


def _validate_finite_number(value: object, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise WaitUsageError(f"{name} must be a number")
    num = float(value)
    if not math.isfinite(num):
        raise WaitUsageError(f"{name} must be finite")
    return num


def _read_read_map_readonly(read_file: Path) -> dict[str, object]:
    if not read_file.exists():
        return {}
    if not read_file.is_file():
        raise OSError("read.json is not a regular file")
    raw = read_file.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        loaded = json.loads(raw.decode("utf-8"))
        if isinstance(loaded, dict):
            return loaded
    except (UnicodeDecodeError, json.JSONDecodeError):
        pass
    return {}


def list_unread(
    self_id: str,
    *,
    brain_dir: Path,
    ignore_ids: Optional[Sequence[str]] = None,
    max_scan: int = DEFAULT_WAIT_SCAN_LIMIT,
    max_total_entries: Optional[int] = None,
) -> list[str]:
    """Return unread message IDs under `brain_dir/<self_id>` without mutating state."""
    try:
        require_safe_path_id(self_id, what="self_id")
    except ValueError as exc:
        raise WaitUsageError(str(exc)) from exc

    if isinstance(max_scan, bool) or not isinstance(max_scan, int) or max_scan <= 0:
        raise WaitUsageError("max_scan must be a positive integer")

    eff_max_entries = DEFAULT_WAIT_MAX_ENTRIES if max_total_entries is None else max_total_entries
    if isinstance(eff_max_entries, bool) or not isinstance(eff_max_entries, int) or eff_max_entries <= 0:
        raise WaitUsageError("max_total_entries must be a positive integer")

    ignore_set = _validate_ignore_ids(ignore_ids)

    msg_dir = brain_dir / self_id / ".system_generated" / "messages"
    undelivered_dir = msg_dir / "undelivered"
    read_file = msg_dir / "read.json"

    ensure_within_root(brain_dir, msg_dir, what="messages dir")
    _reject_links_along_path(brain_dir, msg_dir, what="messages dir")
    _reject_links_along_path(brain_dir, undelivered_dir, what="undelivered dir")
    _reject_links_along_path(brain_dir, read_file, what="read.json")

    if msg_dir.exists() and not msg_dir.is_dir():
        raise OSError("messages path is not a directory")

    read_map = _read_read_map_readonly(read_file)

    if not undelivered_dir.exists():
        return []
    if not undelivered_dir.is_dir():
        raise OSError("undelivered path is not a directory")

    found: list[tuple[int, str]] = []
    total_entries = 0
    unread_scanned = 0
    with os.scandir(undelivered_dir) as it:
        for entry in it:
            if entry.name.startswith("."):
                continue
            entry_path = Path(entry.path)
            if _is_reparse_or_symlink(entry_path):
                raise ValueError("undelivered marker must not be a symlink or reparse point")
            if not is_safe_path_id(entry.name):
                continue
            if not entry.is_file(follow_symlinks=False):
                continue
            total_entries += 1
            if total_entries > eff_max_entries:
                raise OSError(
                    f"undelivered directory exceeded hard entry limit ({eff_max_entries})"
                )
            if read_map.get(entry.name) is True or entry.name in ignore_set:
                continue
            unread_scanned += 1
            try:
                mtime_ns = entry.stat(follow_symlinks=False).st_mtime_ns
            except OSError:
                mtime_ns = 0
            found.append((mtime_ns, entry.name))
            if unread_scanned >= max_scan:
                break

    found.sort(key=lambda item: (item[0], item[1]))
    return [mid for _, mid in found]


def _read_unread_summary(
    *,
    brain_dir: Path,
    msg_dir: Path,
    message_id: str,
) -> dict[str, Any]:
    """Read safe metadata for one unread message ID without reading/emitting content."""
    require_safe_path_id(message_id, what="message_id")
    json_path = msg_dir / f"{message_id}.json"
    ensure_within_root(brain_dir, json_path, what="message json")
    _reject_links_along_path(brain_dir, json_path, what="message json")

    summary: dict[str, Any] = {"message_id": message_id}
    if not json_path.exists():
        return summary
    if not json_path.is_file():
        raise OSError("message json is not a regular file")

    try:
        raw = json_path.read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):
            raw = raw[3:]
        data = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return summary

    if not isinstance(data, dict):
        return summary

    sender = data.get("sender")
    if isinstance(sender, str) and sender:
        summary["sender"] = sender

    chain = data.get("chain")
    if isinstance(chain, Mapping):
        short_val = chain.get("short")
        topic_val = (
            short_val
            if isinstance(short_val, str) and short_val
            else chain.get("topic")
        )
        if isinstance(topic_val, str) and topic_val:
            summary["topic"] = topic_val
        turn_val = chain.get("turn")
        if isinstance(turn_val, int) and not isinstance(turn_val, bool):
            summary["turn"] = turn_val

    render_details = data.get("renderDetails")
    if isinstance(render_details, Mapping) and "messageTitle" in render_details:
        summary["title"] = sanitize_title(render_details.get("messageTitle"))
    elif "title" in data:
        summary["title"] = sanitize_title(data.get("title"))

    return summary


def _build_mail_result(
    self_id: str,
    *,
    brain_dir: Path,
    unread_ids: list[str],
    max_results: int,
    waited_sec: float,
    signal_only: bool = False,
) -> dict[str, Any]:
    msg_dir = brain_dir / self_id / ".system_generated" / "messages"
    truncated = len(unread_ids) > max_results
    selected = unread_ids[:max_results]
    summaries = [
        _read_unread_summary(brain_dir=brain_dir, msg_dir=msg_dir, message_id=mid)
        for mid in selected
    ]
    if signal_only:
        # Only the message id and an integer turn: nothing a sender can choose as text.
        # (`sender` is not shown either: this reader does not validate its format.)
        slim: list[dict[str, Any]] = []
        for item in summaries:
            entry: dict[str, Any] = {"message_id": item["message_id"]}
            turn = item.get("turn")
            if isinstance(turn, int) and not isinstance(turn, bool):
                entry["turn"] = turn
            slim.append(entry)
        return {
            "ok": True,
            "action": "wait",
            "result": "mail",
            "unread": slim,
            "truncated": truncated,
            "waited_sec": waited_sec,
            "signal_only": True,
        }
    out: dict[str, Any] = {
        "ok": True,
        "action": "wait",
        "result": "mail",
        "unread": summaries,
        "truncated": truncated,
        "waited_sec": waited_sec,
    }
    if any("title" in item for item in summaries):
        out["untrusted_fields"] = ["title"]
    return out


def wait_for_unread(
    self_id: str,
    *,
    brain_dir: Path,
    timeout_sec: float = DEFAULT_WAIT_TIMEOUT_SEC,
    interval_sec: float = DEFAULT_WAIT_INTERVAL_SEC,
    coalesce_sec: float = COALESCE_WAIT_SEC,
    ignore_ids: Optional[Sequence[str]] = None,
    max_scan: int = DEFAULT_WAIT_SCAN_LIMIT,
    max_total_entries: Optional[int] = None,
    max_results: int = DEFAULT_WAIT_RESULT_LIMIT,
    signal_only: bool = False,
) -> dict[str, Any]:
    """Wait read-only until at least one unread message arrives or `timeout_sec` expires."""
    timeout_val = _validate_finite_number(timeout_sec, name="timeout")
    if timeout_val <= 0 or timeout_val > MAX_WAIT_TIMEOUT_SEC:
        raise WaitUsageError(
            f"timeout must be > 0 and <= {int(MAX_WAIT_TIMEOUT_SEC)} seconds"
        )

    interval_val = _validate_finite_number(interval_sec, name="interval")
    if interval_val <= 0:
        raise WaitUsageError("interval must be > 0")

    coalesce_val = _validate_finite_number(coalesce_sec, name="coalesce_sec")
    if coalesce_val < 0:
        raise WaitUsageError("coalesce_sec must be >= 0")

    if isinstance(max_results, bool) or not isinstance(max_results, int) or max_results <= 0:
        raise WaitUsageError("max_results must be a positive integer")

    start_mono = time.monotonic()
    deadline = start_mono + timeout_val

    unread_ids = list_unread(
        self_id,
        brain_dir=brain_dir,
        ignore_ids=ignore_ids,
        max_scan=max_scan,
        max_total_entries=max_total_entries,
    )
    if unread_ids:
        return _build_mail_result(
            self_id,
            brain_dir=brain_dir,
            unread_ids=unread_ids,
            max_results=max_results,
            waited_sec=round(time.monotonic() - start_mono, 3),
            signal_only=signal_only,
        )

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {
                "ok": True,
                "action": "wait",
                "result": "timeout",
                "unread": [],
                "truncated": False,
                "waited_sec": round(time.monotonic() - start_mono, 3),
            }

        time.sleep(min(interval_val, remaining))

        unread_ids = list_unread(
            self_id,
            brain_dir=brain_dir,
            ignore_ids=ignore_ids,
            max_scan=max_scan,
            max_total_entries=max_total_entries,
        )
        if unread_ids:
            coalesce_sleep = min(coalesce_val, max(0.0, deadline - time.monotonic()))
            if coalesce_sleep > 0:
                time.sleep(coalesce_sleep)
                unread_ids = list_unread(
                    self_id,
                    brain_dir=brain_dir,
                    ignore_ids=ignore_ids,
                    max_scan=max_scan,
                    max_total_entries=max_total_entries,
                )
            if not unread_ids:
                continue
            return _build_mail_result(
                self_id,
                brain_dir=brain_dir,
                unread_ids=unread_ids,
                max_results=max_results,
                waited_sec=round(time.monotonic() - start_mono, 3),
                signal_only=signal_only,
            )
