# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fixed CLI runner for wakebit operations (status / register / send / start / reply / ack / quarantine / control / state / doctor).

Implements Phase 1-A (single fixed entry point driven by payload.json),
Phase 1-C (explicit locale opt-in; defaults to AgyDeliveryAdapter's "en"
when unspecified), read-only diagnostics (`doctor`), and state protocol
actions (`state`, `quarantine`, `control`).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Mapping, Optional, Sequence
import uuid

from wakebit import Wakebit
from wakebit._contract import (
    AGY_BASE_SUBDIR,
    DEAD_LETTER_DIRNAME,
    REGISTRY_DIRNAME,
    UUID_REGEX,
    DeliveryAdapter,
)
from wakebit.adapters import _linux_proc, _win_console_ctypes
from wakebit.adapters.agy import (
    AgyDeliveryAdapter,
    get_native_status,
    resolve_effective_locales,
)
from wakebit.adapters.agy_tmux import (
    AgyTmuxDeliveryAdapter,
    has_unverified_agy_version,
    wait_notice_trusted,
)
from wakebit.core.mailbox_ops import (
    CONTROL_KINDS,
    ack_messages,
    claim_control,
    peek_control,
    put_control,
    quarantine_message,
    resolve_control,
    _reject_links_along_path,
)
from wakebit.core.platforms import is_claude_id
from wakebit.core.pathsafe import (
    ensure_within_root,
    is_safe_path_id,
    require_safe_path_id,
)
from wakebit.core.probe import AlwaysAliveProbe, FileLockLivenessProbe
from wakebit.core.registry import AliasConflictError, FileSystemAliasRegistry, is_valid_alias
from wakebit.core.state_file import (
    check_alias_ownership,
    publish_transition,
    read_peer_state,
    resolve_sender_candidates,
    touch_state,
)
from wakebit.core.waitnotice import check_wait_notice
from wakebit.topics import (
    DEFAULT_MAX_TURNS,
    TopicError,
)

_UUID_RE = re.compile(UUID_REGEX)
STATES_DIRNAME = "states"
CONTROL_DIRNAME = "control"
DEFAULT_REKNOCK_WAIT_SEC = 0.5
MAX_REKNOCK_WAIT_SEC = 10.0
STATE_GET_MAX_ALIASES = 100
_BUSY_STATE_KINDS = frozenset({"reception", "elaboration", "run", "send", "check"})


def _is_safe_path_token(value: object) -> bool:
    if not isinstance(value, str) or not value or value != value.strip():
        return False
    if value in (".", "..") or "/" in value or "\\" in value:
        return False
    return Path(value).name == value


def _normalize_optional_locale(value: object) -> Optional[str]:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned if cleaned else None


def _is_valid_identity(identity: object) -> bool:
    return bool(
        isinstance(identity, tuple)
        and len(identity) == 2
        and isinstance(identity[0], int)
        and not isinstance(identity[0], bool)
        and isinstance(identity[1], int)
        and not isinstance(identity[1], bool)
        and identity[0] > 0
        and identity[1] > 0
    )


def check_target_status(
    target_id: str,
    *,
    presence_dir: Optional[Path] = None,
) -> dict[str, Any]:
    if not _is_safe_path_token(target_id):
        return {
            "alive": False,
            "reason": "invalid_target_id",
            "pid": None,
            "start_time": None,
        }

    p_dir = (
        presence_dir
        if presence_dir is not None
        else (Path.home() / AGY_BASE_SUBDIR / "presence")
    )
    lock_file = p_dir / f"{target_id}.lock"
    try:
        exists = lock_file.is_file()
    except PermissionError:
        return {
            "alive": False,
            "reason": "permission_denied",
            "pid": None,
            "start_time": None,
        }
    if not exists:
        return {
            "alive": False,
            "reason": "lock_missing",
            "pid": None,
            "start_time": None,
        }

    # status 照合は AttachConsole を伴わないため same_session_only=False で判定する
    if sys.platform.startswith("linux"):
        identity = _linux_proc.find_process_by_lock_path(str(lock_file))
    else:
        identity = _win_console_ctypes.find_process_by_lock_path(
            str(lock_file),
            allowed_images=("agy.exe",),
            same_session_only=False,
        )
    if not _is_valid_identity(identity):
        return {
            "alive": False,
            "reason": "process_not_found_or_ambiguous",
            "pid": None,
            "start_time": None,
        }

    pid, start_time = identity  # type: ignore[misc]
    return {
        "alive": True,
        "reason": "ok",
        "pid": int(pid),
        "start_time": int(start_time),
    }


def run_status(
    payload: dict[str, Any],
    *,
    presence_dir: Optional[Path] = None,
) -> dict[str, Any]:
    targets = payload.get("targets", [])
    if not isinstance(targets, list):
        raise ValueError("payload 'targets' must be a list")

    results: list[dict[str, Any]] = []
    for t in targets:
        if not isinstance(t, dict):
            raise ValueError("each target entry must be a JSON object")
        tid = t["target_id"]
        st = check_target_status(tid, presence_dir=presence_dir)
        results.append(
            {
                "alias": t.get("alias", ""),
                "target_id": tid,
                "role": t.get("role", ""),
                **st,
            }
        )
    return {"ok": True, "action": "status", "results": results}


def knock(
    target_id: str,
    *,
    adapter: DeliveryAdapter,
) -> dict[str, Any]:
    """Perform a single wakeup attempt without retries and return `{woke, detail}`."""
    woke = bool(adapter.wake(target_id))
    detail = getattr(adapter, "last_wake_detail", None)
    return {"woke": woke, "detail": detail}


def _extract_state_kind(states: Mapping[str, Any], alias: str) -> str:
    raw = states.get(alias)
    if isinstance(raw, Mapping):
        return str(raw.get("kind", "unknown"))
    if isinstance(raw, str):
        return raw
    return "unknown"


def reknock_if_idle(
    failed: Sequence[Mapping[str, Any]],
    *,
    states: Mapping[str, Any],
    adapter: DeliveryAdapter,
    wait_sec: float = DEFAULT_REKNOCK_WAIT_SEC,
) -> list[dict[str, Any]]:
    """Wait once then re-knock each failed target exactly once, ordering `idle` first."""
    if not failed:
        return []
    if wait_sec > 0:
        time.sleep(wait_sec)

    ordered_positions = sorted(
        range(len(failed)),
        key=lambda i: 0
        if _extract_state_kind(states, str(failed[i].get("alias", ""))) == "idle"
        else 1,
    )
    outcomes: list[dict[str, Any]] = []
    for pos in ordered_positions:
        item = failed[pos]
        tid = str(item["target_id"])
        k_res = knock(tid, adapter=adapter)
        outcomes.append(
            {
                "index": item.get("index", pos),
                "alias": item.get("alias", ""),
                "target_id": tid,
                "woke": k_res["woke"],
                "detail": k_res["detail"],
                "wake_attempts": 2,
            }
        )
    return outcomes


def create_agy_adapter(**adapter_kwargs: Any) -> DeliveryAdapter:
    """Pick the adapter that wakes `agy` on this OS (tmux on Linux, console on Windows)."""
    if sys.platform.startswith("linux"):
        return AgyTmuxDeliveryAdapter(**adapter_kwargs)
    return AgyDeliveryAdapter(**adapter_kwargs)


