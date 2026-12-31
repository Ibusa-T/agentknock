# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Exhaustive state-protocol test suite (interleaving, crash injection, BFS, mutations).

Covers the safety (S1-S6), liveness (L1-L3), and fairness assumptions (F1-F4)
without modifying any production file. Uses TemporaryDirectory exclusively and
dummy wake adapters.

Accepted limitations (explicit scope boundaries, not protocol bugs):
- Expired registry aliases may be re-registered by another session after expiry.
- Duplicate `control_id` values supplied by callers overwrite in pending/ rather than rejecting.
- Multi-target sends report per-target outcomes without transactional rollback across prior targets.
- High-volume forged stop requests can repeatedly trigger Hold until human review (availability bound).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import uuid
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests._platform import uses_console_adapter
import run_op  # noqa: E402
from wakebit._contract import DEAD_LETTER_DIRNAME  # noqa: E402
from wakebit.core import mailbox as mailbox_mod  # noqa: E402
from wakebit.core import mailbox_ops as mailbox_ops_mod  # noqa: E402
from wakebit.core import state_file as state_file_mod  # noqa: E402
from wakebit.core.mailbox import Mailbox  # noqa: E402
from wakebit.core.mailbox_ops import (  # noqa: E402
    ControlNotFoundError,
    ack_messages,
    claim_control,
    count_unread,
    peek_control,
    put_control,
    quarantine_message,
    resolve_control,
)
from wakebit.core.registry import FileSystemAliasRegistry  # noqa: E402
from wakebit.core.state_file import (  # noqa: E402
    ALLOWED_TRANSITIONS,
    BOOTSTRAP_ALLOWED_STATES,
    NO_LEASE_STATES,
    RESUME_TARGETS,
    VALID_STATES,
    StateProtocolError,
    publish_transition,
    read_peer_state,
    touch_state,
)
from tests._state_harness import (  # noqa: E402
    AbstractProtocolModel,
    AbstractState,
    DeterministicClock,
    DeterministicUUIDs,
    FaultSpec,
    IOTraceAndFaultHook,
    LockstepScheduler,
    SimulatedCrashError,
    WakeRecorder,
    assert_hold_never_expires,
    assert_no_orphan_markers_or_ctrl_dups,
    assert_quarantine_fail_closed_on_dl_oserror,
    assert_rewrite_precedes_non_bootstrap_writes,
    assert_s6_confidentiality,
    enumerate_all_interleavings,
    isolated_sandbox,
    isolated_subsandbox,
    make_uuid_for_tag,
    project_alpha,
    protocol_yield_points,
    receiver_startup_recover,
)


def _seed_working_cycle(
    dirs: Any,
    alias: str,
    self_id: str,
    target_state: str = "Check",
    *,
    now: datetime,
) -> None:
    """Drive valid bootstrap -> working transitions via real `publish_transition`."""
    order = ["Reception", "Elaboration", "Run", "Send", "Check"]
    assert target_state in order
    for st in order:
        publish_transition(
            alias,
            self_id,
            st,
            state_dir=dirs.states,
            registry_dir=dirs.registry,
            brain_dir=dirs.brain,
            now=now,
        )
        if st == target_state:
            break


def _fast_seed_state(
    dirs: Any,
    alias: str,
    self_id: str,
    state: str,
    *,
    now: datetime,
) -> None:
    """Fast deterministic seed matching valid post-bootstrap working/Check state."""
    FileSystemAliasRegistry(registry_dir=dirs.registry).register(alias, self_id, role="")
    state_file_mod._atomic_write_state(
        state_dir=dirs.states,
        alias=alias,
        state=state,
        updated_at=now,
        lease_ttl_sec=None if state in NO_LEASE_STATES else float(state_file_mod.DEFAULT_WORKING_TTL_SEC),
        resume_to=None,
    )


def _has_mutual_crossover(trace: list[tuple[str, str]]) -> bool:
    """True when trace exhibits A -> ... -> B -> ... -> A (true mutual interleaving)."""
    if not trace:
        return False
    transitions = 0
    prev = trace[0][0]
    for actor, _ in trace[1:]:
        if actor != prev:
            transitions += 1
            prev = actor
    return transitions >= 2


def _check_t6_send_interleave_invariants(
    dirs: Any,
    *,
    alias: str,
    recv_id: str,
    wake_events: list[dict[str, Any]],
    clock: DeterministicClock,
) -> None:
    """Check S1, S4, S5, L1, L2 across an arbitrary A(T6) x B(send) interleaving."""
    alpha = project_alpha(dirs, alias=alias, self_id=recv_id, now=clock.now)
    assert_no_orphan_markers_or_ctrl_dups(alpha)

    # S4: never wake when sender's peer-state check observed active working, Rewrite, Hold, or expired.
    # If receiver transitions Idle -> Rewrite -> Elaboration between sender's read and wake arrival,
    # only decision_kind == "idle" (T6b overlap) is permitted per impl spec §1.
    forbidden_wake_kinds = {
        "reception",
        "elaboration",
        "run",
        "send",
        "check",
        "rewrite",
        "hold",
        "expired",
    }
    for ev in wake_events:
        decided = ev.get("decision_kind_at_read")
        assert decided not in forbidden_wake_kinds, (
            f"S4 violation: wake decided after observing peer kind={decided!r}"
        )
        if ev["disk_kind_at_wake"] in forbidden_wake_kinds:
            assert decided == "idle" and ev["disk_kind_at_wake"] in ("rewrite", "elaboration"), (
                f"S4 violation: unexpected wake during disk kind={ev['disk_kind_at_wake']!r} after {decided!r}"
            )

    # S1: No lost wakeup! Once both actors complete (F1 + F2), unread==1 cannot rest in Idle
    # without having either knocked while Idle/unknown (waking receiver to T1) or switched to Elaboration.
    any_wake_while_idle_or_unk = any(
        ev["woke"] and ev["disk_kind_at_wake"] in ("idle", "unknown") for ev in wake_events
    )
    if alpha["unread_count"] > 0 and alpha["disk_state"] == "Idle":
        assert any_wake_while_idle_or_unk, (
            f"S1 lost-wakeup violation: state=Idle with unread={alpha['unread_count']} and no effective wake"
        )

    # L1 / L2: Under F2/F4, either Elaboration picked it up OR an effective wake drives T1 -> Reception -> ack
    if alpha["unread_count"] > 0 and alpha["disk_state"] == "Idle":
        # Receiver wakes via T1 upon effective knock and processes message
        res_t1 = publish_transition(
            alias, recv_id, "Reception", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.tick()
        )
        assert res_t1["state"] == "Reception"
        publish_transition(
            alias, recv_id, "Elaboration", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.tick()
        )

    final_kind = read_peer_state(alias, state_dir=dirs.states, now=clock.now)["kind"]
    if alpha["unread_count"] > 0:
        assert final_kind in ("elaboration", "reception"), (
            f"L1/L2 convergence violation: unread>0 ended in {final_kind!r}"
        )


# ---------------------------------------------------------------------------
# 1. Mutual lockstep interleaving: Receiver T6 x Sender run_send (A1, B1, A2, B2...)
# ---------------------------------------------------------------------------


