# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for alias overwrite prevention (`alias_conflict`) and `replace_from` handover."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sys
import uuid

import pytest

from agentknock import AgentKnock, configure_default, register_self
from agentknock._contract import AGY_BASE_SUBDIR, AliasRegistry, Capabilities, LivenessProbe, REGISTRY_DIRNAME, Recipient
from agentknock.adapters import agy as agy_mod
from agentknock.core.mailbox import Mailbox
from agentknock.core.probe import AlwaysAliveProbe
from agentknock.core.registry import (
    AliasConflictError,
    FileSystemAliasRegistry,
    InMemoryAliasRegistry,
)
from agentknock.core.state_file import StateProtocolError, check_alias_ownership
from agentknock.mcp_server import MCP_TOOLS_SCHEMA, dispatch_mcp_tool, run_stdio_server
import run_op


def _fake_run_op_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    fake_home = tmp_path / "h"
    base = fake_home / AGY_BASE_SUBDIR
    dirs = {
        "home": fake_home,
        "base": base,
        "brain": base / "brain",
        "presence": base / "presence",
        "registry": base / REGISTRY_DIRNAME,
        "states": base / "states",
        "control": base / "control",
    }
    for key in ("brain", "presence", "registry", "states", "control"):
        dirs[key].mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    monkeypatch.setattr(agy_mod, "DEFAULT_PRESENCE_DIR", dirs["presence"])
    monkeypatch.delenv(agy_mod.ENV_CONINJECT_LOCALE, raising=False)
    monkeypatch.delenv(agy_mod.ENV_CONINJECT_WAKE_LOCALE, raising=False)
    monkeypatch.delenv(agy_mod.ENV_CONINJECT_OUTPUT_LOCALE, raising=False)
    return dirs


# ---------------------------------------------------------------------------
# 1. FileSystemAliasRegistry tests
# ---------------------------------------------------------------------------


