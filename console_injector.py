# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Antigravity 別窓エージェント バックグラウンド入力注入モジュール (console_injector.py)

特徴:
1. Win32 カーネル API (AttachConsole + WriteConsoleInputW) および Restart Manager API
   (rstrtmgr.dll) を扱う低レイヤ処理はすべて Cython ネイティブ拡張 (`_win_console.pyx`) に分離。
   `<windows.h>` / `<restartmanager.h>` を直接インクルードし、GIL 完全解放 (`with nogil:`) で動作します。
2. このモジュール (`console_injector.py`) は Python 標準ライブラリが高速に処理できる
   UUID バリデーション、JSON メッセージ生成・検証 (BOM 自動除去)、および
   自作ホットリロードフレームワーク「orochi」連携用エントリポイントを提供します。
3. i18n 対応 (OSS 既定=英語) と セキュリティ不変条件 (R2: Wake, Not Command) を実装。
   CONIN$ へ注入する起床ナッジは必ずローカル定数カタログ由来で、外部メッセージ
   (msg_data) のいかなるフィールドからも導出しない。
"""

from datetime import datetime, timezone
import json
import os
import re
import sys
import uuid
import warnings
from pathlib import Path
from typing import Optional, Dict, Any

# Windows コンソール文字化け対策
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

# agentknock をパッケージ外から実行しても同ディレクトリの純 L2 モジュールを解決可能にする
_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

# [D0/D1] 契約・ロケール・台帳(L2)を読み込む。
# ※ R2 構造保証: この層は L0 (`_win_console`) / L1 (`_adapter`) を一切 import しない。
#   i18n 定数・resolve_* および契約定義は agentknock パッケージ正本を一方向に参照する。
#   起床 (CONIN$ 注入) は受信側常駐ウォッチャ / 診断 CLI からのみ `_adapter` を遅延 import して行う。
from agentknock._contract import (
    AGY_BASE_SUBDIR,
    ALIAS_PATTERN,
    DEAD_LETTER_DIRNAME,
    REGISTRY_DIRNAME,
    UUID_REGEX as UUID_REGEX_PATTERN,
    Recipient,
)
from agentknock._locale import (
    DEFAULT_LOCALE,
    ENV_CONINJECT_LOCALE,
    ENV_CONINJECT_OUTPUT_LOCALE,
    ENV_CONINJECT_WAKE_LOCALE,
    OUTPUT_DIRECTIVE_CATALOG,
    SUPPORTED_LOCALES,
    WAKE_BODY_CATALOG,
    WAKE_NUDGE_CATALOG,
    _normalize_supported_locale,
    resolve_locale,
    resolve_output_locale,
    resolve_wake_locale,
    resolve_wake_prompt,
)
from _registry import (
    is_valid_alias,
    list_recipients,
    register_self,
    unregister_self,
    _resolve_alias_from_registry,
)

warnings.warn(
    (
        "console_injector は v0.2互換モジュール。agentknock パッケージ(agentknock.*)へ移行してください。"
        "2026年内に削除予定。"
        "移行先は agentknock (send, list_recipients, register_self, unregister_self)、"
        "agentknock.core.mailbox (Mailbox, validate_sender, sanitize_title, attributed_title)、"
        "agentknock.core.watcher (ResidentWatcher)、"
        "agentknock.adapters.agy (AgyDeliveryAdapter, resolve_wake_prompt, WAKE_NUDGE_CATALOG 等)、"
        "agentknock.cli (python -m agentknock watch)、"
        "agentknock.mcp_server (run_stdio_server) です"
        "（CLI の doctor / --doctor / --undelivered-file および公開 API としての "
        "resolve_locale / resolve_wake_locale / resolve_output_locale / "
        "create_external_message / validate_and_load_message / on_undelivered_file_created "
        "への直接代替はありません）。"
    ),
    DeprecationWarning,
    stacklevel=2,
)


# UUID (会話ID / Message-ID) バリデーション用正規表現 (_contract.UUID_REGEX 準拠)
UUID_REGEX = re.compile(UUID_REGEX_PATTERN)

# Antigravity CLI のベースディレクトリ
AGY_BASE_DIR = Path.home() / AGY_BASE_SUBDIR
BRAIN_DIR = AGY_BASE_DIR / "brain"
PRESENCE_DIR = AGY_BASE_DIR / "presence"
REGISTRY_DIR = AGY_BASE_DIR / REGISTRY_DIRNAME


# ============================================================================
# 0. i18n 起床ナッジ定数カタログ & ロケール解決コア (正本は agentknock._locale) [T1]
# ============================================================================
# セキュリティ不変条件 (R2):
# 定義正本は `agentknock._locale` に移設済み（本モジュールからは再エクスポートのみ維持）。


# ============================================================================
# 0b. セキュリティ硬化ヘルパ (sender 検証 / title 帰属サニタイズ) [T3]
# ============================================================================

SENDER_FORMAT_REGEX = re.compile(ALIAS_PATTERN)
_TITLE_MAX_LEN = 120
_ENV_DEFAULT = object()


def _load_allowed_senders() -> Optional[frozenset]:
    """
    env CONINJECT_ALLOWED_SENDERS (カンマ区切り) が設定されていればその集合を返す。
    未設定なら None (= フォーマット検証のみ・OSS 既定)。ハードコード固定リストは持たない。
    """
    raw = os.environ.get("CONINJECT_ALLOWED_SENDERS", "").strip()
    if not raw:
        return None
    return frozenset(s.strip() for s in raw.split(",") if s.strip())


def validate_sender(sender_id, allowed_senders=_ENV_DEFAULT) -> bool:
    """
    sender_id がフォーマット (^[a-zA-Z0-9_-]{1,64}$) を満たすか検証する。
    allowed_senders が設定されている (env 経由含む) 場合は所属も強制する。
    既定 (None) ではフォーマット検証のみ。
    """
    if not isinstance(sender_id, str) or not SENDER_FORMAT_REGEX.match(sender_id):
        return False
    if allowed_senders is _ENV_DEFAULT:
        allowed_senders = _load_allowed_senders()
    if allowed_senders is not None and sender_id not in allowed_senders:
        return False
    return True


def _sanitize_title(title) -> str:
    """messageTitle から制御文字・改行を除去し、長さ上限でクリップする。"""
    if not isinstance(title, str):
        title = str(title)
    cleaned = "".join(ch for ch in title if ch.isprintable())
    cleaned = " ".join(cleaned.split())
    return cleaned[:_TITLE_MAX_LEN]


def _attributed_title(title) -> str:
    """送信者制御の自由文字列である title を帰属明示＋サニタイズして返す。"""
    return f"[sender-supplied] {_sanitize_title(title)}"


# ============================================================================
# 1. L3 公開 API: send (alias 宛て mailbox 投函) [D0/D1]
# ============================================================================
# ※ R2 構造保証: この層は `_win_console` / `_adapter` を一切 import しない。
#   alias 解決 / list_recipients は純 L2 モジュール `_registry` に委譲する
#   (is_valid_alias / _resolve_alias_from_registry / list_recipients を再公開)。
# ※ 旧 L0/L1 関数 (find_agy_pid_by_conversation_id / inject_console_input) は
#   `agentknock/_adapter.py` (_AgyAdapter._find_pid / _inject) へ移設済み。

def send(
    recipient: str,
    content: str,
    *,
    sender: str,
    base_brain_dir: Optional[Path] = None,
    registry_dir: Optional[Path] = None,
) -> str:
    """
    [L3 公開 API]
    recipient (alias、生UUID不可) 宛てに署名付き JSON を mailbox へ投函し message_id を返す。
    起床は受信側常駐ウォッチャが担当するため、この関数は mailbox 書込のみで即時完了する。
    ※ R2保証: この関数のコールグラフから CONIN$ / PID / _adapter / _win_console へは到達不能。
    """
    if not is_valid_alias(recipient):
        raise ValueError(
            f"不正な宛先 alias です (生UUIDや不正文字は指定できません): {recipient!r}"
        )
    if not isinstance(content, str) or not content.strip():
        raise ValueError("content は空でない文字列である必要があります。")

    conversation_id = _resolve_alias_from_registry(recipient, registry_dir=registry_dir)
    if not conversation_id:
        raise LookupError(f"有効な宛先 alias が台帳に見つかりません: {recipient!r}")

    undelivered_path = create_external_message(
        recipient_id=conversation_id,
        content=content,
        sender_id=sender,
        base_brain_dir=base_brain_dir,
    )
    return undelivered_path.name


# ============================================================================
# 3. 外部エージェント (Claude等) からのメッセージファイル生成 & Orochi 連携ハンドラ
# ============================================================================

def create_external_message(
    recipient_id: str,
    content: str,
    sender_id: str = "claude-agent",
    message_title: str = "Message from External Agent",
    base_brain_dir: Optional[Path] = None,
) -> Path:
    """
    外部エージェント (Claude Code 等) から Antigravity の指定会話ID宛てに
    `<Message-ID>.json` と `undelivered/<Message-ID>` を生成する。

    Returns:
        Path: 生成された `undelivered/<Message-ID>` のファイルパス
    """
    if not UUID_REGEX.match(recipient_id):
        raise ValueError(f"不正な宛先会話ID形式です: {recipient_id}")

    # [T3] 生成時 sender 検証: フォーマット (+ env 設定時はアローリスト所属) を強制
    if not validate_sender(sender_id):
        raise ValueError(f"不正な sender 形式 または 非許可 sender です: {sender_id!r}")

    target_brain = base_brain_dir or BRAIN_DIR
    messages_dir = target_brain / recipient_id / ".system_generated" / "messages"
    undelivered_dir = messages_dir / "undelivered"
    undelivered_dir.mkdir(parents=True, exist_ok=True)

    message_id = str(uuid.uuid4())
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    payload = {
        "id": message_id,
        "recipient": recipient_id,
        "sender": sender_id,
        "priority": "MESSAGE_PRIORITY_HIGH",
        "timestamp": timestamp,
        # [T3] title は送信者制御の自由文字列。帰属明示＋サニタイズして注入面を硬化
        "renderDetails": {
            "messageTitle": _attributed_title(message_title),
        },
        "content": content,
    }

    # 1. 先に messages/<Message-ID>.json (本文) を書き出す
    json_path = messages_dir / f"{message_id}.json"
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)

    # 2. 直後に undelivered/<Message-ID> (0バイトの未読目印ファイル) を生成する
    undelivered_path = undelivered_dir / message_id
    undelivered_path.touch()

    return undelivered_path


def validate_and_load_message(undelivered_file_path: str | Path) -> Optional[Dict[str, Any]]:
    """
    `messages/undelivered/<Message-ID>` のパスを受け取り、
    1. ファイル名が UUID (Message-ID) 形式か検証
    2. 親階層の `messages/<Message-ID>.json` を読み込み
    3. 外部エージェントからのメッセージ (`sender != "user"` かつ `renderDetails` あり) か判定
    4. [T3] sender がフォーマット (+ env 設定時はアローリスト) を満たすか検証
    条件を満たせば JSON 辞書を返し、対象外なら None を返す。
    """
    path = Path(undelivered_file_path)
    message_id = path.name.removesuffix(".json")

    # 1. UUID 形式のバリデーション
    if not UUID_REGEX.match(message_id):
        return None

    # 2. 親フォルダの <Message-ID>.json のパスを解決
    # undelivered 内のファイルが渡された場合は親の messages/ を参照
    if path.parent.name == "undelivered":
        json_path = path.parent.parent / f"{message_id}.json"
    else:
        json_path = path.with_suffix(".json")

    if not json_path.exists():
        return None

    try:
        raw_bytes = json_path.read_bytes()
        # PowerShell 5.1 等で UTF-8 BOM (\xef\xbb\xbf) 付きで生成された場合、
        # agy.exe (Go製パーサ) がエラーになるため自動で BOM を除去して保存し直す
        if raw_bytes.startswith(b"\xef\xbb\xbf"):
            raw_bytes = raw_bytes[3:]
            json_path.write_bytes(raw_bytes)
        data = json.loads(raw_bytes.decode("utf-8"))
    except Exception:
        return None

    # 3. 人間 (user) の入力ではなく、エージェントからの着信であることを確認
    #    (早期 return 順序依存: BOM 除去・sender==user 除外の後段に sender 検証を置く)
    if data.get("sender") == "user":
        return None
    if "renderDetails" not in data:
        return None
    # 4. [T3] 受信時 sender 検証
    if not validate_sender(str(data.get("sender", ""))):
        return None

    return data


def on_undelivered_file_created(
    undelivered_file_path: str | Path,
    *,
    wake_locale: Optional[str] = None,
    output_locale: Optional[str] = None,
    send_enter: bool = True,
    submit_delay_sec: float = 0.08,
) -> bool:
    """
    【Orochi のファイル監視イベントから直接呼ぶエントリ関数】
    `undelivered/<Message-ID>` の生成を検知した際に呼び出すと、
    バリデーション → PID特定 → バックグラウンド入力注入までを一括実行する。

    ===== R2 INVARIANT（弱体化禁止）=====
    wake_prompt は CONIN$ に書く唯一のテキストで source:USER_EXPLICIT として着信する。
    必ずローカル由来 (カタログ/env/ローカル引数 wake_locale/output_locale) のみで解決し、
    msg_data のいかなるフィールド (content, renderDetails.messageTitle, sender, 独自locale 等)
    からも導出・連結・補間してはならない。送信者ペイロードは JSON <SYSTEM_MESSAGE> 経由のみ。
    固定テスト: tests/test_t3_security.py::test_r2_wake_prompt_never_derives_from_msg_data
    """
    msg_data = validate_and_load_message(undelivered_file_path)
    if not msg_data:
        return False

    recipient_id = msg_data.get("recipient", "")
    sender_id = msg_data.get("sender", "")
    message_id = msg_data.get("id", "")

    # [T3] 空撃ち No-Op: 未読マーカーが既に消費済みなら注入しない
    marker = Path(undelivered_file_path)
    if not marker.exists():
        print(f"⚠️ 未読マーカーが既に消費済みのため注入を中止: {message_id}")
        return False

    # [D1/R2] 受信側ウォッチャ / 診断 CLI 専用: 内部アダプタ (_adapter.wake) 経由で起床する。
    # ※ この遅延 import により、公開 send() のコールグラフには _adapter/_win_console が現れない。
    from agentknock._adapter import _default_adapter

    resolved_wake = resolve_wake_locale(wake_locale)
    resolved_output = resolve_output_locale(output_locale, fallback_locale=resolved_wake)

    success = _default_adapter.wake(
        recipient_id,
        wake_locale=resolved_wake,
        output_locale=resolved_output,
        send_enter=send_enter,
        submit_delay_sec=submit_delay_sec,
    )
    if success:
        print(
            f"✅ [Wakeup成功] Message-ID: {message_id} | "
            f"Sender: {sender_id} -> Recipient: {recipient_id} ("
            f"wake_locale={resolved_wake}, output_locale={resolved_output})"
        )
    else:
        print(f"❌ [Wakeup失敗] 会話ID: {recipient_id} へのコンソール起床に失敗しました。")

    return success


# ============================================================================
# 4. 診断・ウォッチャ手動検証・MCP stdio 専用 CLI (doctor / --undelivered-file / --mcp-stdio) [D1]
# ============================================================================

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="agentknock 診断・ウォッチャ手動検証・MCP stdio ツール (自由文字列注入不可)"
    )
    parser.add_argument(
        "command",
        nargs="?",
        choices=["doctor"],
        help="サブコマンド: 'doctor' で環境・presenceロック・opt-in台帳の健全性を診断",
    )
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="環境・presenceロック・opt-in台帳の健全性を診断して JSON 出力",
    )
    parser.add_argument(
        "--undelivered-file",
        "-f",
        help="[診断用] 検知した undelivered/<Message-ID> を手動で _adapter.wake() 経由起床",
    )
    parser.add_argument(
        "--mcp-stdio",
        action="store_true",
        help="MCP (Model Context Protocol) stdio サーバとして起動 (公開ツール: send, list_recipients)",
    )
    parser.add_argument(
        "--locale",
        "-l",
        choices=list(SUPPORTED_LOCALES),
        default=DEFAULT_LOCALE,
        help="起床ナッジおよび出力言語のロケール (デフォルト: en)",
    )
    parser.add_argument(
        "--wake-locale",
        choices=list(SUPPORTED_LOCALES),
        default=None,
        help="起床ナッジ側のロケールを個別指定する場合に使用 (省略時は --locale に従う)",
    )
    parser.add_argument(
        "--output-locale",
        choices=list(SUPPORTED_LOCALES),
        default=None,
        help="AI応答出力側のロケールを個別指定する場合に使用 (省略時は --locale に従う)",
    )
    args = parser.parse_args()

    cli_wake_locale = args.wake_locale if args.wake_locale is not None else args.locale
    cli_output_locale = args.output_locale if args.output_locale is not None else args.locale

    if args.command == "doctor" or args.doctor:
        from agentknock._adapter import _run_doctor

        report = _run_doctor()
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif args.mcp_stdio:
        from agentknock.mcp_server import run_stdio_server

        run_stdio_server()
    elif args.undelivered_file:
        on_undelivered_file_created(
            args.undelivered_file,
            wake_locale=cli_wake_locale,
            output_locale=cli_output_locale,
        )
    else:
        parser.print_help()