def _build_delivery_adapter(
    payload: dict[str, Any],
    *,
    cli_wake_locale: Optional[str] = None,
    cli_output_locale: Optional[str] = None,
) -> DeliveryAdapter:
    # 明示指定がある場合のみ渡し、未指定 (None) 時は AgyDeliveryAdapter 既定 ("en" / 環境変数) に委譲する
    wake_locale = _normalize_optional_locale(cli_wake_locale) or _normalize_optional_locale(
        payload.get("wake_locale")
    )
    output_locale = _normalize_optional_locale(cli_output_locale) or _normalize_optional_locale(
        payload.get("output_locale")
    )

    adapter_kwargs: dict[str, Any] = {
        "wake_locale": wake_locale,
        "output_locale": output_locale,
    }
    if "respect_user_typing" in payload:
        adapter_kwargs["respect_user_typing"] = bool(payload["respect_user_typing"])
    return create_agy_adapter(**adapter_kwargs)


def _resolve_reknock_wait_sec(
    payload: dict[str, Any],
    *,
    reknock_wait_sec: Optional[float] = None,
) -> float:
    raw_wait = (
        reknock_wait_sec
        if reknock_wait_sec is not None
        else payload.get("reknock_wait_sec", DEFAULT_REKNOCK_WAIT_SEC)
    )
    if isinstance(raw_wait, bool) or not isinstance(raw_wait, (int, float)):
        raise ValueError("reknock_wait_sec must be a finite number in [0, 10]")
    eff_wait_sec = float(raw_wait)
    if (
        not math.isfinite(eff_wait_sec)
        or eff_wait_sec < 0.0
        or eff_wait_sec > MAX_REKNOCK_WAIT_SEC
    ):
        raise ValueError(
            f"reknock_wait_sec must be finite and in [0, {MAX_REKNOCK_WAIT_SEC}]: {raw_wait!r}"
        )
    return eff_wait_sec


def _localized_conflict_hint(
    *, alias: str, expires_at: str, output_locale: str
) -> str:
    if str(output_locale).strip().lower() == "ja":
        return (
            f"別名 {alias!r} は別の会話に登録されています(期限: {expires_at})。"
            f"別の別名を使うか、持ち主が unregister_self({alias!r}) で解除するか、"
            "target の replace_from に今の持ち主の会話 ID を指定してください。"
        )
    return (
        f"Alias {alias!r} is actively registered to another conversation "
        f"(expires {expires_at}). Use a different alias, ask the current owner "
        f"to call unregister_self({alias!r}), or set replace_from on the target "
        "to the current owner's conversation_id."
    )


def _localized_register_conflict_hint(
    *, alias: str, expires_at: str, output_locale: str
) -> str:
    if str(output_locale).strip().lower() == "ja":
        return (
            f"別名 {alias!r} は別の会話に登録されています(期限: {expires_at})。"
            "別の別名を使ってください。前の会話がもう終わっていると使う人が確かめた場合だけ、"
            'この依頼の JSON に "replace_from" を足し、前の持ち主の会話 ID を入れると引き継げます。'
        )
    return (
        f"Alias {alias!r} is actively registered to another conversation "
        f"(expires {expires_at}). Use a different alias. Only if your user confirms "
        'that the old conversation is finished, add "replace_from" to this request '
        "with the old owner's conversation ID to take the alias over."
    )


def _localized_intra_payload_conflict_hint(*, alias: str, output_locale: str) -> str:
    if str(output_locale).strip().lower() == "ja":
        return f"同じ依頼の中で、別名 {alias!r} に、違う会話IDが指定されています。"
    return (
        f"Different conversation_ids are specified for alias {alias!r} "
        "within the same payload."
    )


def _preflight_alias_targets(
    targets: Sequence[Any],
    *,
    registry: FileSystemAliasRegistry,
    output_locale: str,
    use_topic_error: bool = False,
) -> None:
    """Validate all valid target alias ownerships before delivering or waking any target.

    Malformed target entries, invalid aliases, or unsafe target IDs are skipped
    here so the downstream registration loop fails at the original location with
    its pre-existing exception type and message.
    """
    seen_aliases: dict[str, str] = {}
    for t in targets:
        if not isinstance(t, dict):
            continue
        rf = t.get("replace_from")
        if "replace_from" in t and rf is not None:
            if not isinstance(rf, str) or not rf.strip():
                msg = "target 'replace_from' must be a non-empty string"
                raise _TopicValueError(msg) if use_topic_error else ValueError(msg)

        alias = t.get("alias")
        tid = t.get("target_id")
        if not isinstance(alias, str) or not is_valid_alias(alias):
            continue
        if not isinstance(tid, str) or not tid.strip() or not is_safe_path_id(tid):
            continue

        if alias in seen_aliases and seen_aliases[alias] != tid:
            raise AliasConflictError(
                alias=alias,
                owner_id_prefix=seen_aliases[alias][:8],
                hint=_localized_intra_payload_conflict_hint(
                    alias=alias,
                    output_locale=output_locale,
                ),
            )

        try:
            registry.check_registration_conflict(alias, tid, replace_from=rf)
        except AliasConflictError as exc:
            exp = str(exc.extra.get("expires_at", ""))
            exc.extra["hint"] = _localized_conflict_hint(
                alias=alias,
                expires_at=exp,
                output_locale=output_locale,
            )
            raise

        seen_aliases[alias] = tid


def _target_role(target: Mapping[str, Any], registry: FileSystemAliasRegistry) -> Any:
    """Role to write for a target: what the sender says, else what the agent registered."""
    if "role" in target:
        return target["role"]
    return registry.registered_role(target["alias"], target["target_id"]) or "Agent"


def _is_message_already_read(
    target_id: str,
    msg_id: str,
    *,
    brain_dir: Path,
) -> bool:
    """Check whether a single `msg_id` has already been read (by marker absence or read.json)."""
    require_safe_path_id(target_id, what="target_id")
    require_safe_path_id(msg_id, what="msg_id")

    msg_dir = brain_dir / target_id / ".system_generated" / "messages"
    undelivered_dir = msg_dir / "undelivered"
    marker_path = undelivered_dir / msg_id
    read_file = msg_dir / "read.json"

    ensure_within_root(brain_dir, marker_path, what="undelivered marker")
    ensure_within_root(brain_dir, read_file, what="read.json")
    _reject_links_along_path(brain_dir, marker_path, what="undelivered marker")
    _reject_links_along_path(brain_dir, read_file, what="read.json")

    if undelivered_dir.exists() and not undelivered_dir.is_dir():
        raise OSError("undelivered path is not a directory")

    read_map: dict[str, Any] = {}
    if read_file.exists():
        if not read_file.is_file():
            raise OSError("read.json is not a regular file")
        raw = read_file.read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):
            raw = raw[3:]
        try:
            loaded = json.loads(raw.decode("utf-8"))
            if isinstance(loaded, dict):
                read_map = loaded
        except (UnicodeDecodeError, json.JSONDecodeError):
            read_map = {}

    if read_map.get(msg_id) is True:
        return True
    if not marker_path.exists():
        return True
    if not marker_path.is_file():
        raise OSError("undelivered marker is not a regular file")
    return False


def _wait_notice_trusted(target_id: str, *, presence_dir: Optional[Path] = None) -> bool:
    """Linux only: False if `wakebit launch` recorded an agy version not known to react."""
    if not sys.platform.startswith("linux"):
        return True
    return wait_notice_trusted(target_id, presence_dir=presence_dir)