@uses_console_adapter
def test_exhaustive_t6_vs_send_mutually_interleaved_s1_s4_l2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify all mutually interleaved schedules (including A1, B1, A2, B2 crossovers)."""
    recv_alias = "peer-t6"
    recv_id = make_uuid_for_tag(1)
    sender_alias = "peer-sender"
    clock = DeterministicClock()
    run_counter = 0

    with tempfile.TemporaryDirectory(prefix="ak_ex_") as td:
        root_td = Path(td)

        def _run_prefix(prefix: tuple[str, ...] | list[str]) -> dict[str, Any]:
            nonlocal run_counter
            run_counter += 1
            with isolated_subsandbox(root_td, f"t6_{run_counter}", monkeypatch) as dirs:
                (dirs.presence / f"{recv_id}.lock").write_text("", encoding="utf-8")
                _fast_seed_state(dirs, recv_alias, recv_id, "Check", now=clock.now)

                wake_rec = WakeRecorder(dirs, alias_for_id={recv_id: recv_alias}, clock=clock)
                wake_rec.install(monkeypatch)
                scheduler = LockstepScheduler(prefix)

                def _actor_receiver() -> dict[str, Any]:
                    return publish_transition(
                        recv_alias,
                        recv_id,
                        "Idle",
                        state_dir=dirs.states,
                        registry_dir=dirs.registry,
                        brain_dir=dirs.brain,
                        now=clock.now,
                    )

                def _actor_sender() -> dict[str, Any]:
                    return run_op.run_send(
                        {
                            "action": "send",
                            "sender": sender_alias,
                            "targets": [
                                {
                                    "alias": recv_alias,
                                    "target_id": recv_id,
                                    "role": "Worker",
                                    "content": "hello interleaved",
                                }
                            ],
                        },
                        state_dir=dirs.states,
                        reknock_wait_sec=0.0,
                    )

                with protocol_yield_points(dirs, scheduler, monkeypatch):
                    res = scheduler.run(_actor_receiver, _actor_sender)

                assert not res["errors"], f"Unexpected error during prefix={prefix}: {res['errors']}"
                assert res["results"]["B"]["ok"] is True

                _check_t6_send_interleave_invariants(
                    dirs,
                    alias=recv_alias,
                    recv_id=recv_id,
                    wake_events=wake_rec.events,
                    clock=clock,
                )
                return res

        t6_stats: dict[str, int] = {}
        explored = enumerate_all_interleavings(_run_prefix, max_depth=16, stats=t6_stats)
        assert t6_stats["truncated_branches"] == 0, f"Depth limit truncated branches: {t6_stats}"
        assert len(explored) >= 15, f"Expected broad interleaving coverage, got {len(explored)}"
        crossover_count = sum(1 for _p, out in explored if _has_mutual_crossover(out["trace"]))
        assert crossover_count >= 5, (
            f"Expected true A1,B1,A2,B2 crossovers in traces, got {crossover_count}/{len(explored)}"
        )


# ---------------------------------------------------------------------------
# 2. Mutual interleaving: control send (put + read + knock) x receiver Hold lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("trusted_sender", [True, False])
def test_exhaustive_control_vs_receiver_interleaving_s3_s4_s5_l3(
    monkeypatch: pytest.MonkeyPatch,
    trusted_sender: bool,
) -> None:
    """Interleave `run_control(send)` with receiver working/Hold steps under F1-F3."""
    recv_alias = "peer-ctrl"
    recv_id = make_uuid_for_tag(2)
    sender_alias = "ctrl-sender"
    sender_id = make_uuid_for_tag(3)
    ctrl_id = "ctrl-interleave-01"
    clock = DeterministicClock()
    run_counter = 0

    with tempfile.TemporaryDirectory(prefix="ak_ex_") as td:
        root_td = Path(td)

        def _run_prefix(prefix: tuple[str, ...] | list[str]) -> dict[str, Any]:
            nonlocal run_counter
            run_counter += 1
            with isolated_subsandbox(root_td, f"ctrl_{run_counter}", monkeypatch) as dirs:
                (dirs.presence / f"{recv_id}.lock").write_text("", encoding="utf-8")
                if trusted_sender:
                    FileSystemAliasRegistry(registry_dir=dirs.registry).register(sender_alias, sender_id)
                _fast_seed_state(dirs, recv_alias, recv_id, "Run", now=clock.now)

                wake_rec = WakeRecorder(dirs, alias_for_id={recv_id: recv_alias}, clock=clock)
                wake_rec.install(monkeypatch)
                scheduler = LockstepScheduler(prefix)

                def _actor_receiver() -> dict[str, Any]:
                    # Receiver polls control boundary at Run; if present -> T8 -> claim -> T9 or quarantine
                    pk = run_op.peek_control(
                        recv_alias,
                        control_dir=dirs.control,
                        sender_resolver=lambda sids: state_file_mod.resolve_sender_candidates(
                            sids, registry_dir=dirs.registry
                        ),
                    )
                    if pk["pending_count"] == 0:
                        # Control not visible yet: transition normally Run -> Send -> Check
                        publish_transition(
                            recv_alias, recv_id, "Send", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.now
                        )
                        publish_transition(
                            recv_alias, recv_id, "Check", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.now
                        )
                        return {"branch": "normal_check"}

                    cid = pk["items"][0]["control_id"]
                    publish_transition(
                        recv_alias, recv_id, "Hold", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.now
                    )
                    run_op.claim_control(recv_alias, cid, control_dir=dirs.control)
                    if pk["items"][0]["sender_candidates"]:
                        publish_transition(
                            recv_alias, recv_id, "Send", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.now
                        )
                        run_op.resolve_control(recv_alias, cid, control_dir=dirs.control)
                        return {"branch": "hold_t9_resolved"}
                    # Unverified sender stays Hold fail-closed (S3)
                    quarantine_message(recv_id, "msg-stop-ref", "stop_unverified", brain_dir=dirs.brain)
                    return {"branch": "hold_stayed_unverified"}

                def _actor_ctrl_sender() -> dict[str, Any]:
                    return run_op.run_control(
                        {
                            "action": "control",
                            "op": "send",
                            "self_id": sender_id,
                            "kind": "stop",
                            "reknock_wait_sec": 0.0,
                            "targets": [
                                {
                                    "alias": recv_alias,
                                    "target_id": recv_id,
                                    "control_id": ctrl_id,
                                }
                            ],
                        },
                        state_dir=dirs.states,
                        registry_dir=dirs.registry,
                        control_dir=dirs.control,
                        reknock_wait_sec=0.0,
                    )

                with protocol_yield_points(dirs, scheduler, monkeypatch):
                    res = scheduler.run(_actor_receiver, _actor_ctrl_sender)

                assert not res["errors"], f"Unexpected error in prefix={prefix}: {res['errors']}"
                ctrl_out = res["results"]["B"]
                assert_s6_confidentiality(json.dumps(ctrl_out), forbidden_substrings=[sender_id, recv_id, str(dirs.base)])

                # S4: control send NEVER wakes working, Hold, or Rewrite peer
                assert wake_rec.total_knocks == 0, (
                    f"S4 violation: control send knocked working/Hold receiver: {wake_rec.events}"
                )

                alpha = project_alpha(dirs, alias=recv_alias, self_id=recv_id, now=clock.now)
                assert_no_orphan_markers_or_ctrl_dups(alpha)

                if not trusted_sender and res["results"]["A"]["branch"] == "hold_stayed_unverified":
                    # S3: Hold fail-closed — untrusted stop MUST remain Hold until user approval
                    assert alpha["disk_state"] == "Hold"
                    assert alpha["resume_to"] == "Run"
                    assert ctrl_id in alpha["held_control_ids"]
                elif res["results"]["A"]["branch"] == "hold_t9_resolved":
                    assert alpha["disk_state"] == "Send"
                    assert ctrl_id in alpha["processed_control_ids"]
                else:
                    # Pending stop arrived after peek: still preserved safely in pending/ (not lost)
                    assert ctrl_id in alpha["pending_control_ids"]

                return res

        ctrl_stats: dict[str, int] = {}
        explored = enumerate_all_interleavings(_run_prefix, max_depth=16, stats=ctrl_stats)
        assert ctrl_stats["truncated_branches"] == 0, f"Depth limit truncated branches: {ctrl_stats}"
        assert len(explored) >= 8
        assert any(_has_mutual_crossover(out["trace"]) for _p, out in explored)


def _check_t6_control_send_interleave_invariants(
    dirs: Any,
    *,
    alias: str,
    recv_id: str,
    actor_a_res: Mapping[str, Any],
    wake_events: list[dict[str, Any]],
    clock: DeterministicClock,
) -> None:
    """Check T6 control-recheck + control-send invariants across every interleaving."""
    alpha = project_alpha(dirs, alias=alias, self_id=recv_id, now=clock.now)
    assert_no_orphan_markers_or_ctrl_dups(alpha)

    pending_count = len(alpha["pending_control_ids"])
    assert pending_count == 1
    assert alpha["disk_state"] in ("Idle", "Elaboration"), (
        f"Unexpected final disk state {alpha['disk_state']!r} after T6 x control-send"
    )
    assert actor_a_res["state"] in ("Idle", "Elaboration")

    forbidden_wake_kinds = {
        "reception",
        "elaboration",
        "run",
        "send",
        "check",
        "rewrite",
        "hold",
        "expired",
    }
    for ev in wake_events:
        decided = ev.get("decision_kind_at_read")
        assert decided in ("idle", "unknown"), (
            f"S4 violation: control knock decided after observing peer kind={decided!r}"
        )
        assert decided not in forbidden_wake_kinds
        if ev["disk_kind_at_wake"] not in ("idle", "unknown"):
            assert decided == "idle" and ev["disk_kind_at_wake"] in ("rewrite", "elaboration"), (
                f"S4 violation: unexpected knock during disk kind={ev['disk_kind_at_wake']!r} after {decided!r}"
            )

    any_effective_wake = any(
        ev["woke"] and ev["disk_kind_at_wake"] in ("idle", "unknown") for ev in wake_events
    )
    if pending_count > 0 and alpha["disk_state"] == "Idle":
        assert any_effective_wake, (
            f"Lost-control violation: pending_count={pending_count} rested in Idle without effective knock ({wake_events})"
        )
        # Drive woken Idle -> Reception -> Elaboration convergence under F2
        res_t1 = publish_transition(
            alias, recv_id, "Reception", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.tick()
        )
        assert res_t1["state"] == "Reception"
        publish_transition(
            alias, recv_id, "Elaboration", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.tick()
        )
    else:
        assert actor_a_res["state"] == "Elaboration"
        assert actor_a_res.get("pending_control") == 1

    final_kind = read_peer_state(alias, state_dir=dirs.states, now=clock.now)["kind"]
    assert final_kind == "elaboration", (
        f"Convergence violation: pending control did not converge to elaboration, got {final_kind!r}"
    )


@uses_console_adapter
def test_exhaustive_t6_vs_control_send_mutually_interleaved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exhaustively interleave Receiver T6 (with control_dir) and `run_control(send)`."""
    recv_alias = "peer-t6-ctrl"
    recv_id = make_uuid_for_tag(4)
    sender_id = make_uuid_for_tag(5)
    ctrl_id = "ctrl-t6-interleave-01"
    run_counter = 0

    with tempfile.TemporaryDirectory(prefix="ak_ex_") as td:
        root_td = Path(td)

        def _run_prefix(prefix: tuple[str, ...] | list[str]) -> dict[str, Any]:
            nonlocal run_counter
            run_counter += 1
            clock = DeterministicClock()
            with isolated_subsandbox(root_td, f"t6c_{run_counter}", monkeypatch) as dirs:
                monkeypatch.setattr(
                    state_file_mod,
                    "_utc_now",
                    lambda now=None: clock.now if now is None else now,
                )
                (dirs.presence / f"{recv_id}.lock").write_text("", encoding="utf-8")
                _fast_seed_state(dirs, recv_alias, recv_id, "Check", now=clock.now)

                wake_rec = WakeRecorder(dirs, alias_for_id={recv_id: recv_alias}, clock=clock)
                wake_rec.install(monkeypatch)
                scheduler = LockstepScheduler(prefix)

                def _actor_receiver_t6() -> dict[str, Any]:
                    return publish_transition(
                        recv_alias,
                        recv_id,
                        "Idle",
                        state_dir=dirs.states,
                        registry_dir=dirs.registry,
                        brain_dir=dirs.brain,
                        control_dir=dirs.control,
                        now=clock.now,
                    )

                def _actor_sender_ctrl() -> dict[str, Any]:
                    return run_op.run_control(
                        {
                            "action": "control",
                            "op": "send",
                            "self_id": sender_id,
                            "kind": "stop",
                            "reknock_wait_sec": 0.0,
                            "targets": [
                                {
                                    "alias": recv_alias,
                                    "target_id": recv_id,
                                    "control_id": ctrl_id,
                                }
                            ],
                        },
                        state_dir=dirs.states,
                        registry_dir=dirs.registry,
                        control_dir=dirs.control,
                        reknock_wait_sec=0.0,
                    )

                with protocol_yield_points(dirs, scheduler, monkeypatch):
                    res = scheduler.run(_actor_receiver_t6, _actor_sender_ctrl)

                assert not res["errors"], f"Unexpected error during prefix={prefix}: {res['errors']}"
                assert res["results"]["B"]["ok"] is True

                _check_t6_control_send_interleave_invariants(
                    dirs,
                    alias=recv_alias,
                    recv_id=recv_id,
                    actor_a_res=res["results"]["A"],
                    wake_events=wake_rec.events,
                    clock=clock,
                )
                return res

        t6_ctrl_stats: dict[str, int] = {}
        explored = enumerate_all_interleavings(_run_prefix, max_depth=16, stats=t6_ctrl_stats)
        assert t6_ctrl_stats["truncated_branches"] == 0, (
            f"Depth limit truncated branches: {t6_ctrl_stats}"
        )
        assert len(explored) >= 10, f"Expected broad interleaving coverage, got {len(explored)}"
        crossover_count = sum(1 for _p, out in explored if _has_mutual_crossover(out["trace"]))
        assert crossover_count > 0, (
            f"Expected true mutual crossovers in traces, got {crossover_count}/{len(explored)}"
        )
        assert any(
            step_lbl == "peek_control"
            for _p, out in explored
            for _actor, step_lbl in out["trace"]
        ), "Expected T6 peek_control yield point to participate in traces"


