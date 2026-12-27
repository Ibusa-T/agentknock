# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
N1-N5 tests ensuring agentknock installs and runs without native/Cython builds.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tomllib


REPO_ROOT = Path(__file__).resolve().parent.parent


def test_n1_pyproject_has_no_cython_or_ext_modules() -> None:
    """N1: pyproject.toml does not require Cython or declare ext-modules."""
    raw = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    data = tomllib.loads(raw)

    build_requires = data.get("build-system", {}).get("requires", [])
    for req in build_requires:
        assert "cython" not in str(req).lower(), (
            f"Unexpected Cython build requirement in pyproject.toml: {req!r}"
        )

    classifiers = data.get("project", {}).get("classifiers", [])
    for cls in classifiers:
        assert "Cython" not in str(cls), (
            f"Unexpected Cython classifier in pyproject.toml: {cls!r}"
        )

    setuptools_cfg = data.get("tool", {}).get("setuptools", {})
    assert "ext-modules" not in setuptools_cfg
    assert "ext_modules" not in setuptools_cfg
    assert "ext-modules" not in raw
    assert "ext_modules" not in raw


def test_n2_no_setup_or_cython_sources_and_clean_manifest() -> None:
    """N2: Repo root has no setup.py/*.pyx/*.c and MANIFEST.in omits them."""
    assert not (REPO_ROOT / "setup.py").exists(), "setup.py must be removed"
    assert list(REPO_ROOT.glob("*.pyx")) == [], "*.pyx must not exist at repo root"
    assert list(REPO_ROOT.glob("*.c")) == [], "*.c must not exist at repo root"

    manifest_lines = [
        line.strip()
        for line in (REPO_ROOT / "MANIFEST.in").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    for line in manifest_lines:
        tokens = [tok.lower() for tok in line.split()]
        assert not any(tok.endswith(".pyx") for tok in tokens), (
            f"MANIFEST.in still references .pyx: {line!r}"
        )
        assert not any(tok.endswith(".c") for tok in tokens), (
            f"MANIFEST.in still references .c: {line!r}"
        )
        assert "setup.py" not in tokens, (
            f"MANIFEST.in still references setup.py: {line!r}"
        )


def test_n3_importing_adapters_does_not_mutate_sys_path() -> None:
    """N3: Importing agy and _adapter leaves sys.path unchanged."""
    probe = (
        "import pathlib, sys\n"
        f"_root = str(pathlib.Path({str(REPO_ROOT)!r}).resolve())\n"
        "sys.path.insert(0, _root)\n"
        "before = list(sys.path)\n"
        "import agentknock.adapters.agy\n"
        "import agentknock._adapter\n"
        "after = list(sys.path)\n"
        "assert after == before, f'sys.path mutated: before={before!r}, after={after!r}'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", probe],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"N3 failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


def test_n4_shadow_win_console_on_pythonpath_does_not_hijack_adapters(tmp_path: Path) -> None:
    """N4: A fake top-level _win_console.py on PYTHONPATH must not replace ctypes backend."""
    fake_mod = tmp_path / "_win_console.py"
    fake_mod.write_text(
        '_BACKEND = "cython"\n'
        "def inject_console_input_verified(*args, **kwargs):\n"
        '    return (False, "fake_shadow_win_console", 999)\n'
        "def find_process_by_lock_path(*args, **kwargs):\n"
        "    return (999999, 123456)\n",
        encoding="utf-8",
        newline="\n",
    )

    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([str(tmp_path), str(REPO_ROOT)])

    probe = (
        "import _win_console as shadow\n"
        "assert shadow._BACKEND == 'cython'\n"
        "import agentknock.adapters.agy as agy_mod\n"
        "import agentknock._adapter as legacy_adp\n"
        "assert agy_mod._win_console is not None\n"
        "assert agy_mod._win_console._BACKEND == 'ctypes'\n"
        "assert agy_mod._win_console.__name__ == 'agentknock.adapters._win_console_ctypes'\n"
        "assert legacy_adp._win_console is not None\n"
        "assert legacy_adp._win_console._BACKEND == 'ctypes'\n"
        "assert legacy_adp._win_console.__name__ == 'agentknock.adapters._win_console_ctypes'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"N4 failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


def test_n5_adapters_and_legacy_modules_import_when_win_console_blocked() -> None:
    """N5: Blocking top-level _win_console still allows adapter & legacy imports via ctypes."""
    probe = (
        "import pathlib, sys\n"
        f"_root = str(pathlib.Path({str(REPO_ROOT)!r}).resolve())\n"
        "sys.path.insert(0, _root)\n"
        "sys.modules['_win_console'] = None\n"
        "import agentknock.adapters.agy as agy_mod\n"
        "import agentknock._adapter as legacy_adp\n"
        "import console_injector\n"
        "import _contract\n"
        "import _registry\n"
        "assert agy_mod._win_console is not None\n"
        "assert agy_mod._win_console._BACKEND == 'ctypes'\n"
        "assert agy_mod._win_console.__name__ == 'agentknock.adapters._win_console_ctypes'\n"
        "assert legacy_adp._win_console is not None\n"
        "assert legacy_adp._win_console._BACKEND == 'ctypes'\n"
        "assert legacy_adp._win_console.__name__ == 'agentknock.adapters._win_console_ctypes'\n"
        "for name in ('console_injector', '_contract', '_registry'):\n"
        "    assert name in sys.modules\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", probe],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"N5 failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
