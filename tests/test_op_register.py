# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""`register`: an agent writes its own alias, ID and platform into the registry."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
from typing import Iterator

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentknock import ops
from agentknock._contract import AGY_BASE_SUBDIR
from agentknock.core.registry import FileSystemAliasRegistry

A = "aaaaaaaa-0000-4000-8000-0000000000c1"
B = "bbbbbbbb-0000-4000-8000-0000000000a1"


@pytest.fixture
def registry(monkeypatch) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="ak_") as home:
        monkeypatch.setattr(Path, "home", staticmethod(lambda: Path(home)))
        yield Path(home) / AGY_BASE_SUBDIR / "registry"


def _entry(registry: Path, alias: str = "coder") -> dict:
    return json.loads((registry / f"{alias}.json").read_text("utf-8"))


def _payload(**over) -> dict:
    return {"action": "register", "alias": "coder", "self_id": A, "platform": "claude", **over}


def test_register_writes_the_mark_and_expiry(registry):
    out = ops.dispatch(_payload(role="Reviewer"))
    entry = _entry(registry)
    assert out == {
        "ok": True,
        "action": "register",
        "alias": "coder",
        "platform": "claude",
        "expires_at": entry["ttl"],
    }
    assert (entry["conversation_id"], entry["platform"], entry["role"]) == (A, "claude", "Reviewer")


def test_register_again_extends_the_expiry(registry):
    ops.dispatch(_payload())
    entry = _entry(registry)
    entry["ttl"] = "2000-01-01T00:00:00Z"
    (registry / "coder.json").write_text(json.dumps(entry), encoding="utf-8")
    out = ops.dispatch(_payload())
    assert datetime.fromisoformat(out["expires_at"].replace("Z", "+00:00")) > datetime.now(timezone.utc)


def test_upper_case_id_is_stored_in_lower_case(registry):
    """Mailbox folders and locks use the lower-case form."""
    ops.dispatch(_payload(self_id=A.upper()))
    assert _entry(registry)["conversation_id"] == A


@pytest.mark.parametrize("locale,word", [("en", "different alias"), ("ja", "別の別名")])
def test_alias_in_use_is_refused(registry, tmp_path, capsys, locale, word):
    FileSystemAliasRegistry(registry).register("coder", B, platform="agy")
    path = tmp_path / "p.json"
    path.write_text(json.dumps(_payload()), encoding="utf-8")
    code = ops.main(["--payload", str(path), "--output-locale", locale])
    stdout = capsys.readouterr().out
    out = json.loads(stdout)
    assert code == 1 and out["ok"] is False and out["error_type"] == "alias_conflict"
    assert word in out["hint"]
    assert B not in stdout and _entry(registry)["conversation_id"] == B


def test_replace_from_takes_the_alias_over(registry):
    FileSystemAliasRegistry(registry).register("coder", B, platform="agy")
    ops.dispatch(_payload(replace_from=B))
    assert _entry(registry)["conversation_id"] == A


@pytest.mark.parametrize("bad", ["<your id>", "coder", "", None, 5, "../x", A + " ", A + "\n"])
def test_self_id_must_be_a_conversation_id(registry, bad):
    with pytest.raises(ValueError, match="self_id"):
        ops.dispatch(_payload(self_id=bad))
    assert not registry.exists()


@pytest.mark.parametrize("bad", [None, "gemini", "Claude", "", ["agy"]])
def test_platform_is_required(registry, bad):
    with pytest.raises(ValueError, match="payload 'platform' must be 'agy' or 'claude'"):
        ops.dispatch(_payload(platform=bad))
    assert not registry.exists()


@pytest.mark.parametrize("bad", [None, "", "a b", A, 3])
def test_alias_must_be_valid(registry, bad):
    with pytest.raises(ValueError, match="alias"):
        ops.dispatch(_payload(alias=bad))
    assert not registry.exists()


def test_role_must_be_text(registry):
    with pytest.raises(ValueError, match="role"):
        ops.dispatch(_payload(role=["x"]))
    assert not registry.exists()


@pytest.mark.parametrize("locale", ["en", "ja"])
def test_the_hint_describes_what_register_accepts(registry, tmp_path, capsys, locale):
    """An agent that restarts gets a new ID; its old alias is held for up to 24 hours."""
    ops.dispatch(_payload(self_id=B))
    path = tmp_path / "p.json"
    path.write_text(json.dumps(_payload()), encoding="utf-8")
    ops.main(["--payload", str(path), "--output-locale", locale])
    hint = json.loads(capsys.readouterr().out)["hint"]
    assert '"replace_from"' in hint
    assert "target" not in hint and "unregister_self" not in hint


@pytest.mark.parametrize("action", ["send", "start"])
def test_a_message_keeps_the_role_the_agent_registered(registry, action):
    ops.dispatch(_payload(role="Reviewer"))
    target = {"alias": "coder", "target_id": A, "content": "hi"}
    ops.dispatch({"action": action, "sender": B, "targets": [target]})
    assert (_entry(registry)["role"], _entry(registry)["platform"]) == ("Reviewer", "claude")


@pytest.mark.parametrize("action", ["send", "start"])
def test_a_sender_can_still_name_the_role(registry, action):
    ops.dispatch(_payload(role="Reviewer"))
    target = {"alias": "coder", "target_id": A, "content": "hi", "role": "Lead"}
    ops.dispatch({"action": action, "sender": B, "targets": [target]})
    assert _entry(registry)["role"] == "Lead"


def test_a_role_does_not_pass_to_another_conversation(registry):
    ops.dispatch(_payload(self_id=B, role="Reviewer"))
    target = {
        "alias": "coder", "target_id": A, "content": "hi", "is_claude": True, "replace_from": B,
    }
    ops.dispatch({"action": "send", "sender": B, "targets": [target]})
    assert _entry(registry)["role"] == "Agent"
