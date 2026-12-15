# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
v0.4 Step2b: 旧 v0.2 ルート3モジュール (_contract, _registry, console_injector) の
DeprecationWarning 発出・メッセージ要件・公開名維持・CLI 動作不変テスト。
"""
from __future__ import annotations

import importlib
from pathlib import Path
import subprocess
import sys
import warnings

REPO_ROOT = Path(__file__).resolve().parent.parent
COMMON_PHRASE = "v0.2互換モジュール。agentknock パッケージ(agentknock.*)へ移行してください。2026年内に削除予定"


def _fresh_import_with_warnings(
    module_name: str,
    *,
    preload: tuple[str, ...] = (),
) -> tuple[object, list[warnings.WarningMessage]]:
    """
    `sys.modules` 既存エントリを退避・復元しつつ `module_name` を importlib で新規 import し、
    そのモジュール自身から出た DeprecationWarning を捕捉して返す。
    """
    tracked = ("_contract", "_registry", "console_injector")
    saved_modules = {name: sys.modules[name] for name in tracked if name in sys.modules}
    saved_sys_path = list(sys.path)
    try:
        # `_adapter.py` 等が `agentknock/` を sys.path 先頭に追加した後でも
        # 確実に repo root 側の旧モジュール (_contract.py 等) を解決させる
        sys.path.insert(0, str(REPO_ROOT))

        # テスト単体実行時でも下位旧モジュールの初回警告が混入しないよう事前ロードする
        if preload:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                for dep in preload:
                    importlib.import_module(dep)

        sys.modules.pop(module_name, None)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)
            mod = importlib.import_module(module_name)
            # キャッシュ済み2回目 import で重複警告が出ないことも同時に確認
            importlib.import_module(module_name)
        assert Path(getattr(mod, "__file__", "")).resolve() == (
            REPO_ROOT / f"{module_name}.py"
        ).resolve()
        return mod, [w for w in caught if issubclass(w.category, DeprecationWarning)]
    finally:
        sys.path[:] = saved_sys_path
        for name in tracked:
            sys.modules.pop(name, None)
        sys.modules.update(saved_modules)


def test_contract_deprecation_warning_and_public_names() -> None:
    mod, own = _fresh_import_with_warnings("_contract")
    assert len(own) == 1, f"Expected 1 DeprecationWarning from _contract, got {len(own)}"

    msg = str(own[0].message)
    assert msg.startswith("_contract は ")
    assert COMMON_PHRASE in msg
    assert "2026" in msg
    assert "agentknock._contract" in msg

    expected_names = (
        "ALIAS_PATTERN",
        "UUID_REGEX",
        "AGY_BASE_SUBDIR",
        "REGISTRY_DIRNAME",
        "DEAD_LETTER_DIRNAME",
        "Capabilities",
        "RegistryEntry",
        "Recipient",
        "PublicApi",
        "send",
        "list_recipients",
        "_resolve_alias_from_registry",
        "_AgyAdapter",
        "_Watcher",
    )
    for attr in expected_names:
        assert hasattr(mod, attr), f"_contract missing public attribute: {attr}"


def test_registry_deprecation_warning_and_public_names() -> None:
    mod, own = _fresh_import_with_warnings("_registry", preload=("_contract",))
    assert len(own) == 1, f"Expected 1 DeprecationWarning from _registry, got {len(own)}"

    msg = str(own[0].message)
    assert msg.startswith("_registry は ")
    assert COMMON_PHRASE in msg
    assert "2026" in msg
    assert "agentknock.core.registry" in msg
    assert "agentknock" in msg

    expected_names = (
        "DEFAULT_AGY_BASE_DIR",
        "DEFAULT_REGISTRY_DIR",
        "DEFAULT_PRESENCE_DIR",
        "DEFAULT_TTL_SECONDS",
        "DEFAULT_AGY_CAPABILITIES",
        "is_valid_alias",
        "is_valid_uuid",
        "_resolve_alias_from_registry",
        "list_recipients",
        "register_self",
        "unregister_self",
    )
    for attr in expected_names:
        assert hasattr(mod, attr), f"_registry missing public attribute: {attr}"


def test_console_injector_deprecation_warning_and_public_names() -> None:
    mod, own = _fresh_import_with_warnings(
        "console_injector",
        preload=("_contract", "_registry"),
    )
    assert len(own) == 1, f"Expected 1 DeprecationWarning from console_injector, got {len(own)}"

    msg = str(own[0].message)
    assert msg.startswith("console_injector は ")
    assert COMMON_PHRASE in msg
    assert "2026" in msg
    for target in (
        "agentknock",
        "agentknock.core.mailbox",
        "agentknock.adapters.agy",
        "agentknock.cli",
        "agentknock.mcp_server",
    ):
        assert target in msg, f"console_injector warning missing target {target!r}"

    expected_ci_names = (
        "AGY_BASE_SUBDIR",
        "ALIAS_PATTERN",
        "DEAD_LETTER_DIRNAME",
        "REGISTRY_DIRNAME",
        "Recipient",
        "UUID_REGEX",
        "AGY_BASE_DIR",
        "BRAIN_DIR",
        "PRESENCE_DIR",
        "REGISTRY_DIR",
        "DEFAULT_LOCALE",
        "SUPPORTED_LOCALES",
        "WAKE_BODY_CATALOG",
        "OUTPUT_DIRECTIVE_CATALOG",
        "WAKE_NUDGE_CATALOG",
        "resolve_locale",
        "resolve_wake_locale",
        "resolve_output_locale",
        "resolve_wake_prompt",
        "validate_sender",
        "is_valid_alias",
        "list_recipients",
        "register_self",
        "unregister_self",
        "_resolve_alias_from_registry",
        "send",
        "create_external_message",
        "validate_and_load_message",
        "on_undelivered_file_created",
    )
    for attr in expected_ci_names:
        assert hasattr(mod, attr), f"console_injector missing public attribute ci.{attr}"


def test_console_injector_cli_help_emits_deprecation_warning_to_stderr() -> None:
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "console_injector.py"), "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"CLI --help failed: STDERR={proc.stderr}"
    assert "doctor" in proc.stdout
    assert "--undelivered-file" in proc.stdout
    assert "--mcp-stdio" in proc.stdout
    assert "DeprecationWarning" in proc.stderr
    assert "2026" in proc.stderr
    assert "agentknock" in proc.stderr
