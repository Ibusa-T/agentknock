# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Unit & integration tests for `wakebit.ops` wait-notice integration (T13-T16, T18)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from typing import Any
import uuid

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wakebit import ops  # noqa: E402
from wakebit._contract import AGY_BASE_SUBDIR  # noqa: E402
from wakebit.core import procid, waitnotice  # noqa: E402
from wakebit.core.mailbox import Mailbox  # noqa: E402


@pytest.fixture
def fake_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    fake_home = tmp_path / "h"
    base = fake_home / AGY_BASE_SUBDIR
    brain = base / "brain"
    presence = base / "presence"
    registry = base / "registry"
    states = base / "states"
    for d in (brain, presence, registry, states):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    # Never touch real Win32 console probes or agy.exe in unit tests
    monkeypatch.setattr(ops.FileLockLivenessProbe, "is_alive", lambda self, tid: True)

    knock_calls: list[str] = []

    def fake_knock(target_id: str, *, adapter) -> dict[str, object]:
        knock_calls.append(target_id)
        return {"woke": True, "detail": "ok"}

    monkeypatch.setattr(ops, "knock", fake_knock)
    return {
        "home": fake_home,
        "base": base,
        "brain": brain,
        "presence": presence,
        "registry": registry,
        "states": states,
        "knock_calls": knock_calls,
    }


def _uuid() -> str:
    return str(uuid.uuid4())


def _target(alias: str, tid: str, content: str = "hello", **extra) -> dict[str, object]:
    return {
        "alias": alias,
        "target_id": tid,
        "role": "worker",
        "content": content,
        **extra,
    }


