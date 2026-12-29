# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
AST-based static import graph helper for wakebit dependency & packaging tests.

外部依存なし (Python 標準ライブラリのみ)。
- `tests/test_dependency_graph.py` (D1〜D5)
- `tests/test_packaging_consistency.py` (D6)
の両方から共通利用される。
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
import subprocess
from typing import Collection, Iterable, Mapping, Optional

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

REPO_ROOT: Path = Path(__file__).resolve().parent.parent

_EXCLUDED_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "__pycache__",
        ".pytest_cache",
        "build",
        "dist",
        "compat",
    }
)


@dataclass(frozen=True)
class ImportEdge:
    """1 つの AST import 文（またはエイリアス）から解決された有向エッジ情報。"""

    importer: str
    target: str
    raw_module: str
    lineno: int
    is_top_level: bool
    is_internal: bool


def list_git_python_files(
    repo_root: Path = REPO_ROOT,
    *,
    include_tests: bool = False,
) -> list[Path]:
    """
    git 管理下の `.py` ファイル一覧を返す（ソート済み・絶対パス）。
    git が利用できない環境では、`.venv` 等を除外したディレクトリ走査にフォールバックする。
    """
    rel_paths: list[str] = []
    try:
        out = subprocess.check_output(
            [
                "git",
                "-C",
                str(repo_root),
                "ls-files",
                "--cached",
                "--others",
                "--exclude-standard",
                "*.py",
            ],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        rel_paths = [line.strip() for line in out.splitlines() if line.strip()]
    except Exception:
        for p in sorted(repo_root.rglob("*.py")):
            rel = p.relative_to(repo_root)
            if any(
                part in _EXCLUDED_DIR_NAMES or part.endswith(".egg-info")
                for part in rel.parts
            ):
                continue
            rel_paths.append(rel.as_posix())

    results: list[Path] = []
    for rel in sorted(set(rel_paths)):
        norm = rel.replace("\\", "/")
        if any(
            part in _EXCLUDED_DIR_NAMES or part.endswith(".egg-info")
            for part in Path(norm).parent.parts
        ):
            continue
        if not include_tests and (norm == "tests" or norm.startswith("tests/")):
            continue
        candidate = repo_root / norm
        if candidate.is_file():
            results.append(candidate)
    return results


def path_to_module_name(file_path: Path, repo_root: Path = REPO_ROOT) -> str:
    """
    ファイルパスから Python モジュール名を算出する。
    - `wakebit/__init__.py` -> `"wakebit"`
    - `wakebit/core/__init__.py` -> `"wakebit.core"`
    - `wakebit/core/mailbox.py` -> `"wakebit.core.mailbox"`
    - `console_injector.py` -> `"console_injector"`
    """
    rel = file_path.resolve().relative_to(repo_root.resolve())
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts:
        raise ValueError(f"Cannot derive module name from path: {file_path}")
    return ".".join(parts)


def discover_modules(
    repo_root: Path = REPO_ROOT,
    *,
    include_tests: bool = False,
) -> dict[str, Path]:
    """`{module_name: file_path}` のソート済み辞書を返す。"""
    mapping: dict[str, Path] = {}
    for file_path in list_git_python_files(repo_root, include_tests=include_tests):
        mod_name = path_to_module_name(file_path, repo_root)
        mapping[mod_name] = file_path
    return dict(sorted(mapping.items()))


def resolve_relative_module(
    current_module: str,
    is_package: bool,
    module: Optional[str],
    level: int,
) -> Optional[str]:
    """
    `ast.ImportFrom` の `module` / `level` を絶対モジュール名へ解決する。
    root 平置きモジュールでの `from ._contract import ...` (level=1) も `_contract` に解決する。
    """
    if level == 0:
        return module

    base_parts = current_module.split(".") if is_package else current_module.split(".")[:-1]
    up = level - 1
    if up > len(base_parts):
        return module
    anchor = base_parts[: len(base_parts) - up] if up > 0 else base_parts
    if module:
        return ".".join(anchor + [module]) if anchor else module
    return ".".join(anchor) if anchor else None


def _is_guarded_conditional(test: ast.expr) -> bool:
    """`if TYPE_CHECKING:` や `if __name__ == "__main__":` ブロックかを判定する。"""
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Compare) and isinstance(test.left, ast.Name):
        if test.left.id == "__name__":
            return True
    try:
        rendered = ast.unparse(test)
    except Exception:
        return False
    return "__main__" in rendered or "TYPE_CHECKING" in rendered