def test_fs_registry_allows_empty_expired_corrupt_and_boundary(tmp_path: Path) -> None:
    reg_dir = tmp_path / "reg"
    reg = FileSystemAliasRegistry(registry_dir=reg_dir)
    id1 = str(uuid.uuid4())
    id2 = str(uuid.uuid4())

    # Empty -> register
    reg.register("alpha", id1, role="Worker", ttl_sec=3600.0)
    assert reg.resolve("alpha") == id1

    # Expired -> overwrite with different conversation_id allowed
    entry_path = reg_dir / "alpha.json"
    expired = json.loads(entry_path.read_text(encoding="utf-8"))
    expired["ttl"] = (datetime.now(timezone.utc) - timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    entry_path.write_text(json.dumps(expired), encoding="utf-8")
    reg.register("alpha", id2, role="Worker", ttl_sec=3600.0)
    assert reg.resolve("alpha") == id2

    # Exact boundary (ttl == now) -> treated as expired, overwrite allowed
    id3 = str(uuid.uuid4())
    now_dt = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)
    boundary = json.loads(entry_path.read_text(encoding="utf-8"))
    boundary["ttl"] = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    entry_path.write_text(json.dumps(boundary), encoding="utf-8")
    assert reg._load_entry(entry_path, now_dt) is None
    # Also force an already-past-or-equal timestamp in real clock and overwrite
    boundary["ttl"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    entry_path.write_text(json.dumps(boundary), encoding="utf-8")
    reg.register("alpha", id3, role="Worker", ttl_sec=3600.0)
    assert reg.resolve("alpha") == id3

    # Corrupt JSON -> overwrite allowed
    id4 = str(uuid.uuid4())
    entry_path.write_text("{not-json", encoding="utf-8")
    reg.register("alpha", id4, role="Worker", ttl_sec=3600.0)
    assert reg.resolve("alpha") == id4

    # Invalid conversation_id in existing file -> overwrite allowed
    id5 = str(uuid.uuid4())
    entry_path.write_text(
        json.dumps({"alias": "alpha", "conversation_id": "../bad", "ttl": "2099-01-01T00:00:00Z"}),
        encoding="utf-8",
    )
    reg.register("alpha", id5, role="Worker", ttl_sec=3600.0)
    assert reg.resolve("alpha") == id5


def test_fs_registry_same_id_refreshes_and_multiple_aliases_allowed(tmp_path: Path) -> None:
    reg_dir = tmp_path / "reg"
    reg = FileSystemAliasRegistry(registry_dir=reg_dir)
    cid = str(uuid.uuid4())

    reg.register("role-a", cid, role="One", ttl_sec=60.0)
    first_ttl = json.loads((reg_dir / "role-a.json").read_text(encoding="utf-8"))["ttl"]

    reg.register("role-a", cid, role="One", ttl_sec=7200.0)
    second_ttl = json.loads((reg_dir / "role-a.json").read_text(encoding="utf-8"))["ttl"]
    assert second_ttl > first_ttl
    assert reg.resolve("role-a") == cid

    # Same conversation_id may hold another distinct alias
    reg.register("role-b", cid, role="Two", ttl_sec=3600.0)
    assert reg.resolve("role-a") == cid
    assert reg.resolve("role-b") == cid


def test_fs_registry_conflict_and_replace_from(tmp_path: Path) -> None:
    reg_dir = tmp_path / "reg"
    reg = FileSystemAliasRegistry(registry_dir=reg_dir)
    owner_id = str(uuid.uuid4())
    intruder_id = str(uuid.uuid4())
    successor_id = str(uuid.uuid4())

    reg.register("peer-x", owner_id, role="Original", ttl_sec=3600.0)
    entry_path = reg_dir / "peer-x.json"
    before_bytes = entry_path.read_bytes()

    # Different conversation_id without replace_from -> AliasConflictError (NOT ValueError)
    with pytest.raises(AliasConflictError) as exc_info:
        reg.register("peer-x", intruder_id, role="Intruder", ttl_sec=3600.0)
    exc = exc_info.value
    assert not isinstance(exc, ValueError)
    assert exc.error_type == "alias_conflict"
    assert exc.extra["alias"] == "peer-x"
    assert exc.extra["owner_id_prefix"] == owner_id[:8]
    assert exc.extra["expires_at"]
    assert exc.extra["hint"]
    assert owner_id not in str(exc)
    assert owner_id not in json.dumps(exc.extra)
    assert entry_path.read_bytes() == before_bytes

    # Mismatched replace_from -> AliasConflictError, file untouched
    with pytest.raises(AliasConflictError):
        reg.register("peer-x", successor_id, role="New", replace_from=str(uuid.uuid4()))
    assert entry_path.read_bytes() == before_bytes

    # Invalid replace_from type / empty -> ValueError, file untouched
    with pytest.raises(ValueError):
        reg.register("peer-x", successor_id, replace_from="   ")
    assert entry_path.read_bytes() == before_bytes

    # Matching replace_from -> handover succeeds
    reg.register("peer-x", successor_id, role="Successor", replace_from=owner_id)
    assert reg.resolve("peer-x") == successor_id

    # Expired alias with replace_from specified still succeeds
    data = json.loads(entry_path.read_text(encoding="utf-8"))
    data["ttl"] = (datetime.now(timezone.utc) - timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    entry_path.write_text(json.dumps(data), encoding="utf-8")
    final_id = str(uuid.uuid4())
    reg.register("peer-x", final_id, role="Final", replace_from=owner_id)
    assert reg.resolve("peer-x") == final_id


# ---------------------------------------------------------------------------
# 2. InMemoryAliasRegistry tests
# ---------------------------------------------------------------------------


def test_in_memory_registry_conflict_and_replace_from() -> None:
    reg = InMemoryAliasRegistry()
    id1 = str(uuid.uuid4())
    id2 = str(uuid.uuid4())
    id3 = str(uuid.uuid4())

    reg.register("mem-peer", id1, role="One", ttl_sec=60.0)
    reg.register("mem-peer", id1, role="One", ttl_sec=3600.0)
    assert reg.resolve("mem-peer") == id1

    # Different alias with same id allowed
    reg.register("mem-peer-2", id1, role="Two", ttl_sec=3600.0)
    assert reg.resolve("mem-peer-2") == id1

    with pytest.raises(AliasConflictError) as exc_info:
        reg.register("mem-peer", id2, role="Intruder")
    exc = exc_info.value
    assert not isinstance(exc, ValueError)
    assert exc.error_type == "alias_conflict"
    assert exc.extra["alias"] == "mem-peer"
    assert exc.extra["owner_id_prefix"] == id1[:8]
    assert id1 not in str(exc)
    assert reg.resolve("mem-peer") == id1

    # Mismatched replace_from -> rejected
    with pytest.raises(AliasConflictError):
        reg.register("mem-peer", id3, replace_from=id2)
    assert reg.resolve("mem-peer") == id1

    # Matching replace_from -> replaced
    reg.register("mem-peer", id3, role="New", replace_from=id1)
    assert reg.resolve("mem-peer") == id3

    # Expired -> overwritten even without matching replace_from
    reg._entries["mem-peer"] = (id3, "New", {}, 0.0)
    reg.register("mem-peer", id2, role="ExpiredTakeover")
    assert reg.resolve("mem-peer") == id2


# ---------------------------------------------------------------------------
# 3. Facade & third-party AliasRegistry compatibility tests
# ---------------------------------------------------------------------------


def test_facade_and_third_party_protocol_compatibility(tmp_path: Path) -> None:
    class ThirdPartyRegistry:
        """Follows pre-existing AliasRegistry contract without `replace_from`."""

        def __init__(self) -> None:
            self.data: dict[str, str] = {}

        def register(
            self,
            alias: str,
            target_id: str,
            *,
            role: str = "",
            capabilities: Capabilities | None = None,
            ttl_sec: float = 86400.0,
        ) -> None:
            _ = (role, capabilities, ttl_sec)
            self.data[alias] = target_id

        def unregister(self, alias: str) -> bool:
            return self.data.pop(alias, None) is not None

        def resolve(self, alias: str, *, probe: LivenessProbe | None = None) -> str | None:
            _ = probe
            return self.data.get(alias)

        def list_active(self, *, probe: LivenessProbe | None = None) -> list[Recipient]:
            _ = probe
            return []

        def is_registered_id(self, target_id: str, *, probe: LivenessProbe | None = None) -> bool:
            _ = probe
            return target_id in self.data.values()

    third_party = ThirdPartyRegistry()
    assert isinstance(third_party, AliasRegistry)
    compat_client = AgentKnock(
        mailbox=Mailbox(root_dir=tmp_path / "b_tp"),
        registry=third_party,
        probe=AlwaysAliveProbe(),
    )
    # Normal register_self omits replace_from so third-party implementations keep working
    compat_client.register_self("tp-peer", str(uuid.uuid4()), role="Compat")
    assert "tp-peer" in third_party.data

    # Passing replace_from explicitly against a registry that lacks support fails closed
    with pytest.raises(TypeError, match="replace_from"):
        compat_client.register_self("tp-peer", str(uuid.uuid4()), replace_from="old-id")

    # Top-level register_self forwards replace_from and raises AliasConflictError
    configure_default(
        mailbox=Mailbox(root_dir=tmp_path / "b_top"),
        registry=FileSystemAliasRegistry(registry_dir=tmp_path / "r_top"),
        probe=AlwaysAliveProbe(),
    )
    id1 = str(uuid.uuid4())
    id2 = str(uuid.uuid4())
    register_self("top-peer", id1, role="Leader")
    with pytest.raises(AliasConflictError):
        register_self("top-peer", id2, role="Hijack")
    register_self("top-peer", id2, role="Leader", replace_from=id1)
    assert compat_client  # silence unused warning


# ---------------------------------------------------------------------------
# 4. MCP server & state_file compatibility tests
# ---------------------------------------------------------------------------


def test_mcp_server_register_conflict_and_replace_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg_schema = next(t for t in MCP_TOOLS_SCHEMA if t["name"] == "register_self")
    assert "replace_from" in reg_schema["inputSchema"]["properties"]

    configure_default(
        mailbox=Mailbox(root_dir=tmp_path / "b_mcp"),
        registry=FileSystemAliasRegistry(registry_dir=tmp_path / "r_mcp"),
        probe=AlwaysAliveProbe(),
    )
    id1 = str(uuid.uuid4())
    id2 = str(uuid.uuid4())

    res1 = dispatch_mcp_tool("register_self", {"alias": "mcp-a", "target_id": id1, "role": "W"})
    assert res1 == {"status": "ok", "alias": "mcp-a"}

    with pytest.raises(AliasConflictError) as exc_info:
        dispatch_mcp_tool("register_self", {"alias": "mcp-a", "target_id": id2, "role": "W"})
    assert exc_info.value.error_type == "alias_conflict"

    # stdio JSON-RPC server returns tool error (`isError: True`) without leaking full owner ID
    req_line = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "register_self",
                "arguments": {"alias": "mcp-a", "target_id": id2, "role": "W"},
            },
        }
    )
    fake_out = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(req_line + "\n"))
    monkeypatch.setattr(sys, "stdout", fake_out)
    run_stdio_server()
    resp = json.loads(fake_out.getvalue().strip())
    assert resp["result"]["isError"] is True
    err_payload = json.loads(resp["result"]["content"][0]["text"])
    assert err_payload["error_type"] == "alias_conflict"
    assert err_payload["alias"] == "mcp-a"
    assert id1 not in fake_out.getvalue()

    res2 = dispatch_mcp_tool(
        "register_self",
        {"alias": "mcp-a", "target_id": id2, "role": "W", "replace_from": id1},
    )
    assert res2 == {"status": "ok", "alias": "mcp-a"}