def _wait_notice_row_if_active(
    target_id: str,
    *,
    msg_id: Optional[str] = None,
    base_dir: Path,
    presence_dir: Optional[Path] = None,
) -> Optional[str]:
    """Return skip wake_detail if target has active wait notice or invalid-notice already-read msg."""
    brain_dir = base_dir / "brain"
    try:
        if presence_dir is not None:
            notice = check_wait_notice(
                target_id, brain_dir=brain_dir, presence_dir=presence_dir
            )
        else:
            notice = check_wait_notice(target_id, brain_dir=brain_dir)
    except Exception:
        return None

    if not isinstance(notice, Mapping):
        return None
    if notice.get("active"):
        try:
            if _wait_notice_trusted(target_id, presence_dir=presence_dir):
                return "skipped_wait_active"
        except Exception:
            return None

    reason = notice.get("reason")
    if reason in ("missing", "invalid_target_id") or not msg_id:
        return None

    try:
        if _is_message_already_read(target_id, msg_id, brain_dir=brain_dir):
            return "skipped_already_read"
    except Exception:
        return None
    return None


def run_send(
    payload: dict[str, Any],
    *,
    cli_wake_locale: Optional[str] = None,
    cli_output_locale: Optional[str] = None,
    state_dir: Optional[Path] = None,
    reknock_wait_sec: Optional[float] = None,
) -> dict[str, Any]:
    sender = payload.get("sender")
    if not isinstance(sender, str) or not sender.strip():
        raise ValueError("payload 'sender' must be a non-empty string")

    targets = payload.get("targets", [])
    if not isinstance(targets, list):
        raise ValueError("payload 'targets' must be a list")

    adapter = _build_delivery_adapter(
        payload,
        cli_wake_locale=cli_wake_locale,
        cli_output_locale=cli_output_locale,
    )
    base_dir = Path.home() / AGY_BASE_SUBDIR
    registry = FileSystemAliasRegistry(registry_dir=base_dir / REGISTRY_DIRNAME)
    agy_client = Wakebit(registry=registry, probe=FileLockLivenessProbe())
    claude_client = Wakebit(registry=registry, probe=AlwaysAliveProbe())
    eff_state_dir = state_dir if state_dir is not None else (base_dir / STATES_DIRNAME)
    eff_wait_sec = _resolve_reknock_wait_sec(payload, reknock_wait_sec=reknock_wait_sec)

    _preflight_alias_targets(
        targets,
        registry=registry,
        output_locale=str(getattr(adapter, "output_locale", "en")),
    )

    # Pass 1: mailbox delivery + peer state check + initial knock in original order
    results: list[dict[str, Any]] = []
    states_by_alias: dict[str, dict[str, Any]] = {}
    failed_knocks: list[dict[str, Any]] = []

    for idx, t in enumerate(targets):
        if not isinstance(t, dict):
            raise ValueError("each target entry must be a JSON object")
        alias = t["alias"]
        tid = t["target_id"]
        role = _target_role(t, registry)
        content = t["content"]
        is_claude = is_claude_id(tid) or bool(
            t.get("is_claude", False)
        )
        should_wake = bool(t.get("wake", True)) and (not is_claude)
        client = claude_client if is_claude else agy_client

        reg_kwargs: dict[str, Any] = {
            "alias": alias,
            "target_id": tid,
            "role": role,
            "ttl_sec": float(t.get("ttl_sec", 86400.0)),
        }
        if t.get("replace_from") is not None:
            reg_kwargs["replace_from"] = t["replace_from"]
        client.register_self(**reg_kwargs)
        msg_id = client.send(
            recipient=alias,
            content=content,
            sender=sender,
        )

        if not should_wake:
            results.append(
                {
                    "alias": alias,
                    "target_id": tid,
                    "msg_id": msg_id,
                    "woke": False,
                    "wake_detail": "skipped_claude_mailbox_only" if is_claude else "skipped",
                }
            )
            continue

        peer = read_peer_state(alias, state_dir=eff_state_dir)
        states_by_alias[alias] = peer
        peer_kind = str(peer.get("kind", "unknown"))

        if peer_kind not in ("idle", "unknown"):
            results.append(
                {
                    "alias": alias,
                    "target_id": tid,
                    "msg_id": msg_id,
                    "woke": False,
                    "wake_detail": "skipped_peer_state",
                    "peer_state": peer_kind,
                }
            )
            continue

        wait_skip_detail = _wait_notice_row_if_active(
            tid, msg_id=msg_id, base_dir=base_dir
        )
        if wait_skip_detail is not None:
            results.append(
                {
                    "alias": alias,
                    "target_id": tid,
                    "msg_id": msg_id,
                    "woke": False,
                    "wake_detail": wait_skip_detail,
                }
            )
            continue

        k_res = knock(tid, adapter=adapter)
        row: dict[str, Any] = {
            "alias": alias,
            "target_id": tid,
            "msg_id": msg_id,
            "woke": k_res["woke"],
            "wake_detail": k_res["detail"],
        }
        results.append(row)
        if not k_res["woke"]:
            failed_knocks.append({"index": idx, "alias": alias, "target_id": tid})

    # Pass 2: single re-knock only for targets whose initial knock executed and failed
    if failed_knocks:
        rk_outcomes = reknock_if_idle(
            failed_knocks,
            states=states_by_alias,
            adapter=adapter,
            wait_sec=eff_wait_sec,
        )
        for rk in rk_outcomes:
            row = results[int(rk["index"])]
            row["woke"] = rk["woke"]
            row["wake_detail"] = rk["detail"]
            row["wake_attempts"] = rk["wake_attempts"]

    return {"ok": True, "action": "send", "results": results}