# ---------------------------------------------------------------------------
# 3. Exhaustive crash injection across all I/O points + F3 recovery
# ---------------------------------------------------------------------------


def _collect_discovery_events(
    monkeypatch: pytest.MonkeyPatch,
    setup_and_run: Any,
) -> list[dict[str, Any]]:
    with isolated_sandbox(monkeypatch) as dirs:
        hook = IOTraceAndFaultHook(dirs)
        uuids = DeterministicUUIDs()
        monkeypatch.setattr(uuid, "uuid4", uuids.next_uuid)
        with hook.installed(monkeypatch):
            setup_and_run(dirs)
        return list(hook.events)


def test_exhaustive_crash_injection_t6_and_recovery_s1_s2_s5_l2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Crash before/after every filesystem op in T6/T6b; verify S5, S2, and L2 recovery."""
    recv_alias = "crash-t6"
    recv_id = make_uuid_for_tag(10)
    clock = DeterministicClock()

    def _run_t6_with_unread(dirs: Any) -> None:
        FileSystemAliasRegistry(registry_dir=dirs.registry).register("sender-x", make_uuid_for_tag(11))
        _seed_working_cycle(dirs, recv_alias, recv_id, "Check", now=clock.now)
        Mailbox(root_dir=dirs.brain).post(recv_id, "wake up payload", sender="sender-x")
        publish_transition(
            recv_alias,
            recv_id,
            "Idle",
            state_dir=dirs.states,
            registry_dir=dirs.registry,
            brain_dir=dirs.brain,
            now=clock.now,
        )

    events = _collect_discovery_events(monkeypatch, _run_t6_with_unread)
    # Focus crash injection on state_pub / state_tmp operations belonging to the T6 step
    state_events = [e for e in events if e["kind"] in ("state_tmp", "state_pub")]
    assert len(state_events) >= 8

    # T6 + T6b runs after the initial seed sequence; crash at every write/replace/unlink of the final T6
    tail_events = state_events[-12:]
    with tempfile.TemporaryDirectory(prefix="ak_ex_") as td:
        root_td = Path(td)
        idx = 0
        for ev in tail_events:
            for when in ("before", "after"):
                idx += 1
                with isolated_subsandbox(root_td, f"ct6_{idx}", monkeypatch) as dirs:
                    uuids = DeterministicUUIDs()
                    monkeypatch.setattr(uuid, "uuid4", uuids.next_uuid)
                    spec = FaultSpec(target_seq=ev["seq"], when=when, fault="crash")
                    hook = IOTraceAndFaultHook(dirs, fault_spec=spec)
                    crashed = False
                    with hook.installed(monkeypatch):
                        try:
                            _run_t6_with_unread(dirs)
                        except SimulatedCrashError:
                            crashed = True
                    assert crashed, f"Expected crash at {ev} ({when})"

                    # On disk: either prior valid state or new valid state — never corrupt JSON
                    alpha = project_alpha(dirs, alias=recv_alias, self_id=recv_id, now=clock.now)
                    assert alpha["disk_state"] in VALID_STATES
                    assert alpha["unread_count"] == 1
                    assert_no_orphan_markers_or_ctrl_dups(alpha)

                    # F3 recovery after crash reaches Elaboration (via bootstrap Idle -> T6b or pickup)
                    rec = receiver_startup_recover(dirs, alias=recv_alias, self_id=recv_id, now=clock.tick(15.0))
                    post_alpha = rec["final_alpha"]
                    assert post_alpha["disk_state"] in ("Elaboration", "Check")
                    assert post_alpha["unread_count"] == 1


def test_exhaustive_crash_and_retry_mailbox_post_s2_s5_l1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test transient OSError retry (<=1, same msg_id) & all crash points in Mailbox.post."""
    recv_id = make_uuid_for_tag(20)
    sender_alias = "post-sender"

    def _do_post(dirs: Any) -> tuple[str, Path]:
        mb = Mailbox(root_dir=dirs.brain, retry_wait_sec=0.0)
        return mb.post(recv_id, "critical payload", sender=sender_alias)

    events = _collect_discovery_events(monkeypatch, _do_post)
    assert any(e["kind"] == "msg_pub" and e["op"] == "replace" for e in events)
    assert any(e["kind"] == "marker_pub" and e["op"] == "replace" for e in events)

    # 1. Crash before/after every single I/O operation in post()
    for ev in events:
        for when in ("before", "after"):
            with isolated_sandbox(monkeypatch) as dirs:
                uuids = DeterministicUUIDs()
                monkeypatch.setattr(uuid, "uuid4", uuids.next_uuid)
                hook = IOTraceAndFaultHook(
                    dirs, fault_spec=FaultSpec(target_seq=ev["seq"], when=when, fault="crash")
                )
                with hook.installed(monkeypatch):
                    with pytest.raises(SimulatedCrashError):
                        _do_post(dirs)
                msg_dir = dirs.brain / recv_id / ".system_generated" / "messages"
                jsons = {p.stem for p in msg_dir.glob("*.json") if not p.name.startswith(".")} if msg_dir.is_dir() else set()
                markers = {p.name for p in (msg_dir / "undelivered").iterdir() if not p.name.startswith(".")} if (msg_dir / "undelivered").is_dir() else set()
                # S5: Never create an undelivered marker without its JSON body
                assert markers <= jsons, f"S5 orphan marker after crash {ev} ({when}): {markers - jsons}"

    # 2. Single transient OSError succeeds with ZERO duplicate messages (same message_id)
    for ev in events:
        with isolated_sandbox(monkeypatch) as dirs:
            uuids = DeterministicUUIDs()
            monkeypatch.setattr(uuid, "uuid4", uuids.next_uuid)
            hook = IOTraceAndFaultHook(
                dirs, fault_spec=FaultSpec(target_seq=ev["seq"], when="before", fault="oserror")
            )
            with hook.installed(monkeypatch):
                msg_id, marker_path = _do_post(dirs)
            assert marker_path.is_file()
            msg_dir = dirs.brain / recv_id / ".system_generated" / "messages"
            jsons = [p for p in msg_dir.glob("*.json") if not p.name.startswith(".")]
            assert len(jsons) == 1 and jsons[0].stem == msg_id
            assert count_unread(recv_id, brain_dir=dirs.brain) == 1


