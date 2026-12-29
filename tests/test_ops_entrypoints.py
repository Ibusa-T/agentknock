# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The shipped runner (`agentknock.ops`) and the thin entry points around it."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _run(args: list[str], home: Path, **env_extra: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), **env_extra}
    return subprocess.run(
        [sys.executable, *args], cwd=str(ROOT), env=env, capture_output=True, timeout=60
    )


def _payload(tmp_path: Path, payload: object) -> str:
    path = tmp_path / "payload.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return str(path)


def test_run_op_is_the_ops_module():
    """Patching `run_op.<name>` must keep reaching the code that runs."""
    import run_op
    from agentknock import ops

    assert run_op is ops


def test_run_op_script_output_is_unchanged(tmp_path):
    proc = _run(["run_op.py", "--payload", _payload(tmp_path, {"action": "nope"})], tmp_path)
    assert proc.returncode == 1
    assert json.loads(proc.stdout) == {
        "ok": False,
        "action": "nope",
        "error_type": "ValueError",
        "error": "Unsupported or missing action: 'nope'",
    }


def test_run_op_help_keeps_its_name(tmp_path):
    proc = _run(["run_op.py", "--help"], tmp_path)
    assert proc.returncode == 0
    assert b"usage: run_op.py" in proc.stdout


@pytest.mark.parametrize(
    "payload",
    [
        {"action": "nope"},
        {"action": "status", "targets": []},
        {"action": "send", "sender": "", "targets": []},
        {"action": "register", "alias": "coder", "self_id": "me", "platform": "agy"},
        ["not", "an", "object"],
    ],
)
def test_op_matches_run_op(tmp_path, payload):
    path = _payload(tmp_path, payload)
    old = _run(["run_op.py", "--payload", path], tmp_path)
    new = _run(["-m", "agentknock", "op", "--payload", path], tmp_path)
    assert old.stdout.strip()
    assert (new.returncode, new.stdout) == (old.returncode, old.stdout)


def test_op_prints_utf8_when_piped_on_cp932(tmp_path):
    path = _payload(tmp_path, {"action": "絵文字🦀"})
    proc = _run(
        ["-m", "agentknock", "op", "--payload", path], tmp_path, PYTHONIOENCODING="cp932"
    )
    assert proc.returncode == 1
    assert json.loads(proc.stdout.decode("utf-8"))["action"] == "絵文字🦀"


def test_op_passes_the_output_locale(tmp_path):
    entry = tmp_path / ".gemini/antigravity-cli/registry/coder.json"
    entry.parent.mkdir(parents=True)
    owner = "bbbbbbbb-0000-4000-8000-0000000000a1"
    entry.write_text(
        json.dumps({"alias": "coder", "conversation_id": owner, "ttl": "2999-01-01T00:00:00Z"}),
        encoding="utf-8",
    )
    path = _payload(
        tmp_path,
        {
            "action": "register",
            "alias": "coder",
            "self_id": "aaaaaaaa-0000-4000-8000-0000000000c1",
            "platform": "agy",
        },
    )
    proc = _run(
        ["-m", "agentknock", "op", "--payload", path, "--output-locale", "ja"], tmp_path
    )
    out = json.loads(proc.stdout.decode("utf-8"))
    assert out["error_type"] == "alias_conflict"
    assert "別の別名" in out["hint"]


def test_op_without_payload_exits_2(tmp_path):
    proc = _run(["-m", "agentknock", "op"], tmp_path)
    assert proc.returncode == 2
    assert proc.stdout == b""


def test_console_script_is_declared():
    text = (ROOT / "pyproject.toml").read_text("utf-8")
    assert '[project.scripts]\nagentknock = "agentknock.cli:main"\n' in text