def test_state_file_check_alias_ownership_unchanged(tmp_path: Path) -> None:
    reg_dir = tmp_path / "reg"
    reg = FileSystemAliasRegistry(registry_dir=reg_dir)
    id1 = str(uuid.uuid4())
    id2 = str(uuid.uuid4())
    reg.register("worker-st", id1, role="Worker")

    assert check_alias_ownership(alias="worker-st", self_id=id1, registry_dir=reg_dir) is False
    assert check_alias_ownership(alias="fresh-st", self_id=id1, registry_dir=reg_dir) is True
    with pytest.raises(StateProtocolError) as exc_info:
        check_alias_ownership(alias="worker-st", self_id=id2, registry_dir=reg_dir)
    assert exc_info.value.error_type == "alias_conflict"
    assert "actively registered to another conversation" in str(exc_info.value)


# ---------------------------------------------------------------------------
# 5. run_op preflight tests (send / start / reply / control send)
# ---------------------------------------------------------------------------


def _run_op_cli(
    tmp_path: Path,
    payload: dict[str, object],
    *,
    locale: str = "ja",
    filename: str = "payload.json",
) -> tuple[int, dict[str, object]]:
    import contextlib

    p = tmp_path / filename
    p.write_text(json.dumps(payload), encoding="utf-8")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = run_op.main(["--payload", str(p), "--output-locale", locale])
    return rc, json.loads(buf.getvalue().strip())


