# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests T1-T7 for `_ClaudeRosterProbe` in `run_op._run_topic_op` (Claude sender -> non-Claude reply)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
from typing import Any, Iterator
import uuid

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import run_op  # noqa: E402
from agentknock._contract import AGY_BASE_SUBDIR, LivenessProbe, REGISTRY_DIRNAME  # noqa: E402
from agentknock.adapters import agy as agy_mod  # noqa: E402
from agentknock.core.mailbox import Mailbox  # noqa: E402
from agentknock.core.probe import AlwaysAliveProbe  # noqa: E402
from agentknock.core.registry import FileSystemAliasRegistry  # noqa: E402

_TEST_CLAUDE_ID = "00000000-0000-4000-8000-0000000000c1"
_TEST_GEMINI_A_ID = "00000000-0000-4000-8000-0000000000a1"
_TEST_GEMINI_B_ID = "00000000-0000-4000-8000-0000000000b1"
_TEST_UNLISTED_ID = "00000000-0000-4000-8000-0000000000d5"
_TEST_SPOOFED_ID = "00000000-0000-4000-8000-0000000000e6"


@pytest.fixture
def short_tmp() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="ak_fg1_") as td:
        yield Path(td)


def _setup_sandbox(root_dir: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    fake_home = root_dir / "h"
    base = fake_home / AGY_BASE_SUBDIR
    brain = base / "brain"
    presence = base / "presence"
    registry = base / REGISTRY_DIRNAME
    states = base / "states"
    for d in (brain, presence, registry, states):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    monkeypatch.setattr(agy_mod, "DEFAULT_PRESENCE_DIR", presence)
    (base / "claude_ids.json").write_text(json.dumps([_TEST_CLAUDE_ID]), encoding="utf-8")
    return {
        "home": fake_home,
        "base": base,
        "brain": brain,
        "presence": presence,
        "registry": registry,
        "states": states,
    }


def _install_fake_wake(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    woken: list[str] = []

    def _fake_wake(self: Any, target_id: str) -> bool:
        woken.append(target_id)
        self.last_wake_detail = {
            "reason": "ok",
            "win32_error": 0,
            "pid": 12345,
            "verified_start_time": 1,
            "backend": "ctypes",
        }
        return True

    monkeypatch.setattr(run_op.AgyDeliveryAdapter, "wake", _fake_wake)
    return woken


def _run_cli(
    payload_path: Path,
    payload: dict[str, object],
    capsys: pytest.CaptureFixture[str],
    *,
    output_locale: str = "ja",
) -> tuple[int, dict[str, object]]:
    payload_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    rc = run_op.main(
        [
            "--payload",
            str(payload_path),
            "--wake-locale",
            "ja",
            "--output-locale",
            output_locale,
        ]
    )
    out = json.loads(capsys.readouterr().out.strip())
    return rc, out


def _seed_claude_start_to_gemini_a(
    dirs: dict[str, Path],
    payload_path: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    register_claude: bool = True,
) -> tuple[str, str]:
    """Seed a topic started by the test claude_ids.json peer to Gemini A (no presence lock on Claude peer)."""
    if register_claude:
        FileSystemAliasRegistry(registry_dir=dirs["registry"]).register(
            "claude-peer",
            _TEST_CLAUDE_ID,
            role="Agent",
            ttl_sec=3600.0,
        )
    # Non-Claude peers hold presence locks; Claude peer intentionally has none.
    (dirs["presence"] / f"{_TEST_GEMINI_A_ID}.lock").write_text("", encoding="utf-8")
    (dirs["presence"] / f"{_TEST_GEMINI_B_ID}.lock").write_text("", encoding="utf-8")

    rc, res = _run_cli(
        payload_path,
        {
            "action": "start",
            "sender": _TEST_CLAUDE_ID,
            "targets": [
                {
                    "alias": "gemini-a",
                    "target_id": _TEST_GEMINI_A_ID,
                    "role": "Coder",
                    "wake": False,
                    "max_turns": 10,
                    "content": "ring seed topic",
                }
            ],
        },
        capsys,
    )
    assert rc == 0 and res["ok"] is True
    row = res["results"][0]
    assert isinstance(row, dict)
    return str(row["msg_id"]), str(row["topic"])


def test_fg1_t1_claude_start_then_gemini_a_replies_to_gemini_b_with_topic(
    short_tmp: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """T1: Peer in claude_ids.json (registered, no lock) starts topic; Gemini A replies to Gemini B via topic."""
    dirs = _setup_sandbox(short_tmp, monkeypatch)
    _install_fake_wake(monkeypatch)
    payload_path = short_tmp / "payload.json"

    m0, short_tok = _seed_claude_start_to_gemini_a(dirs, payload_path, capsys)

    rc, res = _run_cli(
        payload_path,
        {
            "action": "reply",
            "sender": _TEST_GEMINI_A_ID,
            "targets": [
                {
                    "alias": "gemini-b",
                    "target_id": _TEST_GEMINI_B_ID,
                    "role": "Reviewer",
                    "wake": True,
                    "topic": short_tok,
                    "content": "forward from gemini-a to gemini-b",
                }
            ],
        },
        capsys,
    )
    assert rc == 0 and res["ok"] is True
    row = res["results"][0]
    assert isinstance(row, dict)
    assert row["turn"] == 1
    assert row["topic"] == short_tok

    stored = Mailbox(root_dir=dirs["brain"]).read_message(_TEST_GEMINI_B_ID, str(row["msg_id"]))
    assert stored is not None
    assert stored["chain"]["turn"] == 1
    assert stored["chain"]["parent"] == m0


def test_fg1_t2_claude_start_then_gemini_a_replies_to_gemini_b_with_in_reply_to(
    short_tmp: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """T2: Same scenario as T1 using explicit `in_reply_to` also succeeds."""
    dirs = _setup_sandbox(short_tmp, monkeypatch)
    _install_fake_wake(monkeypatch)
    payload_path = short_tmp / "payload.json"

    m0, short_tok = _seed_claude_start_to_gemini_a(dirs, payload_path, capsys)

    rc, res = _run_cli(
        payload_path,
        {
            "action": "reply",
            "sender": _TEST_GEMINI_A_ID,
            "targets": [
                {
                    "alias": "gemini-b",
                    "target_id": _TEST_GEMINI_B_ID,
                    "role": "Reviewer",
                    "wake": True,
                    "in_reply_to": m0,
                    "content": "reply via in_reply_to",
                }
            ],
        },
        capsys,
    )
    assert rc == 0 and res["ok"] is True
    row = res["results"][0]
    assert isinstance(row, dict)
    assert row["turn"] == 1
    assert row["topic"] == short_tok

    stored = Mailbox(root_dir=dirs["brain"]).read_message(_TEST_GEMINI_B_ID, str(row["msg_id"]))
    assert stored is not None
    assert stored["chain"]["turn"] == 1
    assert stored["chain"]["parent"] == m0


def test_fg1_t3_claude_id_sender_unregistered_still_rejected(
    short_tmp: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """T3: Message from a claude_ids.json member with no registry entry still fails with TopicNotFound."""
    dirs = _setup_sandbox(short_tmp, monkeypatch)
    _install_fake_wake(monkeypatch)
    payload_path = short_tmp / "payload.json"

    _m0, short_tok = _seed_claude_start_to_gemini_a(
        dirs, payload_path, capsys, register_claude=False
    )

    rc, res = _run_cli(
        payload_path,
        {
            "action": "reply",
            "sender": _TEST_GEMINI_A_ID,
            "targets": [
                {
                    "alias": "gemini-b",
                    "target_id": _TEST_GEMINI_B_ID,
                    "role": "Reviewer",
                    "wake": True,
                    "topic": short_tok,
                    "content": "must fail without registry",
                }
            ],
        },
        capsys,
    )
    assert rc != 0
    assert res["ok"] is False
    assert res["error_type"] == "TopicNotFound"


def test_fg1_t4_claude_id_sender_expired_ttl_still_rejected(
    short_tmp: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """T4: Message from a claude_ids.json member with expired registry TTL still fails with TopicNotFound."""
    dirs = _setup_sandbox(short_tmp, monkeypatch)
    _install_fake_wake(monkeypatch)
    payload_path = short_tmp / "payload.json"

    _m0, short_tok = _seed_claude_start_to_gemini_a(
        dirs, payload_path, capsys, register_claude=False
    )
    (dirs["registry"] / "claude-peer.json").write_text(
        json.dumps(
            {
                "alias": "claude-peer",
                "conversation_id": _TEST_CLAUDE_ID,
                "role": "Agent",
                "capabilities": {},
                "ttl": "2020-01-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    reg = FileSystemAliasRegistry(registry_dir=dirs["registry"])
    assert reg.resolve("claude-peer", probe=AlwaysAliveProbe()) is None

    rc, res = _run_cli(
        payload_path,
        {
            "action": "reply",
            "sender": _TEST_GEMINI_A_ID,
            "targets": [
                {
                    "alias": "gemini-b",
                    "target_id": _TEST_GEMINI_B_ID,
                    "role": "Reviewer",
                    "wake": True,
                    "topic": short_tok,
                    "content": "must fail on expired ttl",
                }
            ],
        },
        capsys,
    )
    assert rc != 0
    assert res["ok"] is False
    assert res["error_type"] == "TopicNotFound"


def test_fg1_t5_unlisted_registered_sender_without_lock_still_rejected(
    short_tmp: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """T5: Sender NOT in claude_ids.json and without presence lock (even if registered) fails with TopicNotFound."""
    dirs = _setup_sandbox(short_tmp, monkeypatch)
    _install_fake_wake(monkeypatch)
    payload_path = short_tmp / "payload.json"

    FileSystemAliasRegistry(registry_dir=dirs["registry"]).register(
        "unlisted-peer",
        _TEST_UNLISTED_ID,
        role="Coder",
        ttl_sec=3600.0,
    )
    (dirs["presence"] / f"{_TEST_GEMINI_B_ID}.lock").write_text("", encoding="utf-8")

    # Seed valid-format topic message directly in Gemini A's inbox from unlisted_tid (no lock file)
    msg_id = str(uuid.uuid4())
    short_tok = "unlst001"
    Mailbox(root_dir=dirs["brain"]).post(
        _TEST_GEMINI_A_ID,
        f"[agentknock topic={short_tok} turn=0/10 id={msg_id}]\nunlisted body",
        sender=_TEST_UNLISTED_ID,
        message_id=msg_id,
        chain={"topic": msg_id, "short": short_tok, "parent": None, "turn": 0, "max_turns": 10},
    )

    rc, res = _run_cli(
        payload_path,
        {
            "action": "reply",
            "sender": _TEST_GEMINI_A_ID,
            "targets": [
                {
                    "alias": "gemini-b",
                    "target_id": _TEST_GEMINI_B_ID,
                    "role": "Reviewer",
                    "wake": True,
                    "topic": short_tok,
                    "content": "must fail without lock",
                }
            ],
        },
        capsys,
    )
    assert rc != 0
    assert res["ok"] is False
    assert res["error_type"] == "TopicNotFound"


def test_fg1_t6_spoofed_unregistered_unlisted_sender_rejected(
    short_tmp: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """T6: Spoofed message whose sender is in neither registry nor claude_ids.json is rejected."""
    dirs = _setup_sandbox(short_tmp, monkeypatch)
    _install_fake_wake(monkeypatch)
    payload_path = short_tmp / "payload.json"

    (dirs["presence"] / f"{_TEST_GEMINI_B_ID}.lock").write_text("", encoding="utf-8")
    msg_id = str(uuid.uuid4())
    short_tok = "spoof001"
    Mailbox(root_dir=dirs["brain"]).post(
        _TEST_GEMINI_A_ID,
        f"[agentknock topic={short_tok} turn=0/10 id={msg_id}]\nspoofed body",
        sender=_TEST_SPOOFED_ID,
        message_id=msg_id,
        chain={"topic": msg_id, "short": short_tok, "parent": None, "turn": 0, "max_turns": 10},
    )

    rc, res = _run_cli(
        payload_path,
        {
            "action": "reply",
            "sender": _TEST_GEMINI_A_ID,
            "targets": [
                {
                    "alias": "gemini-b",
                    "target_id": _TEST_GEMINI_B_ID,
                    "role": "Reviewer",
                    "wake": True,
                    "topic": short_tok,
                    "content": "must reject spoofed sender",
                }
            ],
        },
        capsys,
    )
    assert rc != 0
    assert res["ok"] is False
    assert res["error_type"] == "TopicNotFound"


def test_fg1_t7_claude_roster_probe_unit_contract(
    short_tmp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T7: `_ClaudeRosterProbe` satisfies `LivenessProbe`, matches claude_ids.json case-insensitively, and delegates rest."""
    _setup_sandbox(short_tmp, monkeypatch)

    class _DummyInner:
        def __init__(self, result: bool) -> None:
            self.result = result
            self.calls: list[Any] = []

        def is_alive(self, target_id: Any) -> bool:
            self.calls.append(target_id)
            return self.result

    inner_false = _DummyInner(False)
    probe = run_op._ClaudeRosterProbe(inner=inner_false)
    assert isinstance(probe, LivenessProbe)

    # Known claude_ids.json match regardless of case without touching inner probe
    assert probe.is_alive(_TEST_CLAUDE_ID) is True
    assert probe.is_alive(_TEST_CLAUDE_ID.upper()) is True
    assert inner_false.calls == []

    # Non-string inputs delegate cleanly to inner probe
    assert probe.is_alive(None) is False  # type: ignore[arg-type]
    assert probe.is_alive(123) is False  # type: ignore[arg-type]
    assert inner_false.calls == [None, 123]

    # Other IDs delegate to inner probe and honor its boolean result
    assert probe.is_alive(_TEST_UNLISTED_ID) is False
    assert inner_false.calls == [None, 123, _TEST_UNLISTED_ID]

    inner_true = _DummyInner(True)
    probe_true = run_op._ClaudeRosterProbe(inner=inner_true)
    assert probe_true.is_alive(_TEST_UNLISTED_ID) is True
    assert probe_true.is_alive(123) is True  # type: ignore[arg-type]
    assert inner_true.calls == [_TEST_UNLISTED_ID, 123]
