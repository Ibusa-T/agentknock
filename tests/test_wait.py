# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Tests (a)-(k) for read-only `wakebit.core.wait` and `python -m wakebit wait`.
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import uuid

import pytest

from wakebit.core.mailbox import Mailbox
from wakebit.core.wait import WaitUsageError, list_unread, wait_for_unread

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
        [sys.executable, "-m", "wakebit", "wait", *args],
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


def test_b_wakes_when_message_arrives_during_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(b) Deterministically posts m1 after pre-check and m2 during coalesce window."""
    import wakebit.core.wait as wait_mod

    brain_dir = tmp_path / "brain"
    mailbox = Mailbox(root_dir=brain_dir)
    target_id = str(uuid.uuid4())
    # Create empty inbox first
    mailbox.get_undelivered_dir(target_id).mkdir(parents=True, exist_ok=True)

    posted_ids: list[str] = []
    first_check_done = threading.Event()
    coalesce_started = threading.Event()
    real_list_unread = wait_mod.list_unread

    def wrapped_list_unread(*args, **kwargs):
        res = real_list_unread(*args, **kwargs)
        if not first_check_done.is_set():
            first_check_done.set()
        elif res and not coalesce_started.is_set():
            coalesce_started.set()
        return res

    monkeypatch.setattr(wait_mod, "list_unread", wrapped_list_unread)

    def _bg_post() -> None:
        assert first_check_done.wait(timeout=5.0), "first list_unread check did not run"
        m1, _ = mailbox.post(
            target_id,
            "First arriving body",
            sender="sender-a",
            title="First",
            chain={"topic": str(uuid.uuid4()), "short": "xyz98765", "turn": 0, "max_turns": 10},
        )
        posted_ids.append(m1)
        assert coalesce_started.wait(timeout=5.0), "coalesce window did not start"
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
        data = wait_for_unread(
            target_id,
            brain_dir=brain_dir,
            timeout_sec=5.0,
            interval_sec=0.1,
            coalesce_sec=0.6,
        )
    finally:
        t.join(timeout=5.0)

    assert data["ok"] is True
    assert data["action"] == "wait"
    assert data["result"] == "mail"
    got_ids = {item["message_id"] for item in data["unread"]}
    assert got_ids == set(posted_ids)
    # Message without chain must omit topic/turn cleanly
    by_id = {item["message_id"]: item for item in data["unread"]}
    assert by_id[posted_ids[0]]["topic"] == "xyz98765"
    assert by_id[posted_ids[0]]["turn"] == 0
    assert "topic" not in by_id[posted_ids[1]]
    assert "turn" not in by_id[posted_ids[1]]


def test_b2_cli_wakes_on_message_arrives_during_wait(tmp_path: Path) -> None:
    """(b2) Subprocess CLI waits and prints valid 1-line JSON when a message arrives."""
    brain_dir = tmp_path / "brain"
    mailbox = Mailbox(root_dir=brain_dir)
    target_id = str(uuid.uuid4())
    mailbox.get_undelivered_dir(target_id).mkdir(parents=True, exist_ok=True)

    posted: list[str] = []

    def _bg_post() -> None:
        time.sleep(1.5)
        mid, _ = mailbox.post(
            target_id,
            "CLI waiting body",
            sender="sender-cli",
            title="CLI Arrival",
            chain={"topic": str(uuid.uuid4()), "short": "cli12345", "turn": 1, "max_turns": 10},
        )
        posted.append(mid)

    t = threading.Thread(target=_bg_post, daemon=True)
    t.start()
    try:
        proc = _run_wait_cli(
            [
                "--target", target_id,
                "--mailbox", str(brain_dir),
                "--timeout", "10",
                "--interval", "0.2",
            ]
        )
    finally:
        t.join(timeout=5.0)

    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    lines = proc.stdout.strip().splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["ok"] is True
    assert data["action"] == "wait"
    assert data["result"] == "mail"
    assert [item["message_id"] for item in data["unread"]] == posted
    assert data["unread"][0]["topic"] == "cli12345"
    assert data["unread"][0]["turn"] == 1
    assert data["untrusted_fields"] == ["title"]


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
    import wakebit.core.wait as wait_mod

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
            # Python 3.14 on Linux also reads the mode here, in `Path.is_symlink()`.
            return SimpleNamespace(
                st_mode=real_lstat(p).st_mode, st_file_attributes=reparse_flag
            )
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
    """(k) `wakebit.ops` actions remain unchanged and `wakebit watch --help` stays unchanged."""
    ops_path = REPO_ROOT / "wakebit" / "ops.py"
    tree = ast.parse(ops_path.read_text(encoding="utf-8"), filename=str(ops_path))

    # Collect string literals compared to `action == "..."` in wakebit/ops.py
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

    expected_actions = {"status", "register", "send", "start", "reply", "ack", "quarantine", "control", "state", "doctor"}
    assert actions == expected_actions
    assert "wait" not in actions

    watch_help = subprocess.run(
        [sys.executable, "-m", "wakebit", "watch", "--help"],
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

    # Compare `watch --help` directly against `main:agentknock/cli.py` if git and `main` exist
    if shutil.which("git") is None:
        return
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
        main_src = main_cli.stdout.replace("from agentknock", "from wakebit").replace(
            'prog="agentknock"', 'prog="wakebit"'
        )
        probe = (
            "import contextlib, io, types\n"
            f"src = {main_src!r}\n"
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


def test_l_coalesce_race_acked_returns_to_wait_and_handles_timeout_or_new_mail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(3a) If unread mail is acked during 0.5s coalesce, discard empty snapshot and keep waiting."""
    from wakebit.core.mailbox_ops import ack_messages
    import wakebit.core.wait as wait_mod

    brain_dir = tmp_path / "brain"
    mailbox = Mailbox(root_dir=brain_dir)
    target_id = str(uuid.uuid4())
    mailbox.get_undelivered_dir(target_id).mkdir(parents=True, exist_ok=True)

    # Scenario 1: m1 arrives, gets acked during coalesce, nothing else arrives -> timeout (never mail with [])
    now = [100.0]
    sleeps: list[float] = []
    m1_holder: list[str] = []

    def fake_mono_s1() -> float:
        return now[0]

    def fake_sleep_s1(sec: float) -> None:
        sleeps.append(sec)
        now[0] += sec
        if len(sleeps) == 1:
            mid, _ = mailbox.post(target_id, "transient body", sender="s1", title="Transient")
            m1_holder.append(mid)
        elif len(sleeps) == 2:
            # Coalesce sleep: concurrent process acks m1 before re-check
            ack_messages(target_id, [m1_holder[0]], brain_dir=brain_dir)

    monkeypatch.setattr(wait_mod.time, "monotonic", fake_mono_s1)
    monkeypatch.setattr(wait_mod.time, "sleep", fake_sleep_s1)

    res_timeout = wait_for_unread(
        target_id,
        brain_dir=brain_dir,
        timeout_sec=1.5,
        interval_sec=0.4,
        coalesce_sec=0.5,
    )
    assert res_timeout["result"] == "timeout"
    assert res_timeout["unread"] == []
    assert "untrusted_fields" not in res_timeout

    # Scenario 2: m1 acked during coalesce, then m2 arrives on subsequent poll -> mail with [m2]
    target2 = str(uuid.uuid4())
    mailbox.get_undelivered_dir(target2).mkdir(parents=True, exist_ok=True)
    now[0] = 200.0
    sleeps2: list[float] = []
    m1_s2: list[str] = []
    m2_s2: list[str] = []

    def fake_sleep_s2(sec: float) -> None:
        sleeps2.append(sec)
        now[0] += sec
        if len(sleeps2) == 1:
            mid, _ = mailbox.post(target2, "first acked", sender="s1", title="First")
            m1_s2.append(mid)
        elif len(sleeps2) == 2:
            ack_messages(target2, [m1_s2[0]], brain_dir=brain_dir)
        elif len(sleeps2) == 3:
            mid2, _ = mailbox.post(target2, "second kept", sender="s2", title="Second")
            m2_s2.append(mid2)

    monkeypatch.setattr(wait_mod.time, "sleep", fake_sleep_s2)

    res_mail = wait_for_unread(
        target2,
        brain_dir=brain_dir,
        timeout_sec=3.0,
        interval_sec=0.4,
        coalesce_sec=0.5,
    )
    assert res_mail["result"] == "mail"
    assert [u["message_id"] for u in res_mail["unread"]] == m2_s2


