# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
agentknock.topics — Turn Limit & Topic Tree Coordinator.

Implements:
- Per-topic tree metadata (`chain`) stored directly inside message JSON files.
- Single-line content header `[agentknock topic=<short> turn=<N>/<M> id=<uuid>]`
  so text-only runtimes can extract `topic=<short>` without reading JSON keys.
- `start`, `reply`, `render_injected` (existing `send` remains completely unchanged).
- Private per-agent state under `brain/<self_id>/.system_generated/chain_private/`:
  `answered/<message_id>`, `closed_topics.json`, `notices_sent/<parent_id>`,
  and `inbox_cache.json` (incremental scan index preserving full-scan semantics).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Callable, Final, Mapping, Optional, Sequence
import uuid

from agentknock._contract import AliasRegistry, LivenessProbe
from agentknock.core.mailbox import Mailbox, validate_content, validate_sender
from agentknock.core.pathsafe import is_safe_path_id
from agentknock.core.registry import _parse_iso_utc, is_valid_alias

DEFAULT_MAX_TURNS: Final[int] = 50
TURN_LIMIT_NOTICE_TEXT: Final[str] = (
    "[agentknock] This topic reached its turn limit and is closed; replies to it are refused. "
    "Do not resend the same content as a new topic or through another channel. "
    "Report the result so far to your requester and wait for instructions."
)

_SHORT_ALPHABET: Final[str] = "0123456789abcdefghijklmnopqrstuvwxyz"
_SHORT_LEN: Final[int] = 8
_PRIVATE_DIRNAME: Final[str] = "chain_private"
_INBOX_CACHE_FILENAME: Final[str] = "inbox_cache.json"
_INBOX_CACHE_VERSION: Final[int] = 1
_TRANSIENT_WINERRORS: Final[frozenset[int]] = frozenset({5, 32, 33})

_LOCK_MAP_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.Lock] = {}


class TopicError(Exception):
    """Base error for turn-limit and topic-tree operations."""


class TurnLimitReached(TopicError):
    """Raised when `parent.turn + 1 > max_turns` on reply."""


class TopicNotFound(TopicError):
    """Raised when no eligible topic can be resolved for `reply`."""


class TopicClosed(TopicError):
    """Raised when attempting to reply on a closed topic."""


class ReplyToNotice(TopicError):
    """Raised when replying directly to a turn-limit notice message."""


class TopicAmbiguous(TopicError):
    """Raised when a short topic token matches multiple candidate topics."""


@dataclass(frozen=True)
class _InboxEntry:
    msg_id: str
    sender_raw: str
    sender_id: str
    timestamp: datetime
    topic: str
    short: str
    parent: Optional[str]
    turn: int
    max_turns: int
    is_notice: bool


def default_short_generator() -> str:
    """Return a random 8-char lowercase alphanumeric topic tag."""
    return "".join(secrets.choice(_SHORT_ALPHABET) for _ in range(_SHORT_LEN))


def format_topic_header(short: str, turn: int, max_turns: int, message_id: str) -> str:
    """Format the fixed line-1 header visible to text-only runtimes."""
    return f"[agentknock topic={short} turn={turn}/{max_turns} id={message_id}]"


def render_injected(message_json: Mapping[str, Any]) -> str:
    """Reproduce text-only runtime message injection (`timestamp`, `sender`, `priority`, `content`)."""
    ts = str(message_json.get("timestamp", ""))
    sender = str(message_json.get("sender", ""))
    priority = str(message_json.get("priority", ""))
    content = str(message_json.get("content", ""))
    return f"[Message] timestamp={ts} sender={sender} priority={priority} content={content}"


def _lock_for_path(path: Path) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(os.fspath(path)))
    with _LOCK_MAP_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


