# agentknock ワークフロー & 単体テスト仕様書 (`WORK_FLOW.md`)

> 注: v0.4 作業ツリーでは旧 v0.2 ルートモジュール (`console_injector.py` / `_contract.py` / `_registry.py` / `_watcher.py`) および `agentknock/_adapter.py` / `agentknock/_locale.py` を削除し、`agentknock.*` パッケージ単独構成へ整理済みです（PyPI 現行公開版は `v0.3.6`、v0.4 は未公開・保留中）。

- **対象パッケージ**: [`agentknock`](../agentknock/__init__.py) (公開 L3) + [`agentknock/cli.py`](../agentknock/cli.py) (`python -m agentknock watch`) + [`agentknock/mcp_server.py`](../agentknock/mcp_server.py) (MCP stdio) + [`agentknock/core/`](../agentknock/core/) (`mailbox.py`, `registry.py`, `probe.py`, `notifier.py`, `watcher.py`, `pathsafe.py`) + [`agentknock/adapters/`](../agentknock/adapters/) (`agy.py`, `callback.py`, `outbox.py`, `_win_console_ctypes.py`) + [`_win_console.pyx`](../_win_console.pyx) (nogil L0)
- **連携**: `agentknock.core.notifier` (`WatchdogNotifier` / `PollingNotifier`) および `agentknock.core.watcher.ResidentWatcher.enqueue`（または外部ウォッチャ連携）
- **対象環境**: Windows 10/11 + Python ≥ 3.10 (`uv run --offline --no-project`)
- **D0 契約**: [`agentknock/_contract.py`](../agentknock/_contract.py) が型と不変条件を保持する

---

## 1. 全体ワークフロー仕様 (WORK FLOW)

### 1.1 背景と二段分離アーキテクチャ (DESIGN-0001)

Antigravity CLI (`agy.exe`) は、別プロセスからメッセージファイルが配置されても、アイドル状態の間は `messages/undelivered/` フォルダをポーリング監視しない。これを打破するために、本ツールは Win32 カーネル API (`AttachConsole` + `WriteConsoleInputW`) で対象 `agy.exe` の `CONIN$` にキーイベントを注入し、フォーカスを奪わずにバックグラウンドで自動起床 (Wakeup) させる。

初期（v0.1）では「送信者が直接 `CONIN$` を叩く」ため、送信者は実質的に受信者オーナーのキー入力なりすまし権限を得ていた。DESIGN-0001 以降はこれを**二段分離**とし、v0.3 以降で 4 拡張点 DI と型レベル制約へ昇華させている:

- **送信側 (L3 `agentknock.send` / `AgentKnock.send`)** — P1 入力検査・alias 解決のうえ mailbox (`<Message-ID>.json` + `undelivered/<Message-ID>`) に `sender` フィールド付き JSON を投函するのみ。`sender` は送り手の自己申告ラベルで、暗号署名ではない (agentknock 内に `hmac` も `hashlib` も使われていない)。`CONIN$`・PID・Win32 層へは**静的閉包検査上**到達しない (R2)。
- **受信側 (`ResidentWatcher` + `DeliveryAdapter`)** — 受信者自身のローカル常駐ウォッチャ (`python -m agentknock watch` 等) が `undelivered/` 生成イベントを検知し、`Mailbox.validate_marker` 検証後に**ローカル定数カタログ由来の起床ナッジ**だけを `CONIN$` に書き込んで自分自身を叩き起こす (`wake, not command`)。

この結果、`CONIN$` に乗る文字列は常に受信側ローカル定数となり、`source: USER_EXPLICIT` としてタグ付けされてもなりすまし問題が発生しない (R2)。送信者が指定した本文は常に `<SYSTEM_MESSAGE>` の帰属可能チャネル (`sender` ラベル付き JSON) 経由でのみ届く。

### 1.2 ディレクトリ構造とファイルライフサイクル

既定の基準は `~/.gemini/antigravity-cli/` (`AGY_BASE_SUBDIR`、`agentknock/_contract.py`)。各ディレクトリの既定の在りかはコード側 (`core/registry.py` の `DEFAULT_AGY_REGISTRY_DIR`、`core/mailbox.py` の `Mailbox.root_dir` と `FileSystemDeadLetterStore`、`core/watcher.py` の `ResidentWatcher.audit_log_path`) に定義されている。

```text
~/.gemini/antigravity-cli/
├── registry/                                   # opt-in 自己広告台帳 (R1)
│   └── <alias>.json                            #   {alias, conversation_id, role, capabilities, ttl (ISO-8601 UTC)}
├── presence/
│   └── <会話ID>.lock                            # 起動中の agy.exe が排他ロックを保持 (Restart Manager API で PID 逆引き)
├── dead_letter/                                # 中央 dead-letter 層 (tier=central)
│   └── <Message-ID>.json                       #   target_id 特定不能時 / 非安全なマーカー名時の fallback
├── audit.jsonl                                 # 追記のみの監査ログ (既定の在りか。CLI `--audit-log` で別の場所を指定可)
└── brain/
    └── <会話ID>/
        └── .system_generated/
            └── messages/
                ├── <Message-ID>.json           # ① 本文 (sender, recipient, renderDetails, content)
                ├── read.json                   # ③ 既読管理 (agy.exe / 受信エージェントが <Message-ID>: true を追記)
                ├── undelivered/
                │   └── <Message-ID>            # ② 0バイト未読マーカー (AgyDeliveryAdapter は R-M1 により受信側が消費)
                └── dead_letter/                # ローカル dead-letter 層 (tier=local)
                    └── <Message-ID>.json       #   recipient の target_id 特定済みの場合の第一選択
```

**監査ログの性質**: `audit.jsonl` の既定は `~/.gemini/antigravity-cli/audit.jsonl` (`ResidentWatcher.audit_log_path`、`agentknock/core/watcher.py`)。`_append_audit` は `open(path, "a")` で JSON を 1 行追記するだけで、**ハッシュ連鎖・署名・書き込み保護は無く**、同じ OS ユーザーの別プログラムは編集も削除もできる。したがって「改ざんが分かる (tamper-evident)」ような性質は持たない。また書き込みが `OSError` で失敗した場合、記録は黙って捨てられる (失敗自体はログに残らない)。記録される出来事は `WOKEN` / `CONSUMED` / `RETRY` / `DEFERRED` / `DEAD_LETTER` / `REAPED` (いずれも `watcher.py` 内の `_append_audit` 呼び出しから確認)。

