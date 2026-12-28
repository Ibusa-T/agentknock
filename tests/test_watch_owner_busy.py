# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
`watch` must not give up on a message because a human is slow to answer.

When the agent is asking its owner a question, or the owner is typing, the wake
is withheld on purpose. The agent is alive, so the message has to stay in the
inbox and be tried again, not be moved to dead_letter.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

import pytest

from agentknock.core.mailbox import Mailbox
from agentknock.core.watcher import ResidentWatcher

BUSY = ["not_at_input_prompt", "deferred_user_typing"]


class _ScriptedAdapter:
    """Answers each wake with the next reason; the last one repeats."""

    consumes_marker_on_wake = False

    def __init__(self, *reasons: str) -> None:
        self.reasons = list(reasons)
        self.calls = 0
        self.last_wake_detail = None

    def wake(self, target_id: str) -> bool:
        reason = self.reasons[min(self.calls, len(self.reasons) - 1)]
        self.calls += 1
        self.last_wake_detail = {"reason": reason, "win32_error": 0}
        return reason == "ok"


class _Setup:
    def __init__(self, tmp_path: Path, *reasons: str) -> None:
        self.adapter = _ScriptedAdapter(*reasons)
        self.audit = tmp_path / "audit.jsonl"
        self.watcher = ResidentWatcher(
            mailbox=Mailbox(root_dir=tmp_path / "brain"),
            adapter=self.adapter,
            audit_log_path=self.audit,
            base_backoff_sec=0.0,
            max_backoff_sec=0.0,
            max_attempts=3,
        )
        self.mid, self.marker = self.watcher.mailbox.post(
            str(uuid.uuid4()), "hello", sender="sender-agent"
        )
        self.message = self.marker.parent.parent / f"{self.mid}.json"
        self.dead_letter = self.message.parent / "dead_letter" / f"{self.mid}.json"

    def events(self) -> list[str]:
        if not self.audit.exists():
            return []
        lines = self.audit.read_text(encoding="utf-8").splitlines()
        return [json.loads(line)["event"] for line in lines]

    def run_until(self, condition) -> None:
        self.watcher.start()
        try:
            self.watcher.enqueue(self.marker)
            deadline = time.monotonic() + 5.0
            while not condition() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert condition(), self.events()
        finally:
            self.watcher.stop()


@pytest.mark.parametrize("reason", BUSY)
def test_message_stays_in_the_inbox_while_the_owner_is_busy(tmp_path, reason):
    s = _Setup(tmp_path, reason)
    assert s.watcher.on_undelivered(s.marker) is False
    assert s.marker.exists() and s.message.exists()
    assert not s.dead_letter.exists()
    assert s.events() == ["RETRY", "RETRY", "DEFERRED"]


@pytest.mark.parametrize("reason", BUSY)
def test_watch_wakes_the_agent_once_the_owner_is_done(tmp_path, reason):
    s = _Setup(tmp_path, *[reason] * 6, "ok")
    s.run_until(lambda: "WOKEN" in s.events())
    assert s.adapter.calls == 7
    assert s.marker.exists()
    # A long wait must not fill the audit log.
    assert s.events() == ["RETRY", "RETRY", "DEFERRED", "WOKEN"]


def test_watch_stops_trying_once_the_agent_has_read_the_message(tmp_path):
    s = _Setup(tmp_path, "not_at_input_prompt")

    def read_by_agent() -> bool:
        if "DEFERRED" in s.events():
            s.marker.unlink(missing_ok=True)
        return "CONSUMED" in s.events()

    s.run_until(read_by_agent)
    assert s.events().count("CONSUMED") == 1
    assert "DEAD_LETTER" not in s.events()


def test_an_agent_that_exits_while_waiting_still_gets_every_retry(tmp_path):
    s = _Setup(tmp_path, *["not_at_input_prompt"] * 4, "lock_file_missing")
    s.run_until(lambda: "DEAD_LETTER" in s.events())
    assert s.dead_letter.exists()
    assert s.adapter.calls == 3 + 1 + 3


def test_other_messages_are_delivered_while_one_waits(tmp_path):
    s = _Setup(tmp_path, "not_at_input_prompt")
    busy_target = s.marker.parent.parent.parent.parent.name
    other_target = str(uuid.uuid4())
    woken = []

    def wake(target_id: str) -> bool:
        ok = target_id != busy_target
        s.adapter.last_wake_detail = {"reason": "ok" if ok else BUSY[0], "win32_error": 0}
        if ok:
            woken.append(target_id)
        return ok

    s.adapter.wake = wake
    _, other_marker = s.watcher.mailbox.post(other_target, "hi", sender="sender-agent")

    def other_woken() -> bool:
        if "DEFERRED" in s.events() and not woken:
            s.watcher.enqueue(other_marker)
        return bool(woken)

    s.run_until(other_woken)
    assert not s.dead_letter.exists()


def test_stale_marker_cleanup_keeps_a_waiting_message(tmp_path):
    s = _Setup(tmp_path, "not_at_input_prompt")
    s.watcher.on_undelivered(s.marker)
    old = time.time() - 3600
    os.utime(s.marker, (old, old))
    assert s.watcher.reap_stale_markers(s.marker.parent) == []
    assert s.marker.exists()


def test_a_message_is_no_longer_waiting_once_it_has_been_woken(tmp_path):
    s = _Setup(tmp_path, *["not_at_input_prompt"] * 3, "ok")
    s.watcher.on_undelivered(s.marker)
    assert s.watcher.on_undelivered(s.marker) is True
    old = time.time() - 3600
    os.utime(s.marker, (old, old))
    assert s.watcher.reap_stale_markers(s.marker.parent) == [s.mid]


def test_a_waiting_message_read_between_checks_is_logged_as_consumed(tmp_path):
    s = _Setup(tmp_path, "not_at_input_prompt")
    s.watcher.on_undelivered(s.marker)
    s.marker.unlink()
    assert s.watcher.on_undelivered(s.marker) is True
    assert s.events()[-1] == "CONSUMED"
    assert s.adapter.calls == 3


def test_a_due_message_is_queued_only_once(tmp_path):
    s = _Setup(tmp_path, "not_at_input_prompt")
    s.watcher.on_undelivered(s.marker)
    s.watcher._enqueue_due_messages()
    s.watcher._enqueue_due_messages()
    assert s.watcher._queue.qsize() == 1


@pytest.mark.parametrize("args", [["--help"], ["watch", "--help"], ["watch", "--target", "no-such-agent-alias"]])
def test_command_line_output_survives_a_japanese_code_page(tmp_path, args):
    """Redirected output on Japanese Windows is cp932, which has no emoji or em dash.

    The unknown alias stops `watch` right after its start banner.
    """
    env = {**os.environ, "PYTHONIOENCODING": "cp932", "PYTHONUTF8": "0"}
    env["USERPROFILE"] = env["HOME"] = str(tmp_path)
    proc = subprocess.run(
        [sys.executable, "-m", "agentknock", *args],
        cwd=Path(__file__).resolve().parent.parent,
        env=env,
        capture_output=True,
        timeout=30,
    )
    assert b"UnicodeEncodeError" not in proc.stderr
    assert b"agentknock" in proc.stdout
