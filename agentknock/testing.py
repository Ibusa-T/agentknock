# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
agentknock.testing — R2 Verification Testing Utilities (B1 仕様).

アダプタ作者およびコア開発者が、send() の AST コールグラフが
禁止シンボル (CONIN$, AttachConsole, _adapter, _win_console 等) に
一切到達しないことを機械的に検証するためのテストヘルパ。
"""
from __future__ import annotations

import ast
from pathlib import Path
from typing import Iterable, Optional

DEFAULT_FORBIDDEN_SYMBOLS: frozenset[str] = frozenset(
    {
        "_adapter",
        "_win_console",
        "_win_console_ctypes",
        "CONIN$",
        "AttachConsole",
        "WriteConsoleInputW",
        "OpenProcess",
        "GetProcessTimes",
        "wake",
        "_inject",
        "_find_pid",
        "_find_process_identity",
        "find_agy_pid_by_conversation_id",
        "_find_agy_process_by_conversation_id",
        "inject_console_input",
        "inject_console_input_verified",
        "find_pid_by_lock_path",
        "find_process_by_lock_path",
        "_default_adapter",
    }
)


def _matches_forbidden(name: str, forbidden_symbols: frozenset[str]) -> bool:
    """モジュール名または識別子が禁止シンボルと一致するか判定（部分一致の誤判定を防止）。"""
    if name in forbidden_symbols:
        return True
    parts = name.split(".")
    return any(p in forbidden_symbols for p in parts)


_DYNAMIC_IMPORT_NAMES: frozenset[str] = frozenset(
    {"__import__", "importlib", "import_module"}
)


def _is_dynamic_import_attr(node: ast.Attribute) -> bool:
    """`importlib.import_module(...)` / `x.__import__(...)` 等の動的 import 呼び出しか。"""
    if node.attr in _DYNAMIC_IMPORT_NAMES:
        return True
    cur: ast.expr = node.value
    while isinstance(cur, ast.Attribute):
        cur = cur.value
    return isinstance(cur, ast.Name) and cur.id in _DYNAMIC_IMPORT_NAMES


def _find_class_method(
    tree: ast.AST, class_name: str, method_name: str
) -> "ast.FunctionDef | ast.AsyncFunctionDef | None":
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if (
                    isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and item.name == method_name
                ):
                    return item
    return None


def assert_send_cannot_reach(
    module_path: str | Path,
    entry_func_name: str = "send",
    forbidden_symbols: frozenset[str] = DEFAULT_FORBIDDEN_SYMBOLS,
    *,
    entry_class: Optional[str] = None,
) -> None:
    """
    【浅い検査】対象関数「自身の本文のみ」を検査する（呼び出し先は辿らない）。
    薄い委譲ラッパー（例: `agentknock.send` → `_default_client.send`）に対しては
    実装本体を検査しないため、実装系の保証には `assert_send_closure_cannot_reach` を使うこと。
    entry_class を指定すると、そのクラス内メソッド（例: AgentKnock.send）を検査する。

    指定ファイルの entry_func_name の AST を静的解析し、
    1. forbidden_symbols への関数呼び出し・属性アクセス・import が存在しないこと
    2. 動的 import (__import__, importlib) が存在しないこと (fail-closed)
    を検証する。違反時は AssertionError を送出する。
    entry_func_name が関数定義ではなく再エクスポート (import文) の場合は、
    import 元が forbidden_symbols に含まれていないかを検証する。
    """
    path = Path(module_path)
    assert path.is_file(), f"Target file does not exist: {path}"

    tree = ast.parse(path.read_text(encoding="utf-8"))
    entry_node: ast.FunctionDef | None = None
    imported_from: str | None = None

    if entry_class is not None:
        entry_node = _find_class_method(tree, entry_class, entry_func_name)
        assert entry_node is not None, (
            f"Method {entry_class}.{entry_func_name} not found in {path}"
        )

    for node in ([] if entry_class is not None else ast.walk(tree)):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == entry_func_name
        ):
            entry_node = node  # type: ignore[assignment]
            break
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == entry_func_name:
                    imported_from = node.module
                    break
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == entry_func_name:
                    imported_from = alias.name
                    break

    # 再エクスポートされている場合
    if entry_node is None:
        if imported_from is not None:
            if _matches_forbidden(imported_from, forbidden_symbols):
                raise AssertionError(
                    f"R2 Violation: {entry_func_name}() re-exported from forbidden module: {imported_from}"
                )
            return
        raise AssertionError(
            f"Function or re-export of {entry_func_name!r} not found in {path}"
        )

    reached_forbidden: set[str] = set()

    for node in ast.walk(entry_node):
        # 1. 呼び出し先シンボル名検査
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                func_name = node.func.id
                if func_name in _DYNAMIC_IMPORT_NAMES:
                    raise AssertionError(
                        f"R2 Violation: dynamic import detected in {entry_func_name}() (fail-closed)"
                    )
                if _matches_forbidden(func_name, forbidden_symbols):
                    reached_forbidden.add(func_name)
            elif isinstance(node.func, ast.Attribute):
                attr_name = node.func.attr
                if _is_dynamic_import_attr(node.func):
                    raise AssertionError(
                        f"R2 Violation: dynamic import detected in {entry_func_name}() (fail-closed)"
                    )
                if _matches_forbidden(attr_name, forbidden_symbols):
                    reached_forbidden.add(attr_name)
                if isinstance(node.func.value, ast.Name):
                    val_name = node.func.value.id
                    if _matches_forbidden(val_name, forbidden_symbols):
                        reached_forbidden.add(f"{val_name}.{attr_name}")

        # 2. 静的 import 文検査
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if _matches_forbidden(alias.name, forbidden_symbols):
                    reached_forbidden.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module and _matches_forbidden(node.module, forbidden_symbols):
                reached_forbidden.add(node.module)
            for alias in node.names:
                if _matches_forbidden(alias.name, forbidden_symbols):
                    reached_forbidden.add(alias.name)

    if reached_forbidden:
        raise AssertionError(
            f"R2 Violation: {entry_func_name}() can reach forbidden symbols: {sorted(reached_forbidden)}"
        )


# ---------------------------------------------------------------------------
# 推移閉包検査 (S1): send() を根に、import で辿れるパッケージ内モジュール全体へ到達性を検査する
# ---------------------------------------------------------------------------

def _docstring_nodes(root: ast.AST) -> set[int]:
    """root 配下の docstring（モジュール/クラス/関数の先頭の文字列式）の Constant ノード id 集合。"""
    ids: set[int] = set()
    for n in ast.walk(root):
        if isinstance(
            n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            first = n.body[0] if n.body else None
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                ids.add(id(first.value))
    return ids


def _scan_forbidden(
    node: ast.AST, forbidden_symbols: frozenset[str]
) -> tuple[set[str], set[str]]:
    """
    node 配下を走査し (禁止シンボルのヒット集合, 動的 import のヒット集合) を返す。
    呼び出しだけでなく、Name / Attribute の参照・import 文・文字列定数（例: "CONIN$"）も対象とする。
    """
    hits: set[str] = set()
    dynamic: set[str] = set()
    docstrings = _docstring_nodes(node)
    for n in ast.walk(node):
        if isinstance(n, ast.Name):
            if n.id in _DYNAMIC_IMPORT_NAMES:
                dynamic.add(n.id)
            if _matches_forbidden(n.id, forbidden_symbols):
                hits.add(n.id)
        elif isinstance(n, ast.Attribute):
            if _is_dynamic_import_attr(n):
                dynamic.add(n.attr)
            if _matches_forbidden(n.attr, forbidden_symbols):
                hits.add(n.attr)
        elif isinstance(n, ast.Import):
            for alias in n.names:
                if alias.name.split(".")[0] in _DYNAMIC_IMPORT_NAMES:
                    dynamic.add(alias.name)
                if _matches_forbidden(alias.name, forbidden_symbols):
                    hits.add(alias.name)
        elif isinstance(n, ast.ImportFrom):
            if n.module and n.module.split(".")[0] in _DYNAMIC_IMPORT_NAMES:
                dynamic.add(n.module)
            if n.module and _matches_forbidden(n.module, forbidden_symbols):
                hits.add(n.module)
            for alias in n.names:
                if alias.name in _DYNAMIC_IMPORT_NAMES:
                    dynamic.add(alias.name)
                if _matches_forbidden(alias.name, forbidden_symbols):
                    hits.add(alias.name)
        elif (
            isinstance(n, ast.Constant)
            and isinstance(n.value, str)
            and id(n) not in docstrings  # docstring は実行されないため対象外
        ):
            if n.value in forbidden_symbols or "CONIN$" in n.value:
                hits.add(n.value)
    return hits, dynamic


def _module_level_nodes(tree: ast.Module) -> list[ast.AST]:
    """関数本体を除いた、モジュール/クラス直下の文（import 時に実行される部分）を返す。"""
    out: list[ast.AST] = []

    def visit(body: list[ast.stmt]) -> None:
        for idx, stmt in enumerate(body):
            if (
                idx == 0
                and isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                continue  # docstring は実行されない
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                # デコレータ・既定値は import 時に評価される
                out.extend(stmt.decorator_list)
                out.extend(stmt.args.defaults)
                out.extend(d for d in stmt.args.kw_defaults if d is not None)
            elif isinstance(stmt, ast.ClassDef):
                out.extend(stmt.decorator_list)
                out.extend(stmt.bases)
                visit(stmt.body)
            else:
                out.append(stmt)

    visit(tree.body)
    return out


def _resolve_package_module(
    package_root: Path, dotted: str
) -> list[Path]:
    """`agentknock.core.mailbox` -> 親パッケージの __init__.py とモジュールファイルの一覧（存在するもの）。"""
    parts = dotted.split(".")
    found: list[Path] = []
    cur = package_root
    for i, part in enumerate(parts):
        cur = cur / part
        init = cur / "__init__.py"
        if init.is_file():
            found.append(init)
        if i == len(parts) - 1 and cur.with_suffix(".py").is_file():
            found.append(cur.with_suffix(".py"))
    return found


def _module_name_of(package_root: Path, path: Path) -> str:
    rel = path.resolve().relative_to(package_root.resolve()).with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _imports_of(tree: ast.Module, module_name: str, is_pkg: bool) -> list[str]:
    """tree が import する agentknock.* の絶対モジュール名一覧（相対 import を解決）。"""
    base_parts = module_name.split(".") if is_pkg else module_name.split(".")[:-1]
    result: list[str] = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for alias in n.names:
                result.append(alias.name)
        elif isinstance(n, ast.ImportFrom):
            if n.level:
                anchor = base_parts[: len(base_parts) - (n.level - 1)]
                mod = ".".join(anchor + ([n.module] if n.module else []))
            else:
                mod = n.module or ""
            if mod:
                result.append(mod)
                for alias in n.names:  # `from pkg import submodule`
                    result.append(f"{mod}.{alias.name}")
    return [m for m in result if m.split(".")[0] == "agentknock"]


def assert_send_closure_cannot_reach(
    module_path: str | Path,
    entry_func_name: str = "send",
    *,
    entry_class: Optional[str] = None,
    package_root: str | Path,
    forbidden_symbols: frozenset[str] = DEFAULT_FORBIDDEN_SYMBOLS,
    extra_roots: Iterable[tuple[str, Optional[str]]] = (),
) -> set[str]:
    """
    R2 推移閉包検査: entry 関数を根に、次を検査する（違反時 AssertionError, fail-closed）。

    1. module_path から import で辿れる agentknock.* の全モジュール（親パッケージの
       __init__ を含む）の「import 時に実行される部分」が禁止シンボル/動的 import に触れない。
    2. entry 関数本体、およびそこから（名前一致で）到達しうる関数・メソッド
       （閉包内モジュールで同名の def / クラス名なら __init__）の本体が、禁止シンボル
       （呼び出し・参照・import・文字列定数）と動的 import（__import__ / importlib /
       import_module）に触れない。名前一致は過大近似（同名の別実装も到達とみなす）。

    スコープ外（意図的）: DI で注入される外部実装（任意の LivenessProbe 等）と、
    受信側で意図的に wake する経路（`run_op.run_send` 等は閉包に含まれない）。
    extra_roots: [(関数名, クラス名|None), ...] を追加の根として検査する。
    戻り値: 検査した閉包モジュール名の集合（テストが「閉包が空でない」ことを確認するため）。
    """
    root = Path(package_root)
    entry_path = Path(module_path)
    assert entry_path.is_file(), f"Target file does not exist: {entry_path}"

    # --- 1. import 閉包の収集 -------------------------------------------------
    trees: dict[str, ast.Module] = {}
    pending: list[Path] = [entry_path]
    seen: set[Path] = set()
    while pending:
        path = pending.pop()
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        name = _module_name_of(root, path)
        trees[name] = tree
        for dotted in _imports_of(tree, name, path.name == "__init__.py"):
            pending.extend(_resolve_package_module(root, dotted))

    violations: list[str] = []

    # --- 2. import 時実行部分の検査 -----------------------------------------
    for mod_name, tree in sorted(trees.items()):
        hits: set[str] = set()
        dyn: set[str] = set()
        for node in _module_level_nodes(tree):
            h, d = _scan_forbidden(node, forbidden_symbols)
            hits |= h
            dyn |= d
        if hits:
            violations.append(f"{mod_name} (module level) -> {sorted(hits)}")
        if dyn:
            violations.append(f"{mod_name} (module level) dynamic import {sorted(dyn)}")

    # --- 3. 関数到達性（名前一致の過大近似）の検査 ---------------------------
    funcs: dict[str, list[tuple[str, ast.AST]]] = {}
    classes: dict[str, list[tuple[str, ast.ClassDef]]] = {}
    for mod_name, tree in trees.items():
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                funcs.setdefault(node.name, []).append((mod_name, node))
            elif isinstance(node, ast.ClassDef):
                classes.setdefault(node.name, []).append((mod_name, node))

    entry_mod = _module_name_of(root, entry_path)
    roots: list[tuple[str, ast.AST]] = []
    # 根の探索順: まず entry モジュール、無ければ閉包内の他モジュール（extra_roots 用）。
    search_order = [entry_mod] + [m for m in sorted(trees) if m != entry_mod]
    for fn_name, cls_name in [(entry_func_name, entry_class), *extra_roots]:
        label_name = f"{cls_name + '.' if cls_name else ''}{fn_name}"
        found: "ast.AST | None" = None
        found_mod = entry_mod
        for mod_name in search_order:
            if cls_name is not None:
                found = _find_class_method(trees[mod_name], cls_name, fn_name)
            else:
                found = next(
                    (
                        n
                        for n in trees[mod_name].body
                        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and n.name == fn_name
                    ),
                    None,
                )
            if found is not None:
                found_mod = mod_name
                break
        assert found is not None, (
            f"Entry {label_name} not found in closure of {entry_path}"
        )
        roots.append((f"{found_mod}:{label_name}", found))

    visited: set[int] = set()
    work = list(roots)
    while work:
        label, fn = work.pop()
        if id(fn) in visited:
            continue
        visited.add(id(fn))
        hits, dyn = _scan_forbidden(fn, forbidden_symbols)
        if hits:
            violations.append(f"{label} -> {sorted(hits)}")
        if dyn:
            violations.append(f"{label} dynamic import {sorted(dyn)}")
        for n in ast.walk(fn):
            if not isinstance(n, ast.Call):
                continue
            callee = (
                n.func.id
                if isinstance(n.func, ast.Name)
                else n.func.attr
                if isinstance(n.func, ast.Attribute)
                else None
            )
            if callee is None:
                continue
            for mod_name, target in funcs.get(callee, []):
                work.append((f"{mod_name}:{callee}", target))
            for mod_name, cls in classes.get(callee, []):
                for item in cls.body:
                    if isinstance(item, ast.FunctionDef) and item.name in (
                        "__init__",
                        "__post_init__",
                    ):
                        work.append((f"{mod_name}:{callee}.{item.name}", item))

    if violations:
        raise AssertionError(
            "R2 Violation: send() closure can reach forbidden symbols:\n  "
            + "\n  ".join(violations)
        )
    return set(trees)