_TOPIC_FIXED_MESSAGES: dict[str, dict[str, str]] = {
    "TurnLimitReached": {
        "ja": (
            "[wakebit] ターン上限に達したため、この返信は送られませんでした。"
            "この話し合いは終了です。同じ内容を、start で新しい話題にして送り直したり、"
            "send や別の宛先・別の経路で送ったりしないでください。"
            "依頼者(または上位のエージェント)に、ここまでの結果と、"
            "上限に達したことを報告して、返事を待ってください。"
        ),
        "en": (
            "[wakebit] This reply was NOT sent: the turn limit has been reached "
            "and this conversation is over. Do not resend the same content as a new topic "
            "with start, or through send, another recipient, or any other channel. "
            "Report the result so far, and that the limit was reached, to your requester "
            "(or the supervising agent), and wait for their reply."
        ),
    },
    "TopicClosed": {
        "ja": (
            "[wakebit] この話題は、ターン上限に達して閉じています"
            "(終了の知らせには、返信できません)。返信は送られませんでした。"
            "同じ内容を、start で新しい話題にして送り直したり、"
            "send や別の宛先・別の経路で送ったりしないでください。"
            "依頼者(または上位のエージェント)に、ここまでの結果と、"
            "上限に達したことを報告して、返事を待ってください。"
        ),
        "en": (
            "[wakebit] This topic is closed (a turn-limit notice cannot be replied to). "
            "This reply was NOT sent. Do not resend the same content as a new topic "
            "with start, or through send, another recipient, or any other channel. "
            "Report the result so far, and that the limit was reached, to your requester "
            "(or the supervising agent), and wait for their reply."
        ),
    },
    "ReplyToNotice": {
        "ja": (
            "[wakebit] この話題は、ターン上限に達して閉じています"
            "(終了の知らせには、返信できません)。返信は送られませんでした。"
            "同じ内容を、start で新しい話題にして送り直したり、"
            "send や別の宛先・別の経路で送ったりしないでください。"
            "依頼者(または上位のエージェント)に、ここまでの結果と、"
            "上限に達したことを報告して、返事を待ってください。"
        ),
        "en": (
            "[wakebit] This topic is closed (a turn-limit notice cannot be replied to). "
            "This reply was NOT sent. Do not resend the same content as a new topic "
            "with start, or through send, another recipient, or any other channel. "
            "Report the result so far, and that the limit was reached, to your requester "
            "(or the supervising agent), and wait for their reply."
        ),
    },
    "TopicNotFound": {
        "ja": (
            "[wakebit] 返信先の話題が見つかりません。"
            "受け取ったメッセージの 1 行目の見出し `[topic=… ]` の `topic=` の値を、"
            "そのまま `topic` に写してください。"
            "見出しの無い(従来の)メッセージへの返事は、send を使ってください。"
        ),
        "en": (
            "[wakebit] Reply topic not found. Copy the `topic=` value from the "
            "line-1 header `[topic=...]` of the received message into `topic`. "
            "To reply to a legacy message without a header, use `send`."
        ),
    },
    "TopicAmbiguous": {
        "ja": (
            "[wakebit] 同じ短い ID の話題が複数あり、決められません。"
            "見出しの `id=` の値を、`in_reply_to` に写してください。"
        ),
        "en": (
            "[wakebit] Multiple topics share the same short ID and cannot be disambiguated. "
            "Copy the `id=` value from the header into `in_reply_to`."
        ),
    },
}

_REPLY_MAX_TURNS_REJECTED: dict[str, str] = {
    "ja": (
        "[wakebit] reply では max_turns を指定できません。"
        "ターン上限は、話し合いを始めた start で決まり、返信は親から引き継ぎます。"
        "この返信は送られませんでした。max_turns を外して、reply をやり直してください。"
    ),
    "en": (
        "[wakebit] reply does not accept max_turns: the turn limit is set by start "
        "and inherited by every reply. This reply was NOT sent. "
        "Remove max_turns and call reply again."
    ),
}


class _LocalizedTopicOpError(TopicError):
    """Wraps a TopicError with fixed localized text and CLI `extra['message']`."""

    def __init__(self, error_type: str, message: str) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.extra = {"message": message}


class _TopicValueError(ValueError):
    """ValueError carrying explicit `error_type` and `message` for CLI JSON."""

    def __init__(self, msg: str) -> None:
        super().__init__(msg)
        self.error_type = "ValueError"
        self.extra = {"message": msg}


def _localized_topic_error(exc: TopicError, *, output_locale: str) -> _LocalizedTopicOpError:
    err_type = type(exc).__name__
    catalog = _TOPIC_FIXED_MESSAGES.get(err_type)
    if catalog is None:
        msg = str(exc)
    else:
        loc = "ja" if str(output_locale).strip().lower() == "ja" else "en"
        msg = catalog[loc]
    return _LocalizedTopicOpError(err_type, msg)


class _ClaudeRosterProbe:
    """Treat known mailbox-only roster IDs as alive and delegate others to inner probe."""

    def __init__(self, inner: Optional[Any] = None) -> None:
        self._inner = inner if inner is not None else FileLockLivenessProbe()

    def is_alive(self, target_id: str) -> bool:
        if is_claude_id(target_id):
            return True
        return self._inner.is_alive(target_id)


def _run_topic_op(
    action_name: str,
    payload: dict[str, Any],
    *,
    cli_wake_locale: Optional[str] = None,
    cli_output_locale: Optional[str] = None,
    state_dir: Optional[Path] = None,
    reknock_wait_sec: Optional[float] = None,
) -> dict[str, Any]:
    sender = payload.get("sender")
    if not isinstance(sender, str) or not sender.strip():
        raise _TopicValueError("payload 'sender' must be a non-empty string")

    targets = payload.get("targets", [])
    if not isinstance(targets, list):
        raise _TopicValueError("payload 'targets' must be a list")
    if len(targets) != 1:
        raise _TopicValueError(
            f"payload 'targets' for action {action_name!r} must contain exactly 1 target (got {len(targets)})"
        )

    adapter = _build_delivery_adapter(
        payload,
        cli_wake_locale=cli_wake_locale,
        cli_output_locale=cli_output_locale,
    )
    base_dir = Path.home() / AGY_BASE_SUBDIR
    registry = FileSystemAliasRegistry(registry_dir=base_dir / REGISTRY_DIRNAME)
    agy_client = Wakebit(registry=registry, probe=_ClaudeRosterProbe())
    claude_client = Wakebit(registry=registry, probe=AlwaysAliveProbe())
    eff_state_dir = state_dir if state_dir is not None else (base_dir / STATES_DIRNAME)
    eff_wait_sec = _resolve_reknock_wait_sec(payload, reknock_wait_sec=reknock_wait_sec)

    t = targets[0]
    if not isinstance(t, dict):
        raise _TopicValueError("each target entry must be a JSON object")
    eff_output_locale = str(getattr(adapter, "output_locale", "en"))
    if action_name == "reply" and "max_turns" in t:
        loc = "ja" if eff_output_locale.strip().lower() == "ja" else "en"
        raise _TopicValueError(_REPLY_MAX_TURNS_REJECTED[loc])
    _preflight_alias_targets(
        targets,
        registry=registry,
        output_locale=eff_output_locale,
        use_topic_error=True,
    )
    alias = t["alias"]
    tid = t["target_id"]
    role = _target_role(t, registry)
    content = t["content"]
    is_claude = is_claude_id(tid) or bool(
        t.get("is_claude", False)
    )
    should_wake = bool(t.get("wake", True)) and (not is_claude)
    client = claude_client if is_claude else agy_client

    reg_kwargs: dict[str, Any] = {
        "alias": alias,
        "target_id": tid,
        "role": role,
        "ttl_sec": float(t.get("ttl_sec", 86400.0)),
    }
    if t.get("replace_from") is not None:
        reg_kwargs["replace_from"] = t["replace_from"]
    client.register_self(**reg_kwargs)
    try:
        if action_name == "start":
            max_turns = t["max_turns"] if "max_turns" in t else DEFAULT_MAX_TURNS
            msg_id = client.start(
                recipient=alias,
                content=content,
                sender=sender,
                max_turns=max_turns,
            )
        else:
            msg_id = client.reply(
                recipient=alias,
                content=content,
                sender=sender,
                topic=t.get("topic"),
                in_reply_to=t.get("in_reply_to"),
            )
    except TopicError as exc:
        raise _localized_topic_error(exc, output_locale=adapter.output_locale) from exc

    posted = client.mailbox.read_message(tid, msg_id)
    chain = posted.get("chain") if isinstance(posted, dict) else None
    if not isinstance(chain, dict):
        raise RuntimeError(f"Posted topic message missing 'chain' metadata: {msg_id!r}")

    topic_extra = {
        "topic": chain["short"],
        "turn": chain["turn"],
        "max_turns": chain["max_turns"],
    }

    if not should_wake:
        row: dict[str, Any] = {
            "alias": alias,
            "target_id": tid,
            "msg_id": msg_id,
            "woke": False,
            "wake_detail": "skipped_claude_mailbox_only" if is_claude else "skipped",
            **topic_extra,
        }
        return {"ok": True, "action": action_name, "results": [row]}

    peer = read_peer_state(alias, state_dir=eff_state_dir)
    peer_kind = str(peer.get("kind", "unknown"))
    if peer_kind not in ("idle", "unknown"):
        row = {
            "alias": alias,
            "target_id": tid,
            "msg_id": msg_id,
            "woke": False,
            "wake_detail": "skipped_peer_state",
            "peer_state": peer_kind,
            **topic_extra,
        }
        return {"ok": True, "action": action_name, "results": [row]}

    wait_skip_detail = _wait_notice_row_if_active(
        tid, msg_id=msg_id, base_dir=base_dir
    )
    if wait_skip_detail is not None:
        row = {
            "alias": alias,
            "target_id": tid,
            "msg_id": msg_id,
            "woke": False,
            "wake_detail": wait_skip_detail,
            **topic_extra,
        }
        return {"ok": True, "action": action_name, "results": [row]}

    k_res = knock(tid, adapter=adapter)
    row = {
        "alias": alias,
        "target_id": tid,
        "msg_id": msg_id,
        "woke": k_res["woke"],
        "wake_detail": k_res["detail"],
        **topic_extra,
    }
    if not k_res["woke"]:
        rk_outcomes = reknock_if_idle(
            [{"index": 0, "alias": alias, "target_id": tid}],
            states={alias: peer},
            adapter=adapter,
            wait_sec=eff_wait_sec,
        )
        if rk_outcomes:
            rk = rk_outcomes[0]
            row["woke"] = rk["woke"]
            row["wake_detail"] = rk["detail"]
            row["wake_attempts"] = rk["wake_attempts"]

    return {"ok": True, "action": action_name, "results": [row]}


