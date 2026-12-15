# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
D7: Clean import verification for all distributable agentknock modules.

Each module declared in `pyproject.toml` (`packages` and `py-modules`) is
imported in a fresh `python -I` isolated subprocess to verify zero implicit
dependency on `conftest.py`, `PYTHONPATH`, user site-packages, or compiled
native extensions (`_win_console` falls back cleanly to ctypes).
"""
from __future__ import annotations

from pathlib import Path
import re
import subprocess
import sys
import tomllib

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
_MOD_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")


def _discover_distributable_modules() -> tuple[str, ...]:
    """Enumerate all importable modules covered by `[tool.setuptools]`."""
    data = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
    setuptools_cfg = data.get("tool", {}).get("setuptools", {})
    packages = list(setuptools_cfg.get("packages", []))
    py_modules = list(setuptools_cfg.get("py-modules", []))

    modules: set[str] = set()
    for pkg in packages:
        pkg_dir = REPO_ROOT.joinpath(*pkg.split("."))
        assert pkg_dir.is_dir(), f"Configured package directory missing: {pkg_dir}"
        init_file = pkg_dir / "__init__.py"
        assert init_file.is_file(), f"Package __init__.py missing: {init_file}"
        modules.add(pkg)
        for py_file in sorted(pkg_dir.glob("*.py")):
            if py_file.name == "__init__.py":
                continue
            modules.add(f"{pkg}.{py_file.stem}")

    for mod in py_modules:
        mod_file = REPO_ROOT / f"{mod}.py"
        assert mod_file.is_file(), f"Configured py-module missing: {mod_file}"
        modules.add(mod)

    result = tuple(sorted(modules))
    for name in result:
        assert _MOD_NAME_RE.fullmatch(name), f"Unexpected module name: {name!r}"
    return result


DISTRIBUTABLE_MODULES: tuple[str, ...] = _discover_distributable_modules()


def _run_isolated_import(probe_body: str) -> subprocess.CompletedProcess[str]:
    script = (
        "import pathlib, sys\n"
        f"_root = pathlib.Path({str(REPO_ROOT)!r}).resolve()\n"
        "sys.path.insert(0, str(_root))\n"
        f"{probe_body}\n"
    )
    return subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize("module_name", DISTRIBUTABLE_MODULES)
def test_distributable_module_clean_import_isolated(module_name: str) -> None:
    """Each distributable module imports cleanly inside a fresh `python -I` process."""
    probe = (
        f"import {module_name}\n"
        f"mod = sys.modules[{module_name!r}]\n"
        "mod_file = getattr(mod, '__file__', None)\n"
        "assert mod_file is not None, f'missing __file__ for {mod}'\n"
        "assert pathlib.Path(mod_file).resolve().is_relative_to(_root), (\n"
        "    f'imported from outside repo: {mod_file}'\n"
        ")\n"
    )
    proc = _run_isolated_import(probe)
    assert proc.returncode == 0, (
        f"`python -I` import failed for {module_name!r} "
        f"(rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )


def test_clean_import_without_native_cython_extension() -> None:
    """Adapter and CLI modules import via ctypes fallback when `_win_console` is absent."""
    probe = (
        "sys.modules['_win_console'] = None\n"
        "import agentknock.adapters.agy as agy_mod\n"
        "import agentknock._adapter as legacy_adp\n"
        "import agentknock.cli\n"
        "import console_injector\n"
        "assert agy_mod._win_console is not None\n"
        "assert agy_mod._win_console._BACKEND == 'ctypes'\n"
        "assert legacy_adp._win_console is not None\n"
        "assert legacy_adp._win_console._BACKEND == 'ctypes'\n"
        "assert 'pyximport' not in sys.modules\n"
    )
    proc = _run_isolated_import(probe)
    assert proc.returncode == 0, (
        f"ctypes fallback import failed in `python -I`:\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )


@pytest.mark.parametrize(
    "module_name",
    (
        "agentknock",
        "agentknock.adapters._win_console_ctypes",
        "agentknock.adapters.agy",
        "agentknock._adapter",
        "console_injector",
    ),
)
def test_windows_specific_modules_do_not_crash_on_import_non_win32(
    module_name: str,
) -> None:
    """Windows-targeted modules do not raise during import on non-win32 platforms."""
    probe = (
        "sys.platform = 'linux'\n"
        f"import {module_name}\n"
        f"assert {module_name!r} in sys.modules\n"
    )
    proc = _run_isolated_import(probe)
    assert proc.returncode == 0, (
        f"non-win32 simulated `python -I` import failed for {module_name!r}:\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
