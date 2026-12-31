# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stage 5 unit tests for T6 control-pending recheck (A6: P1 & P4a)."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests._platform import uses_console_adapter
import run_op  # noqa: E402
from wakebit._contract import AGY_BASE_SUBDIR, REGISTRY_DIRNAME  # noqa: E402
from wakebit.adapters import agy as agy_mod  # noqa: E402
from wakebit.core import mailbox_ops as mops  # noqa: E402
from wakebit.core import state_file as state_file_mod  # noqa: E402
from wakebit.core.mailbox import Mailbox  # noqa: E402
from wakebit.core.mailbox_ops import (  # noqa: E402
    DEFAULT_CONTROL_PEEK_LIMIT,
    claim_control,
    peek_control,
    put_control,
    resolve_control,
)
from wakebit.core.registry import FileSystemAliasRegistry  # noqa: E402
from wakebit.core.state_file import (  # noqa: E402
    StateProtocolError,
    publish_transition,
    read_peer_state,
)


@pytest.fixture()
def stage5_dirs() -> Any:
    with tempfile.TemporaryDirectory(prefix="ak5_") as td:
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


def _advance_to_check(dirs: dict[str, Path], alias: str, self_id: str) -> None:
    for st in ("Reception", "Elaboration", "Run", "Send", "Check"):
        publish_transition(
            alias,
            self_id,
            st,
            state_dir=dirs["states"],
            registry_dir=dirs["registry"],
        )


# ---------------------------------------------------------------------------
# 1. Core T6 control recheck behavior (pending / mail / empty / unreadable / truncated)
# ---------------------------------------------------------------------------


def test_t6_pending_control_triggers_t6b_without_polluting_unread(
    stage5_dirs: dict[str, Path],
) -> None:
    """With 0 mailbox unread and 1 pending control, T6 triggers T6b with unread==0 & pending_control==1."""
    dirs = stage5_dirs
    alias = "peer-ctrl-only"
    recv_id = "11111111-1111-4111-8111-111111111101"
    sender_id = "22222222-2222-4222-8222-222222222201"
    _advance_to_check(dirs, alias, recv_id)

    put_control(alias, "ctrl-1", "stop", sender_id, control_dir=dirs["control"])

    pub_trace: list[str] = []
    orig_write = state_file_mod._atomic_write_state

    def _spy_write(**kwargs: Any) -> None:
        pub_trace.append(str(kwargs["state"]))
        orig_write(**kwargs)

    state_file_mod._atomic_write_state = _spy_write
    try:
        res = publish_transition(
            alias,
            recv_id,
            "Idle",
            state_dir=dirs["states"],
            registry_dir=dirs["registry"],
            brain_dir=dirs["brain"],
            control_dir=dirs["control"],
        )
    finally:
        state_file_mod._atomic_write_state = orig_write

    assert pub_trace == ["Rewrite", "Idle", "Rewrite", "Elaboration"]
    assert res == {
        "alias": alias,
        "state": "Elaboration",
        "unread": 0,
        "pending_control": 1,
    }
    assert "control_incomplete" not in res
    assert read_peer_state(alias, state_dir=dirs["states"])["kind"] == "elaboration"