def test_exhaustive_crash_control_hold_and_quarantine_lifecycle_s2_s3_s5_l3(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Crash at every I/O boundary of Hold -> claim -> T9 -> resolve & quarantine -> ack."""
    recv_alias = "crash-hold"
    recv_id = make_uuid_for_tag(30)
    sender_alias = "trusted-leader"
    sender_id = make_uuid_for_tag(31)
    ctrl_id = "ctrl-crash-01"
    clock = DeterministicClock()

    def _run_hold_cycle(dirs: Any) -> None:
        FileSystemAliasRegistry(registry_dir=dirs.registry).register(sender_alias, sender_id)
        _seed_working_cycle(dirs, recv_alias, recv_id, "Run", now=clock.now)
        put_control(recv_alias, ctrl_id, "stop", sender_id, control_dir=dirs.control, now=clock.now)
        publish_transition(
            recv_alias, recv_id, "Hold", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.now
        )
        claim_control(recv_alias, ctrl_id, control_dir=dirs.control)
        publish_transition(
            recv_alias, recv_id, "Send", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.now
        )
        resolve_control(recv_alias, ctrl_id, control_dir=dirs.control)

    events = _collect_discovery_events(monkeypatch, _run_hold_cycle)
    # Cover every event from put_control onwards
    start_seq = next(e["seq"] for e in events if e["kind"] in ("ctrl_pending_tmp", "ctrl_pending_pub"))
    with tempfile.TemporaryDirectory(prefix="ak_ex_") as td:
        root_td = Path(td)
        idx = 0
        for ev in [e for e in events if e["seq"] >= start_seq]:
            for when in ("before", "after"):
                idx += 1
                with isolated_subsandbox(root_td, f"ch_{idx}", monkeypatch) as dirs:
                    uuids = DeterministicUUIDs()
                    monkeypatch.setattr(uuid, "uuid4", uuids.next_uuid)
                    hook = IOTraceAndFaultHook(
                        dirs, fault_spec=FaultSpec(target_seq=ev["seq"], when=when, fault="crash")
                    )
                    with hook.installed(monkeypatch):
                        with pytest.raises(SimulatedCrashError):
                            _run_hold_cycle(dirs)

                    alpha = project_alpha(dirs, alias=recv_alias, self_id=recv_id, now=clock.now)
                    assert_no_orphan_markers_or_ctrl_dups(alpha)
                    # S5 Hold safety: if disk_state == "Hold", ctrl MUST still exist in pending or held (never vanished!)
                    if alpha["disk_state"] == "Hold":
                        assert (ctrl_id in alpha["pending_control_ids"]) or (ctrl_id in alpha["held_control_ids"]), (
                            f"S5/L3 permanent Hold trap at crash {ev} ({when}): {alpha}"
                        )

                    # F3 recovery completes without error or double-processing
                    rec = receiver_startup_recover(dirs, alias=recv_alias, self_id=recv_id, now=clock.tick(1.0))
                    final_a = rec["final_alpha"]
                    assert not final_a["held_control_ids"]
                    assert not final_a["duplicate_control_ids"]
                    if ctrl_id in alpha["pending_control_ids"] or ctrl_id in alpha["held_control_ids"] or ctrl_id in alpha["processed_control_ids"]:
                        # Once put_control completed, recovery converges cleanly without remaining in Hold
                        assert final_a["disk_state"] != "Hold"

    # Also test quarantine_message crash safety AND dead_letter write OSError fail-closed (dead-letter-oserror)
    def _run_quarantine(dirs: Any) -> None:
        msg_id = "msg-q-001"
        msg_dir = dirs.brain / recv_id / ".system_generated" / "messages"
        (msg_dir / "undelivered").mkdir(parents=True, exist_ok=True)
        (msg_dir / "read.json").write_text(json.dumps({"prior-acked": True}), encoding="utf-8")
        (msg_dir / f"{msg_id}.json").write_text(json.dumps({"id": msg_id, "content": "SECRET"}), encoding="utf-8")
        (msg_dir / "undelivered" / msg_id).write_text("", encoding="utf-8")
        quarantine_message(recv_id, msg_id, "unknown_sender", brain_dir=dirs.brain, now=clock.now)

    q_events = _collect_discovery_events(monkeypatch, _run_quarantine)
    start_q_seq = next(e["seq"] for e in q_events if e["kind"] in ("dl_tmp", "dl_pub"))
    q_tail = [
        e for e in q_events
        if e["seq"] >= start_q_seq
        and (e["kind"] in ("dl_tmp", "dl_pub", "read_json") or e["op"] == "unlink")
    ]
    for ev in q_tail:
        for when in ("before", "after"):
            with isolated_sandbox(monkeypatch) as dirs:
                uuids = DeterministicUUIDs()
                monkeypatch.setattr(uuid, "uuid4", uuids.next_uuid)
                hook = IOTraceAndFaultHook(
                    dirs, fault_spec=FaultSpec(target_seq=ev["seq"], when=when, fault="crash")
                )
                with hook.installed(monkeypatch):
                    with pytest.raises(SimulatedCrashError):
                        _run_quarantine(dirs)

                msg_id = "msg-q-001"
                msg_dir = dirs.brain / recv_id / ".system_generated" / "messages"
                has_marker = (msg_dir / "undelivered" / msg_id).exists()
                has_dl = (msg_dir / DEAD_LETTER_DIRNAME / f"{msg_id}.json").exists()
                # S5: Marker must never be deleted before dead_letter record is persisted
                if not has_marker:
                    assert has_dl, f"S5 violation: marker acked before dead_letter written at {ev} ({when})"
                # Re-running quarantine idempotently converges to recorded + acked
                res_q = quarantine_message(recv_id, msg_id, "unknown_sender", brain_dir=dirs.brain, now=clock.now)
                assert res_q["reason"] == "unknown_sender"
                assert not (msg_dir / "undelivered" / msg_id).exists()
                assert (msg_dir / DEAD_LETTER_DIRNAME / f"{msg_id}.json").is_file()

    # dead-letter-oserror / S5: When writing dead_letter raises OSError, quarantine MUST fail and keep message unread
    dl_write_events = [e for e in q_events if e["kind"] in ("dl_tmp", "dl_pub") and e["op"] in ("write_text", "replace")]
    assert dl_write_events, "Expected dead_letter write/replace events"
    for ev in dl_write_events:
        with isolated_sandbox(monkeypatch) as dirs:
            uuids = DeterministicUUIDs()
            monkeypatch.setattr(uuid, "uuid4", uuids.next_uuid)
            hook = IOTraceAndFaultHook(
                dirs, fault_spec=FaultSpec(target_seq=ev["seq"], when="before", fault="oserror")
            )
            with hook.installed(monkeypatch):
                assert_quarantine_fail_closed_on_dl_oserror(
                    dirs,
                    recv_id=recv_id,
                    msg_id="msg-q-001",
                    quarantine_fn=lambda: _run_quarantine(dirs),
                    expected_read_map={"prior-acked": True},
                )


# ---------------------------------------------------------------------------
# 4. State matrix fail-closed (S3), Rewrite ordering (S5), Confidentiality (S6), Reknock (F4)
# ---------------------------------------------------------------------------


@uses_console_adapter
def test_exhaustive_state_matrix_fail_closed_s3_s5_s6_and_reknock_f4(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exhaustive 8x8 transitions, bootstrap boundaries, S6 confidentiality, and multi-target reknock."""
    clock = DeterministicClock()

    with isolated_sandbox(monkeypatch) as dirs:
        self_id = make_uuid_for_tag(40)

        # Every (from, to) pair in 8x8 matrix
        for src in VALID_STATES:
            for dst in VALID_STATES:
                alias = f"mat-{src}-{dst}".lower()
                rec_file = dirs.states / f"{alias}.json"
                rec_file.write_text(
                    json.dumps(
                        {
                            "version": 1,
                            "alias": alias,
                            "state": src,
                            "updated_at": clock.now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                            "lease_ttl_sec": None if src in NO_LEASE_STATES else (10.0 if src == "Rewrite" else 600.0),
                            "resume_to": "Run" if src == "Hold" else None,
                        }
                    ),
                    encoding="utf-8",
                )
                before_bytes = rec_file.read_bytes()

                hook = IOTraceAndFaultHook(dirs)
                with hook.installed(monkeypatch):
                    if (src, dst) in ALLOWED_TRANSITIONS and not (src == "Hold" and dst == "Elaboration"):
                        res = publish_transition(
                            alias,
                            self_id,
                            dst,
                            state_dir=dirs.states,
                            registry_dir=dirs.registry,
                            brain_dir=dirs.brain,
                            unread_counter=lambda _sid, _b: 0,
                            now=clock.now,
                        )
                        assert res["state"] == dst
                        assert_rewrite_precedes_non_bootstrap_writes(
                            hook.state_publishes, had_prior_valid_state=True
                        )
                        assert_s6_confidentiality(json.dumps(res), forbidden_substrings=[self_id, str(dirs.base)])
                    else:
                        # S3 fail-closed: forbidden transition (including Idle -> Elaboration T6b & wrong resume_to)
                        with pytest.raises(StateProtocolError) as exc_info:
                            publish_transition(
                                alias,
                                self_id,
                                dst,
                                state_dir=dirs.states,
                                registry_dir=dirs.registry,
                                brain_dir=dirs.brain,
                                unread_counter=lambda _sid, _b: 0,
                                now=clock.now,
                            )
                        assert exc_info.value.error_type == "invalid_transition"
                        assert rec_file.read_bytes() == before_bytes
                        assert hook.state_publishes == []

        # Bootstrap from absent & expired only allows BOOTSTRAP_ALLOWED_STATES without Rewrite
        for idx, dst in enumerate(VALID_STATES):
            alias = f"boot-{idx}-{dst}".lower()
            hook = IOTraceAndFaultHook(dirs)
            with hook.installed(monkeypatch):
                if dst in BOOTSTRAP_ALLOWED_STATES:
                    res = publish_transition(
                        alias,
                        self_id,
                        dst,
                        state_dir=dirs.states,
                        registry_dir=dirs.registry,
                        brain_dir=dirs.brain,
                        now=clock.now,
                    )
                    assert res["state"] == dst
                    assert_rewrite_precedes_non_bootstrap_writes(
                        hook.state_publishes, had_prior_valid_state=False
                    )
                else:
                    with pytest.raises(StateProtocolError):
                        publish_transition(
                            alias,
                            self_id,
                            dst,
                            state_dir=dirs.states,
                            registry_dir=dirs.registry,
                            brain_dir=dirs.brain,
                            now=clock.now,
                        )
                    assert not (dirs.states / f"{alias}.json").exists()

        # Multi-target run_send: S4 skip rules + F4 reknock (idle-first, max 1 retry, original result order)
        for p_alias, p_state, ttl in [
            ("t-unk", None, None),
            ("t-busy", "Run", 600.0),
            ("t-rw", "Rewrite", 10.0),
            ("t-hold", "Hold", None),
            ("t-exp", "Run", 1.0),
            ("t-idle", "Idle", None),
        ]:
            if p_state is None:
                continue
            ts = clock.now - timedelta(seconds=60) if p_alias == "t-exp" else clock.now
            (dirs.states / f"{p_alias}.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "alias": p_alias,
                        "state": p_state,
                        "updated_at": ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                        "lease_ttl_sec": ttl,
                        "resume_to": "Run" if p_state == "Hold" else None,
                    }
                ),
                encoding="utf-8",
            )

        id_unk = make_uuid_for_tag(101)
        id_busy = make_uuid_for_tag(102)
        id_rw = make_uuid_for_tag(103)
        id_hold = make_uuid_for_tag(104)
        id_exp = make_uuid_for_tag(105)
        id_idle = make_uuid_for_tag(106)
        id_nowake = make_uuid_for_tag(107)
        id_claude = make_uuid_for_tag(108)

        for tid in (id_unk, id_busy, id_rw, id_hold, id_exp, id_idle, id_nowake):
            (dirs.presence / f"{tid}.lock").write_text("", encoding="utf-8")

        wake_rec = WakeRecorder(
            dirs,
            alias_for_id={id_unk: "t-unk", id_idle: "t-idle"},
            outcome_fn=lambda tid, att: (tid == id_idle and att == 2),
            clock=clock,
        )
        wake_rec.install(monkeypatch)

        res_send = run_op.run_send(
            {
                "action": "send",
                "sender": "batch-sender",
                "targets": [
                    {"alias": "t-unk", "target_id": id_unk, "content": "m1"},
                    {"alias": "t-busy", "target_id": id_busy, "content": "m2"},
                    {"alias": "t-rw", "target_id": id_rw, "content": "m3"},
                    {"alias": "t-hold", "target_id": id_hold, "content": "m4"},
                    {"alias": "t-exp", "target_id": id_exp, "content": "m5"},
                    {"alias": "t-nowake", "target_id": id_nowake, "wake": False, "content": "m6"},
                    {"alias": "t-claude", "target_id": id_claude, "is_claude": True, "content": "m7"},
                    {"alias": "t-idle", "target_id": id_idle, "content": "m8"},
                ],
            },
            state_dir=dirs.states,
            reknock_wait_sec=0.0,
        )
        assert res_send["ok"] is True
        # Original target order preserved
        assert [r["alias"] for r in res_send["results"]] == [
            "t-unk",
            "t-busy",
            "t-rw",
            "t-hold",
            "t-exp",
            "t-nowake",
            "t-claude",
            "t-idle",
        ]
        # S4 + F4: only t-unk and t-idle knocked; reknock runs idle-first, strictly once each
        assert [ev["target_id"] for ev in wake_rec.events] == [id_unk, id_idle, id_idle, id_unk]
        assert wake_rec.attempts_by_id == {id_unk: 2, id_idle: 2}
        row_unk, _r1, _r2, _r3, _r4, _r5, _r6, row_idle = res_send["results"]
        assert row_unk["woke"] is False and row_unk["wake_attempts"] == 2
        assert row_idle["woke"] is True and row_idle["wake_attempts"] == 2

        # S6: state get and doctor never leak UUIDs or filesystem paths
        state_get = run_op.run_state(
            {"action": "state", "op": "get", "aliases": ["t-unk", "t-busy", "t-idle"]},
            state_dir=dirs.states,
        )
        assert_s6_confidentiality(json.dumps(state_get), forbidden_substrings=[self_id, id_idle, str(dirs.base)])
        doc = run_op.run_doctor(
            {"action": "doctor"},
            base_dir=dirs.base,
            brain_dir=dirs.brain,
            presence_dir=dirs.presence,
            registry_dir=dirs.registry,
            state_dir=dirs.states,
        )
        assert_s6_confidentiality(json.dumps(doc), forbidden_substrings=[self_id, id_idle, str(dirs.base)])

        # hold-expiry / S3: Hold has NO lease (NO_LEASE_STATES); even after 700s or 24h it stays `hold`
        # and CANNOT transition directly to Idle
        hold_alias = "hold-nolease"
        _fast_seed_state(dirs, hold_alias, self_id, "Run", now=clock.now)
        publish_transition(
            hold_alias,
            self_id,
            "Hold",
            state_dir=dirs.states,
            registry_dir=dirs.registry,
            resume_to="Run",
            now=clock.now,
        )
        assert_hold_never_expires(
            dirs,
            alias=hold_alias,
            self_id=self_id,
            base_now=clock.now,
            elapsed_seconds=(700, 86400),
        )


