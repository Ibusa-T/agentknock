# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stage 2 tests for agentknock state protocol (`quarantine` & ack golden)."""
from __future__ import annotations

import ast
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import run_op  # noqa: E402
from agentknock._contract import AGY_BASE_SUBDIR, DEAD_LETTER_DIRNAME  # noqa: E402
from agentknock.adapters import agy as agy_mod  # noqa: E402
from agentknock.core import mailbox as mailbox_mod  # noqa: E402
from agentknock.core.mailbox_ops import (  # noqa: E402
    QUARANTINE_REASONS,
    ack_messages,
    count_unread,
    quarantine_message,
)


@pytest.fixture()
def stage2_dirs() -> Any:
    with tempfile.TemporaryDirectory(prefix="ak2_") as td:
        root = Path(td)
        fake_home = root / "h"
        base = fake_home / AGY_BASE_SUBDIR
        brain = base / "brain"
        presence = base / "presence"
        registry = base / "registry"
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


def test_golden_run_ack_output_and_side_effects_unchanged(
    stage2_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Golden test captured BEFORE Stage 2 edits: run_ack output and side effects remain identical."""
    dirs = stage2_dirs
    monkeypatch.setattr(Path, "home", staticmethod(lambda: dirs["home"]))

    self_id = "11111111-1111-4111-8111-111111111111"
    msg_dir = dirs["brain"] / self_id / ".system_generated" / "messages"
    undelivered = msg_dir / "undelivered"
    undelivered.mkdir(parents=True, exist_ok=True)

    prior_id = "00000000-0000-4000-8000-000000000000"
    m1 = "11111111-2222-4333-8444-555555555551"
    m2 = "11111111-2222-4333-8444-555555555552"
    m3 = "11111111-2222-4333-8444-555555555553"
    keep_unread = "11111111-2222-4333-8444-555555555599"

    read_file = msg_dir / "read.json"
    read_file.write_text(
        json.dumps({prior_id: True}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (undelivered / m1).write_text("", encoding="utf-8")
    (undelivered / m2).write_text("", encoding="utf-8")
    (undelivered / keep_unread).write_text("", encoding="utf-8")

    payload_file = dirs["root"] / "ack_golden.json"
    payload_file.write_text(
        json.dumps(
            {
                "action": "ack",
                "self_id": self_id,
                "message_ids": [m1, m2, m3],
            }
        ),
        encoding="utf-8",
    )

    rc = run_op.main(["--payload", str(payload_file)])
    assert rc == 0

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    out = json.loads(lines[0])
    assert out == {
        "ok": True,
        "action": "ack",
        "acked": [m1, m2, m3],
    }

    assert not (undelivered / m1).exists()
    assert not (undelivered / m2).exists()
    assert (undelivered / keep_unread).is_file()

    saved_read = json.loads(read_file.read_text(encoding="utf-8"))
    assert saved_read == {
        prior_id: True,
        m1: True,
        m2: True,
        m3: True,
    }


# ---------------------------------------------------------------------------
# Stage 2: quarantine action & quarantine_message subroutine tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reason", sorted(QUARANTINE_REASONS))
def test_quarantine_records_metadata_then_acks_and_preserves_original_json(
    stage2_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reason: str,
) -> None:
    dirs = stage2_dirs
    monkeypatch.setattr(Path, "home", staticmethod(lambda: dirs["home"]))
    monkeypatch.setattr(
        agy_mod,
        "_win_console",
        SimpleNamespace(
            _BACKEND="ctypes",
            find_process_by_lock_path=lambda *_a, **_k: None,
            inject_console_input_verified=lambda *_a, **_k: (True, "ok", 0),
        ),
    )

    self_id = "22222222-2222-4222-8222-222222222222"
    msg_id = "msg-unreplyable-001"
    msg_dir = dirs["brain"] / self_id / ".system_generated" / "messages"
    undelivered = msg_dir / "undelivered"
    undelivered.mkdir(parents=True, exist_ok=True)

    # Original message JSON & read.json & marker
    orig_json = msg_dir / f"{msg_id}.json"
    orig_content = json.dumps(
        {
            "id": msg_id,
            "sender": "bad-sender-secret",
            "content": "SENSITIVE BODY MUST NOT COPY",
        }
    )
    orig_json.write_text(orig_content, encoding="utf-8")
    orig_mtime = orig_json.stat().st_mtime_ns
    (undelivered / msg_id).write_text("", encoding="utf-8")
    (msg_dir / "read.json").write_text(
        json.dumps({"existing-msg": True}, indent=2), encoding="utf-8"
    )

    # Track ordering: dead_letter replace MUST occur before read.json replace / marker unlink
    events: list[str] = []
    orig_replace = os.replace

    def _tracking_replace(src: Any, dst: Any) -> None:
        dst_path = Path(dst)
        if dst_path.parent.name == DEAD_LETTER_DIRNAME:
            # At this point undelivered marker MUST still exist
            assert (undelivered / msg_id).exists()
            events.append("record_dead_letter")
        elif dst_path.name == "read.json":
            events.append("update_read_json")
        orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", _tracking_replace)

    payload_file = dirs["root"] / "q_ok.json"
    payload_file.write_text(
        json.dumps(
            {
                "action": "quarantine",
                "self_id": self_id,
                "message_id": msg_id,
                "reason": reason,
            }
        ),
        encoding="utf-8",
    )

    rc = run_op.main(["--payload", str(payload_file)])
    assert rc == 0
    raw_out = capsys.readouterr().out.strip()
    out = json.loads(raw_out)
    assert out == {
        "ok": True,
        "action": "quarantine",
        "message_id": msg_id,
        "reason": reason,
    }
    # No self_id UUID, sender, body, or paths in CLI output
    assert self_id not in raw_out
    assert "bad-sender-secret" not in raw_out
    assert "SENSITIVE BODY" not in raw_out
    assert str(dirs["base"]) not in raw_out

    assert events == ["record_dead_letter", "update_read_json"]

    # Dead letter contains ONLY {id, reason, quarantined_at}
    dl_file = msg_dir / DEAD_LETTER_DIRNAME / f"{msg_id}.json"
    assert dl_file.is_file()
    dl_data = json.loads(dl_file.read_text(encoding="utf-8"))
    assert set(dl_data.keys()) == {"id", "reason", "quarantined_at"}
    assert dl_data["id"] == msg_id
    assert dl_data["reason"] == reason
    parsed_q_at = datetime.fromisoformat(dl_data["quarantined_at"].replace("Z", "+00:00"))
    assert parsed_q_at.tzinfo is not None
    dl_raw = dl_file.read_text(encoding="utf-8")
    assert "bad-sender-secret" not in dl_raw
    assert "SENSITIVE BODY" not in dl_raw

    # Original message JSON was NOT moved or modified
    assert orig_json.is_file()
    assert orig_json.read_text(encoding="utf-8") == orig_content
    assert orig_json.stat().st_mtime_ns == orig_mtime

    # Marker consumed and read.json merged
    assert not (undelivered / msg_id).exists()
    read_data = json.loads((msg_dir / "read.json").read_text(encoding="utf-8"))
    assert read_data == {"existing-msg": True, msg_id: True}

    # doctor dead_letter count matches
    doc = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=dirs["base"],
        brain_dir=dirs["brain"],
        presence_dir=dirs["presence"],
        registry_dir=dirs["registry"],
        state_dir=dirs["states"],
    )
    assert doc["dead_letter"] == {"total": 1, "truncated": False}


def test_quarantine_failure_before_ack_keeps_unread_intact(
    stage2_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dirs = stage2_dirs
    monkeypatch.setattr(Path, "home", staticmethod(lambda: dirs["home"]))

    self_id = "33333333-3333-4333-8333-333333333333"
    msg_id = "msg-fail-record"
    msg_dir = dirs["brain"] / self_id / ".system_generated" / "messages"
    undelivered = msg_dir / "undelivered"
    undelivered.mkdir(parents=True, exist_ok=True)
    marker = undelivered / msg_id
    marker.write_text("", encoding="utf-8")
    read_file = msg_dir / "read.json"
    read_file.write_text(json.dumps({"keep": True}), encoding="utf-8")

    def _fail_dl_replace(src: Any, dst: Any) -> None:
        if Path(dst).parent.name == DEAD_LETTER_DIRNAME:
            raise PermissionError("dead_letter write denied")
        raise AssertionError("ack replace must not be reached when dead_letter write failed")

    monkeypatch.setattr(os, "replace", _fail_dl_replace)

    payload_file = dirs["root"] / "q_fail.json"
    payload_file.write_text(
        json.dumps(
            {
                "action": "quarantine",
                "self_id": self_id,
                "message_id": msg_id,
                "reason": "unknown_sender",
            }
        ),
        encoding="utf-8",
    )
    rc = run_op.main(["--payload", str(payload_file)])
    assert rc == 1
    out = json.loads(capsys.readouterr().out.strip())
    assert out["ok"] is False
    assert out["error_type"] == "PermissionError"

    # Unread marker and read.json remain untouched; no dead_letter file or tmp leftover
    assert marker.is_file()
    assert json.loads(read_file.read_text(encoding="utf-8")) == {"keep": True}
    dl_dir = msg_dir / DEAD_LETTER_DIRNAME
    assert not (dl_dir / f"{msg_id}.json").exists()
    assert not list(dl_dir.glob(".*.tmp"))


def test_quarantine_idempotent_rerun_and_no_legacy_dead_letter_store(
    stage2_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dirs = stage2_dirs
    self_id = "44444444-4444-4444-8444-444444444444"
    msg_id = "msg-idem-001"
    msg_dir = dirs["brain"] / self_id / ".system_generated" / "messages"
    undelivered = msg_dir / "undelivered"
    undelivered.mkdir(parents=True, exist_ok=True)
    orig_json = msg_dir / f"{msg_id}.json"
    orig_json.write_text('{"id":"msg-idem-001"}', encoding="utf-8")
    (undelivered / msg_id).write_text("", encoding="utf-8")

    # Poison FileSystemDeadLetterStore.quarantine to prove it is NOT used
    monkeypatch.setattr(
        mailbox_mod.FileSystemDeadLetterStore,
        "quarantine",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("legacy store used")),
    )

    def _assert_no_symbol_or_import(source_text: str, symbol: str) -> None:
        tree = ast.parse(source_text)
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                assert node.id != symbol
            elif isinstance(node, ast.Attribute):
                assert node.attr != symbol
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    assert symbol not in alias.name.split(".")
                    assert alias.asname != symbol
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    assert symbol not in node.module.split(".")
                for alias in node.names:
                    assert alias.name != symbol
                    assert alias.asname != symbol

    ast_text = (REPO_ROOT / "agentknock" / "core" / "mailbox_ops.py").read_text(encoding="utf-8")
    _assert_no_symbol_or_import(ast_text, "FileSystemDeadLetterStore")

    # Mutation self-check: unused `from ... import FileSystemDeadLetterStore` must fail the AST guard
    for mutant in (
        "from agentknock.core.mailbox import FileSystemDeadLetterStore\n",
        "from agentknock.core.mailbox import FileSystemDeadLetterStore as DLS\n",
        "import FileSystemDeadLetterStore\n",
    ):
        with pytest.raises(AssertionError):
            _assert_no_symbol_or_import(ast_text + "\n" + mutant, "FileSystemDeadLetterStore")

    res1 = quarantine_message(self_id, msg_id, "send_failed", brain_dir=dirs["brain"])
    res2 = quarantine_message(self_id, msg_id, "send_failed", brain_dir=dirs["brain"])
    assert res1 == res2 == {"message_id": msg_id, "reason": "send_failed"}

    dl_files = list((msg_dir / DEAD_LETTER_DIRNAME).glob("*.json"))
    assert len(dl_files) == 1
    assert dl_files[0].name == f"{msg_id}.json"
    assert orig_json.is_file()
    assert not (undelivered / msg_id).exists()
    assert json.loads((msg_dir / "read.json").read_text(encoding="utf-8")) == {msg_id: True}


def test_quarantine_validation_and_p2_path_safety(
    stage2_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dirs = stage2_dirs
    monkeypatch.setattr(Path, "home", staticmethod(lambda: dirs["home"]))
    self_id = "55555555-5555-4555-8555-555555555555"

    # Invalid reasons
    for bad_reason in ("other_reason", "", "dropped", 123, None):
        p_bad = dirs["root"] / "bad_reason.json"
        p_bad.write_text(
            json.dumps(
                {
                    "action": "quarantine",
                    "self_id": self_id,
                    "message_id": "msg-valid-1",
                    "reason": bad_reason,
                }
            ),
            encoding="utf-8",
        )
        assert run_op.main(["--payload", str(p_bad)]) == 1
        out = json.loads(capsys.readouterr().out.strip())
        assert out["ok"] is False
        assert out["error_type"] == "ValueError"

    # P2 unsafe IDs
    for bad_self, bad_msg in [
        ("../escape", "msg-1"),
        (self_id, "../escape"),
        (self_id, "bad.msg"),
        (self_id, "a/b"),
        ("", "msg-1"),
    ]:
        with pytest.raises(ValueError):
            quarantine_message(bad_self, bad_msg, "invalid_sender", brain_dir=dirs["brain"])

    # P2 symlink / reparse point rejection before writing dead_letter or acking
    from agentknock.core import mailbox_ops as mops

    dl_parent = dirs["brain"] / self_id / ".system_generated" / "messages"
    (dl_parent / "undelivered").mkdir(parents=True, exist_ok=True)
    (dl_parent / "undelivered" / "msg-link").write_text("", encoding="utf-8")

    monkeypatch.setattr(
        mops,
        "_is_reparse_or_symlink",
        lambda p: Path(p).name == DEAD_LETTER_DIRNAME,
    )
    with pytest.raises(ValueError, match="symlink or reparse point"):
        quarantine_message(
            self_id, "msg-link", "stop_unverified", brain_dir=dirs["brain"]
        )
    assert (dl_parent / "undelivered" / "msg-link").is_file()
    assert not (dl_parent / "read.json").exists()


def test_fix1_brain_root_link_allowed_mock_and_child_rejected(
    stage2_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deterministic test (always runs): linked brain root is allowed, child links are rejected."""
    from agentknock.core import mailbox_ops as mops

    dirs = stage2_dirs
    self_id = "66666666-6666-4666-8666-666666666661"
    msg_dir = dirs["brain"] / self_id / ".system_generated" / "messages"
    undelivered = msg_dir / "undelivered"
    undelivered.mkdir(parents=True, exist_ok=True)
    (undelivered / "m-u").write_text("", encoding="utf-8")
    (undelivered / "m-a").write_text("", encoding="utf-8")
    (undelivered / "m-q").write_text("", encoding="utf-8")

    # Simulate brain_dir itself being a junction/symlink -> MUST work
    monkeypatch.setattr(mops, "_is_reparse_or_symlink", lambda p: Path(p) == dirs["brain"])
    assert count_unread(self_id, brain_dir=dirs["brain"]) == 3
    assert ack_messages(self_id, ["m-a"], brain_dir=dirs["brain"]) == ["m-a"]
    assert quarantine_message(
        self_id, "m-q", "invalid_sender", brain_dir=dirs["brain"]
    ) == {"message_id": "m-q", "reason": "invalid_sender"}
    assert count_unread(self_id, brain_dir=dirs["brain"]) == 1

    # Simulate child <self_id> directory being a junction/symlink -> MUST be rejected
    monkeypatch.setattr(
        mops, "_is_reparse_or_symlink", lambda p: Path(p) == (dirs["brain"] / self_id)
    )
    with pytest.raises(ValueError, match="symlink or reparse point"):
        count_unread(self_id, brain_dir=dirs["brain"])
    with pytest.raises(ValueError, match="symlink or reparse point"):
        ack_messages(self_id, ["m-u"], brain_dir=dirs["brain"])
    with pytest.raises(ValueError, match="symlink or reparse point"):
        quarantine_message(self_id, "m-u", "invalid_sender", brain_dir=dirs["brain"])


def test_fix1_brain_root_junction_allowed_and_child_link_rejected(
    stage2_dirs: dict[str, Path],
) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows NTFS junction test")

    dirs = stage2_dirs
    real_brain = dirs["root"] / "real_brain"
    real_brain.mkdir(parents=True, exist_ok=True)
    junc_brain = dirs["root"] / "junc_brain"

    res_mk = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junc_brain), str(real_brain)],
        capture_output=True,
        text=True,
    )
    if res_mk.returncode != 0 or not junc_brain.exists():
        pytest.skip(f"Unable to create NTFS junction: {res_mk.stderr.strip()}")

    created_child_juncs: list[Path] = []
    try:
        self_id = "66666666-6666-4666-8666-666666666666"
        msg_dir = real_brain / self_id / ".system_generated" / "messages"
        undelivered = msg_dir / "undelivered"
        undelivered.mkdir(parents=True, exist_ok=True)
        (undelivered / "m-unread").write_text("", encoding="utf-8")
        (undelivered / "m-ack").write_text("", encoding="utf-8")
        (undelivered / "m-quar").write_text("", encoding="utf-8")

        # Brain root as a junction succeeds for count_unread / ack_messages / quarantine_message
        assert count_unread(self_id, brain_dir=junc_brain) == 3
        assert ack_messages(self_id, ["m-ack"], brain_dir=junc_brain) == ["m-ack"]
        assert quarantine_message(
            self_id, "m-quar", "invalid_sender", brain_dir=junc_brain
        ) == {"message_id": "m-quar", "reason": "invalid_sender"}
        assert count_unread(self_id, brain_dir=junc_brain) == 1

        # Child link under brain_dir (<self_id> as junction) MUST still be rejected
        outside_target = dirs["root"] / "outside_target"
        outside_target.mkdir(parents=True, exist_ok=True)
        child_id = "77777777-7777-4777-8777-777777777777"
        child_junc = junc_brain / child_id
        res_child = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(child_junc), str(outside_target)],
            capture_output=True,
            text=True,
        )
        if res_child.returncode == 0 and child_junc.exists():
            created_child_juncs.append(child_junc)
            with pytest.raises(ValueError):
                count_unread(child_id, brain_dir=junc_brain)
            with pytest.raises(ValueError):
                ack_messages(child_id, ["m-1"], brain_dir=junc_brain)
            with pytest.raises(ValueError):
                quarantine_message(child_id, "m-1", "invalid_sender", brain_dir=junc_brain)
    finally:
        for cj in created_child_juncs:
            subprocess.run(["cmd", "/c", "rmdir", str(cj)], capture_output=True)
        subprocess.run(["cmd", "/c", "rmdir", str(junc_brain)], capture_output=True)