### 1.3 シーケンス（二段分離フロー）

送信側シーケンスと受信側シーケンスを分離する。両者は mailbox ファイル (`<Message-ID>.json` + `undelivered/<Message-ID>`) のみを共有し、プロセス間の同期チャネルを持たない。

#### 1.3.a 送信側: `agentknock.send()` (L3 → Core L2 まで)

```mermaid
sequenceDiagram
    participant Sender as 送信元 (別窓 Claude / 別窓 Antigravity)
    participant L3 as AgentKnock.send() [L3]
    participant Reg as FileSystemAliasRegistry.resolve [L2]
    participant Probe as FileLockLivenessProbe.is_alive [L2]
    participant Box as Mailbox.post() [L2]
    participant FS as 受信者の mailbox FS

    Sender->>L3: send(recipient="<alias>", content, sender="<claude-agent等>")
    L3->>L3: P1: validate_content(content) (非str/空白のみは ValueError)
    L3->>L3: is_valid_alias(recipient) (ALIAS_PATTERN ∧ ¬UUID_REGEX)
    L3->>Reg: resolve(recipient, probe=probe)
    Reg->>FS: registry/<alias>.json 読込 (P2: conversation_id 安全識別子検証)
    Reg->>Probe: probe.is_alive(target_id) (P2: 安全識別子 + root境界検証)
    Reg-->>L3: target_id (または None → LookupError)
    L3->>Box: post(target_id, content, sender=sender)
    Box->>Box: P1 validate_content & validate_sender & P2 get_messages_dir
    Box->>FS: temp→rename で <Message-ID>.json 書込 (BOM なし)
    Box->>FS: temp→rename で undelivered/<Message-ID> 作成 (0 byte)
    Box-->>L3: (message_id, marker_path)
    L3-->>Sender: message_id (str)
```

**R2 構造保証**: この送信シーケンスおよび `agentknock` から `import` で辿れるパッケージ内閉包全体は、`_adapter`/`_win_console`/`_win_console_ctypes`/`CONIN$`/`AttachConsole`/`OpenProcess`/`GetProcessTimes`/`find_process_by_lock_path`/`inject_console_input_verified`/`_find_process_identity`/`_default_adapter` に静的閉包上到達しない (`agentknock.testing.assert_send_closure_cannot_reach` により `tests/test_d4_r2_r1_invariants.py`、`tests/test_t_c_adapters.py`、`tests/test_v031_toctou_security.py` で強制。なお意図的に起床を行う `run_op.run_send` はこの閉包外)。送信側は mailbox 書込のみで即時完了し、受信者プロセスへは一切接触しない。

#### 1.3.b 受信側: `ResidentWatcher.on_undelivered` (`WatchDaemon` → L2 → L1 → L0)

```mermaid
sequenceDiagram
    participant Notifier as Notifier (Watchdog / Polling)
    participant Watcher as ResidentWatcher [Core L2]
    participant Box as Mailbox.validate_marker [L2]
    participant Adapter as AgyDeliveryAdapter.wake [L1]
    participant Win as _win_console.pyx / _win_console_ctypes.py [L0]
    participant Target as 宛先 agy.exe (自プロセス)
    participant Audit as audit.jsonl / dead_letter/

    Notifier-->>Watcher: enqueue(undelivered_path)  # 非同期キュー投入
    Watcher->>Watcher: in-memory cooldown 確認 (rewake_cooldown_sec 既定 60s)
    Watcher->>Box: validate_marker(marker)
    Box->>Box: P2 安全識別子検証 / 親JSON読込 / BOM除去 / validate_sender / renderDetails / content
    Box-->>Watcher: msg_data (TypedDict) or None (不正時は例外にせず None)
    alt None → バリデーション失敗
        Watcher->>Audit: dead_letter 隔離 (tier=local|central) + audit DEAD_LETTER
    else 検証通過
        Watcher->>Adapter: wake(target_id)  # A1: 引数は target_id のみ
        Note over Watcher,Adapter: R2: msg_data は wake() に一切渡さない<br/>wake_locale/output_locale はローカル env/コンストラクタ設定のみ
        Adapter->>Win: find_process_by_lock_path(presence/<cid>.lock)  # UUID厳格一致 + 検証
        Win-->>Adapter: (PID, start_time_u64) (or None)
        alt (PID, start_time_u64) None
            Adapter-->>Watcher: False (adapter.last_wake_detail に失敗理由を記録) → 指数バックオフ再試行 (base=0.5s, factor=2.0, cap=8.0s, max=5回)
            Watcher->>Audit: audit RETRY (wake_reason, win32_error)
        else (PID, start_time_u64) 取得
            Adapter->>Adapter: resolve_wake_prompt(wake_locale, output_locale) → ローカル定数カタログ由来
            Adapter->>Win: inject_console_input_verified(PID, start_time_u64, wake_text, Enter, respect_user_typing=True)
            Note over Win: OpenProcess ピン留め + WaitForSingleObject(0) + GetProcessTimes<br/>+ QueryFullProcessImageNameW("agy.exe") + User-Typing Collision Guard<br/>(CONIN$ 未処理 KEY_EVENT / CONOUT$ 行入力文字を最大 2 回・0.4s 間隔で検査)
            alt ユーザー入力中を検知 (または検査 API 失敗)
                Win-->>Adapter: (False, "deferred_user_typing" | "not_at_input_prompt" | "user_typing_check_failed", err)
                Note over Win,Target: WriteConsoleInputW を呼ばず安全中止。メッセージ自体は投函済みのため<br/>進行中の人間ターン終了時に <SYSTEM_MESSAGE> 経由で受信側へ届く
                Adapter-->>Watcher: False (last_wake_detail["reason"] 記録 → 指数バックオフ RETRY & audit 記録)
            else agy の空の入力欄が表示されている ("> " プロンプトのみ)
                Win->>Target: AttachConsole + WriteConsoleInputW → CONIN$ 直接書込 (フォーカス非奪取)
                Win-->>Adapter: (ok, wake_reason, win32_error) → adapter.last_wake_detail 更新
                Adapter-->>Watcher: True (失敗時は False → 指数バックオフ RETRY & audit 記録)
                Note over Watcher,Target: R-M1: AgyDeliveryAdapter.consumes_marker_on_wake == False のため<br/>ウォッチャは undelivered マーカーを unlink しない (WOKEN 記録のみ)
                Watcher->>Audit: audit WOKEN (consumes_marker_on_wake=True の場合のみ消費・CONSUMED記録)
                Target->>Target: 起床 → AGENTS.md ルールに従い <SYSTEM_MESSAGE>.json を読込
                Target->>FS: undelivered/<Message-ID> を消費 & read.json 追記
            end
        end
    end
    opt 理由が deferred_user_typing / not_at_input_prompt
        Watcher->>Audit: audit DEFERRED (初回のみ)。marker は残し、ワーカーを止めずに再確認 (0.5s から最大 max_backoff_sec の間隔)
    end
    opt max_attempts 枯渇 (それ以外の理由)
        Watcher->>Audit: dead_letter 隔離 (tier=local|central) + audit DEAD_LETTER (wake_reason, win32_error)
    end
```