# ---------------------------------------------------------------------------
# 5. Abstract protocol model (BFS) + real-code projection alpha() trace equivalence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "initial",
    [
        AbstractState("Absent", None, 0, 0, 0, True, False, False),
        AbstractState("Idle", None, 0, 0, 0, True, False, False),
        AbstractState("Run", None, 0, 1, 0, True, False, False),
        AbstractState("Run", None, 0, 1, 0, False, False, False),
    ],
)
def test_abstract_protocol_bfs_all_states_and_alpha_equivalence_l1_l2_l3(
    monkeypatch: pytest.MonkeyPatch,
    initial: AbstractState,
) -> None:
    """Explore finite protocol state space via BFS and match trace steps with `project_alpha`."""
    report = AbstractProtocolModel().explore(initial, max_states=1500)
    assert report["visited_count"] >= 10
    assert not report["violations"], f"Abstract safety violations: {report['violations']}"
    assert not report["liveness_deadends"], (
        f"Abstract liveness deadends under F1-F4: {report['liveness_deadends']}"
    )

    # Lock-step trace equivalence check: replay concrete sequence and check alpha() at every step
    with isolated_sandbox(monkeypatch) as dirs:
        alias = "alpha-peer"
        recv_id = make_uuid_for_tag(50)
        sender_id = make_uuid_for_tag(51)
        clock = DeterministicClock()
        FileSystemAliasRegistry(registry_dir=dirs.registry).register("trusted-sender", sender_id)

        def _snap_match(expected_state: str, expected_unread: int, expected_pending: int, expected_held: int) -> None:
            a = project_alpha(dirs, alias=alias, self_id=recv_id, now=clock.now)
            assert a["disk_state"] == expected_state
            assert a["unread_count"] == expected_unread
            assert len(a["pending_control_ids"]) == expected_pending
            assert len(a["held_control_ids"]) == expected_held
            assert_no_orphan_markers_or_ctrl_dups(a)

        _snap_match("absent", 0, 0, 0)
        publish_transition(alias, recv_id, "Idle", state_dir=dirs.states, registry_dir=dirs.registry, brain_dir=dirs.brain, now=clock.now)
        _snap_match("Idle", 0, 0, 0)
        msg_id, _ = Mailbox(root_dir=dirs.brain).post(recv_id, "trace body", sender="trusted-sender")
        _snap_match("Idle", 1, 0, 0)
        for st in ("Reception", "Elaboration", "Run"):
            publish_transition(alias, recv_id, st, state_dir=dirs.states, registry_dir=dirs.registry, now=clock.tick())
            _snap_match(st, 1, 0, 0)
        put_control(alias, "c-trace-1", "stop", sender_id, control_dir=dirs.control, now=clock.tick())
        _snap_match("Run", 1, 1, 0)
        publish_transition(alias, recv_id, "Hold", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.tick())
        _snap_match("Hold", 1, 1, 0)
        claim_control(alias, "c-trace-1", control_dir=dirs.control)
        _snap_match("Hold", 1, 0, 1)
        publish_transition(alias, recv_id, "Send", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.tick())
        _snap_match("Send", 1, 0, 1)
        resolve_control(alias, "c-trace-1", control_dir=dirs.control)
        _snap_match("Send", 1, 0, 0)
        ack_messages(recv_id, [msg_id], brain_dir=dirs.brain)
        publish_transition(alias, recv_id, "Check", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.tick())
        res_t6 = publish_transition(alias, recv_id, "Idle", state_dir=dirs.states, registry_dir=dirs.registry, brain_dir=dirs.brain, now=clock.tick())
        assert res_t6["state"] == "Idle"
        _snap_match("Idle", 0, 0, 0)


# ---------------------------------------------------------------------------
# 6. Resolved protocol invariants (formerly P1-P4a; all enforced)
# ---------------------------------------------------------------------------


