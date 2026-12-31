# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for the deprecated `agentknock` compatibility forwarding package."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib

import pytest

COMPAT_ROOT = Path(__file__).resolve().parent.parent

_ALL_SUBMODULES = (
    "_contract",
    "cli",
    "mcp_server",
    "ops",
    "testing",
    "topics",
    "core",
    "core.mailbox",
    "core.mailbox_ops",
    "core.notifier",
    "core.pathsafe",
    "core.platforms",
    "core.probe",
    "core.procid",
    "core.registry",
    "core.state_file",
    "core.wait",
    "core.waitnotice",
    "core.watcher",
    "adapters",
    "adapters._win_console_ctypes",
    "adapters.agy",
    "adapters.callback",
    "adapters.outbox",
)


def _run_py(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def test_import_emits_deprecation_warning(tmp_path: Path) -> None:
    proc = _run_py(
        [
            "-Wd",
            "-c",
            "import warnings; import agentknock; print('IMPORTED_OK')",
        ],
        cwd=tmp_path,
    )
    assert proc.returncode == 0, proc.stderr
    assert "IMPORTED_OK" in proc.stdout
    assert "DeprecationWarning" in proc.stderr
    assert "2027-03-31" in proc.stderr
    assert "wakebit" in proc.stderr


def test_top_level_aliases_and_identity(tmp_path: Path) -> None:
    script = (
        "import agentknock, wakebit\n"
        "for attr in ('send', 'list_recipients', 'register_self', 'unregister_self', 'configure_default', 'Wakebit'):\n"
        "    assert getattr(agentknock, attr) is getattr(wakebit, attr), attr\n"
        "assert agentknock.AgentKnock is wakebit.Wakebit\n"
        "print('TOPLEVEL_OK')\n"
    )
    proc = _run_py(["-c", script], cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert "TOPLEVEL_OK" in proc.stdout


@pytest.mark.parametrize("order", ("agentknock_first", "wakebit_first"))
def test_submodules_alias_same_objects_and_isinstance(tmp_path: Path, order: str) -> None:
    imports = "\n".join(f"import agentknock.{sub}, wakebit.{sub}" for sub in _ALL_SUBMODULES)
    checks = "\n".join(
        f"assert sys.modules['agentknock.{sub}'] is sys.modules['wakebit.{sub}'], '{sub}'"
        for sub in _ALL_SUBMODULES
    )
    first = "import agentknock\nimport wakebit" if order == "agentknock_first" else "import wakebit\nimport agentknock"
    script = (
        "import pathlib, sys\n"
        f"{first}\n"
        f"{imports}\n"
        f"{checks}\n"
        "from agentknock.core.mailbox import Mailbox as AKMailbox\n"
        "from wakebit.core.mailbox import Mailbox as WKMailbox\n"
        "assert AKMailbox is WKMailbox\n"
        f"inst = AKMailbox(root_dir=pathlib.Path({str(tmp_path / 'brain')!r}))\n"
        "assert isinstance(inst, WKMailbox)\n"
        "try:\n"
        "    import agentknock.does_not_exist\n"
        "except ModuleNotFoundError:\n"
        "    pass\n"
        "else:\n"
        "    raise AssertionError('Expected ModuleNotFoundError')\n"
        "print('SUBMODULES_OK')\n"
    )
    proc = _run_py(["-c", script], cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert "SUBMODULES_OK" in proc.stdout


def test_python_m_agentknock_and_console_script_forwarding(tmp_path: Path) -> None:
    payload = tmp_path / "payload.json"
    payload.write_text(json.dumps({"action": "nope"}), encoding="utf-8")

    wakebit_proc = _run_py(["-m", "wakebit", "op", "--payload", str(payload)], cwd=tmp_path)
    mod_proc = _run_py(["-m", "agentknock", "op", "--payload", str(payload)], cwd=tmp_path)

    assert mod_proc.returncode == wakebit_proc.returncode == 1
    assert mod_proc.stdout == wakebit_proc.stdout
    assert json.loads(mod_proc.stdout)["error_type"] == "ValueError"
    assert "agentknock は wakebit に改名されました" in mod_proc.stderr
    assert "agentknock was renamed to wakebit" in mod_proc.stderr
    assert mod_proc.stderr.count("2027-03-31") == 2

    for subcmd in ("watch", "wait"):
        help_proc = _run_py(["-m", "agentknock", subcmd, "--help"], cwd=tmp_path)
        assert help_proc.returncode == 0, help_proc.stderr
        assert "--target" in help_proc.stdout
        assert "agentknock は wakebit に改名されました" in help_proc.stderr

    scripts_dir = Path(sys.executable).parent
    exe_candidate = scripts_dir / ("agentknock.exe" if sys.platform == "win32" else "agentknock")
    script_path = exe_candidate if exe_candidate.is_file() else shutil.which("agentknock")
    if script_path is not None:
        cli_proc = subprocess.run(
            [str(script_path), "op", "--payload", str(payload)],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        assert cli_proc.returncode == wakebit_proc.returncode == 1
        assert cli_proc.stdout == wakebit_proc.stdout
        assert "agentknock は wakebit に改名されました" in cli_proc.stderr


def test_compat_pyproject_metadata() -> None:
    data = tomllib.loads((COMPAT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    proj = data["project"]
    assert proj["name"] == "agentknock"
    assert proj["version"] == "0.8.0"
    assert "wakebit>=0.8.0,<0.9" in proj["dependencies"]
    assert proj["license"] == "AGPL-3.0-or-later"
    assert proj["scripts"]["agentknock"] == "agentknock._compat_cli:main"
    assert (COMPAT_ROOT / "LICENSE").is_file()
    assert (COMPAT_ROOT / "README.md").is_file()
