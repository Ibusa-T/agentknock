# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
agentknock core.mailbox_ops — Mailbox & Control helper operations.

All functions require explicit directory arguments (`brain_dir`, `control_dir`)
and never reference environment-specific home directories or delivery adapters (R2).
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
from typing import Any, Callable, Collection, Final, Mapping, Optional, Sequence
import uuid

from agentknock._contract import DEAD_LETTER_DIRNAME
from agentknock.core.pathsafe import (
    ensure_within_root,
    is_safe_path_id,
    require_safe_path_id,
)
from agentknock.core.registry import _parse_iso_utc, is_valid_alias

DEFAULT_UNREAD_SCAN_LIMIT: Final[int] = 1000
QUARANTINE_REASONS: Final[frozenset[str]] = frozenset(
    {
        "invalid_sender",
        "unknown_sender",
        "send_failed",
        "stop_unverified",
    }
)
CONTROL_FILE_VERSION: Final[int] = 1
CONTROL_KINDS: Final[frozenset[str]] = frozenset({"stop"})
DEFAULT_CONTROL_PEEK_LIMIT: Final[int] = 50


class ControlNotFoundError(LookupError):
    """Raised when a target control message cannot be found for claim/resolve."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.error_type = "control_not_found"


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
    # Trust caller-supplied root itself (e.g. a symlinked/junctioned brain_dir); reject links under root.
    rel_parts = target.relative_to(root).parts
    cur = root
    for part in rel_parts:
        cur = cur / part
        if _is_reparse_or_symlink(cur):
            raise ValueError(f"{what} must not contain a symlink or reparse point")


def count_unread(
    self_id: str,
    *,
    brain_dir: Path,
    max_scan: int = DEFAULT_UNREAD_SCAN_LIMIT,
) -> int:
    """Read-only unread message count (`undelivered/` entries absent from `read.json`).

    Enumerates `undelivered/` via `os.scandir` with a bounded `max_scan` limit.
    Propagates `OSError` when directory/metadata reads fail (fail-closed for T6).
    """
    require_safe_path_id(self_id, what="self_id")
    if max_scan <= 0:
        raise ValueError("max_scan must be positive")

    msg_dir = brain_dir / self_id / ".system_generated" / "messages"
    undelivered_dir = msg_dir / "undelivered"
    read_file = msg_dir / "read.json"

    ensure_within_root(brain_dir, msg_dir, what="messages dir")
    _reject_links_along_path(brain_dir, undelivered_dir, what="undelivered dir")
    _reject_links_along_path(brain_dir, read_file, what="read.json")

    read_map: dict[str, object] = {}
    if read_file.exists():
        if not read_file.is_file():
            raise OSError(f"read.json is not a regular file: {read_file.name}")
        raw = read_file.read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):
            raw = raw[3:]
        try:
            loaded = json.loads(raw.decode("utf-8"))
            if isinstance(loaded, dict):
                read_map = loaded
        except (UnicodeDecodeError, json.JSONDecodeError):
            read_map = {}

    if not undelivered_dir.exists():
        return 0
    if not undelivered_dir.is_dir():
        raise OSError("undelivered path is not a directory")

    unread = 0
    scanned = 0
    with os.scandir(undelivered_dir) as it:
        for dir_entry in it:
            if dir_entry.name.startswith("."):
                continue
            if not is_safe_path_id(dir_entry.name):
                continue
            try:
                if not dir_entry.is_file(follow_symlinks=False):
                    continue
            except OSError:
                raise
            scanned += 1
            if read_map.get(dir_entry.name) is not True:
                unread += 1
            if scanned >= max_scan:
                break

    return unread


def ack_messages(
    self_id: str,
    message_ids: Sequence[str],
    *,
    brain_dir: Path,
) -> list[str]:
    """Remove `undelivered/` markers and atomically merge entries into `read.json`."""
    require_safe_path_id(self_id, what="self_id")
    if not isinstance(message_ids, Sequence) or isinstance(message_ids, (str, bytes)):
        raise ValueError("message_ids must be a sequence of safe IDs")

    msg_dir = brain_dir / self_id / ".system_generated" / "messages"
    undelivered_dir = msg_dir / "undelivered"
    read_file = msg_dir / "read.json"

    ensure_within_root(brain_dir, msg_dir, what="messages dir")
    _reject_links_along_path(brain_dir, undelivered_dir, what="undelivered dir")
    _reject_links_along_path(brain_dir, read_file, what="read.json")

    validated_ids: list[str] = []
    for mid in message_ids:
        require_safe_path_id(mid, what="message_id")
        marker = undelivered_dir / mid
        ensure_within_root(brain_dir, marker, what="undelivered marker")
        _reject_links_along_path(brain_dir, marker, what="undelivered marker")
        validated_ids.append(mid)

    msg_dir.mkdir(parents=True, exist_ok=True)

    read_map: dict[str, Any] = {}
    if read_file.is_file():
        try:
            loaded = json.loads(read_file.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                read_map = loaded
        except Exception:
            read_map = {}

    acked: list[str] = []
    for mid in validated_ids:
        marker = undelivered_dir / mid
        try:
            marker.unlink(missing_ok=True)
        except OSError:
            pass
        read_map[mid] = True
        acked.append(mid)

    tmp_path = msg_dir / f".read.{uuid.uuid4().hex}.tmp"
    try:
        tmp_path.write_text(
            json.dumps(read_map, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp_path, read_file)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

    return acked


def _read_valid_dead_letter_reason(dl_file: Path, message_id: str) -> Optional[str]:
    """Return existing `reason` if `dl_file` already holds a valid record for `message_id`."""
    if not dl_file.is_file():
        return None
    try:
        raw = dl_file.read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):
            raw = raw[3:]
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    if data.get("id") != message_id:
        return None
    stored_reason = data.get("reason")
    if isinstance(stored_reason, str) and stored_reason in QUARANTINE_REASONS:
        return stored_reason
    return None


def quarantine_message(
    self_id: str,
    message_id: str,
    reason: str,
    *,
    brain_dir: Path,
    now: Optional[datetime] = None,
) -> dict[str, str]:
    """Atomically record metadata under `dead_letter/` and only then ack the message.

    Never moves or modifies the original `<message_id>.json`, and never writes
    sender IDs, content, or paths into the dead-letter record.
    """
    require_safe_path_id(self_id, what="self_id")
    require_safe_path_id(message_id, what="message_id")
    if not isinstance(reason, str) or reason not in QUARANTINE_REASONS:
        raise ValueError(f"Invalid quarantine reason: {reason!r}")

    msg_dir = brain_dir / self_id / ".system_generated" / "messages"
    dl_dir = msg_dir / DEAD_LETTER_DIRNAME
    dl_file = dl_dir / f"{message_id}.json"

    ensure_within_root(brain_dir, dl_file, what="dead_letter file")
    _reject_links_along_path(brain_dir, dl_file, what="dead_letter file")
    _reject_links_along_path(brain_dir, msg_dir / "undelivered" / message_id, what="undelivered marker")
    _reject_links_along_path(brain_dir, msg_dir / "read.json", what="read.json")

    # Preserve existing valid dead_letter evidence and complete ack only (idempotent + crash recovery)
    existing_reason = _read_valid_dead_letter_reason(dl_file, message_id)
    if existing_reason is not None:
        ack_messages(self_id, [message_id], brain_dir=brain_dir)
        return {"message_id": message_id, "reason": existing_reason}

    cur_now = (
        datetime.now(timezone.utc)
        if now is None
        else (now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc))
    )

    # Step 1: atomic write of metadata-only dead_letter record
    dl_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "id": message_id,
        "reason": reason,
        "quarantined_at": cur_now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    }
    tmp_path = dl_dir / f".{message_id}.{uuid.uuid4().hex}.tmp"
    try:
        tmp_path.write_text(
            json.dumps(record, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp_path, dl_file)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

    # Step 2: ack only after Step 1 succeeded
    ack_messages(self_id, [message_id], brain_dir=brain_dir)

    return {"message_id": message_id, "reason": reason}


# ---------------------------------------------------------------------------
# Control messages (`control/<alias>/{pending,held,processed}/<id>.json`)
# ---------------------------------------------------------------------------


def _utc_now(now: Optional[datetime]) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _validate_control_alias(alias: str) -> None:
    if not is_valid_alias(alias) or not is_safe_path_id(alias):
        raise ValueError(f"Invalid alias: {alias!r}")


def _control_paths(control_dir: Path, alias: str) -> tuple[Path, Path, Path, Path]:
    _validate_control_alias(alias)
    alias_dir = control_dir / alias
    ensure_within_root(control_dir, alias_dir, what="control alias dir")
    _reject_links_along_path(control_dir, alias_dir, what="control alias dir")
    return (
        alias_dir,
        alias_dir / "pending",
        alias_dir / "held",
        alias_dir / "processed",
    )


def put_control(
    alias: str,
    control_id: str,
    kind: str,
    sender_id: str,
    *,
    control_dir: Path,
    now: Optional[datetime] = None,
) -> dict[str, str]:
    """Atomically create a body-less control message in `<control_dir>/<alias>/pending/`."""
    _validate_control_alias(alias)
    require_safe_path_id(control_id, what="control_id")
    require_safe_path_id(sender_id, what="sender_id")
    if not isinstance(kind, str) or kind not in CONTROL_KINDS:
        raise ValueError(f"Invalid control kind: {kind!r}")

    _alias_dir, pending_dir, _held_dir, _processed_dir = _control_paths(control_dir, alias)
    target_file = pending_dir / f"{control_id}.json"
    ensure_within_root(control_dir, target_file, what="control pending file")
    _reject_links_along_path(control_dir, target_file, what="control pending file")

    cur_now = _utc_now(now)
    pending_dir.mkdir(parents=True, exist_ok=True)
    record: dict[str, Any] = {
        "version": CONTROL_FILE_VERSION,
        "id": control_id,
        "kind": kind,
        "sender_id": sender_id,
        "created_at": cur_now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    }
    tmp_path = pending_dir / f".{control_id}.{uuid.uuid4().hex}.tmp"
    try:
        tmp_path.write_text(
            json.dumps(record, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp_path, target_file)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

    return {"control_id": control_id, "kind": kind}


def _scan_control_subdir(
    sub_dir: Path,
    where: str,
    *,
    max_per_dir: int,
    cur_now: datetime,
) -> tuple[list[tuple[str, str, str, int, str]], int, bool]:
    """Read-only `os.scandir` over pending/ or held/; never leaks raw sender_id outside."""
    if not sub_dir.exists():
        return ([], 0, False)
    if not sub_dir.is_dir():
        return ([], 1, False)

    records: list[tuple[str, str, str, int, str]] = []
    unreadable = 0
    truncated = False

    try:
        with os.scandir(sub_dir) as it:
            for dir_entry in it:
                if dir_entry.name.startswith("."):
                    continue
                if not dir_entry.name.endswith(".json"):
                    continue
                entry_path = Path(dir_entry.path)
                if _is_reparse_or_symlink(entry_path):
                    # Do not open or follow linked entries; isolate as unreadable so valid stops stay visible.
                    unreadable += 1
                    continue
                try:
                    if not dir_entry.is_file(follow_symlinks=False):
                        continue
                except OSError:
                    unreadable += 1
                    continue

                stem = entry_path.stem
                if not is_safe_path_id(stem):
                    unreadable += 1
                    continue

                try:
                    raw = entry_path.read_bytes()
                    if raw.startswith(b"\xef\xbb\xbf"):
                        raw = raw[3:]
                    data = json.loads(raw.decode("utf-8"))
                except Exception:
                    unreadable += 1
                    continue

                if not isinstance(data, dict):
                    unreadable += 1
                    continue
                if data.get("version") != CONTROL_FILE_VERSION:
                    unreadable += 1
                    continue
                cid = data.get("id")
                kind = data.get("kind")
                sender_id = data.get("sender_id")
                created_dt = _parse_iso_utc(data.get("created_at"))
                if (
                    cid != stem
                    or not is_safe_path_id(cid)
                    or not isinstance(kind, str)
                    or kind not in CONTROL_KINDS
                    or not isinstance(sender_id, str)
                    or not is_safe_path_id(sender_id)
                    or created_dt is None
                ):
                    unreadable += 1
                    continue

                if len(records) >= max_per_dir:
                    truncated = True
                    break

                age_sec = max(0, int((cur_now - created_dt).total_seconds()))
                records.append((str(cid), where, kind, age_sec, sender_id))
    except ValueError:
        raise
    except OSError:
        unreadable += 1

    return (records, unreadable, truncated)


def peek_control(
    alias: str,
    *,
    control_dir: Path,
    max_per_dir: int = DEFAULT_CONTROL_PEEK_LIMIT,
    sender_resolver: Optional[
        Callable[[Collection[str]], Mapping[str, Sequence[str]]]
    ] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Read-only inspection of pending/ and held/ control files for `alias`.

    Never mutates files, wakes targets, or exposes `sender_id` in the output.
    """
    if max_per_dir <= 0:
        raise ValueError("max_per_dir must be positive")
    _alias_dir, pending_dir, held_dir, _processed_dir = _control_paths(control_dir, alias)
    _reject_links_along_path(control_dir, pending_dir, what="control pending dir")
    _reject_links_along_path(control_dir, held_dir, what="control held dir")

    cur_now = _utc_now(now)
    pend_recs, pend_unreadable, pend_trunc = _scan_control_subdir(
        pending_dir, "pending", max_per_dir=max_per_dir, cur_now=cur_now
    )
    held_recs, held_unreadable, held_trunc = _scan_control_subdir(
        held_dir, "held", max_per_dir=max_per_dir, cur_now=cur_now
    )

    all_recs = sorted(held_recs, key=lambda r: r[0]) + sorted(pend_recs, key=lambda r: r[0])
    candidates_map: Mapping[str, Sequence[str]] = {}
    if sender_resolver is not None and all_recs:
        sender_ids = {rec[4] for rec in all_recs}
        candidates_map = sender_resolver(sender_ids)

    items = [
        {
            "control_id": rec[0],
            "where": rec[1],
            "kind": rec[2],
            "age_sec": rec[3],
            "sender_candidates": sorted(set(candidates_map.get(rec[4], ()))),
        }
        for rec in all_recs
    ]

    return {
        "pending_count": len(pend_recs),
        "held_count": len(held_recs),
        "unreadable": pend_unreadable + held_unreadable,
        "truncated": bool(pend_trunc or held_trunc),
        "items": items,
    }