def test_t6_normal_mail_only_and_completely_empty_output_byte_identical(
    stage5_dirs: dict[str, Path],
) -> None:
    """Normal mail only or empty mailbox+control match legacy return structure byte-for-byte."""
    dirs = stage5_dirs

    # Case A: unread mail only (pending == 0)
    alias_mail = "peer-mail-only"
    recv_mail = "11111111-1111-4111-8111-111111111102"
    _advance_to_check(dirs, alias_mail, recv_mail)
    Mailbox(root_dir=dirs["brain"]).post(recv_mail, "task body", sender="sender-1")

    res_mail = run_op.run_state(
        {"action": "state", "op": "set", "alias": alias_mail, "self_id": recv_mail, "state": "Idle"},
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        brain_dir=dirs["brain"],
        control_dir=dirs["control"],
    )
    assert res_mail == {
        "ok": True,
        "action": "state",
        "op": "set",
        "alias": alias_mail,
        "state": "Elaboration",
        "unread": 1,
    }
    assert "pending_control" not in res_mail
    assert "control_incomplete" not in res_mail

    # Case B: empty mailbox AND empty control -> Idle output byte-identical to control_dir=None
    alias_empty_a = "peer-empty"
    recv_empty_a = "11111111-1111-4111-8111-111111111103"
    _advance_to_check(dirs, alias_empty_a, recv_empty_a)
    out_with_ctrl = run_op.run_state(
        {"action": "state", "op": "set", "alias": alias_empty_a, "self_id": recv_empty_a, "state": "Idle"},
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        brain_dir=dirs["brain"],
        control_dir=dirs["control"],
    )
    res_no_ctrl = publish_transition(
        alias_empty_a,
        recv_empty_a,
        "Reception",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
    )
    assert res_no_ctrl["state"] == "Reception"

    # Re-advance same alias with control_dir=None to compare serialized JSON byte-for-byte
    for st in ("Elaboration", "Run", "Send", "Check"):
        publish_transition(alias_empty_a, recv_empty_a, st, state_dir=dirs["states"], registry_dir=dirs["registry"])
    res_legacy_idle = publish_transition(
        alias_empty_a,
        recv_empty_a,
        "Idle",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        brain_dir=dirs["brain"],
        control_dir=None,
    )
    assert out_with_ctrl == {"ok": True, "action": "state", "op": "set", **res_legacy_idle}
    assert json.dumps(out_with_ctrl, ensure_ascii=False) == json.dumps(
        {
            "ok": True,
            "action": "state",
            "op": "set",
            "alias": alias_empty_a,
            "state": "Idle",
            "unread": 0,
        },
        ensure_ascii=False,
    )