def extract_imports(
    file_path: Path,
    known_modules: Collection[str],
    repo_root: Path = REPO_ROOT,
    *,
    top_level_only: bool = False,
) -> list[ImportEdge]:
    """
    1 ファイルの AST を解析し、`ImportEdge` のリストを返す。

    `from pkg import submod` において `pkg.submod` が `known_modules` に存在する場合は
    `target = "pkg.submod"` として解決する（偽のパッケージ自己循環を避けるため）。
    """
    known_set = set(known_modules)
    importer = path_to_module_name(file_path, repo_root)
    is_package = file_path.name == "__init__.py"
    source = file_path.read_text(encoding="utf-8-sig")
    tree = ast.parse(source, filename=str(file_path))

    edges: list[ImportEdge] = []

    def _visit(node: ast.AST, is_top_level: bool) -> None:
        if isinstance(node, ast.Import):
            if not top_level_only or is_top_level:
                for alias in node.names:
                    name = alias.name
                    if name in known_set:
                        target = name
                        is_internal = True
                    else:
                        # 例: `import pkg.submod.attr` で `pkg.submod` のみ known の場合は最長一致を探す
                        parts = name.split(".")
                        matched = None
                        for i in range(len(parts) - 1, 0, -1):
                            prefix = ".".join(parts[:i])
                            if prefix in known_set:
                                matched = prefix
                                break
                        target = matched if matched is not None else name
                        is_internal = matched is not None

                    edges.append(
                        ImportEdge(
                            importer=importer,
                            target=target,
                            raw_module=name,
                            lineno=node.lineno,
                            is_top_level=is_top_level,
                            is_internal=is_internal,
                        )
                    )
            return

        if isinstance(node, ast.ImportFrom):
            if not top_level_only or is_top_level:
                resolved = resolve_relative_module(
                    importer, is_package, node.module, node.level
                )
                raw_mod = ("." * node.level) + (node.module or "")
                need_base = False
                for alias in node.names:
                    if alias.name != "*":
                        candidate = f"{resolved}.{alias.name}" if resolved else alias.name
                        if candidate in known_set:
                            edges.append(
                                ImportEdge(
                                    importer=importer,
                                    target=candidate,
                                    raw_module=raw_mod,
                                    lineno=node.lineno,
                                    is_top_level=is_top_level,
                                    is_internal=True,
                                )
                            )
                            continue
                    need_base = True

                if need_base:
                    target = resolved if resolved else raw_mod
                    is_internal = bool(resolved and resolved in known_set)
                    edges.append(
                        ImportEdge(
                            importer=importer,
                            target=target,
                            raw_module=raw_mod,
                            lineno=node.lineno,
                            is_top_level=is_top_level,
                            is_internal=is_internal,
                        )
                    )
            return

        next_top_level = is_top_level
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            next_top_level = False
        elif isinstance(node, ast.If) and _is_guarded_conditional(node.test):
            next_top_level = False

        if top_level_only and not next_top_level:
            return

        for child in ast.iter_child_nodes(node):
            _visit(child, next_top_level)

    _visit(tree, True)
    return edges


