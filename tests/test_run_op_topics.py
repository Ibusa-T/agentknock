# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""E2E, contract, and M19/M23 mutant-killer tests for `run_op.py` `start` / `reply`."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any, Iterator
import uuid

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests._platform import uses_console_adapter
import run_op  # noqa: E402
from wakebit._contract import AGY_BASE_SUBDIR, REGISTRY_DIRNAME  # noqa: E402
from wakebit.adapters import agy as agy_mod  # noqa: E402
from wakebit.core.mailbox import Mailbox  # noqa: E402
from wakebit.topics import TURN_LIMIT_NOTICE_TEXT  # noqa: E402


@pytest.fixture
def short_tmp() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="ak_r3_") as td:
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
    wake_locale: str = "ja",
    output_locale: str = "ja",
) -> tuple[int, dict[str, object]]:
    payload_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    rc = run_op.main(
        [
            "--payload",
            str(payload_path),
            "--wake-locale",
            wake_locale,
            "--output-locale",
            output_locale,
        ]
    )
    out = json.loads(capsys.readouterr().out.strip())
    return rc, out


@uses_console_adapter
def test_run_op_start_reply_e2e_limit_and_fixed_error_messages(
    short_tmp: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dirs = _setup_sandbox(short_tmp, monkeypatch)
    woken = _install_fake_wake(monkeypatch)
    mailbox = Mailbox(root_dir=dirs["brain"])

    alice_id = str(uuid.uuid4())
    bob_id = str(uuid.uuid4())
    (dirs["presence"] / f"{alice_id}.lock").write_text("", encoding="utf-8")
    (dirs["presence"] / f"{bob_id}.lock").write_text("", encoding="utf-8")
    payload_file = short_tmp / "payload.json"

    # 1. `start` with max_turns=2 (Alice -> Bob)
    rc0, res0 = _run_cli(
        payload_file,
        {
            "action": "start",
            "sender": "alice",
            "targets": [
                {
                    "alias": "bob",
                    "target_id": bob_id,
                    "role": "Worker",
                    "wake": True,
                    "max_turns": 2,
                    "content": "begin task",
                }
            ],
        },
        capsys,
    )
    assert rc0 == 0
    assert res0["ok"] is True and res0["action"] == "start"
    r0 = res0["results"][0]
    assert set(r0.keys()) >= {
        "alias",
        "target_id",
        "msg_id",
        "woke",
        "wake_detail",
        "topic",
        "turn",
        "max_turns",
    }
    assert r0["woke"] is True
    assert woken == [bob_id]
    assert r0["turn"] == 0 and r0["max_turns"] == 2
    topic_short = r0["topic"]
    msg0 = mailbox.read_message(bob_id, r0["msg_id"])
    assert msg0 is not None
    assert msg0["content"].startswith(
        f"[topic={topic_short} turn=0/2 id={r0['msg_id']}]\n"
    )

    # 2. `reply` turn 1 (Bob -> Alice) with explicit topic
    rc1, res1 = _run_cli(
        payload_file,
        {
            "action": "reply",
            "sender": "bob",
            "targets": [
                {
                    "alias": "alice",
                    "target_id": alice_id,
                    "wake": True,
                    "topic": topic_short,
                    "content": "step 1",
                }
            ],
        },
        capsys,
    )
    assert rc1 == 0
    r1 = res1["results"][0]
    assert r1["topic"] == topic_short and r1["turn"] == 1 and r1["max_turns"] == 2
    assert r1["woke"] is True

    # 3. `reply` turn 2 (Alice -> Bob) with `in_reply_to`
    rc2, res2 = _run_cli(
        payload_file,
        {
            "action": "reply",
            "sender": "alice",
            "targets": [
                {
                    "alias": "bob",
                    "target_id": bob_id,
                    "wake": True,
                    "in_reply_to": r1["msg_id"],
                    "content": "step 2",
                }
            ],
        },
        capsys,
    )
    assert rc2 == 0
    r2 = res2["results"][0]
    assert r2["turn"] == 2 and r2["max_turns"] == 2

    # 4. `reply` turn 3 (> 2) -> TurnLimitReached with literal Japanese refusal text (M23)
    rc3, err3 = _run_cli(
        payload_file,
        {
            "action": "reply",
            "sender": "bob",
            "targets": [
                {
                    "alias": "alice",
                    "target_id": alice_id,
                    "wake": True,
                    "topic": topic_short,
                    "content": "step 3 over limit",
                }
            ],
        },
        capsys,
        output_locale="ja",
    )
    assert rc3 == 1
    assert err3["ok"] is False and err3["action"] == "reply"
    assert err3["error_type"] == "TurnLimitReached"
    expected_ja_turn_limit = (
        "[wakebit] ターン上限に達したため、この返信は送られませんでした。"
        "この話し合いは終了です。同じ内容を、start で新しい話題にして送り直したり、"
        "send や別の宛先・別の経路で送ったりしないでください。"
        "依頼者(または上位のエージェント)に、ここまでの結果と、"
        "上限に達したことを報告して、返事を待ってください。"
    )
    assert err3["message"] == expected_ja_turn_limit
    assert len(woken) == 3

    alice_msgs_dir = mailbox.get_messages_dir(alice_id)
    notice_msgs = [
        json.loads(p.read_text(encoding="utf-8"))
        for p in alice_msgs_dir.glob("*.json")
        if p.name != "read.json"
        and json.loads(p.read_text(encoding="utf-8")).get("chain", {}).get("notice") is True
    ]
    assert len(notice_msgs) == 1
    assert notice_msgs[0]["content"] == TURN_LIMIT_NOTICE_TEXT

    # 5. Reply to notice -> ReplyToNotice (en)
    rc_n, err_n = _run_cli(
        payload_file,
        {
            "action": "reply",
            "sender": "alice",
            "targets": [
                {
                    "alias": "bob",
                    "target_id": bob_id,
                    "in_reply_to": notice_msgs[0]["id"],
                    "content": "reply to notice",
                }
            ],
        },
        capsys,
        output_locale="en",
    )
    assert rc_n == 1
    assert err_n["error_type"] == "ReplyToNotice"
    assert "This topic is closed (a turn-limit notice cannot be replied to)." in err_n["message"]

    # 6. Reply to closed topic -> TopicClosed (ja)
    rc_c, err_c = _run_cli(
        payload_file,
        {
            "action": "reply",
            "sender": "bob",
            "targets": [
                {
                    "alias": "alice",
                    "target_id": alice_id,
                    "topic": topic_short,
                    "content": "after close",
                }
            ],
        },
        capsys,
        output_locale="ja",
    )
    assert rc_c == 1
    assert err_c["error_type"] == "TopicClosed"
    assert "この話題は、ターン上限に達して閉じています" in err_c["message"]

    # 7. Unknown topic -> TopicNotFound (ja)
    rc_nf, err_nf = _run_cli(
        payload_file,
        {
            "action": "reply",
            "sender": "bob",
            "targets": [
                {
                    "alias": "alice",
                    "target_id": alice_id,
                    "topic": "missing8",
                    "content": "unknown",
                }
            ],
        },
        capsys,
        output_locale="ja",
    )
    assert rc_nf == 1
    assert err_nf["error_type"] == "TopicNotFound"
    assert "返信先の話題が見つかりません" in err_nf["message"]

    # 8. Ambiguous short topic -> TopicAmbiguous (en)
    for idx in range(2):
        mid = str(uuid.uuid4())
        mailbox.post(
            bob_id,
            f"[topic=dup00001 turn=0/5 id={mid}]\nseed {idx}",
            sender="alice",
            message_id=mid,
            chain={"topic": mid, "short": "dup00001", "parent": None, "turn": 0, "max_turns": 5},
        )
    rc_amb, err_amb = _run_cli(
        payload_file,
        {
            "action": "reply",
            "sender": "bob",
            "targets": [
                {
                    "alias": "alice",
                    "target_id": alice_id,
                    "topic": "dup00001",
                    "content": "which one",
                }
            ],
        },
        capsys,
        output_locale="en",
    )
    assert rc_amb == 1
    assert err_amb["error_type"] == "TopicAmbiguous"
    assert "Multiple topics share the same short ID" in err_amb["message"]


def test_run_op_start_omitted_max_turns_defaults_to_50_m19(
    short_tmp: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M19: `run_start` without `max_turns` defaults to 50."""
    dirs = _setup_sandbox(short_tmp, monkeypatch)
    _install_fake_wake(monkeypatch)
    bob_id = str(uuid.uuid4())
    (dirs["presence"] / f"{bob_id}.lock").write_text("", encoding="utf-8")

    res = run_op.run_start(
        {
            "action": "start",
            "sender": "alice",
            "targets": [{"alias": "bob", "target_id": bob_id, "content": "default 50"}],
        }
    )
    row = res["results"][0]
    assert row["turn"] == 0 and row["max_turns"] == 50
    msg = Mailbox(root_dir=dirs["brain"]).read_message(bob_id, row["msg_id"])
    assert msg is not None
    assert msg["content"].splitlines()[0] == f"[topic={row['topic']} turn=0/50 id={row['msg_id']}]"


def test_run_op_start_reply_rejects_multiple_targets_with_valueerror(
    short_tmp: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dirs = _setup_sandbox(short_tmp, monkeypatch)
    _install_fake_wake(monkeypatch)
    payload_file = short_tmp / "multi.json"

    for action in ("start", "reply"):
        with pytest.raises(ValueError):
            fn = run_op.run_start if action == "start" else run_op.run_reply
            fn(
                {
                    "action": action,
                    "sender": "alice",
                    "targets": [
                        {"alias": "b1", "target_id": str(uuid.uuid4()), "content": "one"},
                        {"alias": "b2", "target_id": str(uuid.uuid4()), "content": "two"},
                    ],
                }
            )
        rc, err = _run_cli(
            payload_file,
            {
                "action": action,
                "sender": "alice",
                "targets": [
                    {"alias": "b1", "target_id": str(uuid.uuid4()), "content": "one"},
                    {"alias": "b2", "target_id": str(uuid.uuid4()), "content": "two"},
                ],
            },
            capsys,
        )
        assert rc == 1
        assert err["ok"] is False and err["error_type"] == "ValueError"
        assert "message" in err

    with pytest.raises(ValueError):
        run_op.run_start({"action": "start", "sender": "alice", "targets": []})
    assert list(dirs["brain"].glob("*")) == []


def _mark_claude(dirs: dict[str, Path]) -> str:
    tid = str(uuid.uuid4())
    path = dirs["registry"].parent / "claude_ids.json"
    path.write_text(json.dumps([tid]), encoding="utf-8")
    return tid


def test_run_op_start_reply_non_locked_target_skips_wake(
    short_tmp: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dirs = _setup_sandbox(short_tmp, monkeypatch)
    woken = _install_fake_wake(monkeypatch)
    mailbox = Mailbox(root_dir=dirs["brain"])
    mailbox_only_tid = _mark_claude(dirs)

    res_start = run_op.run_start(
        {
            "action": "start",
            "sender": "alice",
            "targets": [
                {
                    "alias": "mailbox-peer",
                    "target_id": mailbox_only_tid,
                    "wake": True,
                    "max_turns": 6,
                    "content": "hello mailbox peer",
                }
            ],
        }
    )
    row = res_start["results"][0]
    assert row["woke"] is False
    assert row["wake_detail"] == "skipped_claude_mailbox_only"
    assert row["turn"] == 0 and row["max_turns"] == 6
    assert woken == []
    assert mailbox.read_message(mailbox_only_tid, row["msg_id"]) is not None

    alice_tid = str(uuid.uuid4())
    (dirs["presence"] / f"{alice_tid}.lock").write_text("", encoding="utf-8")
    run_op.run_start(
        {
            "action": "start",
            "sender": "mailbox-peer",
            "targets": [
                {"alias": "alice", "target_id": alice_tid, "wake": False, "max_turns": 6, "content": "seed"}
            ],
        }
    )
    res_reply = run_op.run_reply(
        {
            "action": "reply",
            "sender": "alice",
            "targets": [
                {
                    "alias": "custom-mailbox-peer",
                    "target_id": str(uuid.uuid4()),
                    "is_claude": True,
                    "wake": True,
                    "content": "reply without wake",
                }
            ],
        }
    )
    assert res_reply["results"][0]["woke"] is False
    assert res_reply["results"][0]["wake_detail"] == "skipped_claude_mailbox_only"
    assert woken == []


@uses_console_adapter
def test_run_op_cli_subprocess_start_and_legacy_send_ack_unchanged(
    short_tmp: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dirs = _setup_sandbox(short_tmp, monkeypatch)
    mailbox_only_tid = _mark_claude(dirs)

    payload_path = short_tmp / "cli_start.json"
    payload_path.write_text(
        json.dumps(
            {
                "action": "start",
                "sender": "text-peer",
                "targets": [
                    {
                        "alias": "mailbox-leader",
                        "target_id": mailbox_only_tid,
                        "is_claude": True,
                        "wake": False,
                        "max_turns": 8,
                        "content": "cli subprocess test",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["USERPROFILE"] = str(dirs["home"])
    env["HOME"] = str(dirs["home"])
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "run_op.py"),
            "--payload",
            str(payload_path),
            "--wake-locale",
            "ja",
            "--output-locale",
            "ja",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    cli_out = json.loads(proc.stdout.strip())
    assert cli_out["ok"] is True and cli_out["action"] == "start"
    cli_row = cli_out["results"][0]
    assert cli_row["turn"] == 0 and cli_row["max_turns"] == 8 and len(cli_row["topic"]) == 8

    _install_fake_wake(monkeypatch)
    alice_tid = str(uuid.uuid4())
    (dirs["presence"] / f"{alice_tid}.lock").write_text("", encoding="utf-8")
    send_out = run_op.run_send(
        {
            "action": "send",
            "sender": "tester",
            "targets": [{"alias": "alice", "target_id": alice_tid, "content": "plain send"}],
        }
    )
    assert send_out["ok"] is True and send_out["action"] == "send"
    send_row = send_out["results"][0]
    assert set(send_row.keys()) == {"alias", "target_id", "msg_id", "woke", "wake_detail"}
    stored = Mailbox(root_dir=dirs["brain"]).read_message(alice_tid, send_row["msg_id"])
    assert stored is not None
    assert stored["content"] == "plain send"
    assert "chain" not in stored

    ack_out = run_op.run_ack(
        {"action": "ack", "self_id": alice_tid, "message_ids": [send_row["msg_id"]]}
    )
    assert ack_out == {"ok": True, "action": "ack", "acked": [send_row["msg_id"]]}


_EXPECTED_REPLY_MAX_TURNS_REJECTED_JA = (
    "[wakebit] reply では max_turns を指定できません。"
    "ターン上限は、話し合いを始めた start で決まり、返信は親から引き継ぎます。"
    "この返信は送られませんでした。max_turns を外して、reply をやり直してください。"
)
_EXPECTED_REPLY_MAX_TURNS_REJECTED_EN = (
    "[wakebit] reply does not accept max_turns: the turn limit is set by start "
    "and inherited by every reply. This reply was NOT sent. "
    "Remove max_turns and call reply again."
)


def test_run_op_r_t1_reply_rejects_max_turns_with_exact_fixed_messages(
    short_tmp: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """R-T1: `reply` with `max_turns` returns exact localized ValueError in ja and en."""
    _setup_sandbox(short_tmp, monkeypatch)
    _install_fake_wake(monkeypatch)
    payload_path = short_tmp / "payload.json"

    alice_tid = str(uuid.uuid4())
    bob_tid = str(uuid.uuid4())

    rc_start, res_start = _run_cli(
        payload_path,
        {
            "action": "start",
            "sender": alice_tid,
            "targets": [
                {
                    "alias": "bob",
                    "target_id": bob_tid,
                    "is_claude": True,
                    "wake": False,
                    "max_turns": 6,
                    "content": "seed conversation",
                }
            ],
        },
        capsys,
    )
    assert rc_start == 0 and res_start["ok"] is True

    for locale, expected_msg in (
        ("ja", _EXPECTED_REPLY_MAX_TURNS_REJECTED_JA),
        ("en", _EXPECTED_REPLY_MAX_TURNS_REJECTED_EN),
    ):
        rc_rej, res_rej = _run_cli(
            payload_path,
            {
                "action": "reply",
                "sender": bob_tid,
                "targets": [
                    {
                        "alias": "alice",
                        "target_id": alice_tid,
                        "is_claude": True,
                        "wake": False,
                        "max_turns": 3,
                        "content": "should be rejected",
                    }
                ],
            },
            capsys,
            output_locale=locale,
        )
        assert rc_rej != 0
        assert res_rej["ok"] is False
        assert res_rej["error_type"] == "ValueError"
        assert res_rej["message"] == expected_msg


@pytest.mark.parametrize("bad_max_turns", [None, 0, False, ""])
def test_run_op_r_t2_reply_rejects_null_and_falsy_max_turns(
    short_tmp: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_max_turns: Any,
) -> None:
    """R-T2: Presence of `max_turns` key on `reply` is rejected even when null or falsy."""
    _setup_sandbox(short_tmp, monkeypatch)
    _install_fake_wake(monkeypatch)
    payload_path = short_tmp / "payload.json"

    rc, res = _run_cli(
        payload_path,
        {
            "action": "reply",
            "sender": str(uuid.uuid4()),
            "targets": [
                {
                    "alias": "unregistered-peer",
                    "target_id": str(uuid.uuid4()),
                    "max_turns": bad_max_turns,
                    "content": "reject key regardless of value",
                }
            ],
        },
        capsys,
        output_locale="en",
    )
    assert rc != 0
    assert res["ok"] is False
    assert res["error_type"] == "ValueError"
    assert res["message"] == _EXPECTED_REPLY_MAX_TURNS_REJECTED_EN


def test_run_op_r_t3_reply_max_turns_reject_has_no_side_effects(
    short_tmp: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """R-T3: Rejecting `reply` with `max_turns` writes nothing to registry or target inbox."""
    dirs = _setup_sandbox(short_tmp, monkeypatch)
    _install_fake_wake(monkeypatch)
    payload_path = short_tmp / "payload.json"

    # 1. Fresh unregistered target alias: must not be registered or get a brain dir
    fresh_tid = str(uuid.uuid4())
    before_reg = sorted(p.relative_to(dirs["registry"]) for p in dirs["registry"].rglob("*"))
    before_brain = sorted(p.relative_to(dirs["brain"]) for p in dirs["brain"].rglob("*"))

    rc_fresh, res_fresh = _run_cli(
        payload_path,
        {
            "action": "reply",
            "sender": str(uuid.uuid4()),
            "targets": [
                {
                    "alias": "fresh-unregistered",
                    "target_id": fresh_tid,
                    "max_turns": 2,
                    "content": "no side effects",
                }
            ],
        },
        capsys,
        output_locale="ja",
    )
    assert rc_fresh != 0 and res_fresh["ok"] is False
    after_reg = sorted(p.relative_to(dirs["registry"]) for p in dirs["registry"].rglob("*"))
    after_brain = sorted(p.relative_to(dirs["brain"]) for p in dirs["brain"].rglob("*"))
    assert after_reg == before_reg
    assert after_brain == before_brain
    assert not (dirs["brain"] / fresh_tid).exists()

    # 2. Existing conversation: rejected reply must add zero messages to peer inbox
    alice_tid = str(uuid.uuid4())
    bob_tid = str(uuid.uuid4())
    rc_s, res_s = _run_cli(
        payload_path,
        {
            "action": "start",
            "sender": alice_tid,
            "targets": [
                {
                    "alias": "bob",
                    "target_id": bob_tid,
                    "is_claude": True,
                    "wake": False,
                    "max_turns": 5,
                    "content": "seed",
                }
            ],
        },
        capsys,
    )
    assert rc_s == 0 and res_s["ok"] is True
    _run_cli(
        payload_path,
        {
            "action": "start",
            "sender": str(uuid.uuid4()),
            "targets": [
                {
                    "alias": "alice",
                    "target_id": alice_tid,
                    "is_claude": True,
                    "wake": False,
                    "max_turns": 5,
                    "content": "alice seed",
                }
            ],
        },
        capsys,
    )
    alice_msgs_dir = Mailbox(root_dir=dirs["brain"]).get_messages_dir(alice_tid)
    before_alice_files = sorted(p.name for p in alice_msgs_dir.glob("*.json"))

    rc_r, res_r = _run_cli(
        payload_path,
        {
            "action": "reply",
            "sender": bob_tid,
            "targets": [
                {
                    "alias": "alice",
                    "target_id": alice_tid,
                    "is_claude": True,
                    "wake": False,
                    "max_turns": 4,
                    "content": "blocked reply",
                }
            ],
        },
        capsys,
    )
    assert rc_r != 0 and res_r["ok"] is False
    after_alice_files = sorted(p.name for p in alice_msgs_dir.glob("*.json"))
    assert after_alice_files == before_alice_files


def test_run_op_r_t4_start_with_and_reply_without_max_turns_succeed(
    short_tmp: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """R-T4: Regression — `start` accepts `max_turns` and `reply` without `max_turns` succeeds."""
    _setup_sandbox(short_tmp, monkeypatch)
    _install_fake_wake(monkeypatch)
    payload_path = short_tmp / "payload.json"

    alice_tid = str(uuid.uuid4())
    bob_tid = str(uuid.uuid4())
    rc_s, res_s = _run_cli(
        payload_path,
        {
            "action": "start",
            "sender": alice_tid,
            "targets": [
                {
                    "alias": "bob",
                    "target_id": bob_tid,
                    "is_claude": True,
                    "wake": False,
                    "max_turns": 4,
                    "content": "start with explicit limit",
                }
            ],
        },
        capsys,
    )
    assert rc_s == 0 and res_s["ok"] is True
    assert res_s["results"][0]["max_turns"] == 4

    rc_r, res_r = _run_cli(
        payload_path,
        {
            "action": "reply",
            "sender": bob_tid,
            "targets": [
                {
                    "alias": "alice",
                    "target_id": alice_tid,
                    "is_claude": True,
                    "wake": False,
                    "topic": res_s["results"][0]["topic"],
                    "content": "reply without max_turns",
                }
            ],
        },
        capsys,
    )
    assert rc_r == 0 and res_r["ok"] is True
    assert res_r["results"][0]["turn"] == 1
    assert res_r["results"][0]["max_turns"] == 4