def test_known_gap_p1_control_pending_must_not_rest_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 (resolved in A6): via `run_state`, pending control prevents resting in Idle."""
    with isolated_sandbox(monkeypatch) as dirs:
        recv_alias = "p1-peer"
        recv_id = make_uuid_for_tag(60)
        sender_id = make_uuid_for_tag(61)
        clock = DeterministicClock()
        monkeypatch.setattr(
            state_file_mod,
            "_utc_now",
            lambda now=None: clock.tick() if now is None else now,
        )
        (dirs.presence / f"{recv_id}.lock").write_text("", encoding="utf-8")
        WakeRecorder(dirs, alias_for_id={recv_id: recv_alias}, clock=clock).install(monkeypatch)

        _seed_working_cycle(dirs, recv_alias, recv_id, "Run", now=clock.now)

        # Control request sent while receiver is working in Run (inbox has NO normal message)
        ctrl_out = run_op.run_control(
            {
                "action": "control",
                "op": "send",
                "self_id": sender_id,
                "kind": "stop",
                "targets": [{"alias": recv_alias, "target_id": recv_id, "control_id": "ctrl-p1"}],
            },
            state_dir=dirs.states,
            registry_dir=dirs.registry,
            control_dir=dirs.control,
            reknock_wait_sec=0.0,
        )
        assert ctrl_out["ok"] is True

        # Receiver finishes Run -> Send -> Check -> attempts to rest in Idle
        publish_transition(recv_alias, recv_id, "Send", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.tick())
        publish_transition(recv_alias, recv_id, "Check", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.tick())
        res_idle = run_op.run_state(
            {
                "action": "state",
                "op": "set",
                "alias": recv_alias,
                "self_id": recv_id,
                "state": "Idle",
            },
            state_dir=dirs.states,
            registry_dir=dirs.registry,
            brain_dir=dirs.brain,
            control_dir=dirs.control,
        )

        # Required invariant: return state must be Idle/Elaboration, and if settled at Idle pending MUST be 0
        assert res_idle["state"] in ("Idle", "Elaboration"), (
            f"P1 guard failed: unexpected state {res_idle['state']!r}"
        )
        pk = peek_control(recv_alias, control_dir=dirs.control)
        if res_idle["state"] == "Idle":
            assert pk["pending_count"] == 0 and count_unread(recv_id, brain_dir=dirs.brain) == 0, (
                f"P1 violated: receiver rested in Idle with pending_count={pk['pending_count']}"
            )
        assert res_idle["state"] == "Elaboration"
        assert res_idle["unread"] == 0
        assert res_idle["pending_control"] == 1


def test_known_gap_p4a_second_control_during_hold_must_not_rest_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P4a (resolved in A6): 2nd stop queued while in Hold triggers T6b instead of resting Idle."""
    with isolated_sandbox(monkeypatch) as dirs:
        recv_alias = "p4a-peer"
        recv_id = make_uuid_for_tag(64)
        sender_alias = "p4a-leader"
        sender_id = make_uuid_for_tag(65)
        clock = DeterministicClock()
        monkeypatch.setattr(
            state_file_mod,
            "_utc_now",
            lambda now=None: clock.tick() if now is None else now,
        )
        (dirs.presence / f"{recv_id}.lock").write_text("", encoding="utf-8")
        FileSystemAliasRegistry(registry_dir=dirs.registry).register(sender_alias, sender_id)
        WakeRecorder(dirs, alias_for_id={recv_id: recv_alias}, clock=clock).install(monkeypatch)

        _fast_seed_state(dirs, recv_alias, recv_id, "Run", now=clock.now)
        # 1st stop arrives and receiver moves Run -> Hold -> claim
        run_op.run_control(
            {
                "action": "control",
                "op": "send",
                "self_id": sender_id,
                "kind": "stop",
                "targets": [{"alias": recv_alias, "target_id": recv_id, "control_id": "ctrl-p4a-1"}],
            },
            state_dir=dirs.states,
            registry_dir=dirs.registry,
            control_dir=dirs.control,
            reknock_wait_sec=0.0,
        )
        publish_transition(
            recv_alias, recv_id, "Hold", state_dir=dirs.states, registry_dir=dirs.registry, resume_to="Run", now=clock.tick()
        )
        claim_control(recv_alias, "ctrl-p4a-1", control_dir=dirs.control)

        # 2nd stop arrives while receiver is in Hold (skipped wake, queued in pending/)
        run_op.run_control(
            {
                "action": "control",
                "op": "send",
                "self_id": sender_id,
                "kind": "stop",
                "targets": [{"alias": recv_alias, "target_id": recv_id, "control_id": "ctrl-p4a-2"}],
            },
            state_dir=dirs.states,
            registry_dir=dirs.registry,
            control_dir=dirs.control,
            reknock_wait_sec=0.0,
        )

        # Receiver resolves 1st trusted stop: T9 -> resolve -> T5 Check -> T6 Idle
        publish_transition(recv_alias, recv_id, "Send", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.tick())
        resolve_control(recv_alias, "ctrl-p4a-1", control_dir=dirs.control)
        publish_transition(recv_alias, recv_id, "Check", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.tick())
        res_idle = run_op.run_state(
            {
                "action": "state",
                "op": "set",
                "alias": recv_alias,
                "self_id": recv_id,
                "state": "Idle",
            },
            state_dir=dirs.states,
            registry_dir=dirs.registry,
            brain_dir=dirs.brain,
            control_dir=dirs.control,
        )
        assert res_idle["state"] in ("Idle", "Elaboration"), (
            f"P4a guard failed: unexpected state {res_idle['state']!r}"
        )
        pk = peek_control(recv_alias, control_dir=dirs.control)
        if res_idle["state"] == "Idle":
            assert pk["pending_count"] == 0, (
                f"P4a violated: rested in Idle with pending_count={pk['pending_count']} from 2nd stop"
            )
        assert res_idle["state"] == "Elaboration"
        assert res_idle["unread"] == 0
        assert res_idle["pending_control"] == 1


def test_known_gap_p2_state_write_retries_transient_oserror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 write-side (resolved in A5): single transient PermissionError on os.replace retries and succeeds."""
    with isolated_sandbox(monkeypatch) as dirs:
        alias = "p2-write"
        self_id = make_uuid_for_tag(62)
        clock = DeterministicClock()

        orig_replace = os.replace
        state_replace_calls = 0

        def _flaky_replace(src: Any, dst: Any) -> None:
            nonlocal state_replace_calls
            dst_p = Path(dst)
            if dst_p.parent == dirs.states and dst_p.name == f"{alias}.json":
                state_replace_calls += 1
                if state_replace_calls == 1:
                    raise PermissionError(13, "Simulated Windows sharing violation")
            orig_replace(src, dst)

        monkeypatch.setattr(os, "replace", _flaky_replace)
        res = publish_transition(
            alias,
            self_id,
            "Reception",
            state_dir=dirs.states,
            registry_dir=dirs.registry,
            now=clock.now,
        )
        assert res["state"] == "Reception"
        assert state_replace_calls >= 2
        assert read_peer_state(alias, state_dir=dirs.states, now=clock.now)["kind"] == "reception"


def test_known_gap_p2_state_read_does_not_misclassify_transient_oserror_as_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 read-side (resolved in A5): single transient PermissionError on read retries instead of returning unknown."""
    with isolated_sandbox(monkeypatch) as dirs:
        alias = "p2-read"
        self_id = make_uuid_for_tag(63)
        clock = DeterministicClock()
        _seed_working_cycle(dirs, alias, self_id, "Run", now=clock.now)

        orig_read_bytes = Path.read_bytes
        read_attempts = 0
        target_state_path = (dirs.states / f"{alias}.json").resolve()

        def _flaky_read_bytes(self_p: Path) -> bytes:
            nonlocal read_attempts
            if self_p.resolve(strict=False) == target_state_path:
                read_attempts += 1
                if read_attempts == 1:
                    raise PermissionError(13, "Simulated Windows sharing violation")
            return orig_read_bytes(self_p)

        monkeypatch.setattr(Path, "read_bytes", _flaky_read_bytes)
        peer = read_peer_state(alias, state_dir=dirs.states, now=clock.now)
        assert peer["kind"] == "run"
        assert read_attempts >= 2, (
            f"Known gap P2 guard failed: read_bytes retry hook hit only {read_attempts} time(s)"
        )


def test_known_gap_p3_future_updated_at_must_not_extend_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P3 (resolved in A5): far-future updated_at must NOT remain valid/active and extend the lease."""
    with isolated_sandbox(monkeypatch) as dirs:
        alias = "p3-future"
        now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
        future_ts = (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

        (dirs.states / f"{alias}.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "alias": alias,
                    "state": "Rewrite",
                    "updated_at": future_ts,
                    "lease_ttl_sec": 10.0,
                    "resume_to": None,
                }
            ),
            encoding="utf-8",
        )
        peer = read_peer_state(alias, state_dir=dirs.states, now=now)
        assert peer["kind"] in ("unknown", "expired"), (
            f"Known gap P3 violated: future updated_at extended Rewrite lease as kind={peer['kind']!r}"
        )


# ---------------------------------------------------------------------------
# 7. Mutation tests (>= 6, without editing production code) verifying detection
# ---------------------------------------------------------------------------


def test_mutation_m1_skip_t6_reread_detected_by_s1_lost_wakeup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutation 1: Removing T6 unread reread (`count_unread`) must be caught by S1."""
    recv_alias = "m1-t6"
    recv_id = make_uuid_for_tag(71)
    sender_alias = "m1-sender"
    clock = DeterministicClock()

    # Replace T6 reread with mutant always returning 0
    monkeypatch.setattr(state_file_mod, "count_unread", lambda *_a, **_k: 0)
    run_counter = 0

    with tempfile.TemporaryDirectory(prefix="ak_ex_") as td:
        root_td = Path(td)

        def _run_prefix(prefix: tuple[str, ...] | list[str]) -> dict[str, Any]:
            nonlocal run_counter
            run_counter += 1
            with isolated_subsandbox(root_td, f"m1_{run_counter}", monkeypatch) as dirs:
                (dirs.presence / f"{recv_id}.lock").write_text("", encoding="utf-8")
                _fast_seed_state(dirs, recv_alias, recv_id, "Check", now=clock.now)
                wake_rec = WakeRecorder(dirs, alias_for_id={recv_id: recv_alias}, clock=clock)
                wake_rec.install(monkeypatch)
                scheduler = LockstepScheduler(prefix)

                with protocol_yield_points(dirs, scheduler, monkeypatch):
                    # Also re-apply mutant inside protocol_yield_points context
                    monkeypatch.setattr(state_file_mod, "count_unread", lambda *_a, **_k: 0)
                    res = scheduler.run(
                        lambda: publish_transition(
                            recv_alias, recv_id, "Idle", state_dir=dirs.states, registry_dir=dirs.registry, brain_dir=dirs.brain, now=clock.now
                        ),
                        lambda: run_op.run_send(
                            {
                                "action": "send",
                                "sender": sender_alias,
                                "targets": [{"alias": recv_alias, "target_id": recv_id, "content": "x"}],
                            },
                            state_dir=dirs.states,
                            reknock_wait_sec=0.0,
                        ),
                    )
                _check_t6_send_interleave_invariants(
                    dirs, alias=recv_alias, recv_id=recv_id, wake_events=wake_rec.events, clock=clock
                )
                return res

        with pytest.raises(AssertionError, match="S1 lost-wakeup"):
            enumerate_all_interleavings(_run_prefix, max_depth=10)


