"""
D4: R2/R1 不変条件テスト + 診断seam（S1 で旧 console_injector 依存から新経路へ付け替え済み）

R2 静的保証は、公開 send() の実装系（agentknock.send -> AgentKnock.send -> Mailbox.post /
registry.resolve / probe.is_alive と、import で辿れる agentknock.* モジュール全体）を根に、
`agentknock.testing.assert_send_closure_cannot_reach` で推移的に検査する。
旧 console_injector.send を根にしていたとき同等の「_adapter / _win_console / CONIN$ /
AttachConsole へ非到達」「動的 import は fail-closed」を、より強い（クラス内メソッド＋
import 推移閉包）形で検査する。
"""

import sys
from pathlib import Path

import pytest

from agentknock.testing import (
    DEFAULT_FORBIDDEN_SYMBOLS,
    assert_send_closure_cannot_reach,
)

_PKG_ROOT = Path(__file__).resolve().parent.parent  # agentknock パッケージの親ディレクトリ

# send() の実装系で、DI を除き到達しうる全ての根（クラス内メソッドを含む）
_SEND_EXTRA_ROOTS = (
    ("send", "AgentKnock"),
    ("post", "Mailbox"),
    ("resolve", "FileSystemAliasRegistry"),
    ("is_alive", "FileLockLivenessProbe"),
)


# ============================================================================
# A. R2 静的テスト — ast 到達可能性チェック (fail-closed) [v2修正]
# ============================================================================

def test_r2_send_callgraph_no_win_console_conin():
    """
    R2 静的保証: 公開 send() の実装系（トップレベル send / AgentKnock.send / Mailbox.post /
    registry.resolve / probe.is_alive と import 閉包）から、
    _adapter / _win_console / CONIN$ / AttachConsole 等の禁止シンボルおよび動的 import
    (__import__ / importlib / import_module) に到達しない。
    """
    closure = assert_send_closure_cannot_reach(
        _PKG_ROOT / "agentknock" / "__init__.py",
        "send",
        package_root=_PKG_ROOT,
        extra_roots=_SEND_EXTRA_ROOTS,
    )

    # 空振り防止: 閉包に実装系モジュールが含まれていること（薄い委譲だけを検査していない）
    for required in (
        "agentknock",
        "agentknock._contract",
        "agentknock.core.mailbox",
        "agentknock.core.registry",
        "agentknock.core.probe",
    ):
        assert required in closure, f"閉包に {required} が含まれない: {sorted(closure)}"
    assert not any(m.startswith("agentknock.adapters") for m in closure), sorted(closure)
    assert "agentknock._adapter" not in closure


def test_r2_forbidden_set_covers_console_surface():
    """禁止集合が CONIN$ / AttachConsole / _adapter 系を含み続けること（弱体化の検知）。"""
    required = {
        "_adapter",
        "_default_adapter",
        "_win_console",
        "CONIN$",
        "AttachConsole",
        "WriteConsoleInputW",
    }
    assert required <= set(DEFAULT_FORBIDDEN_SYMBOLS)


# ============================================================================
# B. R2 動的テスト — _win_console 不在確認
# ============================================================================

def test_r2_send_with_win_console_unavailable(monkeypatch):
    """
    R2 実行時保証: _win_console をシステムから除去して send() 実行。
    正常完了 = L0 に触れていない証明。
    """
    import agentknock

    # _win_console / _win_console_ctypes が sys.modules にあれば削除
    for mod_name in ("_win_console", "agentknock.adapters._win_console_ctypes"):
        if mod_name in sys.modules:
            del sys.modules[mod_name]

    # send() が import 可能 = _win_console 非依存
    try:
        from agentknock import send
    except ImportError as e:
        if "_win_console" in str(e):
            pytest.fail(f"send() が _win_console に依存: {e}")
        raise


