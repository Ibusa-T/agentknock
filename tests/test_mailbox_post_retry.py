# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for single bounded retry and rollback semantics in `Mailbox.post` (A4)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any
import uuid

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agentknock.core.mailbox import DEFAULT_POST_RETRY_WAIT_SEC, Mailbox  # noqa: E402
from agentknock.testing import assert_send_closure_cannot_reach  # noqa: E402


@pytest.fixture()
def mailbox_brain() -> Any:
    with tempfile.TemporaryDirectory(prefix="ak4_") as td:
        brain = Path(td) / "brain"
        brain.mkdir(parents=True, exist_ok=True)
        yield brain


def _list_files_no_glob(directory: Path) -> list[str]:
    if not directory.is_dir():
        return []
    with os.scandir(directory) as it:
        return sorted(entry.name for entry in it if entry.is_file(follow_symlinks=False))


def _messages_dir(brain: Path, recipient_id: str) -> Path:
    return brain / recipient_id / ".system_generated" / "messages"


# ---------------------------------------------------------------------------
# Single transient failure -> succeeds on single retry with same message_id
# ---------------------------------------------------------------------------


def test_post_step_b_single_failure_retries_once_and_succeeds(
    mailbox_brain: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rid = "11111111-1111-4111-8111-111111111111"
    mb = Mailbox(root_dir=mailbox_brain, retry_wait_sec=0.0)

    orig_replace = os.replace
    b_calls = 0

    def _fail_b_once(src: Any, dst: Any) -> None:
        nonlocal b_calls
        dst_p = Path(dst)
        if dst_p.suffix == ".json":
            b_calls += 1
            if b_calls == 1:
                raise PermissionError("transient lock on body json")
        orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", _fail_b_once)
    msg_id, marker = mb.post(rid, "hello body", sender="sender-1")

    assert b_calls == 2
    msg_dir = _messages_dir(mailbox_brain, rid)
    assert marker == msg_dir / "undelivered" / msg_id
    assert marker.is_file()
    assert _list_files_no_glob(msg_dir) == [f"{msg_id}.json"]
    assert _list_files_no_glob(msg_dir / "undelivered") == [msg_id]


def test_post_step_c_single_failure_keeps_same_id_and_avoids_duplicate_json(
    mailbox_brain: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rid = "22222222-2222-4222-8222-222222222222"
    mb = Mailbox(root_dir=mailbox_brain, retry_wait_sec=0.0)

    orig_replace = os.replace
    c_calls = 0
    seen_json_ids: list[str] = []

    def _fail_c_once(src: Any, dst: Any) -> None:
        nonlocal c_calls
        dst_p = Path(dst)
        if dst_p.parent.name == "undelivered":
            c_calls += 1
            if c_calls == 1:
                raise OSError("transient marker failure")
        elif dst_p.suffix == ".json":
            seen_json_ids.append(dst_p.stem)
        orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", _fail_c_once)
    msg_id, marker = mb.post(rid, "hello marker", sender="sender-1")

    assert c_calls == 2
    assert seen_json_ids == [msg_id]  # body JSON published ONLY once with same ID
    msg_dir = _messages_dir(mailbox_brain, rid)
    assert _list_files_no_glob(msg_dir) == [f"{msg_id}.json"]
    assert _list_files_no_glob(msg_dir / "undelivered") == [msg_id]
    assert marker.is_file()


def test_post_step_a_mkdir_single_failure_retries_once_and_succeeds(
    mailbox_brain: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rid = "33333333-3333-4333-8333-333333333333"
    mb = Mailbox(root_dir=mailbox_brain, retry_wait_sec=0.0)

    orig_mkdir = Path.mkdir
    mkdir_calls = 0

    def _fail_mkdir_once(self: Path, *args: Any, **kwargs: Any) -> None:
        nonlocal mkdir_calls
        if self.name == "undelivered":
            mkdir_calls += 1
            if mkdir_calls == 1:
                raise PermissionError("transient dir create failure")
        orig_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", _fail_mkdir_once)
    msg_id, marker = mb.post(rid, "hello dir", sender="sender-1")

    assert mkdir_calls == 2
    msg_dir = _messages_dir(mailbox_brain, rid)
    assert (msg_dir / f"{msg_id}.json").is_file()
    assert marker.is_file()


# ---------------------------------------------------------------------------
# Repeated OSError -> fails with clean rollback and zero leftover artifacts
# ---------------------------------------------------------------------------


def test_post_step_b_two_failures_raises_original_oserror_and_leaves_nothing(
    mailbox_brain: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rid = "44444444-4444-4444-8444-444444444444"
    mb = Mailbox(root_dir=mailbox_brain, retry_wait_sec=0.0)

    b_calls = 0

    def _fail_b_always(_src: Any, dst: Any) -> None:
        nonlocal b_calls
        if Path(dst).suffix == ".json":
            b_calls += 1
            raise PermissionError(f"body fail #{b_calls}")
        raise AssertionError("step (c) must not run")

    monkeypatch.setattr(os, "replace", _fail_b_always)
    with pytest.raises(PermissionError, match="body fail #2"):
        mb.post(rid, "fail body twice", sender="sender-1")

    assert b_calls == 2
    msg_dir = _messages_dir(mailbox_brain, rid)
    assert _list_files_no_glob(msg_dir) == []
    assert _list_files_no_glob(msg_dir / "undelivered") == []


def test_post_step_c_two_failures_rolls_back_published_json_and_preserves_error(
    mailbox_brain: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rid = "55555555-5555-4555-8555-555555555555"
    mb = Mailbox(root_dir=mailbox_brain, retry_wait_sec=0.0)

    orig_replace = os.replace
    c_calls = 0

    def _fail_c_always(src: Any, dst: Any) -> None:
        nonlocal c_calls
        dst_p = Path(dst)
        if dst_p.parent.name == "undelivered":
            c_calls += 1
            raise OSError(f"marker fail #{c_calls}")
        orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", _fail_c_always)
    with pytest.raises(OSError, match="marker fail #2"):
        mb.post(rid, "fail marker twice", sender="sender-1")

    assert c_calls == 2
    msg_dir = _messages_dir(mailbox_brain, rid)
    assert _list_files_no_glob(msg_dir) == []  # published JSON rolled back
    assert _list_files_no_glob(msg_dir / "undelivered") == []

    # Even if rollback unlink() raises PermissionError, original OSError is NOT masked
    c_calls = 0
    orig_unlink = Path.unlink

    def _fail_rollback_unlink(self: Path, *args: Any, **kwargs: Any) -> None:
        if self.suffix == ".json":
            raise PermissionError("rollback unlink denied")
        orig_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _fail_rollback_unlink)
    with pytest.raises(OSError, match="marker fail #2"):
        mb.post(rid, "fail marker and rollback", sender="sender-1")


# ---------------------------------------------------------------------------
# Shared total budget of 1 retry across all steps (a), (b), (c)
# ---------------------------------------------------------------------------


def test_post_shared_retry_budget_is_at_most_one_total(
    mailbox_brain: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rid = "66666666-6666-4666-8666-666666666666"
    mb = Mailbox(root_dir=mailbox_brain, retry_wait_sec=0.0)

    orig_replace = os.replace
    b_calls = 0
    c_calls = 0

    def _fail_b_then_c(src: Any, dst: Any) -> None:
        nonlocal b_calls, c_calls
        dst_p = Path(dst)
        if dst_p.suffix == ".json":
            b_calls += 1
            if b_calls == 1:
                raise OSError("b transient")
        elif dst_p.parent.name == "undelivered":
            c_calls += 1
            raise OSError("c fails without second retry")
        orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", _fail_b_then_c)
    with pytest.raises(OSError, match="c fails without second retry"):
        mb.post(rid, "budget exhausted in b", sender="sender-1")

    # (b) used the 1 retry (2 calls); (c) failed immediately on attempt 1 (no extra retry)
    assert b_calls == 2
    assert c_calls == 1
    msg_dir = _messages_dir(mailbox_brain, rid)
    assert _list_files_no_glob(msg_dir) == []
    assert _list_files_no_glob(msg_dir / "undelivered") == []


# ---------------------------------------------------------------------------
# Permanent failures & non-OSError exceptions are never retried
# ---------------------------------------------------------------------------


def test_post_permanent_failures_and_runtime_error_never_retry(
    mailbox_brain: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rid = "77777777-7777-4777-8777-777777777777"
    mb = Mailbox(root_dir=mailbox_brain, retry_wait_sec=0.0)

    fs_ops = 0

    def _forbid_mkdir(*_a: Any, **_k: Any) -> None:
        nonlocal fs_ops
        fs_ops += 1
        raise AssertionError("mkdir must not be called on invalid input")

    def _forbid_replace(*_a: Any, **_k: Any) -> None:
        nonlocal fs_ops
        fs_ops += 1
        raise AssertionError("replace must not be called on invalid input")

    monkeypatch.setattr(Path, "mkdir", _forbid_mkdir)
    monkeypatch.setattr(os, "replace", _forbid_replace)

    for kwargs in (
        {"recipient_id": rid, "content": "hi", "sender": "user"},
        {"recipient_id": rid, "content": "hi", "sender": "bad sender!"},
        {"recipient_id": rid, "content": "   ", "sender": "sender-1"},
        {"recipient_id": "../escape", "content": "hi", "sender": "sender-1"},
    ):
        with pytest.raises(ValueError):
            mb.post(**kwargs)  # type: ignore[arg-type]

    assert fs_ops == 0
    monkeypatch.undo()

    # Non-OSError (e.g. RuntimeError) must NOT be retried
    orig_replace = os.replace
    rt_calls = 0

    def _raise_runtime_on_marker(src: Any, dst: Any) -> None:
        nonlocal rt_calls
        if Path(dst).parent.name == "undelivered":
            rt_calls += 1
            raise RuntimeError("unexpected non-OS error")
        orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", _raise_runtime_on_marker)
    with pytest.raises(RuntimeError, match="unexpected non-OS error"):
        mb.post(rid, "non-oserror", sender="sender-1")

    assert rt_calls == 1
    msg_dir = _messages_dir(mailbox_brain, rid)
    assert _list_files_no_glob(msg_dir) == []
    assert _list_files_no_glob(msg_dir / "undelivered") == []


# ---------------------------------------------------------------------------
# Success compatibility, default wait timing, and R2 static reachability
# ---------------------------------------------------------------------------


def test_post_success_compatibility_wait_timing_and_r2_closure(
    mailbox_brain: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rid = "88888888-8888-4888-8888-888888888888"
    mb_default = Mailbox(root_dir=mailbox_brain)
    assert mb_default.retry_wait_sec == DEFAULT_POST_RETRY_WAIT_SEC == 0.1

    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda sec: sleeps.append(sec))

    msg_id, marker = mb_default.post(
        rid,
        "compat body",
        sender="sender-ok",
        title="Custom Title",
        priority="MESSAGE_PRIORITY_NORMAL",
    )
    assert sleeps == []
    assert uuid.UUID(msg_id)
    msg_dir = _messages_dir(mailbox_brain, rid)
    assert marker == msg_dir / "undelivered" / msg_id
    assert marker.is_file()

    payload = json.loads((msg_dir / f"{msg_id}.json").read_text(encoding="utf-8"))
    assert payload["id"] == msg_id
    assert payload["recipient"] == rid
    assert payload["sender"] == "sender-ok"
    assert payload["priority"] == "MESSAGE_PRIORITY_NORMAL"
    assert payload["renderDetails"] == {"messageTitle": "[sender-supplied] Custom Title"}
    assert payload["content"] == "compat body"
    assert isinstance(payload["timestamp"], str) and payload["timestamp"].endswith("Z")

    # R2: AgentKnock.send static closure must remain clean of adapters/_win_console/state_file/mailbox_ops
    closure = assert_send_closure_cannot_reach(
        REPO_ROOT / "agentknock" / "__init__.py",
        "send",
        package_root=REPO_ROOT,
        extra_roots=(("send", "AgentKnock"), ("post", "Mailbox")),
    )
    for forbidden in (
        "agentknock._adapter",
        "agentknock.core.state_file",
        "agentknock.core.mailbox_ops",
    ):
        assert forbidden not in closure
    assert not any(m.startswith("agentknock.adapters") for m in closure)