def test_mutation_m2_skip_rewrite_detected_by_s5_transition_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutation 2: Skipping Rewrite phase on non-bootstrap transition must be caught by S5."""
    orig_validate = state_file_mod._validate_transition

    def _mutant_no_rewrite(**kwargs: Any) -> tuple[bool, Any]:
        _needs_rw, eff_resume = orig_validate(**kwargs)
        return (False, eff_resume)  # Mutant drops Rewrite!

    monkeypatch.setattr(state_file_mod, "_validate_transition", _mutant_no_rewrite)

    with isolated_sandbox(monkeypatch) as dirs:
        alias = "m2-peer"
        self_id = make_uuid_for_tag(72)
        clock = DeterministicClock()
        publish_transition(alias, self_id, "Idle", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.now)

        hook = IOTraceAndFaultHook(dirs)
        with hook.installed(monkeypatch):
            publish_transition(alias, self_id, "Reception", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.now)
        with pytest.raises(AssertionError, match="S5 violation: .*skipped Rewrite"):
            assert_rewrite_precedes_non_bootstrap_writes(hook.state_publishes, had_prior_valid_state=True)


def test_mutation_m3_non_atomic_claim_detected_by_s5_l3_and_s2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutation 3: Non-atomic unlink+write in `claim_control` loses or duplicates control under crash."""
    alias = "m3-claim"
    recv_id = make_uuid_for_tag(73)
    sender_id = make_uuid_for_tag(74)
    ctrl_id = "ctrl-m3"
    clock = DeterministicClock()

    def _mutant_unlink_first_claim(a: str, cid: str, *, control_dir: Path) -> dict[str, str]:
        pend = control_dir / a / "pending" / f"{cid}.json"
        held_dir = control_dir / a / "held"
        held = held_dir / f"{cid}.json"
        raw = pend.read_bytes()
        pend.unlink()  # Non-atomic unlink BEFORE creating held!
        held_dir.mkdir(parents=True, exist_ok=True)
        held.write_bytes(raw)
        return {"control_id": cid, "status": "held"}

    monkeypatch.setattr(mailbox_ops_mod, "claim_control", _mutant_unlink_first_claim)

    def _flow(dirs: Any) -> None:
        FileSystemAliasRegistry(registry_dir=dirs.registry).register("s", sender_id)
        _seed_working_cycle(dirs, alias, recv_id, "Run", now=clock.now)
        put_control(alias, ctrl_id, "stop", sender_id, control_dir=dirs.control, now=clock.now)
        publish_transition(alias, recv_id, "Hold", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.now)
        mailbox_ops_mod.claim_control(alias, ctrl_id, control_dir=dirs.control)

    events = _collect_discovery_events(monkeypatch, _flow)
    # Find the unlink on pending/<ctrl_id>.json
    unlink_ev = next(e for e in events if e["op"] == "unlink" and e["name"] == f"{ctrl_id}.json")
    with isolated_sandbox(monkeypatch) as dirs:
        uuids = DeterministicUUIDs()
        monkeypatch.setattr(uuid, "uuid4", uuids.next_uuid)
        hook = IOTraceAndFaultHook(
            dirs, fault_spec=FaultSpec(target_seq=unlink_ev["seq"], when="after", fault="crash")
        )
        with hook.installed(monkeypatch):
            with pytest.raises(SimulatedCrashError):
                _flow(dirs)

        alpha = project_alpha(dirs, alias=alias, self_id=recv_id, now=clock.now)
        # S5 / L3 violation detected: state is Hold with BOTH pending and held empty -> ControlNotFoundError on recovery!
        with pytest.raises(AssertionError, match="S5/L3 permanent Hold"):
            assert alpha["disk_state"] != "Hold" or (ctrl_id in alpha["pending_control_ids"]) or (ctrl_id in alpha["held_control_ids"]), (
                "S5/L3 permanent Hold trap detected from non-atomic claim"
            )
        with pytest.raises(ControlNotFoundError):
            claim_control(alias, ctrl_id, control_dir=dirs.control)


def test_mutation_m4_post_marker_first_detected_by_s5_orphan_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutation 4: Creating undelivered marker before message JSON exposes orphan marker on crash (S5)."""
    recv_id = make_uuid_for_tag(75)

    def _mutant_marker_first_post(mb_self: Mailbox, recipient_id: str, content: str, *, sender: str = "agent", **_k: Any) -> tuple[str, Path]:
        msg_dir = mb_self.get_messages_dir(recipient_id)
        undel_dir = mb_self.get_undelivered_dir(recipient_id)
        msg_dir.mkdir(parents=True, exist_ok=True)
        undel_dir.mkdir(parents=True, exist_ok=True)
        mid = str(uuid.uuid4())
        tmp_m = undel_dir / f".{mid}.tmp"
        tmp_m.touch()
        marker_p = undel_dir / mid
        os.replace(tmp_m, marker_p)  # Marker published FIRST!
        tmp_j = msg_dir / f".{mid}.tmp"
        tmp_j.write_text(json.dumps({"id": mid, "content": content}), encoding="utf-8")
        os.replace(tmp_j, msg_dir / f"{mid}.json")
        return mid, marker_p

    monkeypatch.setattr(Mailbox, "post", _mutant_marker_first_post)

    events = _collect_discovery_events(
        monkeypatch, lambda dirs: Mailbox(root_dir=dirs.brain).post(recv_id, "body", sender="s")
    )
    marker_ev = next(e for e in events if e["kind"] == "marker_pub" and e["op"] == "replace")

    with isolated_sandbox(monkeypatch) as dirs:
        uuids = DeterministicUUIDs()
        monkeypatch.setattr(uuid, "uuid4", uuids.next_uuid)
        hook = IOTraceAndFaultHook(
            dirs, fault_spec=FaultSpec(target_seq=marker_ev["seq"], when="after", fault="crash")
        )
        with hook.installed(monkeypatch):
            with pytest.raises(SimulatedCrashError):
                Mailbox(root_dir=dirs.brain).post(recv_id, "body", sender="s")

        alpha = project_alpha(dirs, alias="m4-recv", self_id=recv_id)
        with pytest.raises(AssertionError, match="S5 violation: orphan undelivered marker"):
            assert_no_orphan_markers_or_ctrl_dups(alpha)


def test_mutation_m5_resolve_before_t9_t10_detected_by_l3_permanent_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutation 5: Calling `resolve_control` BEFORE T9/T10 leads to permanent Hold trap on crash (S5/L3)."""
    alias = "m5-resolve"
    recv_id = make_uuid_for_tag(76)
    sender_id = make_uuid_for_tag(77)
    ctrl_id = "ctrl-m5"
    clock = DeterministicClock()

    def _mutant_resolve_first_flow(dirs: Any) -> None:
        FileSystemAliasRegistry(registry_dir=dirs.registry).register("leader", sender_id)
        _seed_working_cycle(dirs, alias, recv_id, "Run", now=clock.now)
        put_control(alias, ctrl_id, "stop", sender_id, control_dir=dirs.control, now=clock.now)
        publish_transition(alias, recv_id, "Hold", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.now)
        claim_control(alias, ctrl_id, control_dir=dirs.control)
        # Mutant resolves BEFORE T9 transition!
        resolve_control(alias, ctrl_id, control_dir=dirs.control)
        publish_transition(alias, recv_id, "Send", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.now)

    events = _collect_discovery_events(monkeypatch, _mutant_resolve_first_flow)
    res_ev = next(e for e in events if e["kind"] == "ctrl_processed_pub" and e["op"] == "replace")

    with isolated_sandbox(monkeypatch) as dirs:
        uuids = DeterministicUUIDs()
        monkeypatch.setattr(uuid, "uuid4", uuids.next_uuid)
        hook = IOTraceAndFaultHook(
            dirs, fault_spec=FaultSpec(target_seq=res_ev["seq"], when="after", fault="crash")
        )
        with hook.installed(monkeypatch):
            with pytest.raises(SimulatedCrashError):
                _mutant_resolve_first_flow(dirs)

        alpha = project_alpha(dirs, alias=alias, self_id=recv_id, now=clock.now)
        rec = receiver_startup_recover(dirs, alias=alias, self_id=recv_id, now=clock.tick(1.0))
        # Recovery CANNOT escape lease-less Hold because pending/ & held/ are both empty (L3 / S5 failure)
        with pytest.raises(AssertionError, match="L3/S5 permanent Hold"):
            assert not (
                rec["final_alpha"]["disk_state"] == "Hold"
                and not alpha["pending_control_ids"]
                and not alpha["held_control_ids"]
            ), "L3/S5 permanent Hold detected after premature resolve_control"


