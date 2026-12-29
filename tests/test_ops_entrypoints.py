# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The shipped runner (`agentknock.ops`) and the thin entry points around it."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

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