def test_t6_unreadable_control_entries_trigger_control_incomplete(
    stage5_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Corrupt JSON or link-isolated entries (`unreadable > 0`) trigger T6b with `control_incomplete=True`."""
    dirs = stage5_dirs

    # Case 1: corrupt JSON in pending/
    alias_bad = "peer-unreadable"
    recv_bad = "11111111-1111-4111-8111-111111111104"
    _advance_to_check(dirs, alias_bad, recv_bad)
    pend_dir = dirs["control"] / alias_bad / "pending"
    pend_dir.mkdir(parents=True, exist_ok=True)
    (pend_dir / "broken.json").write_text("{invalid json", encoding="utf-8")

    res_bad = run_op.run_state(
        {"action": "state", "op": "set", "alias": alias_bad, "self_id": recv_bad, "state": "Idle"},
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        brain_dir=dirs["brain"],
        control_dir=dirs["control"],
    )
    assert res_bad == {
        "ok": True,
        "action": "state",
        "op": "set",
        "alias": alias_bad,
        "state": "Elaboration",
        "unread": 0,
        "control_incomplete": True,
    }
    assert "pending_control" not in res_bad

    # Case 2: link-isolated entry under pending/
    alias_lnk = "peer-link-entry"
    recv_lnk = "11111111-1111-4111-8111-111111111105"
    _advance_to_check(dirs, alias_lnk, recv_lnk)
    lnk_pend = dirs["control"] / alias_lnk / "pending"
    lnk_pend.mkdir(parents=True, exist_ok=True)
    (lnk_pend / "link-ctrl.json").write_text(
        json.dumps(
            {
                "version": 1,
                "id": "link-ctrl",
                "kind": "stop",
                "sender_id": "33333333-3333-4333-8333-333333333301",
                "created_at": "2026-12-22T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    orig_is_link = mops._is_reparse_or_symlink
    link_hits = 0

    def _spy_link(p: Path) -> bool:
        nonlocal link_hits
        if Path(p).name == "link-ctrl.json":
            link_hits += 1
            return True
        return orig_is_link(p)

    monkeypatch.setattr(mops, "_is_reparse_or_symlink", _spy_link)
    res_lnk = publish_transition(
        alias_lnk,
        recv_lnk,
        "Idle",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        brain_dir=dirs["brain"],
        control_dir=dirs["control"],
    )
    assert link_hits >= 1
    assert res_lnk == {
        "alias": alias_lnk,
        "state": "Elaboration",
        "unread": 0,
        "control_incomplete": True,
    }


def test_t6_truncated_pending_and_held_only_truncated_trigger_control_incomplete(
    stage5_dirs: dict[str, Path],
) -> None:
    """Truncated scans (> DEFAULT_CONTROL_PEEK_LIMIT) trigger T6b with `control_incomplete=True`."""
    dirs = stage5_dirs
    sender_id = "22222222-2222-4222-8222-222222222202"

    # Case 1: pending/ > 50 entries -> pending_control == 50 AND control_incomplete == True
    alias_p = "peer-trunc-pend"
    recv_p = "11111111-1111-4111-8111-111111111106"
    _advance_to_check(dirs, alias_p, recv_p)
    for i in range(DEFAULT_CONTROL_PEEK_LIMIT + 1):
        put_control(alias_p, f"c-{i:03d}", "stop", sender_id, control_dir=dirs["control"])

    res_p = run_op.run_state(
        {"action": "state", "op": "set", "alias": alias_p, "self_id": recv_p, "state": "Idle"},
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        brain_dir=dirs["brain"],
        control_dir=dirs["control"],
    )
    assert res_p == {
        "ok": True,
        "action": "state",
        "op": "set",
        "alias": alias_p,
        "state": "Elaboration",
        "unread": 0,
        "pending_control": DEFAULT_CONTROL_PEEK_LIMIT,
        "control_incomplete": True,
    }

    # Case 2: pending/ == 0, held/ > 50 -> truncated=True alone sets control_incomplete without pending_control
    alias_h = "peer-trunc-held"
    recv_h = "11111111-1111-4111-8111-111111111107"
    _advance_to_check(dirs, alias_h, recv_h)
    held_dir = dirs["control"] / alias_h / "held"
    held_dir.mkdir(parents=True, exist_ok=True)
    for i in range(DEFAULT_CONTROL_PEEK_LIMIT + 1):
        cid = f"h-{i:03d}"
        (held_dir / f"{cid}.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "id": cid,
                    "kind": "stop",
                    "sender_id": sender_id,
                    "created_at": "2026-12-22T00:00:00Z",
                }
            ),
            encoding="utf-8",
        )

    res_h = publish_transition(
        alias_h,
        recv_h,
        "Idle",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        brain_dir=dirs["brain"],
        control_dir=dirs["control"],
    )
    assert res_h == {
        "alias": alias_h,
        "state": "Elaboration",
        "unread": 0,
        "control_incomplete": True,
    }
    assert "pending_control" not in res_h


# ---------------------------------------------------------------------------
# 2. Fail-closed errors, control_dir=None, held-only ignore, CLI output
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: PermissionError(13, "control dir denied"),
        lambda: ValueError("control pending dir must not contain a symlink or reparse point"),
    ],
)
def test_t6_peek_control_exception_raises_control_check_failed_and_keeps_idle(
    stage5_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exc_factory: Any,
) -> None:
    """When peek_control raises OSError/ValueError during T6, raise `control_check_failed` and keep Idle."""
    dirs = stage5_dirs
    monkeypatch.setattr(Path, "home", staticmethod(lambda: dirs["home"]))

    alias = "peer-ctrl-err"
    recv_id = "11111111-1111-4111-8111-111111111108"
    _advance_to_check(dirs, alias, recv_id)

    hits = 0

    def _failing_peek(*_a: Any, **_k: Any) -> dict[str, Any]:
        nonlocal hits
        hits += 1
        raise exc_factory()

    monkeypatch.setattr(state_file_mod, "peek_control", _failing_peek)

    # 1. Direct library call
    with pytest.raises(StateProtocolError) as exc_info:
        publish_transition(
            alias,
            recv_id,
            "Idle",
            state_dir=dirs["states"],
            registry_dir=dirs["registry"],
            brain_dir=dirs["brain"],
            control_dir=dirs["control"],
        )
    assert hits == 1
    assert exc_info.value.error_type == "control_check_failed"
    assert exc_info.value.extra == {"state": "Idle"}
    assert read_peer_state(alias, state_dir=dirs["states"])["kind"] == "idle"

    # Re-advance Check -> Idle via CLI main() to confirm structured CLI error JSON
    for st in ("Reception", "Elaboration", "Run", "Send", "Check"):
        publish_transition(alias, recv_id, st, state_dir=dirs["states"], registry_dir=dirs["registry"])

    payload_p = dirs["root"] / "set_idle_fail.json"
    payload_p.write_text(
        json.dumps({"action": "state", "op": "set", "alias": alias, "self_id": recv_id, "state": "Idle"}),
        encoding="utf-8",
    )
    rc = run_op.main(["--payload", str(payload_p)])
    assert rc == 1
    assert hits == 2
    out = json.loads(capsys.readouterr().out.strip())
    assert out["ok"] is False
    assert out["error_type"] == "control_check_failed"
    assert out["state"] == "Idle"
    assert read_peer_state(alias, state_dir=dirs["states"])["kind"] == "idle"


def test_t6_control_dir_none_skips_peek_and_held_only_stays_idle(
    stage5_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`control_dir=None` does not peek control; `held/` only (with pending=0) stays Idle."""
    dirs = stage5_dirs
    sender_id = "22222222-2222-4222-8222-222222222203"

    # 1. control_dir=None skips peek_control completely even with pending entry on disk
    alias_none = "peer-none"
    recv_none = "11111111-1111-4111-8111-111111111109"
    _advance_to_check(dirs, alias_none, recv_none)
    put_control(alias_none, "c-ignored", "stop", sender_id, control_dir=dirs["control"])

    orig_peek = state_file_mod.peek_control
    peek_calls = 0

    def _spy_peek(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal peek_calls
        peek_calls += 1
        return orig_peek(*args, **kwargs)

    monkeypatch.setattr(state_file_mod, "peek_control", _spy_peek)
    res_none = publish_transition(
        alias_none,
        recv_none,
        "Idle",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        brain_dir=dirs["brain"],
        control_dir=None,
    )
    assert peek_calls == 0
    assert res_none == {"alias": alias_none, "state": "Idle", "unread": 0}

    # 2. held/ only (pending == 0, normal counts) stays Idle cleanly
    alias_held = "peer-held-only"
    recv_held = "11111111-1111-4111-8111-111111111110"
    _advance_to_check(dirs, alias_held, recv_held)
    put_control(alias_held, "c-held-1", "stop", sender_id, control_dir=dirs["control"])
    claim_control(alias_held, "c-held-1", control_dir=dirs["control"])

    res_held = publish_transition(
        alias_held,
        recv_held,
        "Idle",
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        brain_dir=dirs["brain"],
        control_dir=dirs["control"],
    )
    assert peek_calls == 1
    assert res_held == {"alias": alias_held, "state": "Idle", "unread": 0}


# ---------------------------------------------------------------------------
# 3. Full roundtrip & read-only / zero-wake / frozen send & ack guarantees
# ---------------------------------------------------------------------------


def test_t6_control_full_roundtrip_t6b_to_hold_claim_resolve_and_back_to_idle(
    stage5_dirs: dict[str, Path],
) -> None:
    """Stop arriving before Check->Idle triggers T6b, processes Hold->claim->T9->resolve, and converges to Idle."""
    dirs = stage5_dirs
    alias = "peer-roundtrip"
    recv_id = "11111111-1111-4111-8111-111111111111"
    sender_alias = "trusted-ctrl"
    sender_id = "22222222-2222-4222-8222-222222222211"
    FileSystemAliasRegistry(registry_dir=dirs["registry"]).register(sender_alias, sender_id)

    _advance_to_check(dirs, alias, recv_id)
    put_control(alias, "ctrl-rt-1", "stop", sender_id, control_dir=dirs["control"])

    # T6 hits pending stop -> enters Elaboration (T6b)
    r1 = run_op.run_state(
        {"action": "state", "op": "set", "alias": alias, "self_id": recv_id, "state": "Idle"},
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        brain_dir=dirs["brain"],
        control_dir=dirs["control"],
    )
    assert r1 == {
        "ok": True,
        "action": "state",
        "op": "set",
        "alias": alias,
        "state": "Elaboration",
        "unread": 0,
        "pending_control": 1,
    }

    # Immediately transition T8 (Elaboration -> Hold), claim, T9 (Hold -> Send), resolve, T5 (Check)
    publish_transition(
        alias, recv_id, "Hold", state_dir=dirs["states"], registry_dir=dirs["registry"], resume_to="Elaboration"
    )
    claim_control(alias, "ctrl-rt-1", control_dir=dirs["control"])
    publish_transition(alias, recv_id, "Send", state_dir=dirs["states"], registry_dir=dirs["registry"])
    resolve_control(alias, "ctrl-rt-1", control_dir=dirs["control"])
    publish_transition(alias, recv_id, "Check", state_dir=dirs["states"], registry_dir=dirs["registry"])

    # Final T6 sees 0 unread & 0 pending -> cleanly rests at Idle
    r2 = run_op.run_state(
        {"action": "state", "op": "set", "alias": alias, "self_id": recv_id, "state": "Idle"},
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        brain_dir=dirs["brain"],
        control_dir=dirs["control"],
    )
    assert r2 == {
        "ok": True,
        "action": "state",
        "op": "set",
        "alias": alias,
        "state": "Idle",
        "unread": 0,
    }
    pk_end = peek_control(alias, control_dir=dirs["control"])
    assert pk_end["pending_count"] == 0 and pk_end["held_count"] == 0


@uses_console_adapter
def test_t6_peek_does_not_wake_or_mutate_files_and_preserves_send_ack_freeze(
    stage5_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T6 control peek never triggers wake, never mutates control files, and keeps send/ack outputs intact."""
    dirs = stage5_dirs
    monkeypatch.setattr(Path, "home", staticmethod(lambda: dirs["home"]))

    alias = "peer-ro-t6"
    recv_id = "11111111-1111-4111-8111-111111111112"
    sender_id = "22222222-2222-4222-8222-222222222212"
    (dirs["presence"] / f"{recv_id}.lock").write_text("", encoding="utf-8")

    wake_calls: list[str] = []
    monkeypatch.setattr(
        agy_mod,
        "_win_console",
        SimpleNamespace(
            _BACKEND="ctypes",
            find_process_by_lock_path=lambda *_a, **_k: (55555, (0x01DC0000 << 32) | 7),
            inject_console_input_verified=lambda *_a, **_k: (True, "ok", 0),
        ),
    )

    def _spy_wake(adapter_self: Any, target_id: str) -> bool:
        wake_calls.append(target_id)
        adapter_self.last_wake_detail = {
            "reason": "ok",
            "win32_error": 0,
            "pid": 55555,
            "verified_start_time": (0x01DC0000 << 32) | 7,
            "backend": "ctypes",
        }
        return True

    monkeypatch.setattr(run_op.AgyDeliveryAdapter, "wake", _spy_wake)

    _advance_to_check(dirs, alias, recv_id)
    put_control(alias, "c-ro-1", "stop", sender_id, control_dir=dirs["control"])
    ctrl_file = dirs["control"] / alias / "pending" / "c-ro-1.json"
    before_bytes = ctrl_file.read_bytes()
    before_mtime = ctrl_file.stat().st_mtime_ns

    res = run_op.run_state(
        {"action": "state", "op": "set", "alias": alias, "self_id": recv_id, "state": "Idle"},
        state_dir=dirs["states"],
        registry_dir=dirs["registry"],
        brain_dir=dirs["brain"],
        control_dir=dirs["control"],
    )
    assert res["state"] == "Elaboration"
    assert res["pending_control"] == 1
    assert wake_calls == []
    assert ctrl_file.read_bytes() == before_bytes
    assert ctrl_file.stat().st_mtime_ns == before_mtime
    assert not (dirs["control"] / alias / "held" / "c-ro-1.json").exists()

    # Verify frozen send and ack output structures remain unchanged
    send_out = run_op.run_send(
        {
            "action": "send",
            "sender": "frozen-sender",
            "targets": [
                {
                    "alias": "frozen-idle",
                    "target_id": recv_id,
                    "content": "hello",
                }
            ],
        },
        state_dir=dirs["states"],
        reknock_wait_sec=0.0,
    )
    assert list(send_out.keys()) == ["ok", "action", "results"]
    assert list(send_out["results"][0].keys()) == ["alias", "target_id", "msg_id", "woke", "wake_detail"]
    mid = send_out["results"][0]["msg_id"]

    ack_out = run_op.run_ack(
        {"action": "ack", "self_id": recv_id, "message_ids": [mid]},
        brain_dir=dirs["brain"],
    )
    assert ack_out == {"ok": True, "action": "ack", "acked": [mid]}