**R2 構造保証**: 受信側は `ResidentWatcher` / `WatchDaemon` → `AgyDeliveryAdapter.wake` → `_win_console.inject_console_input_verified`（Cython `.pyd` または `agentknock/adapters/_win_console_ctypes.py`）の経路で `CONIN$` に触れるが、注入する `text` は `resolve_wake_prompt()` で解決されるローカル定数カタログ (`WAKE_NUDGE_CATALOG` / `WAKE_BODY_CATALOG` / `OUTPUT_DIRECTIVE_CATALOG`) 由来のみ。`msg_data` から導出・連結・補間しない (`tests/test_t3_security.py::test_r2_wake_prompt_never_derives_from_msg_data` が強制)。また、失敗時は `adapter.last_wake_detail` に `reason` / `win32_error` が保持され、`ResidentWatcher` が `audit.jsonl` の `RETRY` / `DEAD_LETTER` イベントへ `wake_reason` と `win32_error` を記録する（本文や起床ナッジ等の秘匿情報は記録しない）。

**R1 保証**: 送信側 `send()` は `registry/<alias>.json` に opt-in 登録された受信者にしか到達できない。`list_recipients()` は (TTL 未失効 ∧ `probe.is_alive(target_id)` 生存) で絞り込み、`conversation_id` を返さない (`tests/test_d4_r2_r1_invariants.py::test_r1_list_recipients_filters_unregistered`)。

---

## 2. コンポーネント（関数・クラス）仕様一覧

### 2.1 L3 — 公開 API 面 (`agentknock/__init__.py`)

`agentknock/__init__.py` の `__all__` は 6 個の公開シンボル (`AgentKnock`, `send`, `list_recipients`, `register_self`, `unregister_self`, `configure_default`) を提供する (`test_r2_public_namespace_only_send_list_recipients`)。

| # | クラス / 関数名 | 引数 | 戻り値 | 責務 | 層 | R2 到達性 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | `AgentKnock.send` / `agentknock.send` | `recipient: str` (alias, 生 UUID 不可), `content: str`, `*, sender: str` | `str` (message_id) | P1 (`validate_content`) → `is_valid_alias` → `registry.resolve` → `mailbox.post` で mailbox にペアを生成。CONIN$ には到達不能 | L3 | **不到達** |
| 2 | `AgentKnock.list_recipients` / `agentknock.list_recipients` | — | `list[Recipient]` (`{alias, role, capabilities}` のみ) | opt-in 台帳から (TTL 未失効 ∧ `probe.is_alive` 生存) のみ返却。`conversation_id` は漏洩しない | L3 (Core L2) | **不到達** |
| 3 | `AgentKnock.register_self` / `agentknock.register_self` | `alias: str, target_id: str, *, role="", capabilities=None, ttl_sec=DEFAULT_TTL_SEC` | `None` | 台帳へ opt-in 自己広告を書き込む (`FileSystemAliasRegistry.register`) | L3 (Core L2) | **不到達** |
| 4 | `AgentKnock.unregister_self` / `agentknock.unregister_self` | `alias: str` | `bool` | 台帳から自身を削除する Kill Switch (`FileSystemAliasRegistry.unregister`) | L3 (Core L2) | **不到達** |
| 5 | `agentknock.configure_default` | `*, mailbox=None, registry=None, probe=None` | `None` | 既定 `AgentKnock` インスタンスを DI 再構成 | L3 | **不到達** |

### 2.2 L2 — Core 純ファイル I/O (`agentknock/core/`)

