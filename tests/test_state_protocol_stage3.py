# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stage 3 tests for `control` actions and Hold lifecycle recovery (§5, §7)."""
from __future__ import annotations

import ast
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests._platform import uses_console_adapter
import run_op  # noqa: E402
from wakebit._contract import AGY_BASE_SUBDIR, REGISTRY_DIRNAME, UUID_REGEX  # noqa: E402
from wakebit.core import mailbox_ops as mops  # noqa: E402
from wakebit.core.mailbox_ops import (  # noqa: E402
    ControlNotFoundError,
    claim_control,
    peek_control,
    put_control,
    quarantine_message,
    resolve_control,
)
from wakebit.core.registry import FileSystemAliasRegistry  # noqa: E402
from wakebit.core.state_file import (  # noqa: E402
    publish_transition,
    read_peer_state,
    resolve_sender_candidates,
)


@pytest.fixture()
def stage3_dirs() -> Any:
    with tempfile.TemporaryDirectory(prefix="ak3_") as td:
        root = Path(td)
        fake_home = root / "h"
        base = fake_home / AGY_BASE_SUBDIR
        brain = base / "brain"
        presence = base / "presence"
        registry = base / REGISTRY_DIRNAME
        states = base / "states"
        control = base / "control"
        for d in (base, brain, presence, registry, states, control):
            d.mkdir(parents=True, exist_ok=True)
        yield {
            "root": root,
            "home": fake_home,
            "base": base,
            "brain": brain,
            "presence": presence,
            "registry": registry,
            "states": states,
            "control": control,
        }


def _bootstrap_working(
    dirs: dict[str, Path],
    alias: str,
    self_id: str,
    target_state: str = "Run",
) -> None:
    publish_transition(
        alias,
        self_id,
        "Reception",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
    )
    publish_transition(
        alias,
        self_id,
        "Elaboration",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
    )
    if target_state == "Run":
        publish_transition(
            alias,
            self_id,
            "Run",
            state_dir=dirs["states"],
            registry_dir=dirs["registry"],
        )


# ---------------------------------------------------------------------------
# D-2: put -> peek -> claim -> resolve, idempotency, control_not_found, caps
# ---------------------------------------------------------------------------