@uses_console_adapter
def test_mutation_m6_duplicate_reknock_detected_by_f4_s4_knock_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutation 6: Re-knocking twice (or knocking skipped targets) violates F4/S4 knock invariant."""
    with isolated_sandbox(monkeypatch) as dirs:
        alias = "m6-idle"
        tid = make_uuid_for_tag(78)
        clock = DeterministicClock()
        (dirs.presence / f"{tid}.lock").write_text("", encoding="utf-8")
        (dirs.states / f"{alias}.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "alias": alias,
                    "state": "Idle",
                    "updated_at": clock.now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    "lease_ttl_sec": None,
                    "resume_to": None,
                }
            ),
            encoding="utf-8",
        )
        wake_rec = WakeRecorder(dirs, alias_for_id={tid: alias}, outcome_fn=lambda *_: False, clock=clock)
        wake_rec.install(monkeypatch)

        orig_reknock = run_op.reknock_if_idle

        def _mutant_double_reknock(failed: Any, *, states: Any, adapter: Any, wait_sec: float = 0.0) -> list[dict[str, Any]]:
            _ = orig_reknock(failed, states=states, adapter=adapter, wait_sec=wait_sec)
            return orig_reknock(failed, states=states, adapter=adapter, wait_sec=0.0)  # Duplicate 2nd reknock!

        monkeypatch.setattr(run_op, "reknock_if_idle", _mutant_double_reknock)

        run_op.run_send(
            {
                "action": "send",
                "sender": "m6-sender",
                "targets": [{"alias": alias, "target_id": tid, "content": "knock twice bug"}],
            },
            state_dir=dirs.states,
            reknock_wait_sec=0.0,
        )
        with pytest.raises(AssertionError, match="F4/S4 violation"):
            assert wake_rec.attempts_by_id[tid] <= 2, (
                f"F4/S4 violation: expected <=2 wake attempts, got {wake_rec.attempts_by_id[tid]}"
            )


def test_mutation_m7_quarantine_ack_first_detected_by_s5_evidence_loss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutation 7: Acking before writing `dead_letter` drops evidence on crash (S5)."""
    recv_id = make_uuid_for_tag(79)
    msg_id = "msg-m7-001"
    clock = DeterministicClock()

    def _mutant_ack_first_quarantine(self_id: str, mid: str, reason: str, *, brain_dir: Path, now: Any = None) -> dict[str, str]:
        ack_messages(self_id, [mid], brain_dir=brain_dir)  # Acked BEFORE dead_letter write!
        dl_dir = brain_dir / self_id / ".system_generated" / "messages" / DEAD_LETTER_DIRNAME
        dl_dir.mkdir(parents=True, exist_ok=True)
        dl_file = dl_dir / f"{mid}.json"
        tmp = dl_dir / f".{mid}.tmp"
        tmp.write_text(json.dumps({"id": mid, "reason": reason, "quarantined_at": clock.now.isoformat()}), encoding="utf-8")
        os.replace(tmp, dl_file)
        return {"message_id": mid, "reason": reason}

    monkeypatch.setattr(mailbox_ops_mod, "quarantine_message", _mutant_ack_first_quarantine)

    def _run(dirs: Any) -> None:
        msg_dir = dirs.brain / recv_id / ".system_generated" / "messages"
        (msg_dir / "undelivered").mkdir(parents=True, exist_ok=True)
        (msg_dir / f"{msg_id}.json").write_text(json.dumps({"id": msg_id}), encoding="utf-8")
        (msg_dir / "undelivered" / msg_id).write_text("", encoding="utf-8")
        mailbox_ops_mod.quarantine_message(recv_id, msg_id, "unknown_sender", brain_dir=dirs.brain)

    events = _collect_discovery_events(monkeypatch, _run)
    ack_ev = next(e for e in events if e["op"] == "unlink" and e["name"] == msg_id)

    with isolated_sandbox(monkeypatch) as dirs:
        uuids = DeterministicUUIDs()
        monkeypatch.setattr(uuid, "uuid4", uuids.next_uuid)
        hook = IOTraceAndFaultHook(
            dirs, fault_spec=FaultSpec(target_seq=ack_ev["seq"], when="after", fault="crash")
        )
        with hook.installed(monkeypatch):
            with pytest.raises(SimulatedCrashError):
                _run(dirs)

        msg_dir = dirs.brain / recv_id / ".system_generated" / "messages"
        has_marker = (msg_dir / "undelivered" / msg_id).exists()
        has_dl = (msg_dir / DEAD_LETTER_DIRNAME / f"{msg_id}.json").exists()
        with pytest.raises(AssertionError, match="S5 violation: marker acked before dead_letter"):
            assert has_marker or has_dl, "S5 violation: marker acked before dead_letter evidence persisted"


def test_mutation_m8_forbid_direct_t6b_bypass_detected_by_s3_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutation 8: Allowing external `Idle -> Elaboration` bypasses T6b confinement (S3)."""
    mutated = ALLOWED_TRANSITIONS | {("Idle", "Elaboration")}
    monkeypatch.setattr(state_file_mod, "ALLOWED_TRANSITIONS", mutated)

    with isolated_sandbox(monkeypatch) as dirs:
        alias = "m8-bypass"
        self_id = make_uuid_for_tag(80)
        clock = DeterministicClock()
        publish_transition(alias, self_id, "Idle", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.now)
        with pytest.raises(AssertionError, match="S3 violation"):
            try:
                publish_transition(alias, self_id, "Elaboration", state_dir=dirs.states, registry_dir=dirs.registry, now=clock.now)
            except StateProtocolError:
                return
            raise AssertionError("S3 violation: external caller bypassed T6b restriction on Idle -> Elaboration")


def test_mutation_m9_hold_lease_expiry_detected_by_no_lease_invariant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutation 9 (hold-expiry): Letting Hold expire after elapsed time breaks NO_LEASE / fail-closed Hold."""
    orig_parse = state_file_mod._parse_and_classify

    def _mutant_expiring_hold(
        alias: str, *, state_dir: Path, now: datetime
    ) -> tuple[str, Any, Any]:
        kind, age_sec, record = orig_parse(alias, state_dir=state_dir, now=now)
        if kind == "hold" and age_sec is not None and age_sec >= 60:
            return ("expired", age_sec, None)  # Mutant erroneously expires Hold!
        return (kind, age_sec, record)

    monkeypatch.setattr(state_file_mod, "_parse_and_classify", _mutant_expiring_hold)

    with isolated_sandbox(monkeypatch) as dirs:
        alias = "m9-hold"
        self_id = make_uuid_for_tag(81)
        clock = DeterministicClock()
        _fast_seed_state(dirs, alias, self_id, "Run", now=clock.now)
        publish_transition(
            alias,
            self_id,
            "Hold",
            state_dir=dirs.states,
            registry_dir=dirs.registry,
            resume_to="Run",
            now=clock.now,
        )
        with pytest.raises(AssertionError, match="hold-expiry / S3 violation"):
            assert_hold_never_expires(
                dirs,
                alias=alias,
                self_id=self_id,
                base_now=clock.now,
                elapsed_seconds=(700, 86400),
            )


def test_mutation_m10_quarantine_swallows_dl_oserror_and_acks_detected_by_s5(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutation 10 (dead-letter-oserror): Swallowing dead_letter OSError and acking loses evidence while clearing unread."""
    recv_id = make_uuid_for_tag(82)
    msg_id = "msg-m10-001"
    clock = DeterministicClock()

    def _mutant_swallow_dl_oserror_quarantine(
        self_id: str,
        mid: str,
        reason: str,
        *,
        brain_dir: Path,
        now: Any = None,
    ) -> dict[str, str]:
        msg_dir = brain_dir / self_id / ".system_generated" / "messages"
        dl_dir = msg_dir / DEAD_LETTER_DIRNAME
        dl_file = dl_dir / f"{mid}.json"
        dl_dir.mkdir(parents=True, exist_ok=True)
        tmp = dl_dir / f".{mid}.tmp"
        try:
            tmp.write_text(
                json.dumps({"id": mid, "reason": reason, "quarantined_at": clock.now.isoformat()}),
                encoding="utf-8",
            )
            os.replace(tmp, dl_file)
        except OSError:
            pass  # Mutant swallows dead_letter write OSError and forces ack anyway!
        ack_messages(self_id, [mid], brain_dir=brain_dir)
        return {"message_id": mid, "reason": reason}

    monkeypatch.setattr(mailbox_ops_mod, "quarantine_message", _mutant_swallow_dl_oserror_quarantine)

    def _run(dirs: Any) -> None:
        msg_dir = dirs.brain / recv_id / ".system_generated" / "messages"
        (msg_dir / "undelivered").mkdir(parents=True, exist_ok=True)
        (msg_dir / "read.json").write_text(json.dumps({"prior": True}), encoding="utf-8")
        (msg_dir / f"{msg_id}.json").write_text(json.dumps({"id": msg_id}), encoding="utf-8")
        (msg_dir / "undelivered" / msg_id).write_text("", encoding="utf-8")
        mailbox_ops_mod.quarantine_message(recv_id, msg_id, "unknown_sender", brain_dir=dirs.brain)

    events = _collect_discovery_events(monkeypatch, _run)
    dl_rep = next(e for e in events if e["kind"] == "dl_pub" and e["op"] == "replace")

    with isolated_sandbox(monkeypatch) as dirs:
        uuids = DeterministicUUIDs()
        monkeypatch.setattr(uuid, "uuid4", uuids.next_uuid)
        hook = IOTraceAndFaultHook(
            dirs, fault_spec=FaultSpec(target_seq=dl_rep["seq"], when="before", fault="oserror")
        )
        with hook.installed(monkeypatch):
            # Mutant fails to raise OSError and silently clears unread without persisting dead_letter!
            with pytest.raises(AssertionError, match="dead-letter-oserror / S5 violation"):
                assert_quarantine_fail_closed_on_dl_oserror(
                    dirs,
                    recv_id=recv_id,
                    msg_id=msg_id,
                    quarantine_fn=lambda: _run(dirs),
                    expected_read_map={"prior": True},
                )