| # | モジュール・シンボル名 | 主な引数 | 戻り値 | 責務 | 層 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 6 | `core.pathsafe.is_safe_path_id` / `require_safe_path_id` / `ensure_within_root` | `value: object` / `root: Path, path: Path` | `bool` / `str` / `Path` | P2 共通防御: 単一パス識別子 `^[a-zA-Z0-9_-]{1,128}$`（`fullmatch`、`/` `\` `..` 制御文字禁止）および `path.resolve().is_relative_to(root.resolve())` 境界検査。非 UUID 文字列（例: `"target-123"`）は許容しつつディレクトリトラバーサルを封鎖 | L2 |
| 7 | `core.registry.is_valid_alias` | `alias: object` | `bool` | `ALIAS_PATTERN` に一致**かつ** `UUID_REGEX` に一致しないこと。生 conversation_id を alias として受け付けない (D0 Amendment #1) | L2 |
| 8 | `core.registry.FileSystemAliasRegistry` / `InMemoryAliasRegistry` | `registry_dir=None, *, default_ttl_sec=86400.0` | `AliasRegistry` | `register`, `unregister`, `resolve`, `list_active`。`FileSystemAliasRegistry` は `register` で `target_id` に P2 違反があれば `ValueError`、`_load_entry` は不正時無視（`None`）。`InMemoryAliasRegistry` は非パス実装のため P2 対象外 | L2 (純) |
| 9 | `core.probe.FileLockLivenessProbe` / `AlwaysAliveProbe` / `CallableLivenessProbe` | `presence_dir=None, *, lock_extension=".lock", extra_checker=None` | `LivenessProbe` | `<presence_dir>/<target_id>.lock` 存在確認。`FileLockLivenessProbe.is_alive` は P2 不正識別子・境界逸脱時に `False` を返す述語契約 | L2 |
| 10 | `core.mailbox.validate_content` | `content: object` | `str` | P1 共通防御: `str` でない、または空白のみ（`not content.strip()`）の場合は `ValueError` | L2 |
| 11 | `core.mailbox.validate_sender` | `sender_id: object, allowed_senders=_ENV_DEFAULT` | `bool` | `ALIAS_PATTERN` フォーマット検査 ∧ `sender_id.lower() != "user"` + env `CONINJECT_ALLOWED_SENDERS` 設定時のみ所属検査 (T3) | L2 |
| 12 | `core.mailbox.sanitize_title` / `attributed_title` | `title: object` | `str` | 制御文字除去＋長さクリップ (120 文字) → `"[sender-supplied] <title>"` 形式で帰属明示 (T3) | L2 |
| 13 | `core.mailbox.Mailbox` (`post`, `get_messages_dir`, `read_message`, `validate_marker`) | `root_dir=None, *, dead_letter_store=None, direct_mode=False` | `(str, Path)` / `Path` / `Optional[MessagePayload]` | `post` は P1 (`validate_content`) + `validate_sender` + P2 (`get_messages_dir`) 適用後に temp→rename 書き込み。`get_messages_dir` / `read_message`（`message_id` も）は P2 違反時 `ValueError`。`validate_marker` は安全識別子でない場合 `None` を返す（`ResidentWatcher` による隔離設計） | L2 |
| 14 | `core.mailbox.FileSystemDeadLetterStore` | `*, agy_base_dir=None, brain_dir=None` | `tuple[Path, str]` | `quarantine()` で 2 段隔離（UUID 形式かつ安全な ID なら `tier=local`、特定不能時は `tier=central`） | L2 |

### 2.3 L2 — i18n 起床ナッジ解決 (`agentknock/adapters/agy.py` 内 R2 境界)

`msg_data` を引数に取らないローカル専権解決。CONIN$ に書く文字列は必ずアダプタ内のローカル定数カタログ由来となる。

| # | 関数・定数名 | 引数 | 戻り値 | 責務 |
| :--- | :--- | :--- | :--- | :--- |
| 15 | `WAKE_NUDGE_CATALOG` / `WAKE_BODY_CATALOG` / `OUTPUT_DIRECTIVE_CATALOG` | - | `MappingProxyType` | ローカル凍結定数カタログ (`en, ja, zh, ko, es, fr, de`)。各ロケールのナッジ本文はその言語で記述＋明示的出力言語指示を併記 (language mirroring + 決定論的言語固定) |
| 16 | `_normalize_locale` | `raw: Optional[str]` | `Optional[str]` | 前後空白除去・小文字化・`_`→`-` 正規化後にプライマリタグ（例: `ja-JP` → `ja`）を照合し、`SUPPORTED_LOCALES` 外は `None` |
| 17 | `resolve_wake_prompt` | `*, wake_locale=None, output_locale=None` | `str` | 優先順位: env `CONINJECT_WAKE_LOCALE` / `CONINJECT_OUTPUT_LOCALE` → `CONINJECT_LOCALE` → コンストラクタ引数 (`wake_locale` / `output_locale`) → `'en'`（`output_locale` は解決済み `w_loc` へフォールバック）。不正コードは fail-closed で `'en'`。戻り値は必ずカタログ由来 |

### 2.4 Core L2 — 受信側常駐ウォッチャ & 通知 (`agentknock/core/watcher.py`, `notifier.py`)

`ResidentWatcher` は `Notifier` (`WatchdogNotifier` / `PollingNotifier`) から `enqueue()` を受け、`DeliveryAdapter.wake(target_id)` を呼ぶ本番実行パイプライン。

| # | クラス/メソッド | 引数 | 戻り値 | 責務 |
| :--- | :--- | :--- | :--- | :--- |
| 18 | `ResidentWatcher.__init__` | `mailbox: Mailbox, adapter: DeliveryAdapter, notifier: Optional[Notifier] = None, *, audit_log_path=None, rewake_cooldown_sec=60.0, base_backoff_sec=0.5, backoff_factor=2.0, max_backoff_sec=8.0, max_attempts=5, clock=time.monotonic, sleep_fn=time.sleep` | - | 常駐ウォッチャ構築。clock/sleep は差し込み可能 (テスト seam) |
| 19 | `ResidentWatcher.on_undelivered` | `undelivered_path: str\|Path` | `bool` | 同期エントリ: marker 残存確認 → in-memory cooldown (`_woken_at`) 重複抑止 → `mailbox.validate_marker(marker)` → 失敗時 dead_letter 隔離 → 成功時 `adapter.wake(cid)`（リトライ間でも marker 残存再確認）→ `consumes_marker_on_wake == True` のみ消費（`False` の `AgyDeliveryAdapter` では不消費・R-M1）→ `audit.jsonl` 追記 → 指数リトライ枯渇で dead_letter。オーナー待ちの理由 (`OWNER_BUSY_WAKE_REASONS`) なら隔離せず、すぐ `DEFERRED` とし、ワーカーが間隔を延ばしながら (最大 `max_backoff_sec`) 再確認 |
| 20 | `ResidentWatcher.enqueue` | `undelivered_path` | `None` | 非同期キュー投入。バックグラウンドワーカーへ受け渡すだけ |
| 21 | `ResidentWatcher.start` / `stop` | `timeout=2.0` | `None` | ワーカー・Reaper スレッド起動/停止 |
| 22 | `notifier.create_notifier` (`WatchdogNotifier` / `PollingNotifier`) | `mode="auto", poll_interval_sec=0.5` | `Notifier` | env `AGENTKNOCK_NOTIFIER` / `AGENTKNOCK_POLL_INTERVAL_SEC` 対応。`watchdog` 未導入時は `PollingNotifier` へ自動フォールバック |

### 2.5 L1 — アダプタ層 (`agentknock/adapters/`)

公開アダプタは `agy.py` (`AgyDeliveryAdapter`, `AgyLockLivenessProbe`)、`callback.py` (`CallbackDeliveryAdapter`)、`outbox.py` (`OutboxDeliveryAdapter`, `ClaudeSessionLivenessProbe`)。（旧 `agentknock/_adapter.py` は v0.4 作業ツリーで削除済み。）

| # | クラス/メソッド | 引数 | 戻り値 | 責務 | 層 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 23 | `AgyDeliveryAdapter.__init__` | `*, presence_dir=None, wake_locale=None, output_locale=None, send_enter=True, submit_delay_sec=0.08, allowed_images=("agy.exe",), respect_user_typing=True` | - | `AgyDeliveryAdapter` 設定・ロケール既定 `"en"` 保持・`last_wake_detail` 初期化 (`consumes_marker_on_wake == False`) | L1 |
| 24 | `AgyDeliveryAdapter._find_process_identity` / `_find_pid` | `conversation_id: str` | `Optional[tuple[int, int]]` / `Optional[int]` | UUID 厳格検証（Antigravity 専用境界）後、`find_process_by_lock_path` により `(pid, start_time_u64)` を返却。monkeypatch seam | L1 → L0 |
| 25 | `AgyDeliveryAdapter._inject` | `pid: int, text: str, *, expected_start_time=None, send_enter=None, submit_delay_sec=None, respect_user_typing=None` | `bool` | monkeypatch seam — `expected_start_time` (`> 0`) 必須の fail-closed (`"invalid_pid_or_start_time"`)。`inject_console_input_verified` を呼び結果を `last_wake_detail` に記録 | L1 → L0 |
| 26 | `AgyDeliveryAdapter.wake` | `target_id: str` | `bool` | UUID 厳格検証 → `_find_process_identity` → `_inject(pid, resolve_wake_prompt(...), expected_start_time=start_time)`。見つからない・曖昧な場合は `"lock_file_missing"` / `"lock_holder_not_found_or_ambiguous"` を `last_wake_detail` に記録し fail-closed。**A1/R2 不変条件**: 引数は `target_id` のみ | L1 |
| 27 | `AgyLockLivenessProbe.is_alive` | `target_id: str` | `bool` | UUID 厳格一致 + `find_process_by_lock_path` によるプロセス生存・イメージ名検証（`_win_console` 不在時は fail-closed `False`） | L1 → L0 |

### 2.6 L0 — ネイティブ Cython 拡張 (`_win_console.pyx`) / ctypes フォールバック (`agentknock/adapters/_win_console_ctypes.py`)

Cython 拡張 `_win_console.pyx` (GIL 完全解放 `with nogil:`、`<windows.h>` / `<restartmanager.h>` 直叩き) を優先ロードし、未コンパイル環境では純 Python の `agentknock/adapters/_win_console_ctypes.py` に自動フォールバックする。v0.3.1 の TOCTOU (PID 再利用) 対策（4 点検証・HANDLE ピニング・fail-closed 設計）に加え、v0.3.4 では両バックエンドとも User-Typing Collision Guard (`respect_user_typing=True`) を実装する。

| # | 関数名 | 引数 | 戻り値 | 責務 |
| :--- | :--- | :--- | :--- | :--- |
| 34 | `_win_console.find_process_by_lock_path` | `lock_path: str, allowed_images=None, *, same_session_only=True` | `Optional[tuple[int, int]]` | Restart Manager API (`rstrtmgr.dll`) + TS セッション一致検証 + `OpenProcess` + `WaitForSingleObject(0)` + `GetProcessTimes` + `QueryFullProcessImageNameW` (既定 `agy.exe`) で検証し、ユニーク保持者が 1 件のみの場合 `(pid, start_time_u64)` を返す (0 件または複数候補時は `None` / fail-closed) |
| 35 | `_win_console.inject_console_input_verified` | `target_pid: int, expected_start_time: int, text="進めて", send_enter=True, submit_delay_sec=0.08, *, allowed_images=None, respect_user_typing=True` | `tuple[bool, str, int]` | カーネル `HANDLE` を最終 `CloseHandle` まで保持 (HANDLE pinning) し、生存確認・`GetProcessTimes` 64bit FILETIME 完全一致・イメージ名検証・`AttachConsole` / `CONIN$` 取得・注入直前の再生存確認に加え、`respect_user_typing=True` 時は User-Typing Collision Guard（`CONIN$` 未処理 `KEY_EVENT` 検査および `CONOUT$` 現在行 `0..X-1` の行頭 `> ` 除外後における ASCII/全角・日本語など可視文字 `ord(ch) > 0x20 and ord(ch) != 0x7F` 検査、最大 2 回・0.4 s 間隔リトライ）を実施する。入力中なら `WriteConsoleInputW` を抑止して `(False, "deferred_user_typing", 0)`、検査 API エラー時は fail-closed で `(False, "user_typing_check_failed", win32_err)`、真アイドル時は注入して `(ok, reason, win32_err)` を返す |
| 36 | `_win_console.find_pid_by_lock_path` | `lock_path: str, allowed_images=None` | `Optional[int]` | `find_process_by_lock_path` の互換ラッパ (PID のみ返却) |
| 37 | `_win_console.inject_console_input` | `target_pid: int, text="進めて", send_enter=True, submit_delay_sec=0.08, *, expected_start_time=None, allowed_images=None, respect_user_typing=True` | `bool` | 互換 API (v0.3.1 以降は `expected_start_time` 必須。未指定または `<= 0` の場合は即時 `False` の fail-closed。`respect_user_typing=True` を `inject_console_input_verified` へ引き渡す) |

### 2.7 MCP stdio サーバ (`agentknock/mcp_server.py`)

| # | 関数名 | 引数 | 戻り値 | 責務 |
| :--- | :--- | :--- | :--- | :--- |
| 38 | `dispatch_mcp_tool` | `name: str, arguments: Optional[dict]` | `Any` | MCP ツール呼び出しディスパッチ (`send`, `list_recipients`, `register_self`, `unregister_self`)。**`additionalProperties: false`** を schema 層で強制し、未宣言フィールドを機械的に拒否する |
| 39 | `run_stdio_server` | - | - | `python -m agentknock.mcp_server` で起動する stdio トランスポート。公開ツールは上記 4 ツール (`MCP_TOOLS_SCHEMA`) |

### 2.8 契約・定数 (`agentknock/_contract.py`) & R2 静的検査ヘルパ (`agentknock/testing.py`)

D0 の正本契約および静的検証ユーティリティ。

| # | 名前 | 種別 | 内容 |
| :--- | :--- | :--- | :--- |
| 40 | `ALIAS_PATTERN` | `str` | `r"^[a-zA-Z0-9_-]{1,64}$"` |
| 41 | `UUID_REGEX` | `str` | `r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"` |
| 42 | `AGY_BASE_SUBDIR` / `REGISTRY_DIRNAME` / `DEAD_LETTER_DIRNAME` | `str` | `.gemini/antigravity-cli` / `registry` / `dead_letter` |
| 43 | `Capabilities` / `RegistryEntry` / `Recipient` / `MessagePayload` | `TypedDict` | 契約スキーマ（`Recipient` は `conversation_id` を含まない） |
| 44 | `DeliveryAdapter` / `LivenessProbe` / `AliasRegistry` / `Notifier` / `DeadLetterStore` | `Protocol` | 4 拡張点 Protocol + Dead-Letter 隔離契約 |
| 45 | `testing.assert_send_cannot_reach` | 関数 | 単一関数/クラスメソッド (`entry_class=...`) 本文の AST 検査＋`__import__`/`importlib` 動的 import 検査（浅い検査） |
| 46 | `testing.assert_send_closure_cannot_reach` | 関数 | `agentknock.*` import 閉包のモジュールレベル実行文＋名前一致到達関数/メソッド本文を検査（禁止シンボル、動的 import、`CONIN$` 文字列定数。`run_op.run_send` は意図的 wake 経路のため閉包外） |

---

## 3. 単体テスト仕様書 (Unit Test Specification)

### 3.1 テスト実行環境・前提条件
- **作業ディレクトリ**: リポジトリのルート (`pyproject.toml` のある場所)
- **Python 実行コマンド**: `uv run --offline --no-project --with pytest python -m pytest -q`
- **実機疎通テスト用の起動中会話ID例** (いずれも架空):
  - 窓1（依頼・検証側）: `123e4567-e89b-12d3-a456-426614174000`
  - 窓2（テストターゲット側）: `987f6543-21ab-45cd-8ef0-123456789abc`

主なテストモジュール:
- [`tests/test_d4_r2_r1_invariants.py`](../tests/test_d4_r2_r1_invariants.py) — R2 閉包検査 (`assert_send_closure_cannot_reach`) + 動的/名前空間 + R1 台帳絞り込み + L1 seam 粒度 (`AgyDeliveryAdapter`)
- [`tests/test_t3_security.py`](../tests/test_t3_security.py) — T3 セキュリティ (`ResidentWatcher` + `AgyDeliveryAdapter` による R2 wake 境界維持 + `Mailbox` / `validate_sender` / title 硬化)
- [`tests/test_s1_p1_p2_defenses.py`](../tests/test_s1_p1_p2_defenses.py) — S1 新経路入力防御 P1 (空/空白 `content` 拒否)・P2 (core 層安全識別子 `^[a-zA-Z0-9_-]{1,128}$` + `resolve().is_relative_to()` 境界検査)・`assert_send_closure_cannot_reach` 否定テスト・`run_op.py send` 互換検証
- [`tests/test_v031_toctou_security.py`](../tests/test_v031_toctou_security.py) — v0.3.1 セキュリティ強化 (HANDLE ピニング・`ProcessStartTime` 厳密一致・`RmGetList` 許可イメージ/TS セッション/曖昧時 fail-closed・`AgyLockLivenessProbe` fail-closed・`audit.jsonl` 構造化理由記録・R2 閉包/禁止シンボル網羅・実サブプロセス時刻一致検証)
- [`tests/test_v034_user_typing_guard_and_runner.py`](../tests/test_v034_user_typing_guard_and_runner.py) — v0.3.4 User-Typing Collision Guard および固定 CLI ランナー `run_op.py` 契約
- [`tests/test_t_c_adapters.py`](../tests/test_t_c_adapters.py) / [`tests/test_rt1_daemon_integration.py`](../tests/test_rt1_daemon_integration.py) / [`tests/test_v03_core_lifecycle.py`](../tests/test_v03_core_lifecycle.py) / [`tests/test_v03_facade.py`](../tests/test_v03_facade.py) — A1/B1/BR1 受入、`WatchDaemon` 統合、R-M1〜R-M4、DI/MCP ファサード
- [`tests/test_dependency_graph.py`](../tests/test_dependency_graph.py) / [`tests/test_packaging_consistency.py`](../tests/test_packaging_consistency.py) / [`tests/test_clean_import.py`](../tests/test_clean_import.py) — D1〜D5 依存不変条件・D6 配布整合・D7 `python -I` クリーン import

### 3.2 【カテゴリ 1】公開 API 面の構造的 R2 保証 (`tests/test_d4_r2_r1_invariants.py`)

| テスト名 | 観点 | 期待 |
| :--- | :--- | :--- |
| `test_r2_send_callgraph_no_win_console_conin` | `assert_send_closure_cannot_reach` で `agentknock.send` / `AgentKnock.send` / `Mailbox.post` / `FileSystemAliasRegistry.resolve` / `FileLockLivenessProbe.is_alive` および `agentknock.*` import 閉包を解析。`DEFAULT_FORBIDDEN_SYMBOLS`（`_adapter`, `_default_adapter`, `_win_console` 等）や `CONIN$` 文字列、動的 import (`__import__` / `importlib` / `import_module`) に到達しないこと | 禁止集合・動的 import への到達なし |
| `test_r2_send_with_win_console_unavailable` | `sys.modules` から `_win_console` を削除後に `from agentknock import send` が ImportError にならない | import 成功 (= L0 非依存) |
| `test_r2_public_namespace_only_send_list_recipients` | `set(dir(agentknock)) - 内部名 == {"AgentKnock", "send", "list_recipients", "register_self", "unregister_self", "configure_default"}` | 公開ファサード 6 シンボルのみ |

### 3.3 【カテゴリ 2】R1 opt-in 台帳絞り込み (`tests/test_d4_r2_r1_invariants.py`)

| テスト名 | 観点 | 期待 |
| :--- | :--- | :--- |
| `test_r1_list_recipients_filters_unregistered` | 返却エントリのキー集合が `{alias, role, capabilities}` のみ (UUID 漏洩なし) | `conversation_id` 不在 |
| `test_r1_list_recipients_positive_valid_entry` | `list_recipients()` が `list` を返す基本契約 | `isinstance(result, list)` |

### 3.4 【カテゴリ 3】L1 アダプタ seam 粒度 (`tests/test_d4_r2_r1_invariants.py`)

| テスト名 | 観点 | 期待 |
| :--- | :--- | :--- |
| `test_adapter_wake_find_pid_inject_granularity` | `AgyDeliveryAdapter._find_pid` / `_find_process_identity` / `_inject` が個別メソッドとして存在し、`monkeypatch.setattr` で個別差し替え可能 | `expected_start_time` 引渡し含む検証成功 |
| `test_adapter_wake_level_monkeypatch` | `AgyDeliveryAdapter.wake` ごとの monkeypatch (結合テスト粒度) | wake 差し替え成功 |

### 3.5 【カテゴリ 4】R2 境界 — 起床ナッジのローカル由来保証 (`tests/test_t3_security.py`)

| テスト名 | 観点 | 期待 |
| :--- | :--- | :--- |
| `test_r2_wake_prompt_never_derives_from_msg_data` | `ResidentWatcher.on_undelivered` + `AgyDeliveryAdapter` で `msg_data.content`/`messageTitle`/独自 locale 等が `_inject` 引数 `text` に混入しないこと | `text == WAKE_NUDGE_CATALOG["en"]`（カタログ由来） |
| `test_r2_sender_claimed_locale_is_ignored` | msg_data に `"locale": "ja"` 等を仕込んでも設定済み `wake_locale` が使われること | 送信者主張 locale は無視される |
| `test_no_op_when_marker_already_consumed` | 実行前・リトライ間に marker が既に消費されていた場合、再注入しないこと | `_inject` 未呼出で `False` 返却 |

### 3.6 【カテゴリ 5】T3 sender / title 硬化 & S1 P1/P2 防御 (`tests/test_t3_security.py`, `tests/test_s1_p1_p2_defenses.py`)

| テスト名 / 観点 | 観点 | 期待 |
| :--- | :--- | :--- |
| `test_sender_format_only_default` / `test_sender_allowlist_enforced` | `Mailbox` の `validate_sender` 形式検査（`user` 拒否含む）・`CONINJECT_ALLOWED_SENDERS` 強制 | 不正/非所属 sender 拒否 |
| `test_validate_and_load_rejects_bad_sender` / `test_create_rejects_bad_sender` | 不正 sender を含む JSON は `Mailbox.validate_marker` で `None` 返却、`Mailbox.post` は `ValueError` | 隔離 / 例外送出 |
| `test_title_attributed_and_sanitized` | `messageTitle` が `"[sender-supplied] <sanitized>"` 形式で記録、制御文字除去・長さ 120 クリップ | 帰属明示＋サニタイズ済み |
| P1 (`validate_content`) | `AgentKnock.send` / `Mailbox.post` で非 `str` または空白のみの `content` を拒否 | 宛先解決前に `ValueError`（`run_op.py` では `ok:false`, `error_type:"ValueError"`） |
| P2 (`core.pathsafe`) | `core` 層の単一パス識別子 `^[a-zA-Z0-9_-]{1,128}$` + `resolve().is_relative_to()` 境界検査 | `Mailbox.get_messages_dir`/`read_message`・`registry.register` は `ValueError`、`validate_marker` は `None`、`FileLockLivenessProbe.is_alive` は `False`（非 UUID ID は許容） |

### 3.7 【カテゴリ 6】実機 E2E テスト（`WatchDaemon` 経由）

| テスト観点 | 手順 | 期待 |
| :--- | :--- | :--- |
| 送信側のみ: `send()` が mailbox を正しく生成 | `agentknock.register_self(alias, cid, role=...)` 後 `agentknock.send(alias, "hello", sender="claude-code")` | 戻り値は `<Message-ID>`、`messages/<Message-ID>.json` と `undelivered/<Message-ID>` が生成される |
| 受信側常駐: `WatchDaemon` で自動起床 | `uv run --offline --no-project python -m agentknock watch --target <alias> --adapter agy` 起動中に `agentknock.send(...)` | 数秒以内に `AgyDeliveryAdapter.wake` 実行、`audit.jsonl` に `WOKEN` 記録、受信側が R-M1 に従い消費・`read.json` 更新 |
| dead-letter 隔離 (指数バックオフ枯渇) | PID が見つからない状態で `undelivered/<Message-ID>` を処理 | `max_attempts=5` 後に tier=local の `dead_letter/<Message-ID>.json` に `os.replace` 隔離 + audit に `DEAD_LETTER` 記録 |
| オーナー待ち (`tests/test_watch_owner_busy.py`) | 許可画面の表示中、または入力中に `undelivered/<Message-ID>` を処理 | `dead_letter` に移さず marker を残し、audit に `DEFERRED` を 1 回記録。用が済んだら `WOKEN`、受信側が先に読めば `CONSUMED` |

### 3.8 【カテゴリ 7】User-Typing Collision Guard & CLI ランナー (`tests/test_v034_user_typing_guard_and_runner.py`)

| テスト群 / 観点 | 観点 | 期待 |
| :--- | :--- | :--- |
| `CONIN$` 未処理キー検知 (`PeekConsoleInputW`) | `KEY_EVENT` (`bKeyDown=True`) がキューにある状態での注入要求 | 最大 2 回（0.4 s 間隔）再確認後に `WriteConsoleInputW` を呼ばず `(False, "deferred_user_typing", 0)` を返却 |
| `CONOUT$` 入力行可視文字検知 (`ReadConsoleOutputCharacterW`) | `0..X-1` 列に ASCII 可視文字（`0x21..0x7E`）または日本語・全角等の非 ASCII 文字（`>= 0x80`）が存在（カーソル静止中の停止を含む） | 入力中と判定し `(False, "deferred_user_typing", 0)` で抑止（文字入力・Enter を送信しない） |
| 真アイドル許容 | 上下を `─` の罫線で挟まれた空の入力欄で、カーソルが先頭行の `X == 2`（`> ` の直後） | 入力中と誤判定せず通常どおり `WriteConsoleInputW` を実行し `(True, "ok", 0)` を返却 |
| 入力欄以外の画面 (`tests/test_wake_permission_prompt.py` を含む) | 許可画面、罫線か先頭の `>` が欠けた画面、`X == 0`、空白のみの入力（`X != 2`） | 何も送信せず `(False, "not_at_input_prompt", 0)` を返却。文字の送信後に画面が変わった場合は Enter を送信しない |
| Fail-Closed / リトライ中終了 / オプトアウト | 検査 Win32 API 失敗・リトライ中のプロセス終了・`respect_user_typing=False` 指定 | API 失敗時は `(False, "user_typing_check_failed", win32_err)`、終了時は `"process_already_exited"`、`respect_user_typing=False` では入力中の検査だけを省き、入力欄の検査は残す |
| アダプタ `last_wake_detail` 伝搬 | `AgyDeliveryAdapter(respect_user_typing=...)` 経由での `wake()` 実行 | `last_wake_detail["reason"]` に L0 理由コード（`"deferred_user_typing"` 等）を記録 |
| CLI ランナー (`run_op.py`) | `status` / `send` / `ack` / `--wake-locale`・`--output-locale` / `main()` 単行 JSON 出力・終了コード | ロケール未指定時は `None` を渡してアダプタ既定 `"en"` を維持、CLI 引数で payload 値を上書き、未知 `action` は `{"ok": false, ...}` + 終了コード `1` |

---

## 4. CLI / 運用コマンドリファレンス

### 4.1 送信: Python API 経由 (推奨)

自由文字列を CLI フラグで直接注入する方式は廃止済みです。送信者は Python API 経由で `sender` フィールド付きの JSON (暗号署名ではない) を投函します。

```python
import agentknock
msg_id = agentknock.send(
    recipient="agent-a",                   # alias (生 UUID 不可)
    content="こんにちは、進捗を共有します。",
    sender="claude-code",                  # ALIAS_PATTERN 必須 (user 不可)
)
print(msg_id)
```

または MCP クライアント経由で `send` ツールを呼ぶ (スキーマは `additionalProperties: false` で機械強制)。

### 4.2 MCP stdio サーバ起動

MCP クライアント (agy.exe 等) から接続する場合:

```powershell
uv run --offline --no-project python -m agentknock.mcp_server
```

公開ツール: `send`, `list_recipients`, `register_self`, `unregister_self` の 4 ツール。

### 4.3 受信常駐デーモン起動 (`agentknock.cli`)

※旧 `console_injector.py` CLI（`doctor` / `--undelivered-file` / `--mcp-stdio`）は v0.4 作業ツリーで廃止・削除されました。運用ステータス確認・送信・既読消費・読み取り専用診断は `run_op.py`（`status` / `send` / `ack` / `doctor`、`run_op.py doctor` が旧 `doctor` の後継）を使用します。

```powershell
uv run --offline --no-project python -m agentknock watch `
  --target <alias-or-uuid> `
  --adapter agy `
  --wake-locale ja --output-locale ja
```

単発テスト用途で 1 件処理後に終了したい場合は `--once` を付与します（旧 `--undelivered-file` の代替用途）。

### 4.4 i18n 環境変数 (優先順位 / `agentknock/adapters/agy.py`)

| 変数 | 影響 | 優先度 (高→低) |
| :--- | :--- | :--- |
| `CONINJECT_WAKE_LOCALE` | 起床ナッジ本文の言語 | `wake_locale` の最優先 |
| `CONINJECT_OUTPUT_LOCALE` | AI 応答の明示的指示 | `output_locale` の最優先 |
| `CONINJECT_LOCALE` | 上記 2 つの共通 fallback | 次段 |
| `AgyDeliveryAdapter(wake_locale=..., output_locale=...)` | ローカルコンストラクタ引数（CLI `--wake-locale` / `--output-locale`） | さらに次段 |
| `DEFAULT_LOCALE = "en"` | fail-closed デフォルト | 最終 fallback |

対応ロケール: `en, ja, zh, ko, es, fr, de`。`_normalize_locale` がプライマリタグ（`ja-JP` → `ja`）まで解決し、未対応コード指定時は fail-closed で `en` にフォールバック。

### 4.5 opt-in 自己広告 (`register_self` / `unregister_self`)

受信者 (agy.exe 等) は自身を台帳に登録することで初めて `list_recipients()` に surface する:

```python
from agentknock import register_self, unregister_self
register_self(
    alias="agent-a",
    target_id="123e4567-e89b-12d3-a456-426614174000",
    role="documentation / spec design",
    ttl_sec=3600.0,  # 1 時間で自動失効
)
# ... session 終了時 ...
unregister_self("agent-a")
```

**R1**: 未登録 / TTL 失効 / `probe.is_alive(target_id)` 失敗（`FileLockLivenessProbe` は P2 不正識別子時も `False`）のいずれかで `list_recipients()` から除外される。
