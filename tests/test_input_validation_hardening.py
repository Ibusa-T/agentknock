# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Hardening tests for Outbox target validation, agy UUID fullmatch, and mailbox/watcher recipient validation."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
import uuid

import pytest

from agentknock._contract import Capabilities
from agentknock.adapters import agy as agy_mod
from agentknock.adapters.agy import AgyDeliveryAdapter, AgyLockLivenessProbe
from agentknock.adapters.outbox import OutboxDeliveryAdapter
from agentknock.core.mailbox import FileSystemDeadLetterStore, Mailbox
from agentknock.core.notifier import PollingNotifier
from agentknock.core.watcher import ResidentWatcher


def _tree_snapshot(root: Path) -> set[str]:
    return {
        str(p.relative_to(root))
        for p in root.rglob("*")
    }


class _RecordingAdapter:
    def __init__(self) -> None:
        self.woken: list[str] = []

    @property
    def capabilities(self) -> Capabilities:
        return {
            "surface_custom_json": False,
            "honor_sender_locale": False,
            "injected_input_trust_label": "ATTRIBUTED_METADATA",
        }

    @property
    def consumes_marker_on_wake(self) -> bool:
        return False

    def wake(self, target_id: str) -> bool:
        self.woken.append(target_id)
        return True


def _write_raw_message(
    mailbox: Mailbox,
    *,
    bucket_id: str,
    message_id: str,
    payload: dict[str, object],
) -> Path:
    msg_dir = mailbox.root_dir / bucket_id / ".system_generated" / "messages"
    undelivered_dir = msg_dir / "undelivered"
    undelivered_dir.mkdir(parents=True, exist_ok=True)
    (msg_dir / f"{message_id}.json").write_text(
        json.dumps(payload, ensure_ascii=False),
        encoding="utf-8",
    )
    marker = undelivered_dir / message_id
    marker.touch()
    return marker


# ---------------------------------------------------------------------------
# 1. OutboxDeliveryAdapter target_id validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_target_id",
    [
        "x/../../escape",
        "y\\..\\..\\escape2",
        "../x",
        "a/b",
        "",
        "a\nb",
        "a" * 129,
    ],
)
def test_outbox_wake_rejects_unsafe_target_ids_without_creating_files(
    tmp_path: Path, bad_target_id: str
) -> None:
    parent_root = tmp_path / "sandbox"
    outbox_dir = parent_root / "nested" / "outbox"
    outbox_dir.mkdir(parents=True, exist_ok=True)
    before = _tree_snapshot(parent_root)

    adapter = OutboxDeliveryAdapter(outbox_dir=outbox_dir)
    ok = adapter.wake(bad_target_id)

    assert ok is False
    assert _tree_snapshot(parent_root) == before


def test_outbox_wake_allows_safe_ids_and_preserves_callback_branch(tmp_path: Path) -> None:
    outbox_dir = tmp_path / "outbox"
    adapter = OutboxDeliveryAdapter(outbox_dir=outbox_dir)

    uid = str(uuid.uuid4())
    assert adapter.wake(uid) is True
    assert (outbox_dir / f".wake_{uid}").is_file()

    assert adapter.wake("target-123") is True
    assert (outbox_dir / ".wake_target-123").is_file()

    # on_wake_signal branch remains unchanged and passes target_id directly
    seen: list[str] = []
    cb_adapter = OutboxDeliveryAdapter(
        outbox_dir=outbox_dir,
        on_wake_signal=lambda tid: (seen.append(tid) or True),
    )
    assert cb_adapter.wake("custom/cb-id") is True
    assert seen == ["custom/cb-id"]


