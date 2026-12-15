# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
D6: Packaging consistency.

Reads `[tool.setuptools]` from `pyproject.toml` and verifies:
  (a) every dotted name in `packages` and `py-modules` points to an actual
      file in the repository, and no runtime root `.py` is left unclassified;
  (b) every module that WILL be shipped (via `packages` / `py-modules`) only
      imports modules that will ALSO be shipped — i.e. no shipped module
      depends on a root file that is deliberately excluded from the wheel
      (notably `run_op.py` and `live_typing_guard_demo.py`).

Scope reference: `agent_docs/think/agentknock_dependency_audit_and_test_spec.md`
§2 D6 and §4 (Claude-side coder assignment, 2026-12-15 by d4).

The `tests/_depgraph.py` AST helper from coder-A is not yet landed when this
file is first authored, so a small local AST helper is used below. If
`_depgraph.py` later lands with a compatible API, this file can be migrated
to import from it without changing the assertions.
"""
from __future__ import annotations

import ast
import tomllib
from pathlib import Path
from typing import Iterable, Optional

import pytest


# ---------------------------------------------------------------------------
# Repo layout: resolve to the agentknock submodule root (the dir that holds
# pyproject.toml + agentknock/ + root py-modules).
# ---------------------------------------------------------------------------
_AGY_ROOT: Path = Path(__file__).resolve().parent.parent
_PYPROJECT: Path = _AGY_ROOT / "pyproject.toml"


# ---------------------------------------------------------------------------
# ORPHAN_ALLOWLIST: root `.py` files that are intentionally NOT shipped. Any
# new root `.py` added outside this list must either be added to `py-modules`
# in `pyproject.toml` or added here with a one-line reason (spec §4 bullet 3).
# ---------------------------------------------------------------------------
_ORPHAN_ALLOWLIST: dict[str, str] = {
    # Operational fixed-command CLI runner for inter-agent comms (OPERATIONS.md
    # §エージェント間のコミニュケーション規約). Invoked via `uv run … run_op.py`
    # from fixed brain paths; never shipped to end users via wheel/sdist.
    "run_op": "operational CLI runner (fixed-command method); not a library module",
    # Manual live-test harness used in orchestrator-attended debugging of
    # Phase 1-B typing-guard real-console behavior (see agentknock_v034_...
    # longpause_spec §9). Not a library module.
    "live_typing_guard_demo": "manual live-test harness; not a library module",
    # Cython extension build script; build-time only, never imported at runtime.
    "setup": "build-time setup.py (Cython extension); not a runtime module",
}


# ---------------------------------------------------------------------------
# Small AST helpers (will be replaced by `tests/_depgraph.py` from coder-A
# once that lands; kept local for now per spec §4 "自分のファイル内の小さな
# ヘルパー" allowance).
# ---------------------------------------------------------------------------


def _load_setuptools_config() -> dict[str, list[str]]:
    """Parse `[tool.setuptools].packages` and `[tool.setuptools].py-modules`."""
    with _PYPROJECT.open("rb") as f:
        doc = tomllib.load(f)
    section = doc.get("tool", {}).get("setuptools", {})
    return {
        "packages": list(section.get("packages", [])),
        "py-modules": list(section.get("py-modules", [])),
    }


def _package_dir(pkg_dotted: str) -> Path:
    """Repo path for a dotted package name (e.g. `agentknock.core` → …/agentknock/core)."""
    return _AGY_ROOT / pkg_dotted.replace(".", "/")


def _module_source_path(dotted: str) -> Optional[Path]:
    """
    Resolve a dotted module name to its source file path within the agentknock
    repo, returning None for anything that lives outside the repo (stdlib,
    third-party installs). Prefers `<path>.py`; falls back to `<path>/__init__.py`.
    """
    rel = dotted.replace(".", "/")
    for candidate in (_AGY_ROOT / f"{rel}.py", _AGY_ROOT / rel / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _enumerate_distributed_modules() -> set[str]:
    """
    Return the set of dotted module names that ship via wheel/sdist, computed
    from `[tool.setuptools] packages` + `py-modules`. For each listed package
    we add the package itself plus every direct `.py` submodule (not recursed
    into un-listed sub-packages, which would be a D4 orphan issue, not D6).
    """
    cfg = _load_setuptools_config()
    out: set[str] = set()
    for pkg in cfg["packages"]:
        pkg_dir = _package_dir(pkg)
        if (pkg_dir / "__init__.py").is_file():
            out.add(pkg)
        if pkg_dir.is_dir():
            for p in pkg_dir.iterdir():
                if p.is_file() and p.suffix == ".py" and p.stem != "__init__":
                    out.add(f"{pkg}.{p.stem}")
    for mod in cfg["py-modules"]:
        out.add(mod)
    return out


def _root_py_stems() -> set[str]:
    """Stems of top-level `.py` files directly under the agentknock root."""
    return {p.stem for p in _AGY_ROOT.glob("*.py") if p.is_file()}


def _resolve_relative_import(
    importer_dotted: str, level: int, module_part: Optional[str]
) -> Optional[str]:
    """
    Resolve a relative `from .x import y` to its absolute dotted name,
    anchored at the IMPORTER's dotted name. Returns None if `level` escapes
    the importer's package root.
    """
    parts = importer_dotted.split(".")
    # For a module file `pkg.sub.mod`, level=1 means the parent package (`pkg.sub`).
    # For a package `__init__.py` of `pkg.sub`, level=1 also means `pkg.sub`.
    # We treat all modules uniformly: strip `level` trailing parts.
    if level > len(parts):
        return None
    base = parts[: len(parts) - level + 1] if level > 0 else parts
    # Re-adjust: a module file `pkg.sub.mod` with `from . import x` (level=1)
    # should resolve inside `pkg.sub`, i.e. drop the final `mod` segment.
    # Our convention: `importer_dotted` is the module's own dotted name.
    if level >= 1:
        # drop the module name itself; `level` additional parents are dropped.
        base = parts[: max(0, len(parts) - level)]
    if module_part:
        return ".".join([*base, module_part]) if base else module_part
    return ".".join(base) if base else None


def _extract_imports(importer_dotted: str) -> set[str]:
    """
    Static AST scan for all `import X` / `from X import Y` targets reachable
    from the top-level and nested statements of the given module. For each
    `import a.b.c` we emit both `a` (top-level) and `a.b.c` (full dotted),
    so the caller can match by whichever granularity it cares about.
    """
    path = _module_source_path(importer_dotted)
    if path is None:
        return set()
    try:
        source = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return set()
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError:
        return set()

    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                full = alias.name
                if full:
                    out.add(full)
                    out.add(full.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                resolved = _resolve_relative_import(
                    importer_dotted, node.level, node.module
                )
                if resolved:
                    out.add(resolved)
                    out.add(resolved.split(".", 1)[0])
            else:
                if node.module:
                    out.add(node.module)
                    out.add(node.module.split(".", 1)[0])
    return out


def _format_sorted(items: Iterable[str]) -> str:
    return ", ".join(sorted(items)) or "(none)"


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_pyproject_has_setuptools_packages_and_py_modules():
    """
    Baseline: `[tool.setuptools]` exists in `pyproject.toml` and declares BOTH
    `packages` (for `agentknock/`) and `py-modules` (for root flat modules).
    If this fails every downstream D6 assertion is meaningless.
    """
    cfg = _load_setuptools_config()
    assert cfg["packages"], (
        "pyproject.toml [tool.setuptools] must declare `packages` "
        "for the agentknock package tree."
    )
    assert cfg["py-modules"], (
        "pyproject.toml [tool.setuptools] must declare `py-modules` "
        "for root flat modules (v0.2 compat: console_injector, _contract, _registry; _watcher removed in v0.4 Step2a)."
    )


def test_packages_listed_in_pyproject_actually_exist():
    """
    D6 (a): every dotted name in `[tool.setuptools] packages` points to an
    actual directory + `__init__.py` under the agentknock repo root.
    """
    cfg = _load_setuptools_config()
    missing: list[str] = []
    for pkg in cfg["packages"]:
        init_path = _package_dir(pkg) / "__init__.py"
        if not init_path.is_file():
            missing.append(f"{pkg} → expected {init_path}")
    assert not missing, (
        f"[tool.setuptools] packages listed but missing on disk:\n  "
        + "\n  ".join(missing)
    )


def test_py_modules_listed_in_pyproject_actually_exist():
    """
    D6 (a): every bare module in `[tool.setuptools] py-modules` has a
    corresponding `.py` file at the agentknock repo root.
    """
    cfg = _load_setuptools_config()
    missing: list[str] = []
    for mod in cfg["py-modules"]:
        mod_path = _AGY_ROOT / f"{mod}.py"
        if not mod_path.is_file():
            missing.append(f"{mod} → expected {mod_path}")
    assert not missing, (
        f"[tool.setuptools] py-modules listed but missing on disk:\n  "
        + "\n  ".join(missing)
    )


def test_all_root_py_files_are_classified_shipped_or_orphan_allowlisted():
    """
    D6 (a) / spec §2 D6 closing clause: every root `.py` file must be either
    (1) listed in `py-modules` (shipped), or
    (2) in `_ORPHAN_ALLOWLIST` (deliberately non-shipped, with a 1-line reason).

    This catches the "oops, I added a new top-level module but forgot to
    update pyproject.toml" bug — the wheel would silently ship without it.
    """
    cfg = _load_setuptools_config()
    shipped_roots = set(cfg["py-modules"])
    allowlisted = set(_ORPHAN_ALLOWLIST)
    classified = shipped_roots | allowlisted
    actual_roots = _root_py_stems()
    unclassified = actual_roots - classified
    assert not unclassified, (
        f"root .py files neither in `py-modules` nor in _ORPHAN_ALLOWLIST: "
        f"{{{_format_sorted(unclassified)}}}. "
        f"If a new module is meant to ship, add it to [tool.setuptools] py-modules. "
        f"If it is deliberately non-shipped, add it to _ORPHAN_ALLOWLIST with a "
        f"1-line reason (spec §4)."
    )


def test_orphan_allowlist_entries_exist_on_disk():
    """
    Hygiene: every entry in `_ORPHAN_ALLOWLIST` must still exist as a root
    `.py` file. A rename/removal without updating the allowlist leaves dead
    reasons behind and dilutes the meaning of the list.
    """
    actual_roots = _root_py_stems()
    stale = [name for name in _ORPHAN_ALLOWLIST if name not in actual_roots]
    assert not stale, (
        f"_ORPHAN_ALLOWLIST entries have no corresponding root .py file: "
        f"{stale}. Remove or rename them in test_packaging_consistency.py."
    )


def test_distributed_modules_do_not_import_non_distributed_root_modules():
    """
    D6 (b): for every module that ships (packages/*.py + py-modules), none of
    its static AST imports resolve to a root `.py` file that is NOT shipped.

    Catches: wheel install succeeds, user does `import agentknock`, and it
    blows up at runtime because some internal module imports `run_op` or
    `live_typing_guard_demo` which were never bundled.
    """
    distributed = _enumerate_distributed_modules()
    non_distributed_root = _root_py_stems() - set(_load_setuptools_config()["py-modules"])
    # `setup` is a build-time script, not importable at runtime; the AST pass
    # on distributed modules should never reach it anyway, but we treat it the
    # same as any other non-shipped root for this check.
    violations: list[str] = []
    for mod in sorted(distributed):
        for imported in _extract_imports(mod):
            if imported in non_distributed_root:
                violations.append(f"{mod} → {imported}")
    assert not violations, (
        "Distributed modules depend on root `.py` files that are NOT shipped "
        f"(see [tool.setuptools] py-modules). These imports would ImportError "
        f"at runtime in a wheel install:\n  "
        + "\n  ".join(violations)
    )


@pytest.mark.parametrize(
    "orphan",
    [
        pytest.param("run_op", id="run_op-non-shipped-operational-cli"),
        pytest.param(
            "live_typing_guard_demo",
            id="live_typing_guard_demo-non-shipped-manual-harness",
        ),
    ],
)
def test_specific_non_shipped_root_modules_have_no_inbound_dependency(orphan):
    """
    Spec §2 D6 explicit clause: `run_op` and `live_typing_guard_demo` must
    NOT be imported by any distributed module. Called out separately so that
    a regression on either shows up as a named test, not just a generic
    "distributed imports non-distributed" diff.
    """
    distributed = _enumerate_distributed_modules()
    offenders = [
        mod for mod in sorted(distributed) if orphan in _extract_imports(mod)
    ]
    assert not offenders, (
        f"`{orphan}` is non-shipped (see test_packaging_consistency._ORPHAN_ALLOWLIST) "
        f"but is imported by distributed module(s): {offenders}. "
        f"This would ImportError at wheel install time."
    )


def test_packages_declaration_covers_every_init_py_under_agentknock():
    """
    D6 (a) extension: every `agentknock/**/__init__.py` must have its dotted
    package name present in `[tool.setuptools] packages`. Without this,
    adding a new sub-package (e.g. `agentknock/transport/`) would silently
    fall off the wheel and users would hit ImportError.
    """
    cfg = _load_setuptools_config()
    declared = set(cfg["packages"])
    agentknock_dir = _AGY_ROOT / "agentknock"
    missing: list[str] = []
    for init_py in agentknock_dir.rglob("__init__.py"):
        # Skip anything under build caches / vendor dirs (defense-in-depth —
        # `rglob` already restricts to inside agentknock/, so this just drops
        # __pycache__/ leftovers if any slipped through).
        if any(part == "__pycache__" for part in init_py.parts):
            continue
        rel = init_py.parent.relative_to(_AGY_ROOT)
        dotted = ".".join(rel.parts)
        if dotted not in declared:
            missing.append(dotted)
    assert not missing, (
        f"__init__.py directories not listed in [tool.setuptools] packages: "
        f"{missing}. Add each to pyproject.toml packages= or the sub-package "
        f"will be dropped from the wheel."
    )
