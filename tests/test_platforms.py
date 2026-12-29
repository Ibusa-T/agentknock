# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Which conversations are Claude Code is data (registry / local file), not code."""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys
import tempfile
from typing import Iterator

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentknock._contract import AGY_BASE_SUBDIR
from agentknock import ops
from agentknock.core.platforms import CLAUDE_IDS_FILENAME, is_claude_id
from agentknock.core.registry import FileSystemAliasRegistry

A = "aaaaaaaa-0000-4000-8000-0000000000c1"
B = "bbbbbbbb-0000-4000-8000-0000000000a1"


@pytest.fixture
def base(monkeypatch) -> Iterator[Path]:
    # A short folder: mailbox paths are long, and Windows stops at 260 characters.
    with tempfile.TemporaryDirectory(prefix="ak_") as home:
        monkeypatch.setattr(Path, "home", staticmethod(lambda: Path(home)))
        path = Path(home) / AGY_BASE_SUBDIR
        path.mkdir(parents=True)
        yield path


@pytest.fixture
def reg(base) -> FileSystemAliasRegistry:
    return FileSystemAliasRegistry(base / "registry")


def _expire(base: Path, alias: str) -> None:
    path = base / "registry" / f"{alias}.json"
    entry = json.loads(path.read_text("utf-8"))
    entry["ttl"] = "2000-01-01T00:00:00Z"
    path.write_text(json.dumps(entry), encoding="utf-8")


def test_registered_claude_is_claude(base, reg):
    reg.register("reviewer", A, platform="claude")
    reg.register("coder", B, platform="agy")
    assert is_claude_id(A.upper(), base_dir=base)
    assert is_claude_id(A)  # default base is under the home folder
    assert not is_claude_id(B, base_dir=base)


def test_mark_survives_reregistration_by_a_sender(base, reg):
    reg.register("reviewer", A, platform="claude")
    reg.register("reviewer", A)
    assert is_claude_id(A, base_dir=base)


def test_mark_survives_expiry(base, reg):
    reg.register("reviewer", A, platform="claude")
    _expire(base, "reviewer")
    assert is_claude_id(A, base_dir=base)
    reg.register("reviewer", A)
    assert is_claude_id(A, base_dir=base)


def test_mark_is_dropped_when_another_conversation_takes_the_alias(base, reg):
    reg.register("reviewer", A, platform="claude")
    reg.register("reviewer", B, replace_from=A)
    assert not is_claude_id(B, base_dir=base)
    assert not is_claude_id(A, base_dir=base)


def test_an_agent_can_correct_its_own_mark(base, reg):
    reg.register("reviewer", A, platform="claude")
    reg.register("reviewer", A, platform="agy")
    assert not is_claude_id(A, base_dir=base)


@pytest.mark.parametrize("bad", ["Claude", "gemini", "", 1])
def test_unknown_platform_is_refused(base, reg, bad):
    with pytest.raises(ValueError, match="platform"):
        reg.register("reviewer", A, platform=bad)
    assert not (base / "registry" / "reviewer.json").exists()


@pytest.mark.parametrize(
    "text,expected",
    [
        (f'["{A}"]', True),
        (f'["{A.upper()}"]', True),
        (f'[1, null, "{A}"]', True),
        ("\ufeff" + f'["{A}"]', True),
        ("{broken", False),
        (f'{{"id": "{A}"}}', False),
        ("", False),
        ("[]", False),
    ],
)
def test_claude_ids_file(base, text, expected):
    (base / CLAUDE_IDS_FILENAME).write_text(text, encoding="utf-8")
    assert is_claude_id(A, base_dir=base) is expected
    assert is_claude_id(B, base_dir=base) is False


@pytest.mark.parametrize("bad", [None, 123, "", b"x"])
def test_non_ids_are_not_claude(base, bad):
    assert is_claude_id(bad, base_dir=base) is False


def test_send_to_expired_claude_only_posts(base, reg, monkeypatch):
    def _forbid(self, target_id):
        raise AssertionError("a Claude Code conversation must never be woken")

    monkeypatch.setattr(ops.AgyDeliveryAdapter, "wake", _forbid)
    reg.register("reviewer", A, platform="claude")
    _expire(base, "reviewer")
    result = ops.run_send(
        {
            "action": "send",
            "sender": "coder",
            "targets": [{"alias": "reviewer", "target_id": A, "content": "hi"}],
        }
    )
    assert result["ok"] is True
    assert result["results"][0]["woke"] is False
    assert result["results"][0]["wake_detail"] == "skipped_claude_mailbox_only"


def test_public_code_has_no_hard_coded_ids():
    uuid = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
    for path in (ROOT / "agentknock").rglob("*.py"):
        assert not uuid.search(path.read_text("utf-8")), path