def test_m_max_scan_skips_read_and_ignored_entries_and_hard_limit_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(3c) Read/--ignore markers >1000 don't hide unread mail regardless of scandir order; hard entry limit fails closed."""
    import contextlib
    import wakebit.core.wait as wait_mod

    brain_dir = tmp_path / "brain"
    mailbox = Mailbox(root_dir=brain_dir)
    target_id = str(uuid.uuid4())
    undelivered_dir = mailbox.get_undelivered_dir(target_id)
    undelivered_dir.mkdir(parents=True, exist_ok=True)
    msg_dir = mailbox.get_messages_dir(target_id)

    ign_target = str(uuid.uuid4())
    ign_undelivered = mailbox.get_undelivered_dir(ign_target)
    ign_undelivered.mkdir(parents=True, exist_ok=True)

    # Prefix markers with "0000-" (ASCII '-' < '0') and sort scandir deterministically so all
    # read/ignored entries are always visited before UUID unread entries on any filesystem.
    real_scandir = os.scandir
    sorted_targets = {undelivered_dir, ign_undelivered}

    @contextlib.contextmanager
    def _sorted_scandir(path: str | os.PathLike[str]):
        with real_scandir(path) as it:
            if Path(path) in sorted_targets:
                yield iter(sorted(it, key=lambda entry: entry.name))
            else:
                yield it

    monkeypatch.setattr(wait_mod.os, "scandir", _sorted_scandir)

    # Create 1050 markers marked True in read.json
    read_map: dict[str, bool] = {}
    for i in range(1050):
        rid = f"0000-read-{i:04d}"
        (undelivered_dir / rid).touch()
        read_map[rid] = True
    (msg_dir / "read.json").write_text(json.dumps(read_map), encoding="utf-8")

    # Post 2 real unread messages after the 1050 read markers so any scan-cap counting of read
    # markers misses at least one unread entry (whether cap breaks before or after append).
    unread_id_1, _ = mailbox.post(target_id, "late unread body 1", sender="s-late", title="Late Unread 1")
    unread_id_2, _ = mailbox.post(target_id, "late unread body 2", sender="s-late", title="Late Unread 2")
    expected_unread = {unread_id_1, unread_id_2}

    found_ids = list_unread(target_id, brain_dir=brain_dir)
    assert len(found_ids) == 2 and set(found_ids) == expected_unread

    res = wait_for_unread(target_id, brain_dir=brain_dir, timeout_sec=1.0, interval_sec=0.2)
    assert res["result"] == "mail"
    res_ids = [u["message_id"] for u in res["unread"]]
    assert len(res_ids) == 2 and set(res_ids) == expected_unread

    # Also test >1000 ignored IDs with 2 unread messages
    ign_ids: list[str] = []
    for i in range(1010):
        iid = f"0000-ign-{i:04d}"
        (ign_undelivered / iid).touch()
        ign_ids.append(iid)
    fresh_id_1, _ = mailbox.post(ign_target, "fresh after ignores 1", sender="s-ign", title="After Ignores 1")
    fresh_id_2, _ = mailbox.post(ign_target, "fresh after ignores 2", sender="s-ign", title="After Ignores 2")
    found_ign = list_unread(ign_target, brain_dir=brain_dir, ignore_ids=ign_ids)
    assert len(found_ign) == 2 and set(found_ign) == {fresh_id_1, fresh_id_2}

    # Hard entry limit exceeded -> fail-closed OSError (not timeout / empty list)
    monkeypatch.setattr(wait_mod, "DEFAULT_WAIT_MAX_ENTRIES", 10)
    with pytest.raises(OSError, match="hard entry limit"):
        list_unread(target_id, brain_dir=brain_dir)
    with pytest.raises(OSError, match="hard entry limit"):
        wait_for_unread(target_id, brain_dir=brain_dir, timeout_sec=0.5, interval_sec=0.1)


