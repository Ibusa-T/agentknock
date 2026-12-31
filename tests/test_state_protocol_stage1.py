# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stage 1 tests for wakebit state protocol and golden backward-compatibility."""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from types import SimpleNamespace
from typing import Any
import uuid

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests._platform import uses_console_adapter
import run_op  # noqa: E402
from wakebit._contract import (  # noqa: E402
    AGY_BASE_SUBDIR,
    DEAD_LETTER_DIRNAME,
    REGISTRY_DIRNAME,
    UUID_REGEX,
)
from wakebit.adapters import agy as agy_mod  # noqa: E402
from wakebit.core import mailbox_ops, state_file as state_file_mod  # noqa: E402
from wakebit.core.mailbox import Mailbox  # noqa: E402
from wakebit.core.registry import FileSystemAliasRegistry  # noqa: E402
from wakebit.core.state_file import (  # noqa: E402
    ALLOWED_TRANSITIONS,
    StateProtocolError,
    VALID_STATES,
    publish_transition,
    read_peer_state,
    touch_state,
)
from wakebit.testing import assert_send_closure_cannot_reach  # noqa: E402


_AGY_CID = "11111111-2222-4333-8444-555555555555"
_CLAUDE_CID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


@uses_console_adapter
def test_golden_send(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Golden test captured BEFORE Stage 1 edits: successful send output must remain identical."""
    fake_home = tmp_path / "h"
    base = fake_home / AGY_BASE_SUBDIR
    for sub in ("brain", "presence", REGISTRY_DIRNAME):
        (base / sub).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    monkeypatch.setattr(agy_mod, "DEFAULT_PRESENCE_DIR", base / "presence")
    monkeypatch.delenv(agy_mod.ENV_CONINJECT_LOCALE, raising=False)
    monkeypatch.delenv(agy_mod.ENV_CONINJECT_WAKE_LOCALE, raising=False)
    monkeypatch.delenv(agy_mod.ENV_CONINJECT_OUTPUT_LOCALE, raising=False)

    (base / "presence" / f"{_AGY_CID}.lock").write_text("", encoding="utf-8")

    verified_start = (0x01DC0000 << 32) | 0x12345678
    fake_native = SimpleNamespace(
        _BACKEND="ctypes",
        find_process_by_lock_path=lambda *_a, **_k: (43210, verified_start),
        inject_console_input_verified=lambda *_a, **_k: (True, "ok", 0),
    )
    monkeypatch.setattr(agy_mod, "_win_console", fake_native)

    payload = {
        "action": "send",
        "sender": "sender-agent",
        "targets": [
            {
                "alias": "worker-agy",
                "target_id": _AGY_CID,
                "role": "Worker",
                "wake": True,
                "content": "hello agy",
            },
            {
                "alias": "worker-skipped",
                "target_id": _AGY_CID,
                "role": "Worker",
                "wake": False,
                "content": "silent agy",
            },
            {
                "alias": "claude-peer",
                "target_id": _CLAUDE_CID,
                "role": "Peer",
                "is_claude": True,
                "content": "hello claude",
            },
        ],
    }

    payload_file = tmp_path / "send_golden.json"
    payload_file.write_text(json.dumps(payload), encoding="utf-8")

    rc = run_op.main(["--payload", str(payload_file)])
    assert rc == 0

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    out = json.loads(lines[0])

    assert list(out.keys()) == ["ok", "action", "results"]
    assert out["ok"] is True
    assert out["action"] == "send"
    assert len(out["results"]) == 3

    row0, row1, row2 = out["results"]
    # Exact key set for initial woke=True (NO peer_state, NO wake_attempts)
    assert list(row0.keys()) == ["alias", "target_id", "msg_id", "woke", "wake_detail"]
    assert row0["alias"] == "worker-agy"
    assert row0["target_id"] == _AGY_CID
    assert isinstance(row0["msg_id"], str) and row0["msg_id"]
    assert row0["woke"] is True
    assert row0["wake_detail"] == {
        "reason": "ok",
        "win32_error": 0,
        "pid": 43210,
        "verified_start_time": verified_start,
        "backend": "ctypes",
    }

    # Exact key set for wake=False skipped target
    assert list(row1.keys()) == ["alias", "target_id", "msg_id", "woke", "wake_detail"]
    assert row1["alias"] == "worker-skipped"
    assert row1["woke"] is False
    assert row1["wake_detail"] == "skipped"

    # Exact key set for is_claude target
    assert list(row2.keys()) == ["alias", "target_id", "msg_id", "woke", "wake_detail"]
    assert row2["alias"] == "claude-peer"
    assert row2["woke"] is False
    assert row2["wake_detail"] == "skipped_claude_mailbox_only"


# ---------------------------------------------------------------------------
# Helpers for Stage 1 tests
# ---------------------------------------------------------------------------


@pytest.fixture()
def stage1_dirs() -> Any:
    with tempfile.TemporaryDirectory(prefix="ak_") as td:
        root = Path(td)
        fake_home = root / "h"
        base = fake_home / AGY_BASE_SUBDIR
        brain = base / "brain"
        presence = base / "presence"
        registry = base / REGISTRY_DIRNAME
        states = base / "states"
        for d in (base, brain, presence, registry, states):
            d.mkdir(parents=True, exist_ok=True)
        yield {
            "root": root,
            "home": fake_home,
            "base": base,
            "brain": brain,
            "presence": presence,
            "registry": registry,
            "states": states,
        }


def _seed_state(
    state_dir: Path,
    alias: str,
    state: str,
    *,
    updated_at: datetime,
    lease_ttl_sec: float | None = 600.0,
    resume_to: str | None = None,
) -> Path:
    if state in ("Idle", "Hold"):
        eff_ttl: float | None = None
    elif state == "Rewrite":
        eff_ttl = 10.0 if lease_ttl_sec is None else lease_ttl_sec
    else:
        eff_ttl = lease_ttl_sec
    p = state_dir / f"{alias}.json"
    p.write_text(
        json.dumps(
            {
                "version": 1,
                "alias": alias,
                "state": state,
                "updated_at": updated_at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "lease_ttl_sec": eff_ttl,
                "resume_to": resume_to,
            }
        ),
        encoding="utf-8",
    )
    return p


# ---------------------------------------------------------------------------
# Transition table exhaustive coverage (T1..T10 + T6b restriction + bootstrap)
# ---------------------------------------------------------------------------


def test_transition_matrix_exhaustive(stage1_dirs: dict[str, Path]) -> None:
    dirs = stage1_dirs
    self_id = "22222222-2222-4222-8222-222222222222"
    base_now = datetime(2026, 12, 20, 1, 0, 0, tzinfo=timezone.utc)

    # All (from_state, to_state) pairs across the 8 states
    for from_state in VALID_STATES:
        for to_state in VALID_STATES:
            alias = f"m-{from_state}-{to_state}".lower()
            seed_resume = "Run" if from_state == "Hold" else None
            path = _seed_state(
                dirs["states"],
                alias,
                from_state,
                updated_at=base_now,
                resume_to=seed_resume,
            )
            before_bytes = path.read_bytes()

            if (from_state, to_state) in ALLOWED_TRANSITIONS:
                if from_state == "Hold" and to_state == "Elaboration":
                    # T10 forbids resuming to Elaboration when resume_to == "Run"
                    with pytest.raises(StateProtocolError) as exc_info:
                        publish_transition(
                            alias,
                            self_id,
                            to_state,
                            state_dir=dirs["states"],
                            registry_dir=dirs["registry"],
                            brain_dir=dirs["brain"],
                            unread_counter=lambda _sid, _b: 0,
                            now=base_now,
                        )
                    assert exc_info.value.error_type == "invalid_transition"
                    assert path.read_bytes() == before_bytes
                else:
                    res = publish_transition(
                        alias,
                        self_id,
                        to_state,
                        state_dir=dirs["states"],
                        registry_dir=dirs["registry"],
                        brain_dir=dirs["brain"],
                        unread_counter=lambda _sid, _b: 0,
                        now=base_now,
                    )
                    assert res["state"] == to_state
            else:
                with pytest.raises(StateProtocolError) as exc_info:
                    publish_transition(
                        alias,
                        self_id,
                        to_state,
                        state_dir=dirs["states"],
                        registry_dir=dirs["registry"],
                        brain_dir=dirs["brain"],
                        unread_counter=lambda _sid, _b: 0,
                        now=base_now,
                    )
                assert exc_info.value.error_type == "invalid_transition"
                assert path.read_bytes() == before_bytes

    # T10 with resume_to == "Elaboration" allows Elaboration and rejects Run
    hold_elab = "hold-elab"
    _seed_state(dirs["states"], hold_elab, "Hold", updated_at=base_now, resume_to="Elaboration")
    with pytest.raises(StateProtocolError) as exc_info:
        publish_transition(
            hold_elab,
            self_id,
            "Run",
            state_dir=dirs["states"],
            registry_dir=dirs["registry"],
            now=base_now,
        )
    assert exc_info.value.error_type == "invalid_transition"
    res_elab = publish_transition(
        hold_elab,
        self_id,
        "Elaboration",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        now=base_now,
    )
    assert res_elab["state"] == "Elaboration"

    # Bootstrap & expired recovery allow only Idle or Reception
    for idx, to_state in enumerate(VALID_STATES):
        alias = f"boot-{idx}"
        if to_state in ("Idle", "Reception"):
            res = publish_transition(
                alias,
                self_id,
                to_state,
                state_dir=dirs["states"],
                registry_dir=dirs["registry"],
                now=base_now,
            )
            assert res["state"] == to_state
        else:
            with pytest.raises(StateProtocolError) as exc_info:
                publish_transition(
                    alias,
                    self_id,
                    to_state,
                    state_dir=dirs["states"],
                    registry_dir=dirs["registry"],
                    now=base_now,
                )
            assert exc_info.value.error_type == "invalid_transition"
            assert not (dirs["states"] / f"{alias}.json").exists()


# ---------------------------------------------------------------------------
# Rewrite ordering, T6 / T6b atomicity, and unread_check_failed handling
# ---------------------------------------------------------------------------


def test_rewrite_ordering_t6_t6b_and_unread_failure(
    stage1_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dirs = stage1_dirs
    self_id = "33333333-3333-4333-8333-333333333333"
    alias = "worker-seq"
    now = datetime.now(timezone.utc)

    writes: list[str] = []
    orig_write = state_file_mod._atomic_write_state

    def _recording_write(**kwargs: Any) -> None:
        writes.append(kwargs["state"])
        orig_write(**kwargs)

    monkeypatch.setattr(state_file_mod, "_atomic_write_state", _recording_write)

    # Bootstrap directly to Idle (no Rewrite)
    publish_transition(
        alias,
        self_id,
        "Idle",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        now=now,
    )
    assert writes == ["Idle"]
    writes.clear()

    # T1..T5 transitions always publish Rewrite first
    for next_st in ("Reception", "Elaboration", "Run", "Send", "Check"):
        publish_transition(
            alias,
            self_id,
            next_st,
            state_dir=dirs["states"],
            registry_dir=dirs["registry"],
            now=now,
        )
        assert writes == ["Rewrite", next_st]
        writes.clear()

    # T6 with unread == 0: Rewrite -> Idle
    res_idle = publish_transition(
        alias,
        self_id,
        "Idle",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        brain_dir=dirs["brain"],
        now=now,
    )
    assert res_idle == {"alias": alias, "state": "Idle", "unread": 0}
    assert writes == ["Rewrite", "Idle"]
    writes.clear()

    # Advance to Check again and seed 2 unread messages in Mailbox
    for next_st in ("Reception", "Elaboration", "Run", "Send", "Check"):
        publish_transition(
            alias,
            self_id,
            next_st,
            state_dir=dirs["states"],
            registry_dir=dirs["registry"],
            now=now,
        )
    writes.clear()

    mb = Mailbox(root_dir=dirs["brain"])
    mb.post(self_id, "msg 1", sender="peer-a")
    mb.post(self_id, "msg 2", sender="peer-b")

    # T6 -> T6b inside single call: Rewrite -> Idle -> unread(2) -> Rewrite -> Elaboration
    res_t6b = publish_transition(
        alias,
        self_id,
        "Idle",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        brain_dir=dirs["brain"],
        now=now,
    )
    assert res_t6b == {"alias": alias, "state": "Elaboration", "unread": 2}
    assert writes == ["Rewrite", "Idle", "Rewrite", "Elaboration"]
    assert read_peer_state(alias, state_dir=dirs["states"], now=now)["kind"] == "elaboration"

    # T6 when count_unread fails with OSError: keeps Idle published and returns unread_check_failed
    for next_st in ("Run", "Send", "Check"):
        publish_transition(
            alias,
            self_id,
            next_st,
            state_dir=dirs["states"],
            registry_dir=dirs["registry"],
            now=now,
        )
    monkeypatch.setattr(Path, "home", staticmethod(lambda: dirs["home"]))
    monkeypatch.setattr(
        state_file_mod,
        "count_unread",
        lambda *_a, **_k: (_ for _ in ()).throw(PermissionError("unread denied")),
    )
    payload_file = dirs["root"] / "t6_err.json"
    payload_file.write_text(
        json.dumps({"action": "state", "op": "set", "alias": alias, "self_id": self_id, "state": "Idle"}),
        encoding="utf-8",
    )
    rc = run_op.main(["--payload", str(payload_file)])
    assert rc == 1
    out = json.loads(capsys.readouterr().out.strip())
    assert out["ok"] is False
    assert out["error_type"] == "unread_check_failed"
    assert out["state"] == "Idle"
    assert read_peer_state(alias, state_dir=dirs["states"])["kind"] == "idle"


# ---------------------------------------------------------------------------
# Lost-wakeup interleaving verification across sender and receiver
# ---------------------------------------------------------------------------


def test_interleaving_no_lost_messages(stage1_dirs: dict[str, Path]) -> None:
    dirs = stage1_dirs
    receiver_id = "44444444-4444-4444-8444-444444444444"
    mb = Mailbox(root_dir=dirs["brain"])
    now = datetime(2026, 12, 20, 3, 0, 0, tzinfo=timezone.utc)

    # Sequence A: Sender posts BEFORE receiver enters T6 re-check -> receiver catches via T6b
    alias_a = "peer-seq-a"
    _seed_state(dirs["states"], alias_a, "Check", updated_at=now)
    mb.post(receiver_id, "seq-a msg", sender="sender-1")
    peer_state_seen_by_sender = read_peer_state(alias_a, state_dir=dirs["states"], now=now)
    assert peer_state_seen_by_sender["kind"] == "check"  # sender skips knock cleanly
    res_a = publish_transition(
        alias_a,
        receiver_id,
        "Idle",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        brain_dir=dirs["brain"],
        now=now,
    )
    assert res_a["state"] == "Elaboration"
    assert res_a["unread"] == 1

    # Sequence B: Sender posts DURING Rewrite -> Idle transition (sees "rewrite" and skips knock),
    # then receiver completes Idle publish and re-reads unread -> catches via T6b.
    recv_b_id = "55555555-5555-4555-8555-555555555555"
    alias_b = "peer-seq-b"
    _seed_state(dirs["states"], alias_b, "Check", updated_at=now)
    orig_write = state_file_mod._atomic_write_state
    sender_posted_during_rewrite = False

    def _interleaving_counter(sid: str, b_dir: Path) -> int:
        nonlocal sender_posted_during_rewrite
        return mailbox_ops.count_unread(sid, brain_dir=b_dir)

    class _HookState:
        step = 0

    def _step_write(**kwargs: Any) -> None:
        nonlocal sender_posted_during_rewrite
        orig_write(**kwargs)
        _HookState.step += 1
        if kwargs["state"] == "Rewrite" and not sender_posted_during_rewrite:
            mb.post(recv_b_id, "seq-b msg", sender="sender-1")
            seen = read_peer_state(alias_b, state_dir=dirs["states"], now=now)
            assert seen["kind"] == "rewrite"  # sender sees Rewrite and skips knock
            sender_posted_during_rewrite = True

    orig_fn = state_file_mod._atomic_write_state
    state_file_mod._atomic_write_state = _step_write
    try:
        res_b = publish_transition(
            alias_b,
            recv_b_id,
            "Idle",
            state_dir=dirs["states"],
            registry_dir=dirs["registry"],
            brain_dir=dirs["brain"],
            unread_counter=_interleaving_counter,
            now=now,
        )
    finally:
        state_file_mod._atomic_write_state = orig_fn
    assert sender_posted_during_rewrite is True
    assert res_b["state"] == "Elaboration"
    assert res_b["unread"] == 1

    # Sequence C: Sender posts AFTER receiver publishes Idle and finishes T6 with 0 unread ->
    # sender reads "idle" and triggers knock!
    recv_c_id = "66666666-6666-4666-8666-666666666666"
    alias_c = "peer-seq-c"
    _seed_state(dirs["states"], alias_c, "Check", updated_at=now)
    res_c = publish_transition(
        alias_c,
        recv_c_id,
        "Idle",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        brain_dir=dirs["brain"],
        now=now,
    )
    assert res_c == {"alias": alias_c, "state": "Idle", "unread": 0}
    mb.post(recv_c_id, "seq-c msg", sender="sender-1")
    seen_c = read_peer_state(alias_c, state_dir=dirs["states"], now=now)
    assert seen_c["kind"] == "idle"  # sender MUST knock when Idle


# ---------------------------------------------------------------------------
# Authorization, self-registration, touch_state, and `state` CLI ops
# ---------------------------------------------------------------------------


def test_authorization_self_register_touch_and_state_cli(
    stage1_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dirs = stage1_dirs
    monkeypatch.setattr(Path, "home", staticmethod(lambda: dirs["home"]))

    owner_id = "77777777-7777-4777-8777-777777777777"
    other_id = "88888888-8888-4888-8888-888888888888"
    alias = "worker-auth"

    # Self-register on missing registry entry (omitting role -> "")
    p_set = dirs["root"] / "set1.json"
    p_set.write_text(
        json.dumps(
            {
                "action": "state",
                "op": "set",
                "alias": alias,
                "self_id": owner_id,
                "state": "Reception",
            }
        ),
        encoding="utf-8",
    )
    assert run_op.main(["--payload", str(p_set)]) == 0
    out_set = json.loads(capsys.readouterr().out.strip())
    assert out_set == {
        "ok": True,
        "action": "state",
        "op": "set",
        "alias": alias,
        "state": "Reception",
    }
    reg_data = json.loads((dirs["registry"] / f"{alias}.json").read_text(encoding="utf-8"))
    assert reg_data["role"] == ""

    # Another active conversation ID cannot overwrite or touch -> alias_conflict
    p_hijack = dirs["root"] / "hijack.json"
    p_hijack.write_text(
        json.dumps(
            {
                "action": "state",
                "op": "set",
                "alias": alias,
                "self_id": other_id,
                "state": "Elaboration",
            }
        ),
        encoding="utf-8",
    )
    assert run_op.main(["--payload", str(p_hijack)]) == 1
    out_hijack = json.loads(capsys.readouterr().out.strip())
    assert out_hijack["ok"] is False
    assert out_hijack["error_type"] == "alias_conflict"
    assert read_peer_state(alias, state_dir=dirs["states"])["kind"] == "reception"

    # Expired registry entry allows legitimate re-registration by new self_id
    reg_expired = dirs["registry"] / "expired-alias.json"
    reg_expired.write_text(
        json.dumps(
            {
                "alias": "expired-alias",
                "conversation_id": other_id,
                "role": "Old",
                "capabilities": {},
                "ttl": "2000-01-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    res_re = publish_transition(
        "expired-alias",
        owner_id,
        "Idle",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
    )
    assert res_re["state"] == "Idle"

    # touch works on working states and refreshes updated_at
    t1 = datetime(2026, 12, 20, 4, 0, 0, tzinfo=timezone.utc)
    t2 = t1 + timedelta(seconds=300)
    _seed_state(dirs["states"], alias, "Run", updated_at=t1, lease_ttl_sec=600.0)
    touch_res = touch_state(
        alias,
        owner_id,
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        now=t2,
    )
    assert touch_res == {"alias": alias, "state": "Run"}
    raw_touched = json.loads((dirs["states"] / f"{alias}.json").read_text(encoding="utf-8"))
    assert raw_touched["updated_at"].startswith("2026-12-20T04:05:00")
    assert "conversation_id" not in raw_touched

    # touch via CLI on Idle is rejected
    _seed_state(dirs["states"], "idle-touch", "Idle", updated_at=t1)
    p_touch_idle = dirs["root"] / "touch_idle.json"
    p_touch_idle.write_text(
        json.dumps(
            {
                "action": "state",
                "op": "touch",
                "alias": "idle-touch",
                "self_id": owner_id,
            }
        ),
        encoding="utf-8",
    )
    assert run_op.main(["--payload", str(p_touch_idle)]) == 1
    out_ti = json.loads(capsys.readouterr().out.strip())
    assert out_ti["ok"] is False
    assert out_ti["error_type"] == "invalid_transition"

    # Expiry check & corrupt state file -> expired / unknown
    old_ts = datetime.now(timezone.utc) - timedelta(seconds=700)
    _seed_state(dirs["states"], "expired-run", "Run", updated_at=old_ts, lease_ttl_sec=600.0)
    (dirs["states"] / "corrupt-state.json").write_text("{bad json", encoding="utf-8")

    # `state get` returns `{alias, kind, age_sec}` without raw timestamps, UUIDs, or paths
    p_get = dirs["root"] / "get.json"
    p_get.write_text(
        json.dumps(
            {
                "action": "state",
                "op": "get",
                "aliases": [alias, "expired-run", "corrupt-state", "missing-peer"],
            }
        ),
        encoding="utf-8",
    )
    assert run_op.main(["--payload", str(p_get)]) == 0
    raw_get_out = capsys.readouterr().out.strip()
    out_get = json.loads(raw_get_out)
    assert out_get["ok"] is True
    assert out_get["op"] == "get"
    kinds = {row["alias"]: row for row in out_get["results"]}
    assert kinds["expired-run"]["kind"] == "expired"
    assert isinstance(kinds["expired-run"]["age_sec"], int)
    assert kinds["corrupt-state"] == {"alias": "corrupt-state", "kind": "unknown", "age_sec": None}
    assert kinds["missing-peer"] == {"alias": "missing-peer", "kind": "unknown", "age_sec": None}
    assert re.search(UUID_REGEX, raw_get_out) is None
    assert str(dirs["base"]) not in raw_get_out

    # `state get` rejects > 100 aliases
    p_get_many = dirs["root"] / "get_many.json"
    p_get_many.write_text(
        json.dumps(
            {"action": "state", "op": "get", "aliases": [f"a-{i}" for i in range(101)]}
        ),
        encoding="utf-8",
    )
    assert run_op.main(["--payload", str(p_get_many)]) == 1
    assert json.loads(capsys.readouterr().out.strip())["ok"] is False


# ---------------------------------------------------------------------------
# Two-pass `run_send`, `knock`, and `reknock_if_idle`
# ---------------------------------------------------------------------------


@uses_console_adapter
def test_send_two_pass_skip_and_reknock_order(
    stage1_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dirs = stage1_dirs
    monkeypatch.setattr(Path, "home", staticmethod(lambda: dirs["home"]))
    monkeypatch.setattr(agy_mod, "DEFAULT_PRESENCE_DIR", dirs["presence"])

    now = datetime.now(timezone.utc)
    # Prepare distinct targets:
    # 0: busy (Run) -> skipped_peer_state, no knock, no reknock
    # 1: unknown fail -> initial knock fails, reknock 2nd (after idle) and stays failed -> wake_attempts: 2
    # 2: idle fail -> initial knock fails, reknock 1st (idle priority!) and succeeds -> woke: True, wake_attempts: 2
    # 3: claude -> skipped_claude_mailbox_only, no reknock
    # 4: wake:false -> skipped, no reknock
    # 5: idle ok -> initial knock succeeds -> NO wake_attempts, NO peer_state
    cid_busy = "10000000-0000-4000-8000-000000000000"
    cid_unk_fail = "20000000-0000-4000-8000-000000000000"
    cid_idle_fail = "30000000-0000-4000-8000-000000000000"
    cid_claude = "40000000-0000-4000-8000-000000000000"
    cid_wake_false = "50000000-0000-4000-8000-000000000000"
    cid_idle_ok = "60000000-0000-4000-8000-000000000000"

    _seed_state(dirs["states"], "t-busy", "Run", updated_at=now)
    _seed_state(dirs["states"], "t-idle-fail", "Idle", updated_at=now)
    _seed_state(dirs["states"], "t-idle-ok", "Idle", updated_at=now)

    # Seed presence lock files so FileLockLivenessProbe resolves non-Claude aliases
    for cid in (cid_busy, cid_unk_fail, cid_idle_fail, cid_wake_false, cid_idle_ok):
        (dirs["presence"] / f"{cid}.lock").write_text("", encoding="utf-8")

    attempt_counts: dict[str, int] = {}
    wake_sequence: list[str] = []
    sleep_calls: list[float] = []

    def _fake_wake(self: Any, target_id: str) -> bool:
        attempt_counts[target_id] = attempt_counts.get(target_id, 0) + 1
        wake_sequence.append(target_id)
        n = attempt_counts[target_id]
        if target_id == cid_idle_ok:
            self.last_wake_detail = {"reason": "ok", "win32_error": 0, "pid": 111, "verified_start_time": 222, "backend": "ctypes"}
            return True
        if target_id == cid_idle_fail:
            if n == 1:
                self.last_wake_detail = {"reason": "deferred_user_typing", "win32_error": 0}
                return False
            self.last_wake_detail = {"reason": "ok", "win32_error": 0, "pid": 333, "verified_start_time": 444, "backend": "ctypes"}
            return True
        self.last_wake_detail = {"reason": "lock_holder_not_found_or_ambiguous", "win32_error": 0}
        return False

    monkeypatch.setattr(run_op.AgyDeliveryAdapter, "wake", _fake_wake)
    monkeypatch.setattr(time, "sleep", lambda sec: sleep_calls.append(sec))

    # Count read_peer_state calls to verify re-knock does NOT re-read state
    read_calls: list[str] = []
    orig_read = state_file_mod.read_peer_state

    def _counting_read(alias: str, *, state_dir: Path, now: datetime | None = None) -> dict[str, Any]:
        read_calls.append(alias)
        return orig_read(alias, state_dir=state_dir, now=now)

    monkeypatch.setattr(run_op, "read_peer_state", _counting_read)

    payload = {
        "action": "send",
        "sender": "coord",
        "reknock_wait_sec": 0.25,
        "targets": [
            {"alias": "t-busy", "target_id": cid_busy, "content": "c0"},
            {"alias": "t-unk-fail", "target_id": cid_unk_fail, "content": "c1"},
            {"alias": "t-idle-fail", "target_id": cid_idle_fail, "content": "c2"},
            {"alias": "t-claude", "target_id": cid_claude, "is_claude": True, "content": "c3"},
            {"alias": "t-wake-false", "target_id": cid_wake_false, "wake": False, "content": "c4"},
            {"alias": "t-idle-ok", "target_id": cid_idle_ok, "content": "c5"},
        ],
    }
    res = run_op.run_send(payload)
    assert res["ok"] is True
    rows = res["results"]
    assert [r["alias"] for r in rows] == [
        "t-busy",
        "t-unk-fail",
        "t-idle-fail",
        "t-claude",
        "t-wake-false",
        "t-idle-ok",
    ]

    # Pass 1 order (unk_fail, idle_fail, idle_ok), then wait(0.25), then Pass 2 (idle_fail FIRST, then unk_fail)
    assert sleep_calls == [0.25]
    assert wake_sequence == [cid_unk_fail, cid_idle_fail, cid_idle_ok, cid_idle_fail, cid_unk_fail]
    assert attempt_counts == {cid_unk_fail: 2, cid_idle_fail: 2, cid_idle_ok: 1}
    # State was only read during Pass 1 (once per wake-eligible non-Claude target), never in Pass 2
    assert read_calls == ["t-busy", "t-unk-fail", "t-idle-fail", "t-idle-ok"]

    # Check per-row shapes
    assert rows[0]["woke"] is False
    assert rows[0]["wake_detail"] == "skipped_peer_state"
    assert rows[0]["peer_state"] == "run"
    assert "wake_attempts" not in rows[0]

    assert rows[1]["woke"] is False
    assert rows[1]["wake_attempts"] == 2
    assert rows[1]["wake_detail"] == {"reason": "lock_holder_not_found_or_ambiguous", "win32_error": 0}

    assert rows[2]["woke"] is True
    assert rows[2]["wake_attempts"] == 2
    assert rows[2]["wake_detail"]["reason"] == "ok"

    assert rows[3]["wake_detail"] == "skipped_claude_mailbox_only"
    assert "wake_attempts" not in rows[3] and "peer_state" not in rows[3]

    assert rows[4]["wake_detail"] == "skipped"
    assert "wake_attempts" not in rows[4] and "peer_state" not in rows[4]

    assert rows[5]["woke"] is True
    assert list(rows[5].keys()) == ["alias", "target_id", "msg_id", "woke", "wake_detail"]


@pytest.mark.parametrize(
    ("seed_st", "expected_kind"),
    [
        ("Rewrite", "rewrite"),
        ("Hold", "hold"),
        ("Elaboration", "elaboration"),
        ("Send", "send"),
        ("Check", "check"),
        ("Reception", "reception"),
    ],
)
def test_send_skips_non_idle_non_unknown_states(
    stage1_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    seed_st: str,
    expected_kind: str,
) -> None:
    dirs = stage1_dirs
    monkeypatch.setattr(Path, "home", staticmethod(lambda: dirs["home"]))
    now = datetime.now(timezone.utc)
    cid_p = "99999999-0000-4000-8000-000000000000"
    (dirs["presence"] / f"{cid_p}.lock").write_text("", encoding="utf-8")
    _seed_state(
        dirs["states"],
        "target-p",
        seed_st,
        updated_at=now,
        resume_to="Run" if seed_st == "Hold" else None,
    )
    wake_called = False

    def _no_wake(_self: Any, _tid: str) -> bool:
        nonlocal wake_called
        wake_called = True
        return True

    monkeypatch.setattr(run_op.AgyDeliveryAdapter, "wake", _no_wake)
    res = run_op.run_send(
        {
            "action": "send",
            "sender": "coord",
            "targets": [
                {
                    "alias": "target-p",
                    "target_id": "99999999-0000-4000-8000-000000000000",
                    "content": "msg",
                }
            ],
        }
    )
    row = res["results"][0]
    assert wake_called is False
    assert row["woke"] is False
    assert row["wake_detail"] == "skipped_peer_state"
    assert row["peer_state"] == expected_kind


# ---------------------------------------------------------------------------
# `doctor` extension: states & dead_letter counts, scandir limits, confidentiality
# ---------------------------------------------------------------------------


def test_doctor_states_dead_letter_and_limits(
    stage1_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dirs = stage1_dirs
    monkeypatch.setattr(
        agy_mod,
        "_win_console",
        SimpleNamespace(
            _BACKEND="ctypes",
            find_process_by_lock_path=lambda *_a, **_k: None,
            inject_console_input_verified=lambda *_a, **_k: (True, "ok", 0),
        ),
    )

    now = datetime.now(timezone.utc)
    old = now - timedelta(seconds=800)
    _seed_state(dirs["states"], "s-idle", "Idle", updated_at=now)
    _seed_state(dirs["states"], "s-run", "Run", updated_at=now)
    _seed_state(dirs["states"], "s-check", "Check", updated_at=now)
    _seed_state(dirs["states"], "s-rewrite", "Rewrite", updated_at=now)
    _seed_state(dirs["states"], "s-hold", "Hold", updated_at=now, resume_to="Run")
    _seed_state(dirs["states"], "s-exp", "Run", updated_at=old, lease_ttl_sec=600.0)
    (dirs["states"] / "s-bad.json").write_text("corrupt", encoding="utf-8")

    # Seed dead letters under brain/<uuid>/... and central base/dead_letter/
    secret_cid = "abcdabcd-1111-4222-8333-444444444444"
    dl_local = dirs["brain"] / secret_cid / ".system_generated" / "messages" / DEAD_LETTER_DIRNAME
    dl_local.mkdir(parents=True, exist_ok=True)
    (dl_local / "dl-1.json").write_text("{}", encoding="utf-8")
    (dl_local / "dl-2.json").write_text("{}", encoding="utf-8")
    dl_central = dirs["base"] / DEAD_LETTER_DIRNAME
    dl_central.mkdir(parents=True, exist_ok=True)
    (dl_central / "dl-3.json").write_text("{}", encoding="utf-8")

    res = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=dirs["base"],
        brain_dir=dirs["brain"],
        presence_dir=dirs["presence"],
        registry_dir=dirs["registry"],
        state_dir=dirs["states"],
    )
    assert res["healthy"] is True
    assert res["states"] == {
        "total": 7,
        "idle": 1,
        "busy": 2,
        "rewrite": 1,
        "hold": 1,
        "expired": 1,
        "unknown": 1,
        "truncated": False,
    }
    assert res["dead_letter"] == {"total": 3, "truncated": False}

    serialized = json.dumps(res, ensure_ascii=False)
    assert re.search(UUID_REGEX, serialized) is None
    for secret in ("s-idle", "s-run", "dl-1", secret_cid, str(dirs["base"])):
        assert secret not in serialized

    # Verify scandir truncation caps (200 for both states and dead_letter)
    for i in range(205):
        _seed_state(dirs["states"], f"cap-{i:03d}", "Idle", updated_at=now)
        (dl_local / f"cap-dl-{i:03d}.json").write_text("{}", encoding="utf-8")

    res_cap = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=dirs["base"],
        brain_dir=dirs["brain"],
        presence_dir=dirs["presence"],
        registry_dir=dirs["registry"],
        state_dir=dirs["states"],
    )
    assert res_cap["states"]["total"] == 200
    assert res_cap["states"]["truncated"] is True
    assert res_cap["dead_letter"]["total"] == 200
    assert res_cap["dead_letter"]["truncated"] is True

    # state_unreadable when os.scandir fails on state_dir
    orig_scandir = os.scandir

    def _deny_state_scandir(path: Any = ".") -> Any:
        if Path(path) == dirs["states"]:
            raise PermissionError("state scandir denied")
        return orig_scandir(path)

    monkeypatch.setattr(os, "scandir", _deny_state_scandir)
    res_unreadable = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=dirs["base"],
        brain_dir=dirs["brain"],
        presence_dir=dirs["presence"],
        registry_dir=dirs["registry"],
        state_dir=dirs["states"],
    )
    assert res_unreadable["healthy"] is False
    assert "state_unreadable" in res_unreadable["problems"]


# ---------------------------------------------------------------------------
# Read-only AST invariants, atomic write failure preservation, R2 isolation
# ---------------------------------------------------------------------------


def test_ast_readonly_write_failure_and_r2_isolation(
    stage1_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forbidden_calls = {
        "inject_console_input",
        "inject_console_input_verified",
        "AttachConsole",
        "WriteConsoleInputW",
        "wake",
        "write_text",
        "write_bytes",
        "replace",
        "unlink",
        "mkdir",
        "touch",
        "glob",
    }

    def _scan_func(py_path: Path, func_names: set[str]) -> set[str]:
        tree = ast.parse(py_path.read_text(encoding="utf-8"))
        hits: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name in func_names:
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Name) and sub.id in forbidden_calls:
                        hits.add(sub.id)
                    elif isinstance(sub, ast.Attribute) and sub.attr in forbidden_calls:
                        hits.add(sub.attr)
                    elif isinstance(sub, ast.Call):
                        fn = sub.func
                        if isinstance(fn, ast.Name) and fn.id == "open":
                            for arg in sub.args[1:]:
                                if isinstance(arg, ast.Constant) and any(
                                    m in str(arg.value) for m in ("w", "a", "+")
                                ):
                                    hits.add("open_write")
        return hits

    assert (
        _scan_func(
            REPO_ROOT / "wakebit" / "core" / "state_file.py",
            {"read_peer_state", "_parse_and_classify"},
        )
        == set()
    )
    assert (
        _scan_func(
            REPO_ROOT / "wakebit" / "core" / "mailbox_ops.py",
            {"count_unread", "_is_reparse_or_symlink", "_reject_links_along_path"},
        )
        == set()
    )

    # Atomic write failure leaves previous state file intact and cleans up tmp files
    dirs = stage1_dirs
    self_id = "abababab-1111-4222-8333-444444444444"
    alias = "atomic-keep"
    now = datetime.now(timezone.utc)
    state_path = _seed_state(dirs["states"], alias, "Idle", updated_at=now)
    before_content = state_path.read_bytes()

    monkeypatch.setattr(
        os,
        "replace",
        lambda *_a, **_k: (_ for _ in ()).throw(PermissionError("replace failed")),
    )
    with pytest.raises(PermissionError):
        publish_transition(
            alias,
            self_id,
            "Reception",
            state_dir=dirs["states"],
            registry_dir=dirs["registry"],
            now=now,
        )
    assert state_path.read_bytes() == before_content
    assert not list(dirs["states"].glob(".*.tmp"))

    # R2: core send closure never touches adapters, _win_console, state_file, or mailbox_ops
    closure = assert_send_closure_cannot_reach(
        REPO_ROOT / "wakebit" / "__init__.py",
        "send",
        package_root=REPO_ROOT,
        extra_roots=(("send", "Wakebit"), ("post", "Mailbox")),
    )
    assert "wakebit.core.state_file" not in closure
    assert "wakebit.core.mailbox_ops" not in closure



# ---------------------------------------------------------------------------
# Regression tests for Stage 1 fixes (A1-fix items 1..6)
# ---------------------------------------------------------------------------


def test_fix1_doctor_dead_letter_200_boundary(
    stage1_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dirs = stage1_dirs
    monkeypatch.setattr(
        agy_mod,
        "_win_console",
        SimpleNamespace(
            _BACKEND="ctypes",
            find_process_by_lock_path=lambda *_a, **_k: None,
            inject_console_input_verified=lambda *_a, **_k: (True, "ok", 0),
        ),
    )

    cid1 = "aaaaaaaa-1111-4111-8111-111111111111"
    dl1 = dirs["brain"] / cid1 / ".system_generated" / "messages" / DEAD_LETTER_DIRNAME
    dl1.mkdir(parents=True, exist_ok=True)
    for i in range(200):
        (dl1 / f"d1-{i:03d}.json").write_text("{}", encoding="utf-8")

    # Exactly 200 in dir1 and nothing more -> total=200, truncated=False
    res_exact_single = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=dirs["base"],
        brain_dir=dirs["brain"],
        presence_dir=dirs["presence"],
        registry_dir=dirs["registry"],
        state_dir=dirs["states"],
    )
    assert res_exact_single["dead_letter"] == {"total": 200, "truncated": False}

    # 200 in dir1 + 5 in dir2 (central or second brain) -> total=200, truncated=True
    dl2 = dirs["base"] / DEAD_LETTER_DIRNAME
    dl2.mkdir(parents=True, exist_ok=True)
    for i in range(5):
        (dl2 / f"d2-{i:03d}.json").write_text("{}", encoding="utf-8")

    res_overflow = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=dirs["base"],
        brain_dir=dirs["brain"],
        presence_dir=dirs["presence"],
        registry_dir=dirs["registry"],
        state_dir=dirs["states"],
    )
    assert res_overflow["dead_letter"] == {"total": 200, "truncated": True}

    # Trim dir1 to 195 + 5 in dir2 = exact 200 across two dirs -> truncated=False
    for i in range(195, 200):
        (dl1 / f"d1-{i:03d}.json").unlink()

    res_exact_two = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=dirs["base"],
        brain_dir=dirs["brain"],
        presence_dir=dirs["presence"],
        registry_dir=dirs["registry"],
        state_dir=dirs["states"],
    )
    assert res_exact_two["dead_letter"] == {"total": 200, "truncated": False}


@pytest.mark.parametrize("bad_ttl", [float("nan"), float("inf"), float("-inf")])
def test_fix2_non_finite_lease_ttl_sec_classified_unknown(
    stage1_dirs: dict[str, Path],
    bad_ttl: float,
) -> None:
    dirs = stage1_dirs
    now = datetime.now(timezone.utc)
    alias = "non-finite-ttl"
    (dirs["states"] / f"{alias}.json").write_text(
        json.dumps(
            {
                "version": 1,
                "alias": alias,
                "state": "Run",
                "updated_at": now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "lease_ttl_sec": bad_ttl,
                "resume_to": None,
            },
            allow_nan=True,
        ),
        encoding="utf-8",
    )
    assert read_peer_state(alias, state_dir=dirs["states"], now=now) == {
        "kind": "unknown",
        "age_sec": None,
    }


@pytest.mark.parametrize(
    "bad_wait",
    [float("nan"), float("inf"), float("-inf"), -0.01, 10.01, True],
)
def test_fix3_reknock_wait_sec_out_of_range_rejected(
    stage1_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_wait: Any,
) -> None:
    dirs = stage1_dirs
    monkeypatch.setattr(Path, "home", staticmethod(lambda: dirs["home"]))

    base_payload: dict[str, Any] = {
        "action": "send",
        "sender": "coord",
        "targets": [],
    }
    # Kwarg validation
    with pytest.raises(ValueError, match="reknock_wait_sec"):
        run_op.run_send(dict(base_payload), reknock_wait_sec=bad_wait)

    # Payload field validation (also via main -> ok:false)
    payload_with_wait = dict(base_payload, reknock_wait_sec=bad_wait)
    with pytest.raises(ValueError, match="reknock_wait_sec"):
        run_op.run_send(payload_with_wait)

    if isinstance(bad_wait, bool) or (
        isinstance(bad_wait, float) and (-1.0 <= bad_wait <= 100.0)
    ):
        p_file = dirs["root"] / "bad_wait.json"
        p_file.write_text(json.dumps(payload_with_wait), encoding="utf-8")
        assert run_op.main(["--payload", str(p_file)]) == 1
        out = json.loads(capsys.readouterr().out.strip())
        assert out["ok"] is False
        assert out["error_type"] == "ValueError"


@pytest.mark.parametrize("blocked_state", ["Hold", "Rewrite"])
def test_fix3_touch_rejects_hold_and_rewrite(
    stage1_dirs: dict[str, Path],
    blocked_state: str,
) -> None:
    dirs = stage1_dirs
    self_id = "12121212-1212-4212-8212-121212121212"
    alias = f"no-touch-{blocked_state.lower()}"
    now = datetime.now(timezone.utc)
    path = _seed_state(
        dirs["states"],
        alias,
        blocked_state,
        updated_at=now,
        resume_to="Run" if blocked_state == "Hold" else None,
    )
    before = path.read_bytes()
    with pytest.raises(StateProtocolError) as exc_info:
        touch_state(
            alias,
            self_id,
            state_dir=dirs["states"],
            registry_dir=dirs["registry"],
            now=now,
        )
    assert exc_info.value.error_type == "invalid_transition"
    assert path.read_bytes() == before


def test_fix4_no_registry_side_effect_on_rejected_transition_and_conflict_first(
    stage1_dirs: dict[str, Path],
) -> None:
    dirs = stage1_dirs
    owner_id = "34343434-3434-4343-8343-343434343434"
    other_id = "56565656-5656-4565-8565-565656565656"
    now = datetime.now(timezone.utc)

    # A. Rejected publish_transition must NOT create a registry entry
    unreg_alias = "no-side-effect-set"
    with pytest.raises(StateProtocolError) as exc_set:
        publish_transition(
            unreg_alias,
            owner_id,
            "Run",  # illegal bootstrap
            state_dir=dirs["states"],
            registry_dir=dirs["registry"],
            now=now,
        )
    assert exc_set.value.error_type == "invalid_transition"
    assert not (dirs["registry"] / f"{unreg_alias}.json").exists()

    # B. Expired registry entry must NOT be refreshed/overwritten when touch is rejected
    expired_reg = dirs["registry"] / "expired-no-touch.json"
    expired_payload = json.dumps(
        {
            "alias": "expired-no-touch",
            "conversation_id": owner_id,
            "role": "Worker",
            "capabilities": {},
            "ttl": "2000-01-01T00:00:00Z",
        }
    )
    expired_reg.write_text(expired_payload, encoding="utf-8")
    _seed_state(dirs["states"], "expired-no-touch", "Idle", updated_at=now)
    with pytest.raises(StateProtocolError) as exc_touch:
        touch_state(
            "expired-no-touch",
            owner_id,
            state_dir=dirs["states"],
            registry_dir=dirs["registry"],
            now=now,
        )
    assert exc_touch.value.error_type == "invalid_transition"
    assert expired_reg.read_text(encoding="utf-8") == expired_payload

    # C. alias_conflict takes top priority even when requested transition is invalid
    FileSystemAliasRegistry(registry_dir=dirs["registry"]).register(
        "claimed-alias", other_id, role="Owner"
    )
    with pytest.raises(StateProtocolError) as exc_conflict_set:
        publish_transition(
            "claimed-alias",
            owner_id,
            "Run",  # also invalid bootstrap
            state_dir=dirs["states"],
            registry_dir=dirs["registry"],
            now=now,
        )
    assert exc_conflict_set.value.error_type == "alias_conflict"

    with pytest.raises(StateProtocolError) as exc_conflict_touch:
        touch_state(
            "claimed-alias",
            owner_id,
            state_dir=dirs["states"],
            registry_dir=dirs["registry"],
            now=now,
        )
    assert exc_conflict_touch.value.error_type == "alias_conflict"


def test_fix5_doctor_states_scandir_stops_at_cap_without_reading_all(
    stage1_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dirs = stage1_dirs
    monkeypatch.setattr(
        agy_mod,
        "_win_console",
        SimpleNamespace(
            _BACKEND="ctypes",
            find_process_by_lock_path=lambda *_a, **_k: None,
            inject_console_input_verified=lambda *_a, **_k: (True, "ok", 0),
        ),
    )

    now = datetime.now(timezone.utc)
    total_files = 250
    for i in range(total_files):
        _seed_state(dirs["states"], f"st-{i:03d}", "Idle", updated_at=now)

    yielded_from_states = 0
    orig_scandir = os.scandir

    class _CountingScandir:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __enter__(self) -> "_CountingScandir":
            self._inner.__enter__()
            return self

        def __exit__(self, *args: Any) -> Any:
            return self._inner.__exit__(*args)

        def __iter__(self) -> "_CountingScandir":
            return self

        def __next__(self) -> Any:
            nonlocal yielded_from_states
            item = next(self._inner)
            yielded_from_states += 1
            return item

    def _wrapped_scandir(path: Any = ".") -> Any:
        it = orig_scandir(path)
        if Path(path) == dirs["states"]:
            return _CountingScandir(it)
        return it

    monkeypatch.setattr(os, "scandir", _wrapped_scandir)
    res = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=dirs["base"],
        brain_dir=dirs["brain"],
        presence_dir=dirs["presence"],
        registry_dir=dirs["registry"],
        state_dir=dirs["states"],
    )
    assert res["states"]["total"] == 200
    assert res["states"]["truncated"] is True
    # Stopped immediately on the 201st entry without reading all 250 entries
    assert yielded_from_states == 201


def test_fix6_t6_unread_check_value_error_preserves_idle(
    stage1_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dirs = stage1_dirs
    self_id = "78787878-7878-4787-8787-787878787878"
    alias = "t6-val-err"
    now = datetime.now(timezone.utc)
    _seed_state(dirs["states"], alias, "Check", updated_at=now)
    FileSystemAliasRegistry(registry_dir=dirs["registry"]).register(alias, self_id)

    def _raising_counter(_sid: str, _b: Path) -> int:
        raise ValueError("reparse point detected")

    with pytest.raises(StateProtocolError) as exc_info:
        publish_transition(
            alias,
            self_id,
            "Idle",
            state_dir=dirs["states"],
            registry_dir=dirs["registry"],
            brain_dir=dirs["brain"],
            unread_counter=_raising_counter,
            now=now,
        )
    assert exc_info.value.error_type == "unread_check_failed"
    assert exc_info.value.extra == {"state": "Idle"}
    assert read_peer_state(alias, state_dir=dirs["states"], now=now)["kind"] == "idle"

    # Also verify CLI (`main`) surfaces state: "Idle" and error_type: "unread_check_failed"
    _seed_state(dirs["states"], alias, "Check", updated_at=now)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: dirs["home"]))
    monkeypatch.setattr(
        state_file_mod,
        "count_unread",
        lambda *_a, **_k: (_ for _ in ()).throw(ValueError("symlink rejected")),
    )
    p_file = dirs["root"] / "t6_val_err.json"
    p_file.write_text(
        json.dumps(
            {
                "action": "state",
                "op": "set",
                "alias": alias,
                "self_id": self_id,
                "state": "Idle",
            }
        ),
        encoding="utf-8",
    )
    assert run_op.main(["--payload", str(p_file)]) == 1
    out = json.loads(capsys.readouterr().out.strip())
    assert out["ok"] is False
    assert out["error_type"] == "unread_check_failed"
    assert out["state"] == "Idle"
    assert read_peer_state(alias, state_dir=dirs["states"])["kind"] == "idle"