def run_start(
    payload: dict[str, Any],
    *,
    cli_wake_locale: Optional[str] = None,
    cli_output_locale: Optional[str] = None,
    state_dir: Optional[Path] = None,
    reknock_wait_sec: Optional[float] = None,
) -> dict[str, Any]:
    return _run_topic_op(
        "start",
        payload,
        cli_wake_locale=cli_wake_locale,
        cli_output_locale=cli_output_locale,
        state_dir=state_dir,
        reknock_wait_sec=reknock_wait_sec,
    )


def run_reply(
    payload: dict[str, Any],
    *,
    cli_wake_locale: Optional[str] = None,
    cli_output_locale: Optional[str] = None,
    state_dir: Optional[Path] = None,
    reknock_wait_sec: Optional[float] = None,
) -> dict[str, Any]:
    return _run_topic_op(
        "reply",
        payload,
        cli_wake_locale=cli_wake_locale,
        cli_output_locale=cli_output_locale,
        state_dir=state_dir,
        reknock_wait_sec=reknock_wait_sec,
    )


def run_ack(
    payload: dict[str, Any],
    *,
    brain_dir: Optional[Path] = None,
) -> dict[str, Any]:
    self_id = payload.get("self_id")
    if not _is_safe_path_token(self_id):
        raise ValueError(f"Invalid self_id: {self_id!r}")

    message_ids = payload.get("message_ids", [])
    if not isinstance(message_ids, list):
        raise ValueError("payload 'message_ids' must be a list")

    b_dir = (
        brain_dir
        if brain_dir is not None
        else (Path.home() / AGY_BASE_SUBDIR / "brain")
    )
    acked = ack_messages(str(self_id), message_ids, brain_dir=b_dir)
    return {"ok": True, "action": "ack", "acked": acked}


def run_quarantine(
    payload: dict[str, Any],
    *,
    brain_dir: Optional[Path] = None,
) -> dict[str, Any]:
    self_id = payload.get("self_id")
    if not isinstance(self_id, str):
        raise ValueError("payload 'self_id' must be a string")
    message_id = payload.get("message_id")
    if not isinstance(message_id, str):
        raise ValueError("payload 'message_id' must be a string")
    reason = payload.get("reason")
    if not isinstance(reason, str):
        raise ValueError("payload 'reason' must be a string")

    b_dir = (
        brain_dir
        if brain_dir is not None
        else (Path.home() / AGY_BASE_SUBDIR / "brain")
    )
    res = quarantine_message(self_id, message_id, reason, brain_dir=b_dir)
    return {
        "ok": True,
        "action": "quarantine",
        "message_id": res["message_id"],
        "reason": res["reason"],
    }


def run_state(
    payload: dict[str, Any],
    *,
    state_dir: Optional[Path] = None,
    registry_dir: Optional[Path] = None,
    brain_dir: Optional[Path] = None,
    control_dir: Optional[Path] = None,
) -> dict[str, Any]:
    eff_base = Path.home() / AGY_BASE_SUBDIR
    eff_state_dir = state_dir if state_dir is not None else (eff_base / STATES_DIRNAME)
    eff_registry_dir = (
        registry_dir if registry_dir is not None else (eff_base / REGISTRY_DIRNAME)
    )
    eff_brain_dir = brain_dir if brain_dir is not None else (eff_base / "brain")
    eff_control_dir = (
        control_dir if control_dir is not None else (eff_base / CONTROL_DIRNAME)
    )

    op = payload.get("op")
    if op == "set":
        alias = payload.get("alias")
        self_id = payload.get("self_id")
        to_state = payload.get("state")
        if not isinstance(alias, str):
            raise ValueError("payload 'alias' must be a string")
        if not isinstance(self_id, str):
            raise ValueError("payload 'self_id' must be a string")
        if not isinstance(to_state, str):
            raise ValueError("payload 'state' must be a string")
        raw_role = payload.get("role", "")
        role = "" if raw_role is None else str(raw_role)
        resume_to = payload.get("resume_to")
        if resume_to is not None and not isinstance(resume_to, str):
            raise ValueError("payload 'resume_to' must be a string or null")

        res = publish_transition(
            alias,
            self_id,
            to_state,
            state_dir=eff_state_dir,
            registry_dir=eff_registry_dir,
            brain_dir=eff_brain_dir,
            control_dir=eff_control_dir,
            resume_to=resume_to,
            role=role,
        )
        out: dict[str, Any] = {
            "ok": True,
            "action": "state",
            "op": "set",
            "alias": res["alias"],
            "state": res["state"],
        }
        if "unread" in res:
            out["unread"] = res["unread"]
        if "pending_control" in res:
            out["pending_control"] = res["pending_control"]
        if "control_incomplete" in res:
            out["control_incomplete"] = res["control_incomplete"]
        return out

    if op == "touch":
        alias = payload.get("alias")
        self_id = payload.get("self_id")
        if not isinstance(alias, str):
            raise ValueError("payload 'alias' must be a string")
        if not isinstance(self_id, str):
            raise ValueError("payload 'self_id' must be a string")
        raw_role = payload.get("role", "")
        role = "" if raw_role is None else str(raw_role)

        res = touch_state(
            alias,
            self_id,
            state_dir=eff_state_dir,
            registry_dir=eff_registry_dir,
            role=role,
        )
        return {
            "ok": True,
            "action": "state",
            "op": "touch",
            "alias": res["alias"],
            "state": res["state"],
        }

    if op == "get":
        aliases = payload.get("aliases")
        if not isinstance(aliases, list):
            raise ValueError("payload 'aliases' must be a list")
        if len(aliases) > STATE_GET_MAX_ALIASES:
            raise ValueError(
                f"payload 'aliases' exceeds limit of {STATE_GET_MAX_ALIASES}"
            )
        results: list[dict[str, Any]] = []
        for item in aliases:
            if not isinstance(item, str) or not is_valid_alias(item):
                raise ValueError(f"Invalid alias in 'aliases': {item!r}")
            info = read_peer_state(item, state_dir=eff_state_dir)
            results.append(
                {
                    "alias": item,
                    "kind": info["kind"],
                    "age_sec": info["age_sec"],
                }
            )
        return {
            "ok": True,
            "action": "state",
            "op": "get",
            "results": results,
        }

    raise ValueError(f"Unsupported or missing state op: {op!r}")