def _utc_now(clock: Optional[Callable[[], datetime]] = None) -> datetime:
    dt = clock() if clock is not None else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_utc(dt: datetime) -> str:
    utc = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(payload)
        for attempt in range(2):
            try:
                os.replace(tmp, path)
                return
            except OSError as exc:
                winerr = getattr(exc, "winerror", None)
                if attempt == 0 and (winerr in _TRANSIENT_WINERRORS or exc.errno in (13, 16)):
                    time.sleep(0.01)
                    continue
                raise
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = path.read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):
            raw = raw[3:]
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _update_json_dict(path: Path, mutator: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
    lock = _lock_for_path(path)
    with lock:
        current = _read_json_dict(path)
        updated = mutator(current)
        _atomic_write_json(path, updated)
        return updated


def _private_dir(mailbox: Mailbox, self_id: str) -> Path:
    return mailbox.get_messages_dir(self_id).parent / _PRIVATE_DIRNAME


def _read_closed_topics(priv_dir: Path) -> set[str]:
    path = priv_dir / "closed_topics.json"
    with _lock_for_path(path):
        data = _read_json_dict(path)
    closed_map = data.get("closed")
    if not isinstance(closed_map, dict):
        return set()
    return {k for k in closed_map.keys() if isinstance(k, str) and k}


def _record_closed_topic(priv_dir: Path, topic_id: str, now: datetime) -> None:
    path = priv_dir / "closed_topics.json"

    def _mutate(data: dict[str, Any]) -> dict[str, Any]:
        closed_map = data.get("closed")
        out_closed = dict(closed_map) if isinstance(closed_map, dict) else {}
        out_closed[topic_id] = _format_utc(now)
        return {"closed": out_closed}

    _update_json_dict(path, _mutate)


def _read_answered_ids(priv_dir: Path) -> set[str]:
    answered_dir = priv_dir / "answered"
    if not answered_dir.is_dir():
        return set()
    out: set[str] = set()
    try:
        with os.scandir(answered_dir) as it:
            for dirent in it:
                if dirent.name.startswith(".") or not is_safe_path_id(dirent.name):
                    continue
                try:
                    if dirent.is_file(follow_symlinks=False):
                        out.add(dirent.name)
                except OSError:
                    continue
    except OSError:
        return out
    return out


def _mark_answered(priv_dir: Path, msg_ids: Sequence[str]) -> None:
    if not msg_ids:
        return
    answered_dir = priv_dir / "answered"
    answered_dir.mkdir(parents=True, exist_ok=True)
    for mid in msg_ids:
        if not is_safe_path_id(mid):
            continue
        flag_path = answered_dir / mid
        try:
            with open(flag_path, "x", encoding="utf-8") as f:
                f.write(mid)
        except FileExistsError:
            pass


def _try_claim_notice_flag(priv_dir: Path, parent_id: str) -> bool:
    if not is_safe_path_id(parent_id):
        return False
    notices_dir = priv_dir / "notices_sent"
    notices_dir.mkdir(parents=True, exist_ok=True)
    flag_path = notices_dir / parent_id
    try:
        with open(flag_path, "x", encoding="utf-8") as f:
            f.write(parent_id)
        return True
    except FileExistsError:
        return False


def _is_registered_sender_id(
    sender_id: str,
    registry: AliasRegistry,
    probe: Optional[LivenessProbe],
) -> Optional[str]:
    """Check whether `sender_id` is registered using public `AliasRegistry.is_registered_id`."""
    checker = getattr(registry, "is_registered_id", None)
    if callable(checker) and checker(sender_id, probe=probe):
        return sender_id
    return None


def _resolve_self_id(
    sender: str,
    registry: AliasRegistry,
    probe: Optional[LivenessProbe],
) -> str:
    if not validate_sender(sender):
        raise ValueError(f"Invalid sender ID: {sender!r}")
    if is_valid_alias(sender):
        resolved = registry.resolve(sender, probe=probe)
        if resolved is not None:
            return resolved
    return sender


def _resolve_msg_sender(
    msg_sender: object,
    registry: AliasRegistry,
    probe: Optional[LivenessProbe],
) -> Optional[str]:
    if not isinstance(msg_sender, str) or "/" in msg_sender:
        return None
    if not validate_sender(msg_sender):
        return None
    resolved = registry.resolve(msg_sender, probe=probe)
    if resolved is not None:
        return resolved
    return _is_registered_sender_id(msg_sender, registry, probe)


def _extract_raw_topic_meta(data: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Extract sender-independent structural metadata from a message dict for caching."""
    chain = data.get("chain")
    if not isinstance(chain, dict):
        return None

    msg_id = data.get("id")
    if not isinstance(msg_id, str) or not is_safe_path_id(msg_id):
        return None
    sender_raw = data.get("sender")
    if not isinstance(sender_raw, str) or "/" in sender_raw or not validate_sender(sender_raw):
        return None

    ts_str = data.get("timestamp")
    if not isinstance(ts_str, str) or _parse_iso_utc(ts_str) is None:
        return None
    if not isinstance(data.get("content"), str):
        return None

    topic = chain.get("topic")
    short = chain.get("short")
    parent = chain.get("parent")
    turn = chain.get("turn")
    max_turns = chain.get("max_turns")
    raw_notice = chain.get("notice", False)

    if not isinstance(topic, str) or not topic.strip():
        return None
    if not isinstance(short, str) or not short.strip():
        return None
    if parent is not None and (not isinstance(parent, str) or not parent.strip()):
        return None
    if isinstance(turn, bool) or not isinstance(turn, int) or turn < 0:
        return None
    if isinstance(max_turns, bool) or not isinstance(max_turns, int) or max_turns < 0:
        return None
    if not isinstance(raw_notice, bool):
        return None

    return {
        "msg_id": msg_id,
        "sender": sender_raw,
        "ts": ts_str,
        "topic": topic,
        "short": short,
        "parent": parent,
        "turn": turn,
        "max_turns": max_turns,
        "notice": raw_notice,
    }


def _is_valid_cached_meta(meta: dict[str, Any]) -> bool:
    """Validate cached raw topic metadata structure so corrupt cache records fall back to disk."""
    msg_id = meta.get("msg_id")
    sender = meta.get("sender")
    ts = meta.get("ts")
    topic = meta.get("topic")
    short = meta.get("short")
    parent = meta.get("parent")
    turn = meta.get("turn")
    max_turns = meta.get("max_turns")
    notice = meta.get("notice")
    return bool(
        isinstance(msg_id, str)
        and is_safe_path_id(msg_id)
        and isinstance(sender, str)
        and isinstance(ts, str)
        and isinstance(topic, str)
        and topic.strip()
        and isinstance(short, str)
        and short.strip()
        and (parent is None or (isinstance(parent, str) and parent.strip()))
        and not isinstance(turn, bool)
        and isinstance(turn, int)
        and turn >= 0
        and not isinstance(max_turns, bool)
        and isinstance(max_turns, int)
        and max_turns >= 0
        and isinstance(notice, bool)
    )


def _meta_to_entry(
    meta: dict[str, Any],
    *,
    registry: AliasRegistry,
    probe: Optional[LivenessProbe],
) -> Optional[_InboxEntry]:
    if not _is_valid_cached_meta(meta):
        return None
    sender_raw = meta["sender"]
    sender_id = _resolve_msg_sender(sender_raw, registry, probe)
    if sender_id is None:
        return None
    ts = _parse_iso_utc(meta["ts"])
    if ts is None:
        return None
    return _InboxEntry(
        msg_id=meta["msg_id"],
        sender_raw=sender_raw,
        sender_id=sender_id,
        timestamp=ts,
        topic=meta["topic"],
        short=meta["short"],
        parent=meta["parent"],
        turn=meta["turn"],
        max_turns=meta["max_turns"],
        is_notice=meta["notice"],
    )


def _parse_inbox_entry(
    data: dict[str, Any],
    *,
    registry: AliasRegistry,
    probe: Optional[LivenessProbe],
) -> Optional[_InboxEntry]:
    meta = _extract_raw_topic_meta(data)
    if meta is None:
        return None
    return _meta_to_entry(meta, registry=registry, probe=probe)


def _load_inbox_cache(cache_path: Path) -> dict[str, dict[str, Any]]:
    with _lock_for_path(cache_path):
        data = _read_json_dict(cache_path)
    if data.get("version") != _INBOX_CACHE_VERSION:
        return {}
    files = data.get("files")
    if not isinstance(files, dict):
        return {}
    return {
        k: v
        for k, v in files.items()
        if isinstance(k, str) and isinstance(v, dict)
    }


def _update_inbox_cache(
    cache_path: Path,
    *,
    updates: dict[str, dict[str, Any]],
    current_names: set[str],
) -> None:
    def _mutate(data: dict[str, Any]) -> dict[str, Any]:
        existing = data.get("files") if data.get("version") == _INBOX_CACHE_VERSION else {}
        merged: dict[str, Any] = {
            k: v
            for k, v in (existing.items() if isinstance(existing, dict) else ())
            if k in current_names
        }
        for name, rec in updates.items():
            if name in current_names:
                merged[name] = rec
        return {"version": _INBOX_CACHE_VERSION, "files": merged}

    try:
        _update_json_dict(cache_path, _mutate)
    except OSError:
        # Cache update failure must never block inbox scanning
        pass


def _scan_inbox(
    mailbox: Mailbox,
    self_id: str,
    *,
    priv_dir: Path,
    registry: AliasRegistry,
    probe: Optional[LivenessProbe],
) -> tuple[list[_InboxEntry], set[str]]:
    """Return `(non_notice_candidates, verified_notice_topics)` using incremental stat cache."""
    messages_dir = mailbox.get_messages_dir(self_id)
    if not messages_dir.is_dir():
        return [], set()

    try:
        dirents = list(os.scandir(messages_dir))
    except OSError:
        return [], set()

    cache_path = priv_dir / _INBOX_CACHE_FILENAME
    cached_files = _load_inbox_cache(cache_path)
    updates: dict[str, dict[str, Any]] = {}
    current_names: set[str] = set()

    candidates: list[_InboxEntry] = []
    notice_topics: set[str] = set()

    for dirent in dirents:
        name = dirent.name
        if name.startswith(".") or name == "read.json" or not name.endswith(".json"):
            continue
        try:
            if not dirent.is_file(follow_symlinks=False):
                continue
            st = dirent.stat(follow_symlinks=False)
        except OSError:
            continue

        current_names.add(name)
        mtime_ns = st.st_mtime_ns
        size = st.st_size

        cached_rec = cached_files.get(name)
        meta: Optional[dict[str, Any]] = None
        cache_hit = False
        if (
            isinstance(cached_rec, dict)
            and cached_rec.get("m") == mtime_ns
            and cached_rec.get("s") == size
            and "d" in cached_rec
        ):
            cached_d = cached_rec.get("d")
            if cached_d is None:
                cache_hit = True
            elif isinstance(cached_d, dict) and _is_valid_cached_meta(cached_d):
                meta = cached_d
                cache_hit = True

        if not cache_hit:
            try:
                raw = Path(dirent.path).read_bytes()
                if b"chain" in raw or b"\\u" in raw:
                    if raw.startswith(b"\xef\xbb\xbf"):
                        raw = raw[3:]
                    data = json.loads(raw.decode("utf-8"))
                    if isinstance(data, dict):
                        meta = _extract_raw_topic_meta(data)
            except Exception:
                meta = None
            updates[name] = {"m": mtime_ns, "s": size, "d": meta}

        if not isinstance(meta, dict):
            continue
        parsed = _meta_to_entry(meta, registry=registry, probe=probe)
        if parsed is None:
            continue
        if parsed.is_notice:
            notice_topics.add(parsed.topic)
        else:
            candidates.append(parsed)

    removed_names = set(cached_files.keys()) - current_names
    if updates or removed_names:
        _update_inbox_cache(cache_path, updates=updates, current_names=current_names)

    return candidates, notice_topics


def _select_parent(entries: list[_InboxEntry], topic_id: str) -> _InboxEntry:
    matching = [e for e in entries if e.topic == topic_id]
    if not matching:
        raise TopicNotFound(f"No parent message found for topic {topic_id!r}")
    return max(matching, key=lambda e: (e.turn, e.timestamp, e.msg_id))


def _resolve_explicit_topic(
    topic: str,
    *,
    candidates: list[_InboxEntry],
    peer_id: str,
    closed_topics: set[str],
    notice_topics: set[str],
) -> str:
    exact_matches = {e.topic for e in candidates if e.topic == topic}
    if exact_matches:
        matched_topic = next(iter(exact_matches))
        if matched_topic in closed_topics:
            raise TopicClosed(f"Topic is closed: {matched_topic!r}")
        return matched_topic
    if topic in closed_topics or topic in notice_topics:
        raise TopicClosed(f"Topic is closed: {topic!r}")

    short_topics = {e.topic for e in candidates if e.short == topic}
    if len(short_topics) > 1:
        peer_narrowed = {e.topic for e in candidates if e.short == topic and e.sender_id == peer_id}
        if peer_narrowed:
            short_topics = peer_narrowed
    if len(short_topics) > 1:
        raise TopicAmbiguous(
            f"Short topic token {topic!r} matches multiple topics: {sorted(short_topics)}"
        )
    if not short_topics:
        raise TopicNotFound(f"No message found matching topic {topic!r}")

    matched_topic = next(iter(short_topics))
    if matched_topic in closed_topics:
        raise TopicClosed(f"Topic is closed: {matched_topic!r}")
    return matched_topic


def _select_topic_auto(
    *,
    candidates: list[_InboxEntry],
    peer_id: str,
    answered_ids: set[str],
    closed_topics: set[str],
) -> str:
    peer_msgs = [e for e in candidates if e.sender_id == peer_id]
    open_peer_msgs = [e for e in peer_msgs if e.msg_id not in answered_ids]

    # 1. Open (unanswered), non-closed topic with this peer -> pick deepest (largest turn)
    active_open_topics: dict[str, tuple[int, datetime, str]] = {}
    for e in open_peer_msgs:
        if e.topic in closed_topics:
            continue
        depth = max((m.turn for m in candidates if m.topic == e.topic), default=e.turn)
        latest_peer_ts = max(m.timestamp for m in peer_msgs if m.topic == e.topic)
        score = (depth, latest_peer_ts, e.topic)
        prev = active_open_topics.get(e.topic)
        if prev is None or score > prev:
            active_open_topics[e.topic] = score
    if active_open_topics:
        return max(active_open_topics.items(), key=lambda item: item[1])[0]

    # 2. Latest non-closed message sent by this peer (allows follow-up reply / final report)
    non_closed_peer_msgs = [e for e in peer_msgs if e.topic not in closed_topics]
    if non_closed_peer_msgs:
        latest = max(non_closed_peer_msgs, key=lambda e: (e.timestamp, e.msg_id))
        return latest.topic

    # 3. Forward: if this peer has NEVER sent any valid message to us, pick latest received message
    if not peer_msgs:
        non_closed_all = [e for e in candidates if e.topic not in closed_topics]
        if non_closed_all:
            latest_any = max(non_closed_all, key=lambda e: (e.timestamp, e.msg_id))
            return latest_any.topic

    if peer_msgs and all(e.topic in closed_topics for e in peer_msgs):
        raise TopicClosed(f"All topics from peer {peer_id!r} are closed")

    raise TopicNotFound(f"No eligible topic found for recipient {peer_id!r}")


class TopicMessenger:
    """Turn-limit & topic-tree coordinator backed by `Mailbox` + `AliasRegistry`."""

    def __init__(
        self,
        mailbox: Mailbox,
        registry: AliasRegistry,
        probe: Optional[LivenessProbe] = None,
        *,
        short_generator: Optional[Callable[[], str]] = None,
        clock: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.mailbox = mailbox
        self.registry = registry
        self.probe = probe
        self.short_generator = short_generator or default_short_generator
        self.clock = clock

    def _resolve_target(self, recipient: str) -> str:
        if not is_valid_alias(recipient):
            raise ValueError(f"Invalid recipient alias: {recipient!r}")
        target_id = self.registry.resolve(recipient, probe=self.probe)
        if target_id is None:
            raise LookupError(f"Recipient alias not found or inactive: {recipient!r}")
        return target_id

    def start(
        self,
        recipient: str,
        content: str,
        *,
        sender: str,
        max_turns: int = DEFAULT_MAX_TURNS,
    ) -> str:
        if isinstance(max_turns, bool) or not isinstance(max_turns, int) or max_turns < 0:
            raise ValueError(f"max_turns must be a non-negative integer: {max_turns!r}")
        validate_content(content)
        target_id = self._resolve_target(recipient)
        _resolve_self_id(sender, self.registry, self.probe)

        msg_id = str(uuid.uuid4())
        short = str(self.short_generator())
        now = _utc_now(self.clock)
        chain = {
            "topic": msg_id,
            "short": short,
            "parent": None,
            "turn": 0,
            "max_turns": max_turns,
        }
        headed = f"{format_topic_header(short, 0, max_turns, msg_id)}\n{content}"
        posted_id, _ = self.mailbox.post(
            target_id,
            headed,
            sender=sender,
            message_id=msg_id,
            now=now,
            chain=chain,
        )
        return posted_id

    def _send_turn_limit_notice(
        self,
        *,
        sender: str,
        self_id: str,
        priv_dir: Path,
        parent: _InboxEntry,
        now: datetime,
    ) -> None:
        peer_id = _resolve_msg_sender(parent.sender_raw, self.registry, self.probe)
        if peer_id is None or peer_id == self_id:
            return
        if not _try_claim_notice_flag(priv_dir, parent.msg_id):
            return
        notice_id = str(uuid.uuid4())
        notice_chain = {
            "topic": parent.topic,
            "short": parent.short,
            "parent": parent.msg_id,
            "turn": parent.turn,
            "max_turns": parent.max_turns,
            "notice": True,
        }
        try:
            self.mailbox.post(
                peer_id,
                TURN_LIMIT_NOTICE_TEXT,
                sender=sender,
                message_id=notice_id,
                now=now,
                chain=notice_chain,
            )
        except Exception:
            # Do not retry notice delivery failure; propagate TurnLimitReached.
            pass

    def reply(
        self,
        recipient: str,
        content: str,
        *,
        sender: str,
        topic: Optional[str] = None,
        in_reply_to: Optional[str] = None,
    ) -> str:
        validate_content(content)
        target_id = self._resolve_target(recipient)
        self_id = _resolve_self_id(sender, self.registry, self.probe)
        priv_dir = _private_dir(self.mailbox, self_id)
        now = _utc_now(self.clock)

        candidates, notice_topics = _scan_inbox(
            self.mailbox,
            self_id,
            priv_dir=priv_dir,
            registry=self.registry,
            probe=self.probe,
        )
        closed_topics = _read_closed_topics(priv_dir) | notice_topics

        if in_reply_to is not None:
            if not isinstance(in_reply_to, str) or not is_safe_path_id(in_reply_to):
                raise TopicNotFound(f"Invalid in_reply_to message ID: {in_reply_to!r}")
            json_path = self.mailbox.get_messages_dir(self_id) / f"{in_reply_to}.json"
            if not json_path.is_file():
                raise TopicNotFound(f"Parent message not found: {in_reply_to!r}")
            data = _read_json_dict(json_path)
            parent_entry = _parse_inbox_entry(data, registry=self.registry, probe=self.probe)
            if parent_entry is None:
                raise TopicNotFound(f"Parent message ineligible or unreadable: {in_reply_to!r}")
            if parent_entry.is_notice:
                raise ReplyToNotice(f"Cannot reply to turn-limit notice {in_reply_to!r}")
            if topic is not None and topic not in (parent_entry.topic, parent_entry.short):
                raise TopicNotFound(
                    f"in_reply_to {in_reply_to!r} does not belong to topic {topic!r}"
                )
            if parent_entry.topic in closed_topics:
                raise TopicClosed(f"Topic is closed: {parent_entry.topic!r}")
            topic_id = parent_entry.topic
        elif topic is not None:
            if not isinstance(topic, str) or not topic.strip():
                raise TopicNotFound(f"Invalid topic selector: {topic!r}")
            topic_id = _resolve_explicit_topic(
                topic.strip(),
                candidates=candidates,
                peer_id=target_id,
                closed_topics=closed_topics,
                notice_topics=notice_topics,
            )
            parent_entry = _select_parent(candidates, topic_id)
        else:
            answered_ids = _read_answered_ids(priv_dir)
            topic_id = _select_topic_auto(
                candidates=candidates,
                peer_id=target_id,
                answered_ids=answered_ids,
                closed_topics=closed_topics,
            )
            parent_entry = _select_parent(candidates, topic_id)

        next_turn = parent_entry.turn + 1
        if next_turn > parent_entry.max_turns:
            _record_closed_topic(priv_dir, topic_id, now)
            self._send_turn_limit_notice(
                sender=sender,
                self_id=self_id,
                priv_dir=priv_dir,
                parent=parent_entry,
                now=now,
            )
            raise TurnLimitReached(
                f"Turn {next_turn} exceeds max_turns={parent_entry.max_turns} on topic {topic_id}"
            )

        msg_id = str(uuid.uuid4())
        chain = {
            "topic": parent_entry.topic,
            "short": parent_entry.short,
            "parent": parent_entry.msg_id,
            "turn": next_turn,
            "max_turns": parent_entry.max_turns,
        }
        headed = (
            f"{format_topic_header(parent_entry.short, next_turn, parent_entry.max_turns, msg_id)}\n"
            f"{content}"
        )
        posted_id, _ = self.mailbox.post(
            target_id,
            headed,
            sender=sender,
            message_id=msg_id,
            now=now,
            chain=chain,
        )
        to_mark = [
            e.msg_id
            for e in candidates
            if e.sender_id == target_id and e.topic == topic_id
        ]
        _mark_answered(priv_dir, to_mark)
        return posted_id


_default_messenger: Optional[TopicMessenger] = None


def _set_default_messenger(messenger: Optional[TopicMessenger]) -> None:
    global _default_messenger
    _default_messenger = messenger


def _get_default_messenger() -> TopicMessenger:
    if _default_messenger is None:
        raise RuntimeError("Default TopicMessenger is not configured")
    return _default_messenger


def start(
    recipient: str,
    content: str,
    *,
    sender: str,
    max_turns: int = DEFAULT_MAX_TURNS,
) -> str:
    return _get_default_messenger().start(
        recipient, content, sender=sender, max_turns=max_turns
    )


def reply(
    recipient: str,
    content: str,
    *,
    sender: str,
    topic: Optional[str] = None,
    in_reply_to: Optional[str] = None,
) -> str:
    return _get_default_messenger().reply(
        recipient, content, sender=sender, topic=topic, in_reply_to=in_reply_to
    )


__all__ = [
    "DEFAULT_MAX_TURNS",
    "ReplyToNotice",
    "TURN_LIMIT_NOTICE_TEXT",
    "TopicAmbiguous",
    "TopicClosed",
    "TopicError",
    "TopicMessenger",
    "TopicNotFound",
    "TurnLimitReached",
    "default_short_generator",
    "format_topic_header",
    "render_injected",
    "reply",
    "start",
]
