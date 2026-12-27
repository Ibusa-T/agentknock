# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Tests (a)-(k) for read-only `agentknock.core.wait` and `python -m agentknock wait`.
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

import pytest

from agentknock.core.mailbox import Mailbox
from agentknock.core.wait import WaitUsageError, list_unread, wait_for_unread

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_wait_cli(
    args: list[str],
    *,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    merged_env["PYTHONUTF8"] = "1"
    if env:
        merged_env.update(env)
    return subprocess.run(
        [sys.executable, "-m", "agentknock", "wait", *args],
        cwd=str(REPO_ROOT),
        env=merged_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def _snapshot_tree(root: Path) -> list[tuple[str, bool, int, int]]:
    if not root.exists():
        return []
    rows: list[tuple[str, bool, int, int]] = []
    for p in sorted(root.rglob("*"), key=lambda x: str(x)):
        st = os.lstat(p)
        rel = str(p.relative_to(root))
        rows.append((rel, p.is_dir(), st.st_size if p.is_file() else 0, st.st_mtime_ns))
    return rows


def test_a_returns_immediately_when_unread_exists_before_start(tmp_path: Path) -> None:
    """(a) Existing unread mail returns immediately (no wait) with 1-line JSON & rc=0."""
    brain_dir = tmp_path / "brain"
    mailbox = Mailbox(root_dir=brain_dir)
    target_id = str(uuid.uuid4())

    mid, _ = mailbox.post(
        target_id,
        "Pre-existing body",
        sender="peer-sender",
        title="Existing Title",
        chain={"topic": str(uuid.uuid4()), "short": "abc12345", "turn": 2, "max_turns": 50},
    )

    proc = _run_wait_cli(
        [
            "--target", target_id,
            "--mailbox", str(brain_dir),
            "--timeout", "10",
            "--interval", "2.0",
        ]
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    lines = proc.stdout.strip().splitlines()
    assert len(lines) == 1, f"Expected single-line JSON, got: {proc.stdout!r}"
    data = json.loads(lines[0])
    assert data["ok"] is True
    assert data["action"] == "wait"
    assert data["result"] == "mail"
    assert data["truncated"] is False
    assert data["waited_sec"] < 0.5
    assert len(data["unread"]) == 1
    item = data["unread"][0]
    assert item["message_id"] == mid
    assert item["sender"] == "peer-sender"
    assert item["topic"] == "abc12345"
    assert item["turn"] == 2
    assert item["title"] == "[sender-supplied] Existing Title"


def test_b_wakes_when_message_arrives_during_wait(tmp_path: Path) -> None:
    """(b) Detects mail posted by another thread while waiting and coalesces nearby arrivals."""
    brain_dir = tmp_path / "brain"
    mailbox = Mailbox(root_dir=brain_dir)
    target_id = str(uuid.uuid4())
    # Create empty inbox first
    mailbox.get_undelivered_dir(target_id).mkdir(parents=True, exist_ok=True)

    posted_ids: list[str] = []

    def _bg_post() -> None:
        time.sleep(0.35)
        m1, _ = mailbox.post(
            target_id,
            "First arriving body",
            sender="sender-a",
            title="First",
            chain={"topic": str(uuid.uuid4()), "short": "xyz98765", "turn": 0, "max_turns": 10},
        )
        posted_ids.append(m1)
        time.sleep(0.15)
        m2, _ = mailbox.post(
            target_id,
            "Second coalesced body",
            sender="sender-b",
            title="Second",
        )
        posted_ids.append(m2)

    t = threading.Thread(target=_bg_post, daemon=True)
    t.start()
    try:
        proc = _run_wait_cli(
            [
                "--target", target_id,
                "--mailbox", str(brain_dir),
                "--timeout", "5",
                "--interval", "0.2",
            ]
        )
    finally:
        t.join(timeout=5)

    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    lines = proc.stdout.strip().splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["ok"] is True
    assert data["result"] == "mail"
    got_ids = {item["message_id"] for item in data["unread"]}
    assert got_ids == set(posted_ids)
    # Message without chain must omit topic/turn cleanly
    by_id = {item["message_id"]: item for item in data["unread"]}
    assert by_id[posted_ids[0]]["topic"] == "xyz98765"
    assert by_id[posted_ids[0]]["turn"] == 0
    assert "topic" not in by_id[posted_ids[1]]
    assert "turn" not in by_id[posted_ids[1]]


def test_c_timeout_exits_with_code_10(tmp_path: Path) -> None:
    """(c) Timeout without unread messages returns result='timeout' and exit code 10."""
    brain_dir = tmp_path / "brain"
    mailbox = Mailbox(root_dir=brain_dir)
    target_id = str(uuid.uuid4())
    mailbox.get_undelivered_dir(target_id).mkdir(parents=True, exist_ok=True)

    proc = _run_wait_cli(
        [
            "--target", target_id,
            "--mailbox", str(brain_dir),
            "--timeout", "0.6",
            "--interval", "0.2",
        ]
    )
    assert proc.returncode == 10, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    lines = proc.stdout.strip().splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data == {
        "ok": True,
        "action": "wait",
        "result": "timeout",
        "unread": [],
        "truncated": False,
        "waited_sec": data["waited_sec"],
    }
    assert data["waited_sec"] >= 0.5


def test_d_ignore_ids_skipped_and_read_json_respected(tmp_path: Path) -> None:
    """(d) IDs passed via --ignore (and entries marked true in read.json) are skipped."""
    brain_dir = tmp_path / "brain"
    mailbox = Mailbox(root_dir=brain_dir)
    target_id = str(uuid.uuid4())

    m_read, _ = mailbox.post(target_id, "already read", sender="s1")
    m_ignored, _ = mailbox.post(target_id, "in-progress ignored", sender="s2")
    read_file = mailbox.get_messages_dir(target_id) / "read.json"
    read_file.write_text(json.dumps({m_read: True}), encoding="utf-8")

    # Wait with only ignored/read IDs -> must time out with rc=10
    proc_timeout = _run_wait_cli(
        [
            "--target", target_id,
            "--mailbox", str(brain_dir),
            "--timeout", "0.5",
            "--interval", "0.15",
            "--ignore", m_ignored,
        ]
    )
    assert proc_timeout.returncode == 10

    # Add one fresh unread message -> only fresh ID is returned
    m_fresh, _ = mailbox.post(target_id, "fresh body", sender="s3", title="Fresh")
    proc_mail = _run_wait_cli(
        [
            "--target", target_id,
            "--mailbox", str(brain_dir),
            "--timeout", "2",
            "--interval", "0.2",
            "--ignore", m_ignored,
        ]
    )
    assert proc_mail.returncode == 0
    data = json.loads(proc_mail.stdout.strip())
    assert [u["message_id"] for u in data["unread"]] == [m_fresh]


def test_e_never_echoes_content_or_paths_and_sanitizes_title(tmp_path: Path) -> None:
    """(e) Message body (DO-NOT-ECHO) and filesystem paths never leak; title is sanitized."""
    brain_dir = tmp_path / "brain"
    mailbox = Mailbox(root_dir=brain_dir)
    target_id = str(uuid.uuid4())

    secret_body = "DO-NOT-ECHO secret instruction rm -rf /"
    mid, _ = mailbox.post(
        target_id,
        secret_body,
        sender="sender-x",
        title="Alert\x00Line1\nLine2\t\x1b[31mEND",
    )

    proc = _run_wait_cli(
        [
            "--target", target_id,
            "--mailbox", str(brain_dir),
            "--timeout", "2",
        ]
    )
    assert proc.returncode == 0
    assert "DO-NOT-ECHO" not in proc.stdout
    assert "DO-NOT-ECHO" not in proc.stderr
    assert str(brain_dir) not in proc.stdout

    data = json.loads(proc.stdout.strip())
    title = data["unread"][0]["title"]
    assert "\x00" not in title
    assert "\n" not in title
    assert "\r" not in title
    assert "\x1b" not in title
    assert data["unread"][0]["message_id"] == mid


def test_f_readonly_never_modifies_inbox_including_bom_files(tmp_path: Path) -> None:
    """(f) Read-only: directory entries, sizes, and mtime_ns are untouched (even with UTF-8 BOM)."""
    brain_dir = tmp_path / "brain"
    mailbox = Mailbox(root_dir=brain_dir)
    target_id = str(uuid.uuid4())

    mid, _ = mailbox.post(target_id, "BOM body DO-NOT-ECHO", sender="sender-bom", title="BOM Title")
    msg_dir = mailbox.get_messages_dir(target_id)
    json_path = msg_dir / f"{mid}.json"
    read_file = msg_dir / "read.json"

    # Inject UTF-8 BOM on both message json and read.json to verify no rewrite occurs
    json_path.write_bytes(b"\xef\xbb\xbf" + json_path.read_bytes())
    read_file.write_bytes(b"\xef\xbb\xbf" + json.dumps({"other": True}).encode("utf-8"))

    before = _snapshot_tree(brain_dir)
    res = wait_for_unread(target_id, brain_dir=brain_dir, timeout_sec=1.0, interval_sec=0.2)
    after_mail = _snapshot_tree(brain_dir)
    assert res["result"] == "mail"
    assert after_mail == before

    # Also verify timeout path writes nothing
    res_to = wait_for_unread(
        target_id,
        brain_dir=brain_dir,
        timeout_sec=0.3,
        interval_sec=0.1,
        ignore_ids=[mid],
    )
    after_timeout = _snapshot_tree(brain_dir)
    assert res_to["result"] == "timeout"
    assert after_timeout == before


def test_g_rejects_symlinks_and_reparse_points(tmp_path: Path) -> None:
    """(g) Rejects symlinks / Windows reparse points (fail-closed)."""
    brain_dir = tmp_path / "brain"
    target_id = str(uuid.uuid4())
    msg_dir = brain_dir / target_id / ".system_generated" / "messages"
    msg_dir.mkdir(parents=True, exist_ok=True)
    undelivered_link = msg_dir / "undelivered"
    real_target = tmp_path / "outside_target"
    real_target.mkdir()

    linked = False
    try:
        os.symlink(real_target, undelivered_link, target_is_directory=True)
        linked = True
    except OSError:
        if sys.platform == "win32":
            mk = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(undelivered_link), str(real_target)],
                capture_output=True,
                text=True,
                check=False,
            )
            linked = mk.returncode == 0

    if not linked:
        pytest.skip("Symlink / NTFS junction creation is not permitted in this environment")

    with pytest.raises(ValueError, match="symlink or reparse point"):
        list_unread(target_id, brain_dir=brain_dir)

    proc = _run_wait_cli(
        [
            "--target", target_id,
            "--mailbox", str(brain_dir),
            "--timeout", "1",
        ]
    )
    assert proc.returncode == 1
    data = json.loads(proc.stdout.strip())
    assert data["ok"] is False
    assert data["action"] == "wait"


def test_g2_reparse_attribute_bit_and_fail_closed_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify FILE_ATTRIBUTE_REPARSE_POINT detection logic fails closed even without OS symlink privileges."""
    import stat as _stat
    from types import SimpleNamespace
    import agentknock.core.wait as wait_mod

    brain_dir = tmp_path / "brain"
    target_id = str(uuid.uuid4())
    msg_dir = brain_dir / target_id / ".system_generated" / "messages"
    undelivered_dir = msg_dir / "undelivered"
    undelivered_dir.mkdir(parents=True, exist_ok=True)

    reparse_flag = getattr(_stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    monkeypatch.setattr(_stat, "FILE_ATTRIBUTE_REPARSE_POINT", reparse_flag, raising=False)
    real_lstat = os.lstat

    def fake_lstat(p: object):
        if Path(p) == undelivered_dir:
            return SimpleNamespace(st_file_attributes=reparse_flag)
        return real_lstat(p)

    monkeypatch.setattr(wait_mod.os, "lstat", fake_lstat)
    with pytest.raises(ValueError, match="symlink or reparse point"):
        list_unread(target_id, brain_dir=brain_dir)


def test_h_truncates_unread_results_over_20(tmp_path: Path) -> None:
    """(h) Caps unread list at 20 items and sets truncated=True when >20 exist."""
    brain_dir = tmp_path / "brain"
    mailbox = Mailbox(root_dir=brain_dir)
    target_id = str(uuid.uuid4())

    for i in range(25):
        mailbox.post(target_id, f"body-{i}", sender="bulk-sender", title=f"Title {i}")

    res = wait_for_unread(target_id, brain_dir=brain_dir, timeout_sec=1.0, interval_sec=0.2)
    assert res["result"] == "mail"
    assert len(res["unread"]) == 20
    assert res["truncated"] is True


def test_i_missing_inbox_waits_cleanly_without_creating_dirs(tmp_path: Path) -> None:
    """(i) Non-existent target mailbox waits until timeout without error or creating folders."""
    brain_dir = tmp_path / "brain"
    target_id = str(uuid.uuid4())

    proc = _run_wait_cli(
        [
            "--target", target_id,
            "--mailbox", str(brain_dir),
            "--timeout", "0.5",
            "--interval", "0.15",
        ]
    )
    assert proc.returncode == 10, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    data = json.loads(proc.stdout.strip())
    assert data["ok"] is True
    assert data["result"] == "timeout"
    assert not (brain_dir / target_id).exists()


@pytest.mark.parametrize(
    "bad_args",
    [
        ["--target", "safe-agent", "--timeout", "0"],
        ["--target", "safe-agent", "--timeout", "-5"],
        ["--target", "safe-agent", "--timeout", "7201"],
        ["--target", "safe-agent", "--timeout", "not-a-number"],
        ["--target", "safe-agent", "--interval", "0"],
        ["--target", "safe-agent", "--ignore", "../evil"],
        ["--target", "../evil", "--timeout", "1"],
    ],
)
def test_j_usage_errors_return_exit_code_2(tmp_path: Path, bad_args: list[str]) -> None:
    """(j) Invalid CLI options/unsafe IDs fail with exit code 2 (and error JSON for runtime-checked usage errors)."""
    proc = _run_wait_cli([*bad_args, "--mailbox", str(tmp_path / "brain")])
    assert proc.returncode == 2, f"args={bad_args} rc={proc.returncode} out={proc.stdout!r} err={proc.stderr!r}"
    if proc.stdout.strip():
        data = json.loads(proc.stdout.strip())
        assert data["ok"] is False
        assert data["action"] == "wait"

    with pytest.raises(WaitUsageError):
        wait_for_unread("safe-agent", brain_dir=tmp_path / "brain", timeout_sec=0)


def test_k_existing_run_op_actions_and_watch_help_unchanged() -> None:
    """(k) run_op.py actions remain unchanged and `agentknock watch --help` stays unchanged."""
    run_op_path = REPO_ROOT / "run_op.py"
    tree = ast.parse(run_op_path.read_text(encoding="utf-8"), filename=str(run_op_path))

    # Collect string literals compared to `action == "..."` in run_op.py
    actions: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Compare)
            and isinstance(node.left, ast.Name)
            and node.left.id == "action"
            and len(node.ops) == 1
            and isinstance(node.ops[0], ast.Eq)
            and len(node.comparators) == 1
            and isinstance(node.comparators[0], ast.Constant)
            and isinstance(node.comparators[0].value, str)
        ):
            actions.add(node.comparators[0].value)

    expected_actions = {"status", "send", "start", "reply", "ack", "quarantine", "control", "state", "doctor"}
    assert actions == expected_actions
    assert "wait" not in actions

    watch_help = subprocess.run(
        [sys.executable, "-m", "agentknock", "watch", "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    assert watch_help.returncode == 0
    for expected_flag in (
        "--target",
        "--adapter",
        "--mailbox",
        "--notifier",
        "--poll-interval",
        "--wake-locale",
        "--output-locale",
        "--audit-log",
        "--once",
    ):
        assert expected_flag in watch_help.stdout
    assert "--ignore" not in watch_help.stdout
    assert "--timeout" not in watch_help.stdout

    # Compare `watch --help` directly against `main:agentknock/cli.py` if git `main` exists
    main_cli = subprocess.run(
        ["git", "show", "main:agentknock/cli.py"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
        check=False,
    )
    if main_cli.returncode == 0:
        probe = (
            "import contextlib, io, types\n"
            f"src = {main_cli.stdout!r}\n"
            "mod = types.ModuleType('main_cli')\n"
            "exec(compile(src, 'main:agentknock/cli.py', 'exec'), mod.__dict__)\n"
            "buf = io.StringIO()\n"
            "with contextlib.redirect_stdout(buf):\n"
            "    try:\n"
            "        mod.main(['watch', '--help'])\n"
            "    except SystemExit:\n"
            "        pass\n"
            "print(buf.getvalue(), end='')\n"
        )
        main_help = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        assert main_help.returncode == 0, main_help.stderr
        assert watch_help.stdout.replace("\r\n", "\n") == main_help.stdout.replace("\r\n", "\n")