# ---------------------------------------------------------------------------
# T13: run_send skip / fallback / mixed targets / no reknock
# ---------------------------------------------------------------------------
def test_t13_run_send_skips_knock_when_wait_notice_active(
    fake_env: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = _uuid()
    reknock_calls: list[object] = []
    monkeypatch.setattr(
        ops,
        "check_wait_notice",
        lambda target_id, *, brain_dir: {"active": True, "reason": "ok"},
    )
    monkeypatch.setattr(
        ops,
        "reknock_if_idle",
        lambda failed, **kw: reknock_calls.append(failed) or [],
    )

    res = ops.run_send(
        {"action": "send", "sender": "leader", "targets": [_target("w1", tid)]}
    )

    assert res["ok"] is True
    assert res["action"] == "send"
    assert len(res["results"]) == 1
    row = res["results"][0]
    assert row["alias"] == "w1"
    assert row["target_id"] == tid
    assert row["msg_id"]
    assert row["woke"] is False
    assert row["wake_detail"] == "skipped_wait_active"
    assert fake_env["knock_calls"] == []
    assert reknock_calls == []


@pytest.mark.parametrize(
    "reason",
    [
        "missing",
        "invalid_target_id",
        "unsafe_path",
        "unreadable",
        "malformed",
        "wrong_target",
        "future_timestamp",
        "expired",
        "process_gone",
        "process_mismatch",
        "unsupported_platform",
    ],
)
def test_t13_run_send_falls_back_to_knock_when_notice_inactive_and_unread(
    fake_env: dict[str, object], monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    tid = _uuid()
    monkeypatch.setattr(
        ops,
        "check_wait_notice",
        lambda target_id, *, brain_dir: {"active": False, "reason": reason},
    )

    res = ops.run_send(
        {"action": "send", "sender": "leader", "targets": [_target("w1", tid)]}
    )

    row = res["results"][0]
    assert row["woke"] is True
    assert row["wake_detail"] == "ok"
    assert fake_env["knock_calls"] == [tid]


def test_t13_run_send_mixed_targets_preserve_order_and_reknock_only_failed_knock(
    fake_env: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    t_active = _uuid()
    t_missing = _uuid()
    t_expired = _uuid()

    def fake_check(target_id: str, *, brain_dir: Path) -> dict[str, object]:
        if target_id == t_active:
            return {"active": True, "reason": "ok"}
        if target_id == t_expired:
            return {"active": False, "reason": "expired"}
        return {"active": False, "reason": "missing"}

    monkeypatch.setattr(ops, "check_wait_notice", fake_check)

    # First knock fails for missing, succeeds for expired
    knock_seq: list[str] = []

    def fail_missing_knock(target_id: str, *, adapter) -> dict[str, object]:
        knock_seq.append(target_id)
        if target_id == t_missing:
            return {"woke": False, "detail": "no_console"}
        return {"woke": True, "detail": "ok"}

    reknock_batches: list[list[dict[str, object]]] = []

    def fake_reknock(failed, *, states, adapter, wait_sec=0.0):
        reknock_batches.append(list(failed))
        return [
            {
                "index": failed[0]["index"],
                "woke": True,
                "detail": "ok_reknock",
                "wake_attempts": 2,
            }
        ]

    monkeypatch.setattr(ops, "knock", fail_missing_knock)
    monkeypatch.setattr(ops, "reknock_if_idle", fake_reknock)

    res = ops.run_send(
        {
            "action": "send",
            "sender": "leader",
            "targets": [
                _target("a1", t_active),
                _target("m1", t_missing),
                _target("e1", t_expired),
            ],
        },
        reknock_wait_sec=0.0,
    )

    assert [r["alias"] for r in res["results"]] == ["a1", "m1", "e1"]
    assert res["results"][0]["wake_detail"] == "skipped_wait_active"
    assert res["results"][0]["woke"] is False
    assert res["results"][1]["wake_detail"] == "ok_reknock"
    assert res["results"][1]["woke"] is True
    assert res["results"][2]["wake_detail"] == "ok"
    assert res["results"][2]["woke"] is True
    assert knock_seq == [t_missing, t_expired]
    assert len(reknock_batches) == 1
    assert [item["target_id"] for item in reknock_batches[0]] == [t_missing]


# ---------------------------------------------------------------------------
# T14: run_start and run_reply share the exact same skip behavior
# ---------------------------------------------------------------------------
def test_t14_run_start_and_reply_skip_knock_and_preserve_topic_fields(
    fake_env: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    sender_id = _uuid()
    peer_id = _uuid()
    monkeypatch.setattr(
        ops,
        "check_wait_notice",
        lambda target_id, *, brain_dir: {"active": True, "reason": "ok"},
    )

    start_res = ops.run_start(
        {
            "action": "start",
            "sender": sender_id,
            "targets": [_target("peer", peer_id, "topic start", max_turns=4)],
        }
    )
    assert start_res["ok"] is True
    s_row = start_res["results"][0]
    assert s_row["woke"] is False
    assert s_row["wake_detail"] == "skipped_wait_active"
    assert s_row["turn"] == 0
    assert s_row["max_turns"] == 4
    short = s_row["topic"]

    # Register sender alias so peer can reply back on the same topic
    mb = Mailbox(root_dir=fake_env["brain"])
    ops.run_register({"action": "register", "alias": "alice", "self_id": sender_id, "platform": "agy"})
    # Pretend sender had active wait notice too; reply checks peer (sender_id)
    reply_res = ops.run_reply(
        {
            "action": "reply",
            "sender": peer_id,
            "targets": [_target("alice", sender_id, "reply body", topic=short)],
        }
    )
    r_row = reply_res["results"][0]
    assert r_row["woke"] is False
    assert r_row["wake_detail"] == "skipped_wait_active"
    assert r_row["topic"] == short
    assert r_row["turn"] == 1
    assert r_row["max_turns"] == 4
    assert fake_env["knock_calls"] == []


def test_t14_run_start_falls_back_to_knock_when_notice_inactive(
    fake_env: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    peer_id = _uuid()
    monkeypatch.setattr(
        ops,
        "check_wait_notice",
        lambda target_id, *, brain_dir: {"active": False, "reason": "missing"},
    )
    res = ops.run_start(
        {
            "action": "start",
            "sender": "leader",
            "targets": [_target("peer", peer_id, "hi", max_turns=3)],
        }
    )
    assert res["results"][0]["woke"] is True
    assert res["results"][0]["wake_detail"] == "ok"
    assert fake_env["knock_calls"] == [peer_id]


# ---------------------------------------------------------------------------
# T15: skipped_already_read narrowing & single-message check + exception fail-safe
# ---------------------------------------------------------------------------
def test_t15_skipped_already_read_when_invalid_notice_and_marked_in_read_json(
    fake_env: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = _uuid()
    monkeypatch.setattr(
        ops,
        "check_wait_notice",
        lambda target_id, *, brain_dir: {"active": False, "reason": "expired"},
    )

    msg_dir = fake_env["brain"] / tid / ".system_generated" / "messages"
    msg_dir.mkdir(parents=True, exist_ok=True)
    read_file = msg_dir / "read.json"

    # Simulate receiver marking every newly posted message read right away
    orig_send = ops.Wakebit.send

    def send_and_mark_read(self, recipient: str, content: str, *, sender: str) -> str:
        mid = orig_send(self, recipient, content, sender=sender)
        read_file.write_text(json.dumps({mid: True}), encoding="utf-8")
        return mid

    monkeypatch.setattr(ops.Wakebit, "send", send_and_mark_read)

    res = ops.run_send(
        {"action": "send", "sender": "leader", "targets": [_target("w1", tid)]}
    )
    row = res["results"][0]
    assert row["woke"] is False
    assert row["wake_detail"] == "skipped_already_read"
    assert fake_env["knock_calls"] == []


def test_t15_skipped_already_read_when_invalid_notice_and_marker_unlinked(
    fake_env: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = _uuid()
    monkeypatch.setattr(
        ops,
        "check_wait_notice",
        lambda target_id, *, brain_dir: {"active": False, "reason": "process_gone"},
    )

    orig_send = ops.Wakebit.send

    def send_and_unlink(self, recipient: str, content: str, *, sender: str) -> str:
        mid = orig_send(self, recipient, content, sender=sender)
        marker = fake_env["brain"] / tid / ".system_generated" / "messages" / "undelivered" / mid
        marker.unlink()
        return mid

    monkeypatch.setattr(ops.Wakebit, "send", send_and_unlink)

    res = ops.run_send(
        {"action": "send", "sender": "leader", "targets": [_target("w1", tid)]}
    )
    row = res["results"][0]
    assert row["woke"] is False
    assert row["wake_detail"] == "skipped_already_read"
    assert fake_env["knock_calls"] == []


def test_t15_missing_notice_never_triggers_skipped_already_read_070_compat(
    fake_env: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = _uuid()
    monkeypatch.setattr(
        ops,
        "check_wait_notice",
        lambda target_id, *, brain_dir: {"active": False, "reason": "missing"},
    )

    msg_dir = fake_env["brain"] / tid / ".system_generated" / "messages"
    msg_dir.mkdir(parents=True, exist_ok=True)
    orig_send = ops.Wakebit.send

    def send_and_mark(self, recipient: str, content: str, *, sender: str) -> str:
        mid = orig_send(self, recipient, content, sender=sender)
        (msg_dir / "read.json").write_text(json.dumps({mid: True}), encoding="utf-8")
        return mid

    monkeypatch.setattr(ops.Wakebit, "send", send_and_mark)

    res = ops.run_send(
        {"action": "send", "sender": "leader", "targets": [_target("w1", tid)]}
    )
    assert res["results"][0]["woke"] is True
    assert res["results"][0]["wake_detail"] == "ok"
    assert fake_env["knock_calls"] == [tid]


def test_t15_single_message_check_ignores_over_1000_unrelated_markers(
    fake_env: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = _uuid()
    monkeypatch.setattr(
        ops,
        "check_wait_notice",
        lambda target_id, *, brain_dir: {"active": False, "reason": "expired"},
    )

    undelivered = fake_env["brain"] / tid / ".system_generated" / "messages" / "undelivered"
    undelivered.mkdir(parents=True, exist_ok=True)
    # Create 1,100 unrelated unread markers that sort ahead of or around new UUID
    for i in range(1100):
        (undelivered / f"00000000-0000-4000-8000-{i:012d}").touch()

    res = ops.run_send(
        {"action": "send", "sender": "leader", "targets": [_target("w1", tid)]}
    )
    # New message is unread -> MUST wake via A (not fooled by max_scan=1000)
    assert res["results"][0]["woke"] is True
    assert res["results"][0]["wake_detail"] == "ok"
    assert fake_env["knock_calls"] == [tid]


def test_t15_read_check_exception_falls_back_to_knock(
    fake_env: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = _uuid()
    monkeypatch.setattr(
        ops,
        "check_wait_notice",
        lambda target_id, *, brain_dir: {"active": False, "reason": "expired"},
    )
    # Corrupt read.json into a directory so reading raises OSError
    msg_dir = fake_env["brain"] / tid / ".system_generated" / "messages"
    msg_dir.mkdir(parents=True, exist_ok=True)
    (msg_dir / "read.json").mkdir()

    res = ops.run_send(
        {"action": "send", "sender": "leader", "targets": [_target("w1", tid)]}
    )
    assert res["results"][0]["woke"] is True
    assert res["results"][0]["wake_detail"] == "ok"
    assert fake_env["knock_calls"] == [tid]


# ---------------------------------------------------------------------------
# T16: skipped_peer_state and should_wake take priority before notice check
# ---------------------------------------------------------------------------
def test_t16_skipped_peer_state_and_should_wake_skip_notice_check(
    fake_env: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[str] = []

    def spy_check(target_id: str, *, brain_dir: Path) -> dict[str, object]:
        called.append(target_id)
        return {"active": True, "reason": "ok"}

    monkeypatch.setattr(ops, "check_wait_notice", spy_check)

    t_busy = _uuid()
    t_nowake = _uuid()
    t_claude = _uuid()

    (fake_env["states"] / "busy.json").write_text(
        json.dumps(
            {
                "version": 1,
                "alias": "busy",
                "self_id": t_busy,
                "kind": "run",
                "updated_at": "2999-01-01T00:00:00Z",
                "expires_at": "2999-01-01T00:10:00Z",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        ops,
        "read_peer_state",
        lambda alias, *, state_dir: {"kind": "run"} if alias == "busy" else {"kind": "idle"},
    )

    res = ops.run_send(
        {
            "action": "send",
            "sender": "leader",
            "targets": [
                _target("busy", t_busy),
                _target("nowake", t_nowake, wake=False),
                _target("cl", t_claude, is_claude=True),
            ],
        }
    )

    assert [r["wake_detail"] for r in res["results"]] == [
        "skipped_peer_state",
        "skipped",
        "skipped_claude_mailbox_only",
    ]
    assert called == []


# ---------------------------------------------------------------------------
# Integration with real wakebit.core.waitnotice (announce_waiting + check_wait_notice)
# ---------------------------------------------------------------------------
def test_integration_real_announce_waiting_and_ops_run_send(
    fake_env: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = _uuid()
    (fake_env["brain"] / tid / ".system_generated").mkdir(parents=True, exist_ok=True)

    handle, status = waitnotice.announce_waiting(
        tid,
        brain_dir=fake_env["brain"],
        timeout_sec=120.0,
        identity=(os.getpid(), 123456789),
    )
    assert status == "ok" and handle is not None

    real_check = waitnotice.check_wait_notice
    monkeypatch.setattr(
        ops,
        "check_wait_notice",
        lambda target_id, *, brain_dir: real_check(
            target_id,
            brain_dir=brain_dir,
            process_check=lambda pid, st: (True, "ok"),
        ),
    )

    res1 = ops.run_send(
        {"action": "send", "sender": "leader", "targets": [_target("w1", tid)]}
    )
    assert res1["results"][0]["woke"] is False
    assert res1["results"][0]["wake_detail"] == "skipped_wait_active"
    assert fake_env["knock_calls"] == []

    # Simulate stale notice where process exited before read -> falls back to knock
    monkeypatch.setattr(
        ops,
        "check_wait_notice",
        lambda target_id, *, brain_dir: real_check(
            target_id,
            brain_dir=brain_dir,
            process_check=lambda pid, st: (False, "process_gone"),
        ),
    )
    res2 = ops.run_send(
        {"action": "send", "sender": "leader", "targets": [_target("w1", tid)]}
    )
    assert res2["results"][0]["woke"] is True
    assert res2["results"][0]["wake_detail"] == "ok"
    assert fake_env["knock_calls"] == [tid]

    # Closing notice handle removes file; subsequent send sees 'missing' and knocks
    handle.close()
    assert not handle.path.exists()
    res3 = ops.run_send(
        {"action": "send", "sender": "leader", "targets": [_target("w1", tid)]}
    )
    assert res3["results"][0]["woke"] is True
    assert fake_env["knock_calls"] == [tid, tid]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only real process identity check")
def test_integration_real_process_identity_announce_and_ops_run_send(
    fake_env: dict[str, object],
) -> None:
    """End-to-end wait_notice check using real procid.current_process_identity and procid.process_matches."""
    tid = _uuid()
    (fake_env["brain"] / tid / ".system_generated").mkdir(parents=True, exist_ok=True)

    ident = procid.current_process_identity()
    assert ident is not None and ident[0] == os.getpid() and ident[1] > 0

    handle, status = waitnotice.announce_waiting(
        tid,
        brain_dir=fake_env["brain"],
        timeout_sec=120.0,
    )
    assert status == "ok" and handle is not None
    try:
        res1 = ops.run_send(
            {"action": "send", "sender": "leader", "targets": [_target("w1", tid)]}
        )
        assert res1["results"][0]["woke"] is False
        assert res1["results"][0]["wake_detail"] == "skipped_wait_active"
        assert fake_env["knock_calls"] == []
    finally:
        handle.close()

    assert not handle.path.exists()
    res2 = ops.run_send(
        {"action": "send", "sender": "leader", "targets": [_target("w1", tid)]}
    )
    assert res2["results"][0]["woke"] is True
    assert res2["results"][0]["wake_detail"] == "ok"
    assert fake_env["knock_calls"] == [tid]


def test_wait_notice_helper_forwards_presence_dir_only_when_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_kwargs: list[dict[str, object]] = []

    def fake_check(target_id: str, **kwargs):
        seen_kwargs.append(kwargs)
        return {"active": True, "reason": "ok"}

    monkeypatch.setattr(ops, "check_wait_notice", fake_check)

    detail1 = ops._wait_notice_row_if_active("t1", msg_id="m1", base_dir=tmp_path)
    detail2 = ops._wait_notice_row_if_active(
        "t1", msg_id="m1", base_dir=tmp_path, presence_dir=tmp_path / "presence"
    )

    assert detail1 == "skipped_wait_active"
    assert detail2 == "skipped_wait_active"
    assert seen_kwargs[0] == {"brain_dir": tmp_path / "brain"}
    assert seen_kwargs[1] == {
        "brain_dir": tmp_path / "brain",
        "presence_dir": tmp_path / "presence",
    }


def test_t13_t14_run_control_still_knocks_even_with_active_wait_notice(
    fake_env: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_control is intentionally out of scope and continues to knock 0.7.0-style."""
    sender_id = _uuid()
    target_id = _uuid()
    called: list[str] = []
    monkeypatch.setattr(
        ops,
        "check_wait_notice",
        lambda tid, *, brain_dir: (called.append(tid) or {"active": True, "reason": "ok"}),
    )

    res = ops.run_control(
        {
            "action": "control",
            "op": "send",
            "self_id": sender_id,
            "kind": "stop",
            "targets": [{"alias": "w1", "target_id": target_id}],
        }
    )

    assert res["ok"] is True
    assert res["results"][0]["woke"] is True
    assert res["results"][0]["knock"] == "performed"
    assert fake_env["knock_calls"] == [target_id]
    assert called == []


# ---------------------------------------------------------------------------
# T18: ops action dispatch set remains unchanged
# ---------------------------------------------------------------------------
def test_t18_ops_action_set_unchanged(
    fake_env: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    import ast

    with pytest.raises(ValueError, match="Unsupported or missing action"):
        ops.dispatch({"action": "wait"})

    expected = (
        "status",
        "register",
        "send",
        "start",
        "reply",
        "ack",
        "quarantine",
        "control",
        "state",
        "doctor",
    )
    called: list[str] = []
    for name in expected:
        fn_name = f"run_{name}"
        monkeypatch.setattr(
            ops,
            fn_name,
            lambda payload, _n=name, **kw: (called.append(_n) or {"ok": True, "action": _n}),
        )
        out = ops.dispatch({"action": name})
        assert out == {"ok": True, "action": name}
    assert tuple(called) == expected

    # Verify AST action comparisons inside ops.dispatch stay exact
    tree = ast.parse((ROOT / "wakebit" / "ops.py").read_text(encoding="utf-8"))
    dispatch_fn = next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "dispatch"
    )
    ast_actions = {
        cmp.comparators[0].value
        for cmp in ast.walk(dispatch_fn)
        if isinstance(cmp, ast.Compare)
        and isinstance(cmp.left, ast.Name)
        and cmp.left.id == "action"
        and len(cmp.comparators) == 1
        and isinstance(cmp.comparators[0], ast.Constant)
    }
    assert ast_actions == set(expected)