def run_control(
    payload: dict[str, Any],
    *,
    cli_wake_locale: Optional[str] = None,
    cli_output_locale: Optional[str] = None,
    state_dir: Optional[Path] = None,
    registry_dir: Optional[Path] = None,
    control_dir: Optional[Path] = None,
    reknock_wait_sec: Optional[float] = None,
) -> dict[str, Any]:
    eff_base = Path.home() / AGY_BASE_SUBDIR
    eff_state_dir = state_dir if state_dir is not None else (eff_base / STATES_DIRNAME)
    eff_registry_dir = (
        registry_dir if registry_dir is not None else (eff_base / REGISTRY_DIRNAME)
    )
    eff_control_dir = (
        control_dir if control_dir is not None else (eff_base / CONTROL_DIRNAME)
    )

    op = payload.get("op")
    if op == "send":
        self_id = payload.get("self_id")
        if not isinstance(self_id, str):
            raise ValueError("payload 'self_id' must be a string")
        require_safe_path_id(self_id, what="self_id")
        kind = payload.get("kind")
        if not isinstance(kind, str) or kind not in CONTROL_KINDS:
            raise ValueError(f"Invalid control kind: {kind!r}")
        targets = payload.get("targets", [])
        if not isinstance(targets, list):
            raise ValueError("payload 'targets' must be a list")

        eff_wait_sec = _resolve_reknock_wait_sec(
            payload, reknock_wait_sec=reknock_wait_sec
        )
        adapter = _build_delivery_adapter(
            payload,
            cli_wake_locale=cli_wake_locale,
            cli_output_locale=cli_output_locale,
        )

        # Validate targets up front before creating any pending control files
        prepared_targets: list[tuple[str, str, str, bool]] = []
        for t in targets:
            if not isinstance(t, dict):
                raise ValueError("each target entry must be a JSON object")
            alias = t.get("alias")
            tid = t.get("target_id")
            if not isinstance(alias, str) or not is_valid_alias(alias):
                raise ValueError(f"Invalid target 'alias': {alias!r}")
            if not isinstance(tid, str) or not tid.strip():
                raise ValueError("target 'target_id' must be a non-empty string")
            raw_cid = t.get("control_id")
            if raw_cid is not None and not isinstance(raw_cid, str):
                raise ValueError("target 'control_id' must be a string")
            cid = raw_cid if raw_cid is not None else str(uuid.uuid4())
            require_safe_path_id(cid, what="control_id")
            is_claude = is_claude_id(tid) or bool(t.get("is_claude", False))
            prepared_targets.append((alias, tid, cid, is_claude))

        results: list[dict[str, Any]] = []
        states_by_alias: dict[str, dict[str, Any]] = {}
        failed_knocks: list[dict[str, Any]] = []

        for idx, (alias, tid, cid, is_claude) in enumerate(prepared_targets):
            put_control(
                alias,
                cid,
                kind,
                self_id,
                control_dir=eff_control_dir,
            )
            if is_claude:
                results.append(
                    {
                        "alias": alias,
                        "control_id": cid,
                        "woke": False,
                        "knock": "skipped_claude",
                    }
                )
                continue

            peer = read_peer_state(alias, state_dir=eff_state_dir)
            states_by_alias[alias] = peer
            peer_kind = str(peer.get("kind", "unknown"))
            if peer_kind not in ("idle", "unknown"):
                results.append(
                    {
                        "alias": alias,
                        "control_id": cid,
                        "woke": False,
                        "knock": "skipped_peer_state",
                    }
                )
                continue

            k_res = knock(tid, adapter=adapter)
            results.append(
                {
                    "alias": alias,
                    "control_id": cid,
                    "woke": k_res["woke"],
                    "knock": "performed",
                }
            )
            if not k_res["woke"]:
                failed_knocks.append({"index": idx, "alias": alias, "target_id": tid})

        if failed_knocks:
            rk_outcomes = reknock_if_idle(
                failed_knocks,
                states=states_by_alias,
                adapter=adapter,
                wait_sec=eff_wait_sec,
            )
            for rk in rk_outcomes:
                results[int(rk["index"])]["woke"] = rk["woke"]

        return {
            "ok": True,
            "action": "control",
            "op": "send",
            "results": results,
        }

    if op in ("peek", "claim", "resolve"):
        alias = payload.get("alias")
        self_id = payload.get("self_id")
        if not isinstance(alias, str):
            raise ValueError("payload 'alias' must be a string")
        if not isinstance(self_id, str):
            raise ValueError("payload 'self_id' must be a string")

        # Ownership check only: never self-register on read/claim/resolve
        check_alias_ownership(
            alias=alias,
            self_id=self_id,
            registry_dir=eff_registry_dir,
        )

        if op == "peek":
            peek_res = peek_control(
                alias,
                control_dir=eff_control_dir,
                sender_resolver=lambda sids: resolve_sender_candidates(
                    sids, registry_dir=eff_registry_dir
                ),
            )
            return {
                "ok": True,
                "action": "control",
                "op": "peek",
                "alias": alias,
                **peek_res,
            }

        control_id = payload.get("control_id")
        if not isinstance(control_id, str):
            raise ValueError("payload 'control_id' must be a string")

        if op == "claim":
            res = claim_control(alias, control_id, control_dir=eff_control_dir)
        else:
            res = resolve_control(alias, control_id, control_dir=eff_control_dir)

        return {
            "ok": True,
            "action": "control",
            "op": op,
            "alias": alias,
            "control_id": res["control_id"],
            "status": res["status"],
        }

    raise ValueError(f"Unsupported or missing control op: {op!r}")


def _check_dir_status(path: Path) -> tuple[bool, bool]:
    """Returns (is_dir, permission_denied) without mutating anything."""
    try:
        return (path.is_dir(), False)
    except PermissionError:
        return (False, True)
    except OSError:
        return (False, False)


def _count_json_dir_bounded(dir_path: Path, limit: int) -> tuple[int, bool]:
    """Count `*.json` regular files via `os.scandir` up to `limit`."""
    eff_limit = max(0, limit)
    count = 0
    truncated = False
    try:
        with os.scandir(dir_path) as it:
            for entry in it:
                if not entry.name.endswith(".json"):
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                if count >= eff_limit:
                    truncated = True
                    break
                count += 1
    except OSError:
        return (count, truncated)
    return (count, truncated)