def test_control_put_peek_claim_resolve_idempotency_and_limits(
    stage3_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dirs = stage3_dirs
    monkeypatch.setattr(Path, "home", staticmethod(lambda: dirs["home"]))

    recv_alias = "worker-ctrl"
    recv_id = "11111111-1111-4111-8111-111111111111"
    sender_alias = "sender-peer"
    sender_id = "22222222-2222-4222-8222-222222222222"

    reg = FileSystemAliasRegistry(registry_dir=dirs["registry"])
    reg.register(recv_alias, recv_id, role="Worker")
    reg.register(sender_alias, sender_id, role="Sender")

    ctrl_id = "ctrl-req-001"
    put_res = put_control(
        recv_alias, ctrl_id, "stop", sender_id, control_dir=dirs["control"]
    )
    assert put_res == {"control_id": ctrl_id, "kind": "stop"}

    # Control file contains strictly body-less metadata
    raw_file = json.loads(
        (dirs["control"] / recv_alias / "pending" / f"{ctrl_id}.json").read_text(
            encoding="utf-8"
        )
    )
    assert set(raw_file.keys()) == {"version", "id", "kind", "sender_id", "created_at"}
    assert "content" not in raw_file
    assert raw_file["kind"] == "stop"

    # peek sees it in pending with sender_candidates resolved and NO raw sender_id
    p_peek = dirs["root"] / "c_peek.json"
    p_peek.write_text(
        json.dumps({"action": "control", "op": "peek", "alias": recv_alias, "self_id": recv_id}),
        encoding="utf-8",
    )
    assert run_op.main(["--payload", str(p_peek)]) == 0
    raw_peek = capsys.readouterr().out.strip()
    out_peek = json.loads(raw_peek)
    assert out_peek["ok"] is True
    assert out_peek["op"] == "peek"
    assert out_peek["pending_count"] == 1
    assert out_peek["held_count"] == 0
    assert out_peek["unreadable"] == 0
    assert out_peek["truncated"] is False
    assert len(out_peek["items"]) == 1
    item = out_peek["items"][0]
    assert item["control_id"] == ctrl_id
    assert item["where"] == "pending"
    assert item["kind"] == "stop"
    assert isinstance(item["age_sec"], int)
    assert item["sender_candidates"] == [sender_alias]
    assert sender_id not in raw_peek
    assert recv_id not in raw_peek
    assert str(dirs["base"]) not in raw_peek

    # claim moves pending -> held; subsequent peek shows held=1, pending=0 (not re-detected as pending)
    p_claim = dirs["root"] / "c_claim.json"
    p_claim.write_text(
        json.dumps(
            {
                "action": "control",
                "op": "claim",
                "alias": recv_alias,
                "self_id": recv_id,
                "control_id": ctrl_id,
            }
        ),
        encoding="utf-8",
    )
    assert run_op.main(["--payload", str(p_claim)]) == 0
    out_claim1 = json.loads(capsys.readouterr().out.strip())
    assert out_claim1 == {
        "ok": True,
        "action": "control",
        "op": "claim",
        "alias": recv_alias,
        "control_id": ctrl_id,
        "status": "held",
    }
    # Idempotent 2nd claim succeeds
    assert run_op.main(["--payload", str(p_claim)]) == 0
    assert json.loads(capsys.readouterr().out.strip()) == out_claim1

    assert run_op.main(["--payload", str(p_peek)]) == 0
    out_peek_held = json.loads(capsys.readouterr().out.strip())
    assert out_peek_held["pending_count"] == 0
    assert out_peek_held["held_count"] == 1
    assert out_peek_held["items"][0]["where"] == "held"

    # resolve moves held -> processed; idempotent on 2nd call
    p_resolve = dirs["root"] / "c_resolve.json"
    p_resolve.write_text(
        json.dumps(
            {
                "action": "control",
                "op": "resolve",
                "alias": recv_alias,
                "self_id": recv_id,
                "control_id": ctrl_id,
            }
        ),
        encoding="utf-8",
    )
    assert run_op.main(["--payload", str(p_resolve)]) == 0
    out_res1 = json.loads(capsys.readouterr().out.strip())
    assert out_res1 == {
        "ok": True,
        "action": "control",
        "op": "resolve",
        "alias": recv_alias,
        "control_id": ctrl_id,
        "status": "processed",
    }
    assert (dirs["control"] / recv_alias / "processed" / f"{ctrl_id}.json").is_file()
    assert not (dirs["control"] / recv_alias / "held" / f"{ctrl_id}.json").exists()
    # Idempotent 2nd resolve succeeds
    assert run_op.main(["--payload", str(p_resolve)]) == 0
    assert json.loads(capsys.readouterr().out.strip()) == out_res1

    # control_not_found on missing IDs
    for op_name in ("claim", "resolve"):
        p_missing = dirs["root"] / f"missing_{op_name}.json"
        p_missing.write_text(
            json.dumps(
                {
                    "action": "control",
                    "op": op_name,
                    "alias": recv_alias,
                    "self_id": recv_id,
                    "control_id": "nonexistent-ctrl-999",
                }
            ),
            encoding="utf-8",
        )
        assert run_op.main(["--payload", str(p_missing)]) == 1
        err_out = json.loads(capsys.readouterr().out.strip())
        assert err_out["ok"] is False
        assert err_out["error_type"] == "control_not_found"

    # Corrupt / malformed entries are excluded from pending_count and counted in unreadable
    bad_alias = "bad-entries-peer"
    bad_pending_dir = dirs["control"] / bad_alias / "pending"
    for i in range(3):
        put_control(bad_alias, f"ok-{i}", "stop", sender_id, control_dir=dirs["control"])
    (bad_pending_dir / "corrupt-1.json").write_text("{bad json", encoding="utf-8")
    (bad_pending_dir / "wrong-kind.json").write_text(
        json.dumps(
            {
                "version": 1,
                "id": "wrong-kind",
                "kind": "other",
                "sender_id": sender_id,
                "created_at": "2026-12-20T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    peek_bad = peek_control(bad_alias, control_dir=dirs["control"])
    assert peek_bad["pending_count"] == 3
    assert peek_bad["unreadable"] == 2
    assert peek_bad["truncated"] is False

    # Limit 50 per dir sets truncated=True
    cap_alias = "cap-peer"
    for i in range(51):
        put_control(cap_alias, f"c-{i:03d}", "stop", sender_id, control_dir=dirs["control"])
    peek_cap = peek_control(cap_alias, control_dir=dirs["control"])
    assert peek_cap["pending_count"] == 50
    assert peek_cap["truncated"] is True


# ---------------------------------------------------------------------------
# D-3: Crash/interruption recovery points ("state transition first, file op later")
# ---------------------------------------------------------------------------


def test_hold_crash_recovery_order_state_before_file_ops(
    stage3_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify §5 invariant: state transition MUST happen BEFORE control file operations.

    Why `resolve` is always AFTER T9/T10 (never before):
    If `resolve` ran first and the process crashed before T9/T10 updated the state file,
    a lease-less `Hold` state would persist while both `pending/` and `held/` are empty,
    leaving the agent trapped in permanent `Hold` with no pending/held trigger to recover.
    """
    dirs = stage3_dirs
    monkeypatch.setattr(Path, "home", staticmethod(lambda: dirs["home"]))

    sender_id = "aaaaaaaa-0000-4000-8000-000000000001"
    FileSystemAliasRegistry(registry_dir=dirs["registry"]).register("trusted-sender", sender_id)

    # (a) Crash after T8 (state set Hold), BEFORE claim -> pending/ remains; resume claims cleanly
    alias_a = "crash-a"
    id_a = "aaaaaaaa-0000-4000-8000-00000000000a"
    _bootstrap_working(dirs, alias_a, id_a, "Run")
    put_control(alias_a, "ctrl-a", "stop", sender_id, control_dir=dirs["control"])

    t8_a = publish_transition(
        alias_a,
        id_a,
        "Hold",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
    )
    assert t8_a["state"] == "Hold"
    # Simulated crash before claim: file is still in pending/
    assert (dirs["control"] / alias_a / "pending" / "ctrl-a.json").is_file()

    # Recovery on restart: state get -> Hold; peek shows pending -> claim -> continues
    st_a = read_peer_state(alias_a, state_dir=dirs["states"])
    assert st_a["kind"] == "hold"
    pk_a = peek_control(
        alias_a,
        control_dir=dirs["control"],
        sender_resolver=lambda sids: resolve_sender_candidates(sids, registry_dir=dirs["registry"]),
    )
    assert pk_a["pending_count"] == 1
    assert pk_a["items"][0]["where"] == "pending"
    claim_res_a = claim_control(alias_a, "ctrl-a", control_dir=dirs["control"])
    assert claim_res_a["status"] == "held"

    # (b) Crash after claim, BEFORE sender verification -> Hold remains, peek shows held -> continue
    pk_b = peek_control(
        alias_a,
        control_dir=dirs["control"],
        sender_resolver=lambda sids: resolve_sender_candidates(sids, registry_dir=dirs["registry"]),
    )
    assert pk_b["held_count"] == 1
    assert pk_b["items"][0]["where"] == "held"
    assert pk_b["items"][0]["sender_candidates"] == ["trusted-sender"]

    # (c) Legitimate sender: Crash after T9 (Hold -> Send), BEFORE resolve ->
    # state is Send (has working lease), held/ still exists -> startup sees non-Hold + held/ -> resolve cleans up
    t9_a = publish_transition(
        alias_a,
        id_a,
        "Send",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
    )
    assert t9_a["state"] == "Send"
    assert (dirs["control"] / alias_a / "held" / "ctrl-a.json").is_file()

    # Recovery: state is no longer Hold, held/ has leftover -> resolve tidies without re-processing T9
    assert read_peer_state(alias_a, state_dir=dirs["states"])["kind"] == "send"
    pk_c = peek_control(alias_a, control_dir=dirs["control"])
    assert pk_c["held_count"] == 1
    resolve_control(alias_a, pk_c["items"][0]["control_id"], control_dir=dirs["control"])
    assert peek_control(alias_a, control_dir=dirs["control"])["held_count"] == 0
    assert (dirs["control"] / alias_a / "processed" / "ctrl-a.json").is_file()

    # (d) Unverified sender: stays Hold -> quarantine(stop_unverified) -> user approves ->
    # T10 (Hold -> resume_to), crash BEFORE resolve -> startup sees non-Hold + held/ -> resolve cleans up
    alias_d = "crash-d"
    id_d = "dddddddd-0000-4000-8000-00000000000d"
    _bootstrap_working(dirs, alias_d, id_d, "Elaboration")
    put_control(
        alias_d,
        "ctrl-d",
        "stop",
        "99999999-9999-4999-8999-999999999999",  # unknown sender
        control_dir=dirs["control"],
    )
    publish_transition(
        alias_d,
        id_d,
        "Hold",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
    )
    claim_control(alias_d, "ctrl-d", control_dir=dirs["control"])
    pk_d = peek_control(
        alias_d,
        control_dir=dirs["control"],
        sender_resolver=lambda sids: resolve_sender_candidates(sids, registry_dir=dirs["registry"]),
    )
    assert pk_d["items"][0]["sender_candidates"] == []

    # Quarantine with stop_unverified while staying Hold (no automatic resume without approval)
    quarantine_message(id_d, "orig-msg-d", "stop_unverified", brain_dir=dirs["brain"])
    assert read_peer_state(alias_d, state_dir=dirs["states"])["kind"] == "hold"

    # After user approval -> T10 back to recorded resume_to ("Elaboration"), then crash before resolve
    t10_d = publish_transition(
        alias_d,
        id_d,
        "Elaboration",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
    )
    assert t10_d["state"] == "Elaboration"
    assert peek_control(alias_d, control_dir=dirs["control"])["held_count"] == 1
    resolve_control(alias_d, "ctrl-d", control_dir=dirs["control"])
    assert peek_control(alias_d, control_dir=dirs["control"])["held_count"] == 0


# ---------------------------------------------------------------------------
# D-4: Sender spoofing / expiry / ownership check without self-registration
# ---------------------------------------------------------------------------


def test_control_sender_spoofing_expiry_and_ownership_without_registration(
    stage3_dirs: dict[str, Path],
) -> None:
    dirs = stage3_dirs
    recv_alias = "victim-alias"
    recv_id = "12121212-1212-4212-8212-121212121212"
    other_id = "34343434-3434-4343-8343-343434343434"
    unknown_sender = "56565656-5656-4565-8565-565656565656"
    expired_sender = "78787878-7878-4787-8787-787878787878"

    # Seed an expired registry entry -> MUST NOT become sender_candidate
    (dirs["registry"] / "stale-sender.json").write_text(
        json.dumps(
            {
                "alias": "stale-sender",
                "conversation_id": expired_sender,
                "role": "Old",
                "capabilities": {},
                "ttl": "2000-01-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    put_control(recv_alias, "c-unk", "stop", unknown_sender, control_dir=dirs["control"])
    put_control(recv_alias, "c-exp", "stop", expired_sender, control_dir=dirs["control"])

    # Unregistered victim can peek/claim WITHOUT auto-registering into registry
    res_peek = run_op.run_control(
        {"action": "control", "op": "peek", "alias": recv_alias, "self_id": recv_id},
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        control_dir=dirs["control"],
    )
    assert res_peek["pending_count"] == 2
    for row in res_peek["items"]:
        assert row["sender_candidates"] == []
    assert not (dirs["registry"] / f"{recv_alias}.json").exists()

    # If victim_alias IS registered to another active ID, peek/claim/resolve raise alias_conflict
    FileSystemAliasRegistry(registry_dir=dirs["registry"]).register(recv_alias, other_id)
    for op_name, extra in (("peek", {}), ("claim", {"control_id": "c-unk"}), ("resolve", {"control_id": "c-unk"})):
        with pytest.raises(Exception) as exc_info:
            run_op.run_control(
                {"action": "control", "op": op_name, "alias": recv_alias, "self_id": recv_id, **extra},
                state_dir=dirs["states"],
                registry_dir=dirs["registry"],
                control_dir=dirs["control"],
            )
        assert getattr(exc_info.value, "error_type", None) == "alias_conflict"


# ---------------------------------------------------------------------------
# D-5, D-6, D-7: P2 safety, junction root, read-only AST, and confidentiality
# ---------------------------------------------------------------------------


def test_control_p2_safety_readonly_ast_and_confidentiality(
    stage3_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dirs = stage3_dirs

    # Invalid aliases / control_ids / paths rejected
    for bad_alias, bad_cid in [
        ("../escape", "cid-1"),
        ("11111111-1111-4111-8111-111111111111", "cid-1"),  # raw UUID alias invalid
        ("valid-alias", "../escape"),
        ("valid-alias", "bad.id"),
    ]:
        with pytest.raises(ValueError):
            put_control(bad_alias, bad_cid, "stop", "sender-1", control_dir=dirs["control"])
        with pytest.raises(ValueError):
            claim_control(bad_alias, bad_cid, control_dir=dirs["control"])
        with pytest.raises(ValueError):
            resolve_control(bad_alias, bad_cid, control_dir=dirs["control"])

    # Child symlink/reparse under control_dir rejected
    put_control("safe-peer", "c-1", "stop", "sender-1", control_dir=dirs["control"])
    monkeypatch.setattr(
        mops,
        "_is_reparse_or_symlink",
        lambda p: Path(p).name == "pending",
    )
    with pytest.raises(ValueError, match="symlink or reparse point"):
        peek_control("safe-peer", control_dir=dirs["control"])
    monkeypatch.undo()

    # Control root itself as link (mock + optional real mklink /J) allowed
    monkeypatch.setattr(
        mops, "_is_reparse_or_symlink", lambda p: Path(p) == dirs["control"]
    )
    pk_root_link = peek_control("safe-peer", control_dir=dirs["control"])
    assert pk_root_link["pending_count"] == 1
    monkeypatch.undo()

    if sys.platform == "win32":
        junc_ctrl = dirs["root"] / "junc_control"
        mk = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junc_ctrl), str(dirs["control"])],
            capture_output=True,
            text=True,
        )
        if mk.returncode == 0 and junc_ctrl.exists():
            try:
                assert peek_control("safe-peer", control_dir=junc_ctrl)["pending_count"] == 1
            finally:
                subprocess.run(["cmd", "/c", "rmdir", str(junc_ctrl)], capture_output=True)

    # Read-only AST check on peek_control, _scan_control_subdir, resolve_sender_candidates, check_alias_ownership
    forbidden = {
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

    def _scan(py_path: Path, fn_names: set[str]) -> set[str]:
        tree = ast.parse(py_path.read_text(encoding="utf-8"))
        hits: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name in fn_names:
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Name) and sub.id in forbidden:
                        hits.add(sub.id)
                    elif isinstance(sub, ast.Attribute) and sub.attr in forbidden:
                        hits.add(sub.attr)
                    elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == "open":
                        for arg in sub.args[1:]:
                            if isinstance(arg, ast.Constant) and any(m in str(arg.value) for m in ("w", "a", "+")):
                                hits.add("open_write")
        return hits

    assert _scan(REPO_ROOT / "wakebit" / "core" / "mailbox_ops.py", {"peek_control", "_scan_control_subdir"}) == set()
    assert _scan(REPO_ROOT / "wakebit" / "core" / "state_file.py", {"resolve_sender_candidates", "check_alias_ownership"}) == set()


# ---------------------------------------------------------------------------
# D-8: control `send` knock decisions, re-knock once, output confidentiality
# ---------------------------------------------------------------------------


@uses_console_adapter
def test_control_send_knock_rules_and_single_reknock_and_no_leaks(
    stage3_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dirs = stage3_dirs
    now = datetime.now(timezone.utc)

    # Seed states: idle, unknown(no file), busy(Run), hold, rewrite, expired
    for st_alias, st_val, ttl, res_to in [
        ("c-idle", "Idle", None, None),
        ("c-busy", "Run", 600.0, None),
        ("c-hold", "Hold", None, "Run"),
        ("c-rewrite", "Rewrite", 10.0, None),
        ("c-expired", "Run", 1.0, None),
    ]:
        ts = (
            datetime(2000, 1, 1, tzinfo=timezone.utc) if st_alias == "c-expired" else now
        ).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        (dirs["states"] / f"{st_alias}.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "alias": st_alias,
                    "state": st_val,
                    "updated_at": ts,
                    "lease_ttl_sec": ttl,
                    "resume_to": res_to,
                }
            ),
            encoding="utf-8",
        )

    self_id = "e1e1e1e1-1111-4111-8111-111111111111"
    id_idle = "a1000000-0000-4000-8000-000000000001"
    id_unk = "a1000000-0000-4000-8000-000000000002"
    id_busy = "a1000000-0000-4000-8000-000000000003"
    id_hold = "a1000000-0000-4000-8000-000000000004"
    id_rw = "a1000000-0000-4000-8000-000000000005"
    id_exp = "a1000000-0000-4000-8000-000000000006"
    id_claude = "a1000000-0000-4000-8000-000000000007"

    wake_seq: list[str] = []
    attempts: dict[str, int] = {}
    sleeps: list[float] = []

    def _fake_wake(self: Any, tid: str) -> bool:
        attempts[tid] = attempts.get(tid, 0) + 1
        wake_seq.append(tid)
        self.last_wake_detail = {"reason": "mock", "pid": 99999}
        # idle fails 1st attempt, recovers 2nd; unk fails both attempts
        if tid == id_idle and attempts[tid] == 2:
            return True
        return False

    monkeypatch.setattr(run_op.AgyDeliveryAdapter, "wake", _fake_wake)
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))

    res = run_op.run_control(
        {
            "action": "control",
            "op": "send",
            "self_id": self_id,
            "kind": "stop",
            "reknock_wait_sec": 0.1,
            "targets": [
                {"alias": "c-unk", "target_id": id_unk, "control_id": "ctrl-u"},
                {"alias": "c-busy", "target_id": id_busy, "control_id": "ctrl-b"},
                {"alias": "c-hold", "target_id": id_hold, "control_id": "ctrl-h"},
                {"alias": "c-rewrite", "target_id": id_rw, "control_id": "ctrl-r"},
                {"alias": "c-expired", "target_id": id_exp, "control_id": "ctrl-e"},
                {"alias": "c-claude", "target_id": id_claude, "is_claude": True, "control_id": "ctrl-c"},
                {"alias": "c-idle", "target_id": id_idle, "control_id": "ctrl-i"},
            ],
        },
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        control_dir=dirs["control"],
    )

    assert res["ok"] is True
    assert res["action"] == "control"
    assert res["op"] == "send"
    assert res["results"] == [
        {"alias": "c-unk", "control_id": "ctrl-u", "woke": False, "knock": "performed"},
        {"alias": "c-busy", "control_id": "ctrl-b", "woke": False, "knock": "skipped_peer_state"},
        {"alias": "c-hold", "control_id": "ctrl-h", "woke": False, "knock": "skipped_peer_state"},
        {"alias": "c-rewrite", "control_id": "ctrl-r", "woke": False, "knock": "skipped_peer_state"},
        {"alias": "c-expired", "control_id": "ctrl-e", "woke": False, "knock": "skipped_peer_state"},
        {"alias": "c-claude", "control_id": "ctrl-c", "woke": False, "knock": "skipped_claude"},
        {"alias": "c-idle", "control_id": "ctrl-i", "woke": True, "knock": "performed"},
    ]

    # Re-knock ran ONCE with idle first, no 3rd attempt even when unk stayed False
    assert sleeps == [0.1]
    assert wake_seq == [id_unk, id_idle, id_idle, id_unk]
    assert attempts == {id_unk: 2, id_idle: 2}

    # Strict confidentiality: NO UUID (self_id or target_id), NO PID, NO wake_detail, NO paths
    serialized = json.dumps(res, ensure_ascii=False)
    assert re.search(UUID_REGEX, serialized) is None
    assert "99999" not in serialized
    assert "wake_detail" not in serialized
    assert str(dirs["base"]) not in serialized


# ---------------------------------------------------------------------------
# Regression tests for Stage 3 fixes (A3-fix items 1..2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_kind", ["other", "", "pause", "STOP"])
def test_fix1_invalid_control_kind_rejected_and_writes_no_pending(
    stage3_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_kind: str,
) -> None:
    dirs = stage3_dirs
    monkeypatch.setattr(Path, "home", staticmethod(lambda: dirs["home"]))

    alias = "target-kind-check"
    sender_id = "11111111-1111-4111-8111-111111111111"
    target_id = "22222222-2222-4222-8222-222222222222"

    # Direct put_control rejects invalid kind without creating pending file
    with pytest.raises(ValueError, match="kind"):
        put_control(alias, "ctrl-bad-1", bad_kind, sender_id, control_dir=dirs["control"])
    pending_dir = dirs["control"] / alias / "pending"
    assert not pending_dir.exists() or list(pending_dir.iterdir()) == []

    # run_control(send) via main rejects invalid kind (ok:false) and creates NO pending files
    p_bad = dirs["root"] / "bad_ctrl_send.json"
    p_bad.write_text(
        json.dumps(
            {
                "action": "control",
                "op": "send",
                "self_id": sender_id,
                "kind": bad_kind,
                "targets": [
                    {
                        "alias": alias,
                        "target_id": target_id,
                        "control_id": "ctrl-bad-2",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    assert run_op.main(["--payload", str(p_bad)]) == 1
    out = json.loads(capsys.readouterr().out.strip())
    assert out["ok"] is False
    assert out["error_type"] == "ValueError"
    assert not pending_dir.exists() or list(pending_dir.iterdir()) == []

    # Even with empty targets list, run_control(send) MUST reject invalid kind up front
    p_bad_empty = dirs["root"] / "bad_ctrl_send_empty.json"
    p_bad_empty.write_text(
        json.dumps(
            {
                "action": "control",
                "op": "send",
                "self_id": sender_id,
                "kind": bad_kind,
                "targets": [],
            }
        ),
        encoding="utf-8",
    )
    assert run_op.main(["--payload", str(p_bad_empty)]) == 1
    out_empty = json.loads(capsys.readouterr().out.strip())
    assert out_empty["ok"] is False
    assert out_empty["error_type"] == "ValueError"


def test_fix2_peek_skips_linked_entry_as_unreadable_while_returning_valid_mock(
    stage3_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deterministic check: one linked entry under pending/ increments unreadable without blocking valid stops."""
    dirs = stage3_dirs
    alias = "peek-link-peer"
    sender_id = "33333333-3333-4333-8333-333333333333"
    put_control(alias, "valid-stop", "stop", sender_id, control_dir=dirs["control"])

    poison_file = dirs["control"] / alias / "pending" / "link-stop.json"
    poison_file.write_text(
        json.dumps(
            {
                "version": 1,
                "id": "link-stop",
                "kind": "stop",
                "sender_id": sender_id,
                "created_at": "2026-12-20T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        mops,
        "_is_reparse_or_symlink",
        lambda p: Path(p).name == "link-stop.json",
    )
    pk = peek_control(alias, control_dir=dirs["control"])
    assert pk["pending_count"] == 1
    assert pk["unreadable"] == 1
    assert [it["control_id"] for it in pk["items"]] == ["valid-stop"]

    # claim and resolve MUST still refuse link-stop with ValueError
    with pytest.raises(ValueError, match="symlink or reparse point"):
        claim_control(alias, "link-stop", control_dir=dirs["control"])
    held_dir = dirs["control"] / alias / "held"
    held_dir.mkdir(parents=True, exist_ok=True)
    with pytest.raises(ValueError, match="symlink or reparse point"):
        resolve_control(alias, "link-stop", control_dir=dirs["control"])


def test_fix2_peek_skips_real_symlink_entry_and_claim_resolve_reject(
    stage3_dirs: dict[str, Path],
) -> None:
    """Real OS symlink under pending/: peek isolates it as unreadable; claim/resolve reject it."""
    dirs = stage3_dirs
    alias = "real-link-peer"
    sender_id = "44444444-4444-4444-8444-444444444444"
    put_control(alias, "valid-stop", "stop", sender_id, control_dir=dirs["control"])

    outside = dirs["root"] / "outside_secret.json"
    outside.write_text(
        json.dumps(
            {
                "version": 1,
                "id": "link-stop",
                "kind": "stop",
                "sender_id": sender_id,
                "created_at": "2026-12-20T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    pending_dir = dirs["control"] / alias / "pending"
    link_path = pending_dir / "link-stop.json"
    try:
        os.symlink(outside, link_path)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Unable to create symlink in this environment: {exc}")

    pk = peek_control(alias, control_dir=dirs["control"])
    assert pk["pending_count"] == 1
    assert pk["unreadable"] == 1
    assert [it["control_id"] for it in pk["items"]] == ["valid-stop"]

    # Either check may refuse the link first, depending on the OS.
    refused = "symlink or reparse point|escapes root directory"
    with pytest.raises(ValueError, match=refused):
        claim_control(alias, "link-stop", control_dir=dirs["control"])
    # resolve only looks in held/ and processed/, so it never reaches a link in pending/.
    with pytest.raises(ControlNotFoundError):
        resolve_control(alias, "link-stop", control_dir=dirs["control"])

    secret = outside.read_bytes()
    held_dir = dirs["control"] / alias / "held"
    held_dir.mkdir(parents=True, exist_ok=True)
    os.symlink(outside, held_dir / "held-link.json")
    for refuse in (claim_control, resolve_control):
        with pytest.raises(ValueError, match=refused):
            refuse(alias, "held-link", control_dir=dirs["control"])
    assert outside.read_bytes() == secret
    assert link_path.is_symlink() and (held_dir / "held-link.json").is_symlink()