def claim_control(
    alias: str,
    control_id: str,
    *,
    control_dir: Path,
) -> dict[str, str]:
    """Atomically move `pending/<id>.json` to `held/<id>.json` (idempotent if already held)."""
    _validate_control_alias(alias)
    require_safe_path_id(control_id, what="control_id")

    _alias_dir, pending_dir, held_dir, _processed_dir = _control_paths(control_dir, alias)
    pending_file = pending_dir / f"{control_id}.json"
    held_file = held_dir / f"{control_id}.json"

    ensure_within_root(control_dir, pending_file, what="control pending file")
    ensure_within_root(control_dir, held_file, what="control held file")
    _reject_links_along_path(control_dir, pending_file, what="control pending file")
    _reject_links_along_path(control_dir, held_file, what="control held file")

    if pending_file.is_file():
        held_dir.mkdir(parents=True, exist_ok=True)
        os.replace(pending_file, held_file)
        return {"control_id": control_id, "status": "held"}

    if held_file.is_file():
        return {"control_id": control_id, "status": "held"}

    raise ControlNotFoundError(f"Control message not found: {control_id!r}")


def resolve_control(
    alias: str,
    control_id: str,
    *,
    control_dir: Path,
) -> dict[str, str]:
    """Atomically move `held/<id>.json` to `processed/<id>.json` (idempotent if already resolved)."""
    _validate_control_alias(alias)
    require_safe_path_id(control_id, what="control_id")

    _alias_dir, _pending_dir, held_dir, processed_dir = _control_paths(control_dir, alias)
    held_file = held_dir / f"{control_id}.json"
    processed_file = processed_dir / f"{control_id}.json"

    ensure_within_root(control_dir, held_file, what="control held file")
    ensure_within_root(control_dir, processed_file, what="control processed file")
    _reject_links_along_path(control_dir, held_file, what="control held file")
    _reject_links_along_path(control_dir, processed_file, what="control processed file")

    if held_file.is_file():
        processed_dir.mkdir(parents=True, exist_ok=True)
        os.replace(held_file, processed_file)
        return {"control_id": control_id, "status": "processed"}

    if processed_file.is_file():
        return {"control_id": control_id, "status": "processed"}

    raise ControlNotFoundError(f"Control message not found: {control_id!r}")