def test_run_op_send_preflight_blocks_all_delivery_and_wakes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dirs = _fake_run_op_env(tmp_path, monkeypatch)
    woken: list[str] = []
    monkeypatch.setattr(run_op, "knock", lambda tid, adapter: (woken.append(tid) or {"woke": True, "detail": "ok"}))

    t1_id = "11111111-1111-4111-8111-111111111111"
    owner_t2 = "22222222-2222-4222-8222-222222222222"
    hijack_t2 = "33333333-3333-4333-8333-333333333333"
    (dirs["presence"] / f"{t1_id}.lock").write_text("", encoding="utf-8")
    (dirs["presence"] / f"{hijack_t2}.lock").write_text("", encoding="utf-8")
    FileSystemAliasRegistry(registry_dir=dirs["registry"]).register("target-two", owner_t2, role="Worker")
    _ = capsys

    # 2 targets: target 1 is free, target 2 conflicts -> NOTHING sent to target 1, NOBODY woken!
    payload = {
        "action": "send",
        "sender": "coord-sender",
        "targets": [
            {"alias": "target-one", "target_id": t1_id, "role": "Worker", "content": "msg1"},
            {"alias": "target-two", "target_id": hijack_t2, "role": "Worker", "content": "msg2"},
        ],
    }
    rc_ja, out_ja = _run_op_cli(tmp_path, payload, locale="ja", filename="p_ja.json")
    assert rc_ja == 1
    assert out_ja["ok"] is False
    assert out_ja["action"] == "send"
    assert out_ja["error_type"] == "alias_conflict"
    assert out_ja["alias"] == "target-two"
    assert "expires_at" in out_ja and out_ja["expires_at"]
    assert "replace_from" in str(out_ja["hint"])
    assert owner_t2 not in json.dumps(out_ja)
    assert woken == []
    assert not (dirs["brain"] / t1_id).exists()
    assert not (dirs["registry"] / "target-one.json").exists()

    # English locale hint check
    rc_en, out_en = _run_op_cli(tmp_path, payload, locale="en", filename="p_en.json")
    assert rc_en == 1
    assert out_en["error_type"] == "alias_conflict"
    assert "Alias 'target-two'" in str(out_en["hint"])

    # Invalid replace_from type rejected cleanly before sending anything
    bad_rf_payload = {
        "action": "send",
        "sender": "coord-sender",
        "targets": [
            {"alias": "target-one", "target_id": t1_id, "role": "Worker", "content": "msg1", "replace_from": 123},
        ],
    }
    rc_bad, out_bad = _run_op_cli(tmp_path, bad_rf_payload, locale="en", filename="p_bad_rf.json")
    assert rc_bad == 1
    assert out_bad["ok"] is False
    assert not (dirs["brain"] / t1_id).exists()

    # Claude mailbox-only route is also protected
    claude_payload = {
        "action": "send",
        "sender": "coord-sender",
        "targets": [
            {"alias": "target-two", "target_id": hijack_t2, "role": "Peer", "is_claude": True, "content": "msg-claude"},
        ],
    }
    rc_cl, out_cl = _run_op_cli(tmp_path, claude_payload, locale="ja", filename="p_claude.json")
    assert rc_cl == 1
    assert out_cl["error_type"] == "alias_conflict"
    assert not (dirs["brain"] / hijack_t2).exists()

    # Invalid alias and unsafe target_id keep exact pre-existing register error wording
    bad_alias_payload = {
        "action": "send",
        "sender": "coord-sender",
        "targets": [{"alias": "bad alias", "target_id": t1_id, "content": "msg1"}],
    }
    rc_ba, out_ba = _run_op_cli(tmp_path, bad_alias_payload, locale="ja", filename="p_bad_alias.json")
    assert rc_ba == 1
    assert out_ba["error_type"] == "ValueError"
    assert "must match" in str(out_ba["error"])

    bad_tid_payload = {
        "action": "send",
        "sender": "coord-sender",
        "targets": [{"alias": "target-one", "target_id": "../escaped", "content": "msg1"}],
    }
    rc_bt, out_bt = _run_op_cli(tmp_path, bad_tid_payload, locale="ja", filename="p_bad_tid.json")
    assert rc_bt == 1
    assert out_bt["error_type"] == "ValueError"
    assert "Unsafe target_id (must match" in str(out_bt["error"])

    # Intra-payload conflict: same alias with two different target_ids -> blocked without fake expires_at
    intra_payload = {
        "action": "send",
        "sender": "coord-sender",
        "targets": [
            {"alias": "dup-alias", "target_id": t1_id, "role": "Worker", "content": "m1"},
            {"alias": "dup-alias", "target_id": hijack_t2, "role": "Worker", "content": "m2"},
        ],
    }
    rc_dup, out_dup = _run_op_cli(tmp_path, intra_payload, locale="ja", filename="p_dup.json")
    assert rc_dup == 1
    assert out_dup["error_type"] == "alias_conflict"
    assert out_dup["alias"] == "dup-alias"
    assert out_dup["owner_id_prefix"] == t1_id[:8]
    assert "expires_at" not in out_dup
    assert "pending_in_payload" not in json.dumps(out_dup)
    assert "同じ依頼の中で" in str(out_dup["hint"])
    assert not (dirs["brain"] / t1_id).exists()
    assert not (dirs["brain"] / hijack_t2).exists()

    rc_dup_en, out_dup_en = _run_op_cli(tmp_path, intra_payload, locale="en", filename="p_dup_en.json")
    assert rc_dup_en == 1
    assert "expires_at" not in out_dup_en
    assert "same payload" in str(out_dup_en["hint"])

    # Handover with matching replace_from succeeds and updates owner
    handover_payload = {
        "action": "send",
        "sender": "coord-sender",
        "targets": [
            {"alias": "target-one", "target_id": t1_id, "role": "Worker", "content": "ok1"},
            {
                "alias": "target-two",
                "target_id": hijack_t2,
                "role": "Worker",
                "content": "ok2",
                "replace_from": owner_t2,
            },
        ],
    }
    rc_ok, out_ok = _run_op_cli(tmp_path, handover_payload, locale="ja", filename="p_ok.json")
    assert rc_ok == 0
    assert set(out_ok.keys()) == {"ok", "action", "results"}
    assert out_ok["ok"] is True
    assert len(out_ok["results"]) == 2
    assert FileSystemAliasRegistry(registry_dir=dirs["registry"]).resolve("target-two") == hijack_t2