def run_doctor(
    payload: Optional[dict[str, Any]] = None,
    *,
    cli_wake_locale: Optional[str] = None,
    cli_output_locale: Optional[str] = None,
    base_dir: Optional[Path] = None,
    brain_dir: Optional[Path] = None,
    presence_dir: Optional[Path] = None,
    registry_dir: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    max_locks: int = 200,
    max_registry_items: int = 100,
    max_registry_scan: int = 500,
    max_states: int = 200,
    max_dead_letters: int = 200,
) -> dict[str, Any]:
    """Read-only environment, presence-lock, registry, state, and locale diagnostics.

    Never writes files, consumes markers, acquires locks, attaches to consoles,
    or exposes conversation UUIDs, PIDs, process start times, or file paths.
    """
    _ = payload  # Extra fields in {"action": "doctor"} are ignored.

    eff_base = base_dir if base_dir is not None else (Path.home() / AGY_BASE_SUBDIR)
    eff_brain = brain_dir if brain_dir is not None else (eff_base / "brain")
    eff_presence = presence_dir if presence_dir is not None else (eff_base / "presence")
    eff_registry = registry_dir if registry_dir is not None else (eff_base / REGISTRY_DIRNAME)
    eff_state = state_dir if state_dir is not None else (eff_base / STATES_DIRNAME)

    problems: list[str] = []

    def _add_problem(code: str) -> None:
        if code not in problems:
            problems.append(code)

    native_info = get_native_status()
    if not native_info.get("loaded"):
        _add_problem("native_extension_unavailable")
    elif not native_info.get("toctou_hardened"):
        _add_problem("toctou_not_hardened")
    if sys.platform.startswith("linux") and has_unverified_agy_version():
        # Works as far as we know, but waiting was not checked with this agy yet.
        _add_problem("agy_newer_than_verified")

    base_ok, _ = _check_dir_status(eff_base)
    brain_ok, _ = _check_dir_status(eff_brain)
    pres_ok, presence_unreadable = _check_dir_status(eff_presence)
    reg_ok, registry_unreadable = _check_dir_status(eff_registry)
    state_ok, state_unreadable = _check_dir_status(eff_state)

    directories = {
        "base": base_ok,
        "brain": brain_ok,
        "presence": pres_ok,
        "registry": reg_ok,
        "states": state_ok,
    }
    if not directories["base"]:
        _add_problem("base_dir_missing")
    if not directories["brain"]:
        _add_problem("brain_dir_missing")
    if presence_unreadable:
        _add_problem("presence_unreadable")
    elif not directories["presence"]:
        _add_problem("presence_dir_missing")
    if registry_unreadable:
        _add_problem("registry_unreadable")
    elif not directories["registry"]:
        _add_problem("registry_dir_missing")
    if state_unreadable:
        _add_problem("state_unreadable")
    elif not directories["states"]:
        _add_problem("state_dir_missing")

    # ---- Presence locks (read-only via check_target_status) ----------------
    uuid_locks: list[Path] = []
    skipped_non_uuid = 0
    if directories["presence"]:
        try:
            with os.scandir(eff_presence) as it:
                pres_entries = sorted(
                    (e for e in it if e.name.endswith(".lock")),
                    key=lambda e: e.name,
                )
        except OSError:
            pres_entries = []
            _add_problem("presence_unreadable")
        for dir_entry in pres_entries:
            try:
                if not dir_entry.is_file():
                    continue
            except OSError:
                _add_problem("presence_unreadable")
                continue
            lock_path = Path(dir_entry.path)
            if _UUID_RE.fullmatch(lock_path.stem):
                uuid_locks.append(lock_path)
            else:
                skipped_non_uuid += 1

    lock_total = len(uuid_locks)
    locks_truncated = lock_total > max_locks
    checked_locks = uuid_locks[:max_locks]
    lock_alive = 0
    not_alive_reasons: dict[str, int] = {}
    status_cache: dict[str, dict[str, Any]] = {}

    for lock_path in checked_locks:
        cid = lock_path.stem
        st = check_target_status(cid, presence_dir=eff_presence)
        status_cache[cid] = st
        if st.get("alive"):
            lock_alive += 1
        else:
            reason = str(st.get("reason") or "unknown")
            not_alive_reasons[reason] = not_alive_reasons.get(reason, 0) + 1

    # ---- Registry entries (read-only; conversation_id stays internal) ------
    total_entries = 0
    active_aliases: list[str] = []
    inactive_aliases: list[str] = []
    stale_aliases: list[str] = []
    invalid_entries = 0
    reg_truncated = False

    if directories["registry"]:
        reg = FileSystemAliasRegistry(registry_dir=eff_registry)
        probe = FileLockLivenessProbe(presence_dir=eff_presence)
        try:
            with os.scandir(eff_registry) as it:
                reg_dir_entries = sorted(
                    (e for e in it if e.name.endswith(".json")),
                    key=lambda e: e.name,
                )
        except OSError:
            reg_dir_entries = []
            _add_problem("registry_unreadable")

        now_utc = datetime.now(timezone.utc)
        reg_scan_truncated = False
        for dir_entry in reg_dir_entries:
            try:
                if not dir_entry.is_file():
                    continue
            except OSError:
                _add_problem("registry_unreadable")
                continue

            if total_entries >= max_registry_scan:
                reg_scan_truncated = True
                break

            total_entries += 1
            entry_path = Path(dir_entry.path)
            alias_name = entry_path.stem
            if not is_valid_alias(alias_name):
                invalid_entries += 1
                continue

            entry_data = reg._load_entry(entry_path, now_utc)
            if entry_data is None:
                if not os.access(entry_path, os.R_OK):
                    _add_problem("registry_unreadable")
                inactive_aliases.append(alias_name)
                continue

            target_id = entry_data["conversation_id"]
            if probe.is_alive(target_id):
                active_aliases.append(alias_name)
                st = status_cache.get(target_id)
                if st is None:
                    st = check_target_status(target_id, presence_dir=eff_presence)
                    status_cache[target_id] = st
                if not st.get("alive"):
                    stale_aliases.append(alias_name)
            else:
                inactive_aliases.append(alias_name)

        active_aliases = sorted(active_aliases)
        inactive_aliases = sorted(inactive_aliases)
        stale_aliases = sorted(stale_aliases)
        reg_truncated = (
            reg_scan_truncated
            or len(active_aliases) > max_registry_items
            or len(inactive_aliases) > max_registry_items
            or len(stale_aliases) > max_registry_items
        )

    # ---- State files (read-only counts; no raw alias/UUID/path) ------------
    states_summary: dict[str, Any] = {
        "total": 0,
        "idle": 0,
        "busy": 0,
        "rewrite": 0,
        "hold": 0,
        "expired": 0,
        "unknown": 0,
        "truncated": False,
    }
    if directories["states"]:
        try:
            with os.scandir(eff_state) as it:
                for dir_entry in it:
                    if not dir_entry.name.endswith(".json"):
                        continue
                    try:
                        if not dir_entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        _add_problem("state_unreadable")
                        continue

                    if states_summary["total"] >= max_states:
                        states_summary["truncated"] = True
                        break

                    states_summary["total"] += 1
                    alias_stem = Path(dir_entry.name).stem
                    if not is_valid_alias(alias_stem):
                        states_summary["unknown"] += 1
                        continue

                    peer_info = read_peer_state(alias_stem, state_dir=eff_state)
                    kind = str(peer_info.get("kind", "unknown"))
                    if kind in _BUSY_STATE_KINDS:
                        states_summary["busy"] += 1
                    elif kind in ("idle", "rewrite", "hold", "expired"):
                        states_summary[kind] += 1
                    else:
                        states_summary["unknown"] += 1
        except OSError:
            _add_problem("state_unreadable")

    # ---- Dead letter counts (read-only bounded scandir; no IDs/paths) ------
    dl_total = 0
    dl_truncated = False
    if directories["brain"]:
        try:
            with os.scandir(eff_brain) as it:
                brain_subs = sorted(it, key=lambda e: e.name)
        except OSError:
            brain_subs = []
        for sub_entry in brain_subs:
            try:
                if not sub_entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            dl_dir = Path(sub_entry.path) / ".system_generated" / "messages" / DEAD_LETTER_DIRNAME
            if dl_dir.is_dir():
                added, hit_cap = _count_json_dir_bounded(
                    dl_dir, max_dead_letters - dl_total
                )
                dl_total += added
                if hit_cap:
                    dl_truncated = True
                    break

    if not dl_truncated and directories["base"]:
        central_dl = eff_base / DEAD_LETTER_DIRNAME
        if central_dl.is_dir():
            added, hit_cap = _count_json_dir_bounded(
                central_dl, max_dead_letters - dl_total
            )
            dl_total += added
            if hit_cap:
                dl_truncated = True

    w_loc, o_loc = resolve_effective_locales(
        wake_locale=_normalize_optional_locale(cli_wake_locale),
        output_locale=_normalize_optional_locale(cli_output_locale),
    )

    return {
        "ok": True,
        "action": "doctor",
        "healthy": len(problems) == 0,
        "problems": problems,
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "native": {
            "loaded": bool(native_info.get("loaded")),
            "backend": native_info.get("backend"),
            "toctou_hardened": bool(native_info.get("toctou_hardened")),
        },
        "directories": directories,
        "presence_locks": {
            "total": lock_total,
            "checked": len(checked_locks),
            "alive": lock_alive,
            "not_alive_reasons": not_alive_reasons,
            "skipped_non_uuid": skipped_non_uuid,
            "truncated": locks_truncated,
        },
        "registry": {
            "total_entries": total_entries,
            "active_aliases": active_aliases[:max_registry_items],
            "inactive_aliases": inactive_aliases[:max_registry_items],
            "stale_aliases": stale_aliases[:max_registry_items],
            "invalid_entries": invalid_entries,
            "truncated": reg_truncated,
        },
        "states": states_summary,
        "dead_letter": {
            "total": dl_total,
            "truncated": dl_truncated,
        },
        "locales": {
            "wake": w_loc,
            "output": o_loc,
        },
    }