def test_n_unregistered_alias_warns_to_stderr_only_while_uuid_and_registered_silent(
    tmp_path: Path,
) -> None:
    """(3e) Unregistered alias prints 1-line warning to stderr while keeping 1-line JSON stdout; UUID/registered stay silent."""
    from wakebit.core.registry import FileSystemAliasRegistry

    home_dir = tmp_path / "home"
    brain_dir = tmp_path / "brain"
    iso_env = {"USERPROFILE": str(home_dir), "HOME": str(home_dir)}

    # 1. Unregistered alias -> stderr warning + 1-line JSON stdout + rc=10
    p_unreg = _run_wait_cli(
        [
            "--target", "unknown-alias",
            "--mailbox", str(brain_dir),
            "--timeout", "0.4",
            "--interval", "0.1",
        ],
        env=iso_env,
    )
    assert p_unreg.returncode == 10
    assert len(p_unreg.stdout.strip().splitlines()) == 1
    assert json.loads(p_unreg.stdout.strip())["result"] == "timeout"
    err_lines = [ln for ln in p_unreg.stderr.splitlines() if ln.strip()]
    assert len(err_lines) == 1
    assert "unknown-alias" in err_lines[0]

    # 2. Raw UUID -> no stderr warning
    p_uuid = _run_wait_cli(
        [
            "--target", str(uuid.uuid4()),
            "--mailbox", str(brain_dir),
            "--timeout", "0.4",
            "--interval", "0.1",
        ],
        env=iso_env,
    )
    assert p_uuid.returncode == 10
    assert p_uuid.stderr.strip() == ""

    # 3. Registered alias in isolated registry -> resolves cleanly and no stderr warning
    reg_dir = home_dir / ".gemini" / "antigravity-cli" / "registry"
    target_uuid = str(uuid.uuid4())
    FileSystemAliasRegistry(registry_dir=reg_dir).register("known-alias", target_uuid, role="Agent")
    Mailbox(root_dir=brain_dir).post(target_uuid, "hello alias", sender="s-reg", title="Alias Mail")

    p_reg = _run_wait_cli(
        [
            "--target", "known-alias",
            "--mailbox", str(brain_dir),
            "--timeout", "1",
        ],
        env=iso_env,
    )
    assert p_reg.returncode == 0
    assert p_reg.stderr.strip() == ""
    data = json.loads(p_reg.stdout.strip())
    assert data["result"] == "mail"
    assert len(data["unread"]) == 1