def test_run_op_start_reply_and_control_preflight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dirs = _fake_run_op_env(tmp_path, monkeypatch)
    woken: list[str] = []
    monkeypatch.setattr(run_op, "knock", lambda tid, adapter: (woken.append(tid) or {"woke": True, "detail": "ok"}))

    sender_id = "44444444-4444-4444-8444-444444444444"
    owner_b = "55555555-5555-4555-8555-555555555555"
    new_b = "66666666-6666-4666-8666-666666666666"
    (dirs["presence"] / f"{sender_id}.lock").write_text("", encoding="utf-8")
    (dirs["presence"] / f"{new_b}.lock").write_text("", encoding="utf-8")

    reg = FileSystemAliasRegistry(registry_dir=dirs["registry"])
    reg.register("sender-p", sender_id, role="Sender")
    reg.register("peer-b", owner_b, role="Peer")

    # 1. `start` conflicts -> nothing posted
    start_conflict = {
        "action": "start",
        "sender": "sender-p",
        "targets": [{"alias": "peer-b", "target_id": new_b, "role": "Peer", "content": "topic0"}],
    }
    rc_s1, out_s1 = _run_op_cli(tmp_path, start_conflict, locale="ja", filename="s1.json")
    assert rc_s1 == 1
    assert out_s1["error_type"] == "alias_conflict"
    assert out_s1["alias"] == "peer-b"
    assert not (dirs["brain"] / new_b).exists()

    # `start` with replace_from succeeds
    start_ok = {
        "action": "start",
        "sender": "sender-p",
        "targets": [
            {
                "alias": "peer-b",
                "target_id": new_b,
                "role": "Peer",
                "content": "topic0",
                "replace_from": owner_b,
            }
        ],
    }
    rc_s2, out_s2 = _run_op_cli(tmp_path, start_ok, locale="ja", filename="s2.json")
    assert rc_s2 == 0
    assert out_s2["ok"] is True
    topic_short = out_s2["results"][0]["topic"]

    # 2. `reply` conflicts when sender-p was taken over by another active ID
    other_sender = "77777777-7777-4777-8777-777777777777"
    (dirs["presence"] / f"{other_sender}.lock").write_text("", encoding="utf-8")
    reply_conflict = {
        "action": "reply",
        "sender": "peer-b",
        "targets": [
            {
                "alias": "sender-p",
                "target_id": other_sender,
                "role": "Sender",
                "topic": topic_short,
                "content": "reply1",
            }
        ],
    }
    rc_r1, out_r1 = _run_op_cli(tmp_path, reply_conflict, locale="ja", filename="r1.json")
    assert rc_r1 == 1
    assert out_r1["error_type"] == "alias_conflict"
    assert not (dirs["brain"] / other_sender).exists()

    # 3. `control` send has NO alias-conflict preflight: delivers stop to ALL targets even if one alias conflicts
    free_target = "88888888-8888-4888-8888-888888888888"
    (dirs["presence"] / f"{free_target}.lock").write_text("", encoding="utf-8")
    ctrl_with_conflict = {
        "action": "control",
        "op": "send",
        "self_id": sender_id,
        "kind": "stop",
        "targets": [
            {"alias": "free-peer", "target_id": free_target},
            {"alias": "peer-b", "target_id": owner_b, "replace_from": "ignored-value"},
        ],
    }
    rc_c1, out_c1 = _run_op_cli(tmp_path, ctrl_with_conflict, locale="ja", filename="c1.json")
    assert rc_c1 == 0
    assert out_c1["ok"] is True
    assert len(out_c1["results"]) == 2
    assert len(list((dirs["control"] / "free-peer" / "pending").glob("*.json"))) == 1
    assert len(list((dirs["control"] / "peer-b" / "pending").glob("*.json"))) == 1
    # control send does not alter existing registry ownership
    assert reg.resolve("peer-b") == new_b


