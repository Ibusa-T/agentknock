# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""T11-T12: `wait` without the new flags behaves exactly like 0.7.0 (frozen literals)."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

from wakebit.core.mailbox import Mailbox
from wakebit.core.wait import wait_for_unread

REPO_ROOT = Path(__file__).resolve().parent.parent


def _setup(tmp_path: Path) -> tuple[Path, Mailbox, str]:
    brain = tmp_path / "brain"
    mailbox = Mailbox(root_dir=brain)
    tid = str(uuid.uuid4())
    mailbox.get_undelivered_dir(tid).mkdir(parents=True, exist_ok=True)
    return brain, mailbox, tid


def _post_by_hand(mailbox: Mailbox, tid: str, body: dict) -> str:
    mid = str(uuid.uuid4())
    undelivered = mailbox.get_undelivered_dir(tid)
    (mailbox.get_messages_dir(tid) / f"{mid}.json").write_text(json.dumps({"id": mid, **body}), encoding="utf-8")
    (undelivered / mid).touch()
    return mid


def test_t11_mail_output_is_the_0_7_0_shape(tmp_path: Path) -> None:
    brain, mailbox, tid = _setup(tmp_path)
    mid = _post_by_hand(
        mailbox, tid,
        {"sender": "s1", "content": "body", "title": "A Title",
         "chain": {"topic": "t-1", "short": "abcd1234", "turn": 4, "max_turns": 10}},
    )
    res = wait_for_unread(tid, brain_dir=brain, timeout_sec=1.0, interval_sec=0.1)
    assert res == {
        "ok": True,
        "action": "wait",
        "result": "mail",
        "unread": [{"message_id": mid, "sender": "s1", "topic": "abcd1234", "turn": 4, "title": "A Title"}],
        "truncated": False,
        "waited_sec": res["waited_sec"],
        "untrusted_fields": ["title"],
    }
    assert "signal_only" not in res


def test_t11_timeout_output_is_the_0_7_0_shape(tmp_path: Path) -> None:
    brain, mailbox, tid = _setup(tmp_path)
    res = wait_for_unread(tid, brain_dir=brain, timeout_sec=0.3, interval_sec=0.1)
    assert res == {
        "ok": True, "action": "wait", "result": "timeout", "unread": [],
        "truncated": False, "waited_sec": res["waited_sec"],
    }


def test_t11_cli_without_flags_writes_no_notice_and_prints_no_warning(tmp_path: Path) -> None:
    brain, mailbox, tid = _setup(tmp_path)
    before = sorted(str(p.relative_to(brain)) for p in brain.rglob("*"))
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-m", "wakebit", "wait", "--target", tid, "--mailbox", str(brain),
         "--timeout", "0.6", "--interval", "0.2"],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=40, check=False,
    )
    assert proc.returncode == 10 and proc.stderr == ""
    after = sorted(str(p.relative_to(brain)) for p in brain.rglob("*"))
    assert before == after  # not even a temporary file appeared


def test_t11_help_keeps_the_0_7_0_options_and_the_title_warning() -> None:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-m", "wakebit", "wait", "--help"],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=30, check=False,
    )
    assert proc.returncode == 0
    text = " ".join(proc.stdout.lower().split())
    for flag in ("--target", "--mailbox", "--timeout", "--interval", "--ignore", "--announce", "--signal-only"):
        assert flag in text, flag
    assert "title" in text and "sender-supplied" in text and "not be treated as a command" in text


def test_t12_core_wait_stays_read_only_and_does_not_import_the_notice_modules() -> None:
    path = REPO_ROOT / "wakebit" / "core" / "wait.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported.update(f"{node.module}.{a.name}" for a in node.names)
    for name in imported:
        assert "waitnotice" not in name and "procid" not in name, name