def test_outbox_wake_layer2_ensure_within_root_blocks_escape_even_if_is_safe_path_id_bypassed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Layer 2 outbox ensure_within_root prevents escape even if is_safe_path_id is bypassed."""
    from agentknock.adapters import outbox as outbox_mod

    parent_root = tmp_path / "sandbox"
    outbox_dir = parent_root / "nested" / "outbox"
    outbox_dir.mkdir(parents=True, exist_ok=True)
    before = _tree_snapshot(parent_root)

    monkeypatch.setattr(outbox_mod, "is_safe_path_id", lambda _v: True)
    adapter = OutboxDeliveryAdapter(outbox_dir=outbox_dir)
    assert adapter.wake("x/../../escape") is False
    assert _tree_snapshot(parent_root) == before


# ---------------------------------------------------------------------------
# 2. agy UUID trailing-newline rejection (fullmatch)
# ---------------------------------------------------------------------------


def test_agy_rejects_uuid_with_trailing_newline_and_accepts_clean_uuid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    presence_dir = tmp_path / "presence"
    presence_dir.mkdir(parents=True, exist_ok=True)
    valid_uuid = str(uuid.uuid4())
    newline_uuid = f"{valid_uuid}\n"

    (presence_dir / f"{valid_uuid}.lock").write_text("", encoding="utf-8")
    fake_win = SimpleNamespace(
        find_process_by_lock_path=lambda *_a, **_k: (4321, 987654321),
    )
    monkeypatch.setattr(agy_mod, "_win_console", fake_win)

    adapter = AgyDeliveryAdapter(presence_dir=presence_dir)
    monkeypatch.setattr(adapter, "_inject", lambda *_a, **_k: True)
    probe = AgyLockLivenessProbe(presence_dir=presence_dir)

    # Trailing newline must be rejected everywhere UUID is validated
    assert adapter.wake(newline_uuid) is False
    assert adapter.last_wake_detail == {
        "reason": "invalid_conversation_id",
        "win32_error": 0,
    }
    assert adapter._find_process_identity(newline_uuid) is None
    assert probe.is_alive(newline_uuid) is False

    # Clean UUID continues to succeed
    assert probe.is_alive(valid_uuid) is True
    assert adapter._find_process_identity(valid_uuid) == (4321, 987654321)
    assert adapter.wake(valid_uuid) is True
    assert adapter.last_wake_detail is not None
    assert adapter.last_wake_detail["reason"] == "ok"


# ---------------------------------------------------------------------------
# 3. Mailbox validate_marker & ResidentWatcher recipient validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_payload",
    [
        {
            "id": str(uuid.uuid4()),
            "sender": "peer-sender",
            "renderDetails": {"messageTitle": "[sender-supplied] Hi"},
            "content": "missing recipient",
        },
        {
            "id": str(uuid.uuid4()),
            "recipient": 12345,
            "sender": "peer-sender",
            "renderDetails": {"messageTitle": "[sender-supplied] Hi"},
            "content": "non-string recipient",
        },
        {
            "id": str(uuid.uuid4()),
            "recipient": "../x",
            "sender": "peer-sender",
            "renderDetails": {"messageTitle": "[sender-supplied] Hi"},
            "content": "traversal recipient",
        },
        {
            "id": str(uuid.uuid4()),
            "recipient": "a/b",
            "sender": "peer-sender",
            "renderDetails": {"messageTitle": "[sender-supplied] Hi"},
            "content": "slash recipient",
        },
    ],
)
def test_validate_marker_and_watcher_quarantine_invalid_recipient(
    tmp_path: Path, bad_payload: dict[str, object]
) -> None:
    brain_dir = tmp_path / "brain"
    agy_base = tmp_path / "agy_base"
    mailbox = Mailbox(
        root_dir=brain_dir,
        dead_letter_store=FileSystemDeadLetterStore(agy_base_dir=agy_base, brain_dir=brain_dir),
    )
    adapter = _RecordingAdapter()
    audit_path = tmp_path / "audit.jsonl"
    watcher = ResidentWatcher(
        mailbox=mailbox,
        adapter=adapter,
        notifier=PollingNotifier(),
        audit_log_path=audit_path,
    )

    msg_id = str(bad_payload["id"])
    bucket_id = str(uuid.uuid4())
    marker = _write_raw_message(
        mailbox,
        bucket_id=bucket_id,
        message_id=msg_id,
        payload=bad_payload,
    )

    # Layer 1: validate_marker rejects invalid/missing recipient
    assert mailbox.validate_marker(marker) is None

    # Layer 1 + Watcher: quarantines cleanly with no exception and zero wakes
    assert watcher.on_undelivered(marker) is False
    assert adapter.woken == []
    assert not marker.exists()

    # Quarantined to dead_letter with validation_failed
    dl_file = agy_base / "dead_letter" / f"{msg_id}.json"
    assert dl_file.is_file()
    dl_data = json.loads(dl_file.read_text(encoding="utf-8"))
    # Note: quarantine moves original json when present; audit records validation_failed reason
    assert dl_data["id"] == msg_id

    # Single DEAD_LETTER audit record
    audit_lines = [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    dl_events = [r for r in audit_lines if r["event"] == "DEAD_LETTER"]
    assert len(dl_events) == 1
    assert dl_events[0]["reason"] == "validation_failed"
    assert dl_events[0]["message_id"] == msg_id


@pytest.mark.parametrize("good_recipient", [str(uuid.uuid4()), "target-123"])
def test_validate_marker_and_watcher_accept_valid_recipients(
    tmp_path: Path, good_recipient: str
) -> None:
    brain_dir = tmp_path / "brain"
    mailbox = Mailbox(root_dir=brain_dir)
    adapter = _RecordingAdapter()
    watcher = ResidentWatcher(
        mailbox=mailbox,
        adapter=adapter,
        notifier=PollingNotifier(),
        audit_log_path=tmp_path / "audit.jsonl",
    )

    msg_id, marker = mailbox.post(good_recipient, "hello world", sender="peer-sender")
    loaded = mailbox.validate_marker(marker)
    assert loaded is not None
    assert loaded["recipient"] == good_recipient

    assert watcher.on_undelivered(marker) is True
    assert adapter.woken == [good_recipient]
    assert msg_id


@pytest.mark.parametrize(
    "forged_payload",
    [
        {"sender": "peer-sender", "content": "no recipient", "renderDetails": {}},
        {"recipient": 999, "sender": "peer-sender", "content": "int", "renderDetails": {}},
        {"recipient": "../x", "sender": "peer-sender", "content": "trav", "renderDetails": {}},
        {"recipient": "a/b", "sender": "peer-sender", "content": "slash", "renderDetails": {}},
    ],
)
def test_watcher_layer2_blocks_invalid_recipient_even_when_validate_marker_bypassed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    forged_payload: dict[str, object],
) -> None:
    """Layer 2 defense-in-depth catches unsafe/missing recipient even if Mailbox returns it."""
    brain_dir = tmp_path / "brain"
    agy_base = tmp_path / "agy_base"
    mailbox = Mailbox(
        root_dir=brain_dir,
        dead_letter_store=FileSystemDeadLetterStore(agy_base_dir=agy_base, brain_dir=brain_dir),
    )
    adapter = _RecordingAdapter()
    audit_path = tmp_path / "audit.jsonl"
    watcher = ResidentWatcher(
        mailbox=mailbox,
        adapter=adapter,
        notifier=PollingNotifier(),
        audit_log_path=audit_path,
    )

    msg_id = str(uuid.uuid4())
    bucket_id = str(uuid.uuid4())
    marker = _write_raw_message(
        mailbox,
        bucket_id=bucket_id,
        message_id=msg_id,
        payload=forged_payload,
    )
    monkeypatch.setattr(mailbox, "validate_marker", lambda _m: dict(forged_payload))

    assert watcher.on_undelivered(marker) is False
    assert adapter.woken == []
    assert not marker.exists()

    dl_file = agy_base / "dead_letter" / f"{msg_id}.json"
    assert dl_file.is_file()

    audit_lines = [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(audit_lines) == 1
    assert audit_lines[0]["event"] == "DEAD_LETTER"
    assert audit_lines[0]["reason"] == "validation_failed"
