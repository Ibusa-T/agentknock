# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
D1〜D5 依存関係不変条件テスト (v0.3.5 / 整理回帰ガード).

対象仕様: `agent_docs/think/agentknock_dependency_audit_and_test_spec.md` §2・§4
AST ヘルパー: `tests/_depgraph.py`
注意:
- 本ファイルはテストのみを追加し、本番コードは一切変更しない。
- D6 (配布整合) は `tests/test_packaging_consistency.py`、
  D7 (クリーン import) は `tests/test_clean_import.py` が担当する。
"""
from __future__ import annotations

import pytest

from tests._depgraph import (
    REPO_ROOT,
    build_import_graph,
    discover_modules,
    extract_imports,
    find_cycles,
    find_reachable,
)

# ---------------------------------------------------------------------------
# D3 許可リスト: root の旧 v0.2 モジュールを import してよい agentknock 配下のモジュール
# v0.4 Step1 で _adapter の console_injector 依存を解消済み（空リストで新規依存を禁止）
# ---------------------------------------------------------------------------
LEGACY_ROOT_MODULES: frozenset[str] = frozenset(
    {
        "console_injector",  # v0.2 旧一体モジュール（v0.4 S2 で削除済み。再導入検知用に保持）
        "_contract",  # v0.2 旧プロトコル定義（v0.4 S2 で削除済み。再導入検知用に保持）
        "_registry",  # v0.2 旧エイリアス台帳（v0.4 S2 で削除済み。再導入検知用に保持）
        "_watcher",  # v0.2 旧受信ウォッチャ（v0.4 Step2a で撤去済み。再導入検知用に保持）
    }
)

LEGACY_IMPORT_ALLOWLIST: dict[str, str] = {}

# ---------------------------------------------------------------------------
# D4 エントリポイント & 孤立許容リスト (ORPHAN_ALLOWLIST)
# ---------------------------------------------------------------------------
ENTRYPOINTS: frozenset[str] = frozenset(
    {
        "agentknock",  # パッケージ公開ファサード (agentknock/__init__.py)
        "agentknock.__main__",  # `python -m agentknock` 実行入口
        "agentknock.cli",  # CLI / WatchDaemon 実行入口
        "agentknock.mcp_server",  # MCP stdio サーバ入口
    }
)

ORPHAN_ALLOWLIST: dict[str, str] = {
    "agentknock.testing": "テスト専用の R2 AST 検証ユーティリティであり本番経路からは参照されないため許可",
    "live_typing_guard_demo": "手動動作確認用のデモスクリプトであり配布対象外・本番非到達のため許可",
    "run_op": "運用用の固定 CLI ランナーであり sdist/wheel 配布対象外・本番非到達のため許可",
    "agentknock.ops": "`agentknock op` を cli につなぐまでの間だけ、本番の入口から到達しないため許可",
    "agentknock.core.platforms": "agentknock.ops からだけ使うため、ops と同じ理由で許可",
    "agentknock.core.state_file": "運用の境界（run_op）専用の状態ファイル操作モジュールであり、コアのクライアントから非到達のため許可",
    "agentknock.core.mailbox_ops": "運用の境界（run_op / state_file）専用のメールボックス補助モジュールであり、コアのクライアントから非到達のため許可",
}

# ---------------------------------------------------------------------------
# D5 遅延 import による相互参照の許容リスト（v0.4 Step1 で解消済み・閉路は一切許可しない）
# ---------------------------------------------------------------------------
DEFERRED_CYCLE_ALLOWLIST: dict[frozenset[str], str] = {}


def _is_in_namespace(module_name: str, namespace: str) -> bool:
    return module_name == namespace or module_name.startswith(f"{namespace}.")


# ===========================================================================
# D1: 層構造不変条件
# ===========================================================================


def test_d1_core_does_not_import_adapters() -> None:
    """D1: `agentknock.core.*` は `agentknock.adapters.*`（および上位層）を import しない。"""
    graph = build_import_graph(REPO_ROOT, include_tests=False, top_level_only=False)
    violations: list[str] = []

    for mod, deps in sorted(graph.items()):
        if not _is_in_namespace(mod, "agentknock.core"):
            continue
        for target in sorted(deps):
            if _is_in_namespace(target, "agentknock.adapters"):
                violations.append(f"{mod} -> {target} (adapters)")
            elif target in {"agentknock.cli", "agentknock.mcp_server", "agentknock._adapter"}:
                violations.append(f"{mod} -> {target} (upper layer)")

    assert not violations, "D1 層構造違反 (core -> adapters/上位層):\n" + "\n".join(violations)


def test_d1_adapters_do_not_import_cli_or_mcp_server() -> None:
    """D1: `agentknock.adapters.*` は `agentknock.cli` / `agentknock.mcp_server` を import しない。"""
    graph = build_import_graph(REPO_ROOT, include_tests=False, top_level_only=False)
    forbidden = {"agentknock.cli", "agentknock.mcp_server"}
    violations: list[str] = []

    for mod, deps in sorted(graph.items()):
        if not _is_in_namespace(mod, "agentknock.adapters"):
            continue
        for target in sorted(deps):
            if target in forbidden:
                violations.append(f"{mod} -> {target}")

    assert not violations, "D1 層構造違反 (adapters -> cli/mcp_server):\n" + "\n".join(violations)


# ===========================================================================
# D2: 本番コードが tests を参照しない
# ===========================================================================


def test_d2_production_and_root_never_import_tests() -> None:
    """D2: パッケージ (`agentknock/`) と root モジュールは `tests` を一切 import しない。"""
    non_test_modules = discover_modules(REPO_ROOT, include_tests=False)
    known = set(non_test_modules.keys())
    violations: list[str] = []

    for mod, file_path in non_test_modules.items():
        for edge in extract_imports(file_path, known, REPO_ROOT, top_level_only=False):
            if _is_in_namespace(edge.target, "tests") or edge.raw_module == "tests" or edge.raw_module.startswith("tests."):
                violations.append(f"{mod}:{edge.lineno} -> {edge.raw_module}")

    assert not violations, "D2 違反 (本番/root から tests への import):\n" + "\n".join(violations)


# ===========================================================================
# D3: 旧クラスタへの依存を許可リストで固定
# ===========================================================================


def test_d3_legacy_root_cluster_import_allowlist() -> None:
    """
    D3: root の旧モジュール (console_injector, _contract, _registry, _watcher) を
    import してよい agentknock 配下のモジュールは LEGACY_IMPORT_ALLOWLIST のみに固定する。
    """
    graph = build_import_graph(REPO_ROOT, include_tests=False, top_level_only=False)
    actual_importers: dict[str, list[str]] = {}

    for mod, deps in sorted(graph.items()):
        if not _is_in_namespace(mod, "agentknock"):
            continue
        legacy_hits = sorted(d for d in deps if d in LEGACY_ROOT_MODULES)
        if legacy_hits:
            actual_importers[mod] = legacy_hits

    unexpected = set(actual_importers.keys()) - set(LEGACY_IMPORT_ALLOWLIST.keys())
    assert not unexpected, (
        "D3 違反: agentknock 配下に旧 root モジュールへの新規依存が追加された:\n"
        + "\n".join(f"  {m} -> {actual_importers[m]}" for m in sorted(unexpected))
    )

    resolved = set(LEGACY_IMPORT_ALLOWLIST.keys()) - set(actual_importers.keys())
    assert not resolved, (
        "D3 許可リスト更新要: 旧依存が解消されているため LEGACY_IMPORT_ALLOWLIST から削除してください: "
        + str(sorted(resolved))
    )


# ===========================================================================
# D4: 孤立モジュール検出
# ===========================================================================


def test_d4_no_unexpected_orphan_modules() -> None:
    """
    D4: エントリポイント (agentknock, __main__, cli, mcp_server) から
    到達できないモジュールは ORPHAN_ALLOWLIST に列挙されたもののみ許可する。
    """
    modules = discover_modules(REPO_ROOT, include_tests=False)
    graph = build_import_graph(REPO_ROOT, include_tests=False, top_level_only=False)

    reachable = find_reachable(
        graph,
        ENTRYPOINTS,
        known_modules=modules.keys(),
        include_implicit_parents=True,
    )
    orphans = set(modules.keys()) - reachable

    unexpected_orphans = orphans - set(ORPHAN_ALLOWLIST.keys())
    assert not unexpected_orphans, (
        "D4 違反: 新しい孤立モジュールを検出:\n"
        + "\n".join(f"  - {m} ({modules[m].relative_to(REPO_ROOT)})" for m in sorted(unexpected_orphans))
    )

    no_longer_orphan = set(ORPHAN_ALLOWLIST.keys()) - orphans
    assert not no_longer_orphan, (
        "D4 許可リスト更新要: 以下は到達可能になったため ORPHAN_ALLOWLIST から除外してください: "
        + str(sorted(no_longer_orphan))
    )


# ===========================================================================
# D5: 循環 import なし
# ===========================================================================


def test_d5_no_top_level_import_cycles() -> None:
    """D5 (import 時): トップレベル import グラフに閉路が一切存在しないこと。"""
    top_graph = build_import_graph(
        REPO_ROOT,
        include_tests=False,
        top_level_only=True,
        include_implicit_parents=False,
    )
    cycles = find_cycles(top_graph)
    assert not cycles, "D5 違反: トップレベル循環 import を検出:\n" + "\n".join(
        " -> ".join(c + [c[0]]) for c in cycles
    )


def test_d5_full_ast_cycles_confined_to_allowlist() -> None:
    """
    D5 (全 AST): 関数内/__main__ 遅延 import を含む全 AST グラフにも閉路が存在しないこと
    （DEFERRED_CYCLE_ALLOWLIST が空でない場合のみ許可対象を照合）。
    """
    full_graph = build_import_graph(
        REPO_ROOT,
        include_tests=False,
        top_level_only=False,
        include_implicit_parents=False,
    )
    cycles = find_cycles(full_graph)
    actual_sets = {frozenset(c): c for c in cycles}

    unexpected = [c for key, c in actual_sets.items() if key not in DEFERRED_CYCLE_ALLOWLIST]
    assert not unexpected, (
        "D5 違反: 許可されていない循環 import（遅延含む）を検出:\n"
        + "\n".join(" -> ".join(c + [c[0]]) for c in unexpected)
    )

    resolved = [sorted(key) for key in DEFERRED_CYCLE_ALLOWLIST if key not in actual_sets]
    assert not resolved, (
        "D5 許可リスト更新要: 遅延循環が解消されたため DEFERRED_CYCLE_ALLOWLIST を更新してください: "
        + str(resolved)
    )


def test_d1_state_protocol_modules_isolation_and_direction() -> None:
    """状態プロトコル新モジュールはコアクライアント/アダプタから非 import かつ一方向依存。"""
    graph = build_import_graph(REPO_ROOT, include_tests=False, top_level_only=False)
    isolated = {"agentknock.core.state_file", "agentknock.core.mailbox_ops"}

    # コアのクライアント・ファサード・アダプタからは一切 import されない
    for mod, deps in sorted(graph.items()):
        if mod == "agentknock.ops" or mod in isolated:
            continue
        bad = deps & isolated
        assert not bad, f"{mod} が運用境界専用モジュールを import している: {sorted(bad)}"

    # アダプタ / _win_console / コアのクライアントへ依存しない
    forbidden_targets = {
        "agentknock.core.client",
        "agentknock._adapter",
        "agentknock._win_console",
    }
    for mod in sorted(isolated):
        deps = graph.get(mod, set())
        assert not any(
            _is_in_namespace(d, "agentknock.adapters") or d in forbidden_targets
            for d in deps
        ), f"{mod} に禁止依存あり: {sorted(deps)}"

    # mailbox_ops から state_file への逆方向依存は禁止
    assert "agentknock.core.state_file" not in graph.get(
        "agentknock.core.mailbox_ops", set()
    )