def run_register(
    payload: dict[str, Any],
    *,
    cli_output_locale: Optional[str] = None,
    registry_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Let the calling agent write its own alias, ID and platform into the registry."""
    alias = payload.get("alias")
    if not isinstance(alias, str) or not is_valid_alias(alias):
        raise ValueError(
            "payload 'alias' must be 1-64 letters, digits, '_' or '-' and not a conversation ID"
        )
    self_id = payload.get("self_id")
    if not isinstance(self_id, str) or not _UUID_RE.fullmatch(self_id.lower()):
        raise ValueError(
            "payload 'self_id' must be your own conversation ID "
            "(8-4-4-4-12 hexadecimal digits)"
        )
    platform = payload.get("platform")
    if platform not in ("agy", "claude"):
        raise ValueError("payload 'platform' must be 'agy' or 'claude'")
    role = payload.get("role", "")
    if not isinstance(role, str):
        raise ValueError("payload 'role' must be a string")

    registry = FileSystemAliasRegistry(
        registry_dir
        if registry_dir is not None
        else Path.home() / AGY_BASE_SUBDIR / REGISTRY_DIRNAME
    )
    try:
        registry.register(
            alias,
            self_id.lower(),
            role=role,
            platform=platform,
            replace_from=payload.get("replace_from"),
        )
    except AliasConflictError as exc:
        _, output_locale = resolve_effective_locales(
            output_locale=_normalize_optional_locale(cli_output_locale)
            or _normalize_optional_locale(payload.get("output_locale")),
        )
        exc.extra["hint"] = _localized_register_conflict_hint(
            alias=alias,
            expires_at=str(exc.extra.get("expires_at", "")),
            output_locale=output_locale,
        )
        raise
    entry = registry.check_registration_conflict(alias, self_id.lower())
    return {
        "ok": True,
        "action": "register",
        "alias": alias,
        "platform": platform,
        "expires_at": entry["ttl"] if entry is not None else None,
    }


def dispatch(
    payload: dict[str, Any],
    *,
    cli_wake_locale: Optional[str] = None,
    cli_output_locale: Optional[str] = None,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("payload root must be a JSON object")
    action = payload.get("action")
    if action == "status":
        return run_status(payload)
    if action == "register":
        return run_register(payload, cli_output_locale=cli_output_locale)
    if action == "send":
        return run_send(
            payload,
            cli_wake_locale=cli_wake_locale,
            cli_output_locale=cli_output_locale,
        )
    if action == "start":
        return run_start(
            payload,
            cli_wake_locale=cli_wake_locale,
            cli_output_locale=cli_output_locale,
        )
    if action == "reply":
        return run_reply(
            payload,
            cli_wake_locale=cli_wake_locale,
            cli_output_locale=cli_output_locale,
        )
    if action == "ack":
        return run_ack(payload)
    if action == "quarantine":
        return run_quarantine(payload)
    if action == "control":
        return run_control(
            payload,
            cli_wake_locale=cli_wake_locale,
            cli_output_locale=cli_output_locale,
        )
    if action == "state":
        return run_state(payload)
    if action == "doctor":
        return run_doctor(
            payload,
            cli_wake_locale=cli_wake_locale,
            cli_output_locale=cli_output_locale,
        )
    raise ValueError(f"Unsupported or missing action: {action!r}")


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the options shared by `wakebit op` and `run_op.py`."""
    parser.add_argument(
        "--payload",
        required=True,
        type=Path,
        help="Path to the input JSON payload file.",
    )
    parser.add_argument(
        "--wake-locale",
        default=None,
        help="Optional wake nudge locale override (default: AgyDeliveryAdapter default 'en').",
    )
    parser.add_argument(
        "--output-locale",
        default=None,
        help="Optional output directive locale override (default: AgyDeliveryAdapter default 'en').",
    )


def build_parser(prog: str = "wakebit op") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Fixed CLI runner for wakebit operations (status / register / send / start / reply / ack / quarantine / control / state / doctor).",
    )
    add_arguments(parser)
    return parser


def run_from_args(args: argparse.Namespace) -> int:
    """Run one payload and print one line of UTF-8 JSON. Returns the exit code."""
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    action: Any = None
    try:
        raw = args.payload.read_text(encoding="utf-8-sig")
        payload = json.loads(raw)
        if isinstance(payload, dict):
            action = payload.get("action")
        result = dispatch(
            payload,
            cli_wake_locale=args.wake_locale,
            cli_output_locale=args.output_locale,
        )
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1
    except Exception as exc:
        err_out: dict[str, Any] = {
            "ok": False,
            "action": action,
            "error_type": getattr(exc, "error_type", type(exc).__name__),
            "error": str(exc),
        }
        extra = getattr(exc, "extra", None)
        if isinstance(extra, dict):
            err_out.update(extra)
        print(json.dumps(err_out, ensure_ascii=False))
        return 1


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    prog: str = "wakebit op",
) -> int:
    return run_from_args(build_parser(prog).parse_args(argv))
