# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""T17: R2 AST closure tests verifying send/start/reply never reach waitnotice/procid/OpenProcess."""
from __future__ import annotations

from pathlib import Path

from wakebit.testing import (
    DEFAULT_FORBIDDEN_SYMBOLS,
    assert_send_closure_cannot_reach,
)

_PKG_ROOT = Path(__file__).resolve().parent.parent

_WAIT_NOTICE_FORBIDDEN = DEFAULT_FORBIDDEN_SYMBOLS | frozenset(
    {
        "procid",
        "waitnotice",
        "announce_waiting",
        "check_wait_notice",
        "get_process_start_time",
        "current_process_identity",
        "process_matches",
        "WaitNoticeHandle",
    }
)


def test_t17_send_and_topics_closure_cannot_reach_waitnotice_or_procid() -> None:
    """
    R2 static closure invariant:
    `wakebit.send`, `Wakebit.send`, `Wakebit.start`, `Wakebit.reply`, `TopicMessenger.start/reply`,
    `Mailbox.post`, `FileSystemAliasRegistry.resolve`, and `FileLockLivenessProbe.is_alive`
    must not reach `waitnotice`, `procid`, `OpenProcess`, `GetProcessTimes`, or `ops`.
    """
    closure = assert_send_closure_cannot_reach(
        _PKG_ROOT / "wakebit" / "__init__.py",
        entry_func_name="send",
        package_root=_PKG_ROOT,
        forbidden_symbols=_WAIT_NOTICE_FORBIDDEN,
        extra_roots=(
            ("send", "Wakebit"),
            ("start", "Wakebit"),
            ("reply", "Wakebit"),
            ("start", "TopicMessenger"),
            ("reply", "TopicMessenger"),
            ("post", "Mailbox"),
            ("resolve", "FileSystemAliasRegistry"),
            ("is_alive", "FileLockLivenessProbe"),
        ),
    )

    for required in (
        "wakebit",
        "wakebit.core.mailbox",
        "wakebit.core.registry",
        "wakebit.core.probe",
        "wakebit.topics",
    ):
        assert required in closure
    assert "wakebit.core.waitnotice" not in closure
    assert "wakebit.core.procid" not in closure
    assert "wakebit.ops" not in closure
    assert not any(m.startswith("wakebit.adapters") for m in closure)