def build_import_graph(
    repo_root: Path = REPO_ROOT,
    *,
    include_tests: bool = False,
    top_level_only: bool = False,
    include_implicit_parents: bool = False,
) -> dict[str, set[str]]:
    """
    リポジトリ内モジュール間の有向依存グラフ `{module: {imported_modules...}}` を返す。
    """
    modules = discover_modules(repo_root, include_tests=include_tests)
    known = set(modules.keys())
    graph: dict[str, set[str]] = {mod: set() for mod in known}

    for mod, file_path in modules.items():
        for edge in extract_imports(
            file_path, known, repo_root, top_level_only=top_level_only
        ):
            if not edge.is_internal or edge.target == mod:
                continue
            graph[mod].add(edge.target)
            if include_implicit_parents:
                parts = edge.target.split(".")
                for i in range(1, len(parts)):
                    parent = ".".join(parts[:i])
                    if parent in known and parent != mod:
                        graph[mod].add(parent)
    return graph


def find_reachable(
    graph: Mapping[str, Iterable[str]],
    entrypoints: Iterable[str],
    *,
    known_modules: Optional[Collection[str]] = None,
    include_implicit_parents: bool = True,
) -> set[str]:
    """
    `entrypoints` から有向グラフを辿って到達可能な全モジュール集合を返す。
    `include_implicit_parents=True` の場合、`a.b.c` へ到達すると親パッケージ `a`, `a.b`
    （`known_modules` / `graph` に存在するもの）も暗黙ロードされたとみなす。
    """
    known = set(known_modules) if known_modules is not None else set(graph.keys())
    visited: set[str] = set()
    queue: list[str] = [ep for ep in entrypoints if ep in known]

    while queue:
        curr = queue.pop(0)
        if curr in visited:
            continue
        visited.add(curr)

        if include_implicit_parents:
            parts = curr.split(".")
            for i in range(1, len(parts)):
                parent = ".".join(parts[:i])
                if parent in known and parent not in visited:
                    queue.append(parent)

        for nxt in sorted(graph.get(curr, ())):
            if nxt in known and nxt not in visited:
                queue.append(nxt)

    return visited


def _canonicalize_cycle(cycle_nodes: list[str]) -> tuple[str, ...]:
    """閉路 `[a, b, c]` を最小モジュール名が先頭になるよう回転正規化する。"""
    if not cycle_nodes:
        return ()
    min_idx = min(range(len(cycle_nodes)), key=lambda i: cycle_nodes[i])
    return tuple(cycle_nodes[min_idx:] + cycle_nodes[:min_idx])


def find_cycles(graph: Mapping[str, Iterable[str]]) -> list[list[str]]:
    """
    有向グラフ内の単純閉路を検出し、正規化・重複除去・ソートした閉路リストを返す。
    各閉路は `[m0, m1, ..., mk]`（先頭==末尾を含まない単純巡回順、m0 が最小名）。
    """
    found: set[tuple[str, ...]] = set()
    state: dict[str, int] = {}  # 0/absent=unvisited, 1=visiting, 2=done
    stack: list[str] = []

    def _dfs(u: str) -> None:
        state[u] = 1
        stack.append(u)
        for v in sorted(graph.get(u, ())):
            v_state = state.get(v, 0)
            if v_state == 0:
                _dfs(v)
            elif v_state == 1:
                idx = stack.index(v)
                found.add(_canonicalize_cycle(stack[idx:]))
        stack.pop()
        state[u] = 2

    for node in sorted(graph.keys()):
        if state.get(node, 0) == 0:
            _dfs(node)

    return [list(c) for c in sorted(found)]


def load_setuptools_targets(repo_root: Path = REPO_ROOT) -> tuple[list[str], list[str]]:
    """
    `pyproject.toml` の `[tool.setuptools]` から `(packages, py_modules)` を読み出す。
    D6 (配布整合チェック) の補助ヘルパー。
    """
    pyproject_path = repo_root / "pyproject.toml"
    text = pyproject_path.read_text(encoding="utf-8")
    if tomllib is not None:
        data = tomllib.loads(text)
        setuptools_cfg = data.get("tool", {}).get("setuptools", {})
        return (
            list(setuptools_cfg.get("packages", [])),
            list(setuptools_cfg.get("py-modules", [])),
        )
    raise RuntimeError("Python 3.11+ tomllib is required to parse pyproject.toml")
