# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests ensuring regex checks use fullmatch and reject trailing newlines."""
from __future__ import annotations

from pathlib import Path
import uuid

import pytest

from agentknock import cli as cli_mod
from agentknock.core.mailbox import FileSystemDeadLetterStore, validate_sender
from agentknock.core.registry import is_valid_alias


def test_alias_and_sender_reject_nl() -> None:
    assert is_valid_alias("alice") is True
    assert is_valid_alias("alice\n") is False
    assert is_valid_alias(f"{uuid.uuid4()}\n") is False

    assert validate_sender("alice") is True
    assert validate_sender("alice\n") is False


def test_dead_letter_uuid_reject_nl(tmp_path: Path) -> None:
    agy_base = tmp_path / "agy"
    brain_dir = agy_base / "brain"
    store = FileSystemDeadLetterStore(agy_base_dir=agy_base, brain_dir=brain_dir)

    valid_uuid = str(uuid.uuid4())
    nl_uuid = f"{valid_uuid}\n"
    marker = tmp_path / "safe-marker"
    marker.write_text("", encoding="utf-8")

    # message_id with trailing newline must NOT match UUID branch -> falls back to marker.name
    dest1, tier1 = store.quarantine(
        marker,
        message_id=nl_uuid,
        recipient_id="safe-rec",
        sender_id="alice",
        attempts=1,
        reason="validation_failed",
    )
    assert tier1 == "central"
    assert dest1.name == "safe-marker.json"
    assert dest1.is_file()

    # recipient_id with trailing newline must NOT match UUID local branch -> central tier
    marker2 = tmp_path / "safe-marker-2"
    marker2.write_text("", encoding="utf-8")
    dest2, tier2 = store.quarantine(
        marker2,
        message_id=str(uuid.uuid4()),
        recipient_id=nl_uuid,
        sender_id="alice",
        attempts=1,
        reason="validation_failed",
    )
    assert tier2 == "central"
    assert dest2.is_file()

    # Clean UUIDs continue to route to local tier with <uuid>.json
    marker3 = tmp_path / "safe-marker-3"
    marker3.write_text("", encoding="utf-8")
    msg_uid = str(uuid.uuid4())
    dest3, tier3 = store.quarantine(
        marker3,
        message_id=msg_uid,
        recipient_id=valid_uuid,
        sender_id="alice",
        attempts=1,
        reason="validation_failed",
    )
    assert tier3 == "local"
    assert dest3.name == f"{msg_uid}.json"
    assert dest3.is_file()


def test_cli_uuid_reject_nl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen_alias_checks: list[object] = []

    def _spy_is_valid_alias(val: object) -> bool:
        seen_alias_checks.append(val)
        return False

    monkeypatch.setattr(cli_mod, "is_valid_alias", _spy_is_valid_alias)
    daemon = cli_mod.WatchDaemon(mailbox_dir=tmp_path / "brain", adapter_type="outbox")

    clean_uuid = str(uuid.uuid4())
    nl_uuid = f"{clean_uuid}\n"

    # Clean UUID matches immediately without calling is_valid_alias
    assert daemon._resolve_target_id(clean_uuid) == clean_uuid
    assert seen_alias_checks == []

    # UUID with trailing newline must NOT match UUID shortcut; must fall through to alias check
    assert daemon._resolve_target_id(nl_uuid) == nl_uuid
    assert seen_alias_checks == [nl_uuid]