def test_run_op_send_allows_duplicate_same_alias_with_same_target_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same alias paired twice with the identical target_id in one payload is allowed."""
    dirs = _fake_run_op_env(tmp_path, monkeypatch)
    woken: list[str] = []
    monkeypatch.setattr(
        run_op,
        "knock",
        lambda tid, adapter: (woken.append(tid) or {"woke": True, "detail": "ok"}),
    )

    same_id = "99999999-9999-4999-8999-999999999999"
    (dirs["presence"] / f"{same_id}.lock").write_text("", encoding="utf-8")

    payload = {
        "action": "send",
        "sender": "coord-sender",
        "targets": [
            {"alias": "same-peer", "target_id": same_id, "role": "Worker", "content": "msg1"},
            {"alias": "same-peer", "target_id": same_id, "role": "Worker", "content": "msg2"},
        ],
    }
    rc, out = _run_op_cli(tmp_path, payload, locale="ja", filename="same_dup.json")
    assert rc == 0
    assert out["ok"] is True
    assert len(out["results"]) == 2
    assert len(list((dirs["brain"] / same_id / ".system_generated" / "messages" / "undelivered").iterdir())) == 2


def test_replace_from_matching_new_target_id_instead_of_owner_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """replace_from must match the current owner, never the incoming target_id."""
    owner_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    new_id = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"

    # FileSystemAliasRegistry
    fs_reg = FileSystemAliasRegistry(registry_dir=tmp_path / "fs_reg")
    fs_reg.register("fs-peer", owner_id, role="Owner")
    with pytest.raises(AliasConflictError):
        fs_reg.register("fs-peer", new_id, role="New", replace_from=new_id)
    assert fs_reg.resolve("fs-peer") == owner_id

    # InMemoryAliasRegistry
    mem_reg = InMemoryAliasRegistry()
    mem_reg.register("mem-peer", owner_id, role="Owner")
    with pytest.raises(AliasConflictError):
        mem_reg.register("mem-peer", new_id, role="New", replace_from=new_id)
    assert mem_reg.resolve("mem-peer") == owner_id

    # run_op send
    dirs = _fake_run_op_env(tmp_path, monkeypatch)
    monkeypatch.setattr(run_op, "knock", lambda tid, adapter: {"woke": True, "detail": "ok"})
    (dirs["presence"] / f"{new_id}.lock").write_text("", encoding="utf-8")
    op_reg = FileSystemAliasRegistry(registry_dir=dirs["registry"])
    op_reg.register("op-peer", owner_id, role="Owner")

    payload = {
        "action": "send",
        "sender": "coord-sender",
        "targets": [
            {
                "alias": "op-peer",
                "target_id": new_id,
                "role": "Worker",
                "content": "hijack attempt",
                "replace_from": new_id,
            }
        ],
    }
    rc, out = _run_op_cli(tmp_path, payload, locale="ja", filename="rf_new.json")
    assert rc == 1
    assert out["ok"] is False
    assert out["error_type"] == "alias_conflict"
    assert op_reg.resolve("op-peer") == owner_id
    assert not (dirs["brain"] / new_id).exists()