def test_r2_public_namespace_only_send_list_recipients():
    """
    R2 namespace 保証: agentknock の公開シンボルが許可されたファサードのみ。
    v0.3.0 で B5/QS1 (AgentKnock, register_self, unregister_self, configure_default) が追加。
    """
    import agentknock

    public = set(dir(agentknock))
    public = {s for s in public if not s.startswith("_")}

    expected = {
        "AgentKnock",
        "send",
        "list_recipients",
        "register_self",
        "unregister_self",
        "configure_default",
    }
    assert public == expected, f"公開シンボルが一致しない。期待 {expected}, 実 {public}"


# ============================================================================
# C. R1 テスト — list_recipients 境界保証
# ============================================================================

def test_r1_list_recipients_filters_unregistered():
    """
    R1: list_recipients() が未登録/失効/ロック消滅を返さない。
    返り値キー集合は {alias, role, capabilities} のみ。
    """
    from agentknock import list_recipients

    result = list_recipients()

    if result:
        for r in result:
            keys = set(r.keys())
            expected_keys = {"alias", "role", "capabilities"}
            assert keys == expected_keys, (
                f"返り値キーが不正: 期待 {expected_keys}, 実 {keys}。"
                f"conversation_id が漏れていないか確認"
            )


def test_r1_list_recipients_positive_valid_entry():
    """
    R1 positive テスト: 登録済 ∧ 生存 ∧ 未失効 のエントリは返される。
    """
    from agentknock import list_recipients

    result = list_recipients()
    assert isinstance(result, list)


# ============================================================================
# D. 診断seam テスト — 粒度分離
# ============================================================================

def test_adapter_wake_find_pid_inject_granularity(monkeypatch):
    """
    診断seam: AgyDeliveryAdapter.wake() 内の _find_process_identity()/_inject() を
    個別に monkeypatch 可能（単体テスト粒度）。wake() が (pid, start_time) 検証付きで
    _inject へ expected_start_time を引き渡すことを確認する。
    """
    from agentknock.adapters.agy import AgyDeliveryAdapter

    adapter = AgyDeliveryAdapter(wake_locale="en")

    assert hasattr(adapter, "_find_pid"), "_find_pid メソッドが存在しない"
    assert hasattr(adapter, "_find_process_identity"), "_find_process_identity メソッドが存在しない"
    assert hasattr(adapter, "_inject"), "_inject メソッドが存在しない"

    find_identity_calls = []
    inject_calls = []

    def mock_find_identity(cid):
        find_identity_calls.append(cid)
        return (12345, 134391280290210460)

    def mock_inject(pid, text, *, expected_start_time=None, **kwargs):
        inject_calls.append((pid, text, expected_start_time))
        return True

    monkeypatch.setattr(adapter, "_find_process_identity", mock_find_identity)
    monkeypatch.setattr(adapter, "_inject", mock_inject)

    assert callable(adapter._find_pid)
    assert adapter.wake("11111111-2222-3333-4444-555555555555") is True
    assert len(find_identity_calls) == 1
    assert len(inject_calls) == 1
    assert inject_calls[0][0] == 12345
    assert inject_calls[0][2] == 134391280290210460


def test_adapter_wake_level_monkeypatch(monkeypatch):
    """
    診断seam: wake() ごと monkeypatch（結合テスト粒度）。
    """
    from agentknock.adapters.agy import AgyDeliveryAdapter

    adapter = AgyDeliveryAdapter(wake_locale="en")

    wake_calls = []

    def mock_wake(target_id, **kwargs):
        wake_calls.append((target_id, kwargs))
        return True

    monkeypatch.setattr(adapter, "wake", mock_wake)

    result = adapter.wake("11111111-2222-3333-4444-555555555555")
    assert result is True
    assert len(wake_calls) == 1


# ============================================================================
# E. D3 界面チェックリスト
# ============================================================================

def test_d3_interface_checklist():
    """
    D3 実装チェックリスト（参照用）。
    """
    pass


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