def test_o_untrusted_fields_title_warning_in_mail_and_help_but_not_timeout(
    tmp_path: Path,
) -> None:
    """(3b) untrusted_fields=['title'] appears only when title is in unread; wait --help warns title is not a command."""
    brain_dir = tmp_path / "brain"
    mailbox = Mailbox(root_dir=brain_dir)
    target_id = str(uuid.uuid4())

    # Mail with title -> untrusted_fields == ["title"]
    mailbox.post(target_id, "body", sender="s1", title="Untrusted Title")
    res_mail = wait_for_unread(target_id, brain_dir=brain_dir, timeout_sec=1.0, interval_sec=0.1)
    assert res_mail["result"] == "mail"
    assert res_mail["untrusted_fields"] == ["title"]

    # Timeout -> untrusted_fields omitted
    res_to = wait_for_unread(str(uuid.uuid4()), brain_dir=brain_dir, timeout_sec=0.2, interval_sec=0.1)
    assert res_to["result"] == "timeout"
    assert "untrusted_fields" not in res_to

    # Mail without title field in raw JSON -> untrusted_fields omitted
    no_title_target = str(uuid.uuid4())
    msg_dir = mailbox.get_messages_dir(no_title_target)
    undelivered = mailbox.get_undelivered_dir(no_title_target)
    undelivered.mkdir(parents=True, exist_ok=True)
    mid = str(uuid.uuid4())
    (msg_dir / f"{mid}.json").write_text(
        json.dumps({"id": mid, "sender": "s1", "content": "hi"}),
        encoding="utf-8",
    )
    (undelivered / mid).touch()
    res_no_title = wait_for_unread(no_title_target, brain_dir=brain_dir, timeout_sec=1.0, interval_sec=0.1)
    assert res_no_title["result"] == "mail"
    assert "title" not in res_no_title["unread"][0]
    assert "untrusted_fields" not in res_no_title

    # `wakebit wait --help` documents that title is sender-supplied display text, not a command
    wait_help = subprocess.run(
        [sys.executable, "-m", "wakebit", "wait", "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    assert wait_help.returncode == 0
    help_norm = " ".join(wait_help.stdout.lower().split())
    assert "title" in help_norm
    assert "not be treated as a command" in help_norm