def test_fix2_quarantine_idempotency_preserves_first_record_overwrites_corrupt_and_recovers_ack(
    stage2_dirs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import timedelta

    dirs = stage2_dirs
    self_id = "88888888-8888-4888-8888-888888888888"
    msg_dir = dirs["brain"] / self_id / ".system_generated" / "messages"
    undelivered = msg_dir / "undelivered"
    dl_dir = msg_dir / DEAD_LETTER_DIRNAME
    undelivered.mkdir(parents=True, exist_ok=True)

    # A. First record reason & quarantined_at are preserved even if re-run with another reason
    m1 = "msg-first-wins"
    (undelivered / m1).write_text("", encoding="utf-8")
    t0 = datetime(2026, 12, 20, 5, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=10)

    r1 = quarantine_message(self_id, m1, "send_failed", brain_dir=dirs["brain"], now=t0)
    assert r1 == {"message_id": m1, "reason": "send_failed"}
    dl_file_1 = dl_dir / f"{m1}.json"
    first_bytes = dl_file_1.read_bytes()

    r2 = quarantine_message(self_id, m1, "invalid_sender", brain_dir=dirs["brain"], now=t1)
    assert r2 == {"message_id": m1, "reason": "send_failed"}
    assert dl_file_1.read_bytes() == first_bytes

    # B. Corrupt or invalidly shaped dead_letter files ARE overwritten with valid metadata
    for idx, bad_text in enumerate(
        (
            "{corrupt json",
            json.dumps(["not", "a", "dict"]),
            json.dumps({"id": "wrong-id", "reason": "send_failed"}),
            json.dumps({"id": "msg-bad-3", "reason": "unknown_reason"}),
        )
    ):
        mbad = f"msg-bad-{idx}"
        dl_dir.mkdir(parents=True, exist_ok=True)
        (dl_dir / f"{mbad}.json").write_text(bad_text, encoding="utf-8")
        (undelivered / mbad).write_text("", encoding="utf-8")
        res_bad = quarantine_message(
            self_id, mbad, "stop_unverified", brain_dir=dirs["brain"], now=t0
        )
        assert res_bad == {"message_id": mbad, "reason": "stop_unverified"}
        saved = json.loads((dl_dir / f"{mbad}.json").read_text(encoding="utf-8"))
        assert saved["id"] == mbad
        assert saved["reason"] == "stop_unverified"
        assert not (undelivered / mbad).exists()

    # C. Failure in Step 2 (ack) after Step 1 succeeded -> retry skips rewrite and completes ack
    from agentknock.core import mailbox_ops as mops

    m_rec = "msg-recover-ack"
    (undelivered / m_rec).write_text("", encoding="utf-8")
    orig_ack = mops.ack_messages

    def _fail_ack_once(*_a: Any, **_k: Any) -> list[str]:
        raise PermissionError("transient ack error")

    monkeypatch.setattr(mops, "ack_messages", _fail_ack_once)
    with pytest.raises(PermissionError):
        quarantine_message(self_id, m_rec, "unknown_sender", brain_dir=dirs["brain"], now=t0)

    dl_file_rec = dl_dir / f"{m_rec}.json"
    assert dl_file_rec.is_file()
    recorded_bytes = dl_file_rec.read_bytes()
    assert (undelivered / m_rec).is_file()  # ack did not happen
    assert json.loads((msg_dir / "read.json").read_text(encoding="utf-8")).get(m_rec) is None

    # Restore ack_messages and retry with different time & reason -> preserves original record and finishes ack
    monkeypatch.setattr(mops, "ack_messages", orig_ack)
    res_rec = quarantine_message(
        self_id, m_rec, "send_failed", brain_dir=dirs["brain"], now=t1
    )
    assert res_rec == {"message_id": m_rec, "reason": "unknown_sender"}
    assert dl_file_rec.read_bytes() == recorded_bytes
    assert not (undelivered / m_rec).exists()
    assert json.loads((msg_dir / "read.json").read_text(encoding="utf-8")).get(m_rec) is True


