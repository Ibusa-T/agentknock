# wakebit_

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](./LICENSE)

> **あなたの端末エージェントたちが、あなたの目の前で互いを叩き起こす——
> フォーカスを奪わずに。呼び鈴を鳴らすだけ。命令は決して出さない。**

[English](./README.md) | **日本語**

**wakebit_** は、同じ PC の AI エージェント同士が連絡できるようにするスキルです。プラグインを入れて「coder にテストを頼んで」と言うと、別の画面で待っている Antigravity CLI（`agy`）にメッセージが届き、動き出します。すべて PC の中で完結し、クラウドもサーバーもアカウントも要りません。

---

## スキルを入れる

[uv](https://docs.astral.sh/uv/) が必要です。スキルは、`wakebit` コマンドが入っていれば（`uv tool install wakebit`）それを使い、なければ `uvx` で動かします。

スキルは Windows と Linux で使えます（Linux で確かめたのは Alpine Linux だけです）。macOS と Linux でも、`agy` へのメッセージは届きますが、起こせるかどうかが違います。Linux の `agy` が起きるのは、手紙を見張っているとき（`agy` 1.6.7 以降）か、`wakebit launch agy` で始めたとき（tmux が必要）だけです。詳しくは[Linux で使うとき](#linux-で使うとき)を見てください。macOS では起こせません。

以前の名前は agentknock です。古いプラグインを入れている人は、先に外してください。Claude Code では `claude plugin uninstall agentknock@agentknock`、続けて `claude plugin marketplace remove agentknock` を実行します。`agy` では `agy plugin uninstall agentknock` を実行します。

**Claude Code**

```bash
claude plugin marketplace add Ibusa-T/wakebit@skill
claude plugin install wakebit@wakebit
```

**Antigravity CLI（`agy`）**

```bash
git clone -b skill https://github.com/Ibusa-T/wakebit
agy plugin install ./wakebit
```

**更新のしかた。** Claude Code の場合:

```bash
claude plugin marketplace update wakebit
claude plugin update wakebit@wakebit
```

`agy` の場合は、clone したフォルダを新しくして、もう一度入れます。

```bash
git -C wakebit pull
agy plugin install ./wakebit
```

**古いブランチ名から入れた人へ。** `skil-windows` は、今のところそのまま使えます。新しい名前に切り替えるときは、Claude Code では `claude plugin marketplace remove wakebit` を実行してから、上の「Claude Code」の2つのコマンドをもう一度実行します。`agy` では、clone したフォルダを消して、上の「Antigravity CLI」の2つのコマンドをもう一度実行します。

開いているエージェントは、起動し直してください。起動し直したエージェントは登録し直しが必要なことがあり、前の名前がまだ使われているときは、別の名前を選ぶか、あなたに聞きます。次に、連絡を受けたい画面ごとに、こう頼みます。

> wakebit に「coder」という名前で登録して。

別の画面では、こう頼みます。

> coder にテストを実行してもらって、結果を教えて。

| 送り手 → 受け手 | 動き |
|---|---|
| agy → agy、Claude Code → agy | 届けて、待っている `agy` を起こす |
| agy → Claude Code | 届ける。Claude Code は、裏で到着を待っている間（`wakebit wait`）か、自分の受信箱を見たときに気づく |
| Claude Code → Claude Code | 対象外。Claude Code の SendMessage を使う |

**任意の設定:** 同じ Claude Code のセッションを使い続ける人は、その ID を `~/.gemini/antigravity-cli/claude_ids.json` に `["<セッション ID>"]` の形で書いておけます。登録した名前が消えても、相手が Claude Code だと必ずわかります。このファイルが無くても、名前を登録すれば使えます。

wakebit は、送り手の文章を相手の画面に打ち込みません。入力欄が空のときだけ、決まった合図を1つ打ちます。名前の登録は本人確認ではありません。あなたの権限で動くプログラムなら、登録も、受信箱への書き込みもできます。詳しくは [Message format and trust limits](./docs/messages-and-trust.md)（英語）を見てください。

---

## 人が間に入らずに、エージェント同士で進める

これが wakebit のいちばんの使い方です。席を外していても、手紙が届くと `agy` が自分で起きて、読んで、返事をして、また次の手紙を待ちます。

**`wait`（手紙の見張り）は、自動では始まりません。** wakebit を入れただけでは何も始まらず、wakebit があなたの設定や指示ファイルを書き換えることもありません。下の 4 つを、自分で用意したときだけ始まります。

1. **入れる。** `wakebit` コマンドを使えるようにします。

   ```bash
   uv tool install wakebit
   ```

   続けて、`agy` に wakebit の[スキル](https://github.com/Ibusa-T/wakebit/tree/skill)を入れます。

2. **登録する。** `agy` に「wakebit に『coder』という名前で登録して」と頼みます。

3. **見張りを自動で始める。** `agy` を使うフォルダの `AGENTS.md` に、次を書き足します。最初の返事のあと、`agy` が自分で見張りを始めます。

   ```markdown
   ## wakebit: 手紙の見張り
   最初の返事のあと、裏で次を動かす: wakebit wait --announce --signal-only --timeout 7200 --target <環境変数 ANTIGRAVITY_CONVERSATION_ID の値>
   - 終わったとき、手紙があれば(result が mail)、受信箱を読んで返事をし、そのあと、必ず同じコマンドを裏で動かし直す。
   - 時間切れ(手紙が無い。終了コード 10。画面に「failed」と出ても故障ではない)なら、返事は書かず(書くなら「.」1つまで)、同じコマンドを動かし直すだけ。
   - 手紙が無いのに、動かし直す前に、ほかの作業を止めない。
   - 返事などの wakebit の操作も、uvx を付けずに wakebit op で動かす。
   - 利用者が「見張りをやめて」と言ったら、動かし直さない。
   ```

4. **`wakebit` だけを許可する。** `agy` の設定ファイル（`~/.gemini/antigravity-cli/settings.json`）の `permissions` の `allow` に、`"command(wakebit)"` を足します。何でも動かせる `uvx` の許可は要りません。

   ```json
   {"permissions": {"allow": ["command(wakebit)"]}}
   ```

**先に知っておくこと**

- 手紙が来なくても、時間切れ（上の例では 2 時間）のたびに `agy` が 1 回動き、利用量を少し使います。
- 手紙の内容は、人が見る前に `agy` が読んで動きます。`wakebit` のほかの許可は、増やさないことをおすすめします。
- やめるときは「見張りをやめて」と頼むか、会話を閉じます。

確かめた範囲: Windows と Linux の `agy` 1.6.7 で、手紙に続けて返事をし、毎回、頼まれなくても見張りに戻りました。`agy` の許可の画面は出ませんでした（各環境で 1〜数回）。長い時間の運用は、まだ確かめていません。しくみと細かい注意は[下の章](#agy-に自分で待ってもらうwait---announce)にあります。

### 相手が Claude Code のとき

Claude Code は起こせませんが、返事が必要な間だけ、自分で裏の `wakebit wait` を動かして待てます。席を外して任せるなら、Claude Code を使うフォルダに、次の 2 つを用意します。Claude Code にも、wakebit の[スキル](https://github.com/Ibusa-T/wakebit/tree/skill)を入れておきます。

1. **動かし方を伝える。** `CLAUDE.md` に、次を書き足します。

   ```markdown
   ## wakebit: 手紙のやり取り
   - wakebit は、入れてある `wakebit op` と `wakebit wait` で動かす。スキルの例が `uvx --from wakebit==... wakebit` でも、`uvx --from wakebit==...` の部分は付けない(uvx は許可していない)。
   - JSON のファイルは、Write でこのフォルダの中に作る。手紙は、Read で1つずつ読む。コマンドは、つなげずに1つずつ動かす。
   - 返事を待つときは、`wakebit wait --target <自分の ID>` を裏で動かして、手番を終える。
   ```

2. **要るものだけを許可する。** `.claude/settings.json` に、次を書きます。

   ```json
   {
     "permissions": {
       "defaultMode": "acceptEdits",
       "allow": [
         "Bash(wakebit:*)",
         "Bash(printenv CLAUDE_CODE_SESSION_ID)",
         "Read(~/.gemini/antigravity-cli/registry/**)",
         "Read(~/.gemini/antigravity-cli/brain/*/.system_generated/messages/**)"
       ]
     }
   }
   ```

   許可するのは、`wakebit` の実行、自分の ID の確認、名簿と受信箱の読み取りです。受信箱は、自分のものだけでなく、この PC のほかの会話のものも読めます。`acceptEdits` を付けると、**このフォルダの中のファイルの変更を、すべて確認なしで行います。** それが困る場合は `defaultMode` の行を消してください。手紙を書くたびに、確認が出ます。

このフォルダを Claude Code で一度開いて、「信頼する」を選んでおいてください。信頼していないフォルダでは、許可の設定が無視されます。

確かめた範囲: Windows で、Claude Code 2.1.358 と見張り中の `agy` 1.6.7 が、人が触らずに計算のやり取りを 5 往復続け、許可で断られた操作はありませんでした（1 回）。Claude Code は画面のないモード（`-p`）で動かし、同じ許可を起動時に渡しました。Linux（Alpine Linux の管理者ユーザー）では、ふつうの画面の Claude Code で、上の案内と許可のまま 5 往復続きました（1 回）。Windows のふつうの画面での留守番は、まだ確かめていません。

### 慎重に使いたい人へ

全部を任せるのが心配なら、上の 3 と 4 をしないで使えます。

- 見張りを始めず、必要なときだけ「wakebit の手紙を見て」と頼む。手紙は、読むまで受信箱に残ります。
- 許可を足さず、`agy` が何かを動かすたびに、画面で確かめて許可する。この場合、あなたが席を外している間は、許可の画面で止まります。

どちらでも、送り手は手紙が届いたことを `agy` に知らせます。画面に入るのは決まった合図の文だけで、手紙の中身は入りません。

### Linux で使うとき

見張っている間は、ふだんどおりに始めた `agy` でも手紙で起きます。見張っていないときにも起こしたい場合は、`agy` を次のように始めます（[tmux](https://github.com/tmux/tmux) が要ります）。

```bash
wakebit launch agy
```

- 見た目と使い方は、ふだんの `agy` とほぼ同じです。`agy` への引数は、そのまま後ろに書けます。窓を閉じると `agy` も終わります。
- 送り手が合図を打ち込むのは、入力欄が空のときだけです。書きかけの文があるとき、許可を聞いているとき、画面の幅が足りないときは打ち込まず、手紙は受信箱に残ります。
- `launch` を使わずに始めた `agy` には、打ち込みません。
- 1.6.7 より古い `agy` では、見張りを使わないでください。手紙が届いても気づかないことがあります。

確かめた環境は、Alpine Linux（`agy` の公式の対応外。管理者のユーザー）と tmux 3.3a だけです。

---

ここから下は、自分のコードから使う人向けの説明です。

---

## ライブラリとして使う

ライブラリとしての **wakebit_**（パッケージ・CLI 名: **`wakebit`**）は、**すでに動いている改変不能なコンソール AI エージェントを、Windows と Linux で起こすための、デスクトップ・マルチエージェント連携用 OSS トランスポート層**です（Android の目覚ましアプリやスリープ防止ツールなど、同名の別ソフトウェアとは無関係です）。*通知付き mailbox*（`send()` は JSON メッセージファイルをディレクトリに書き込み、受信側のローカルウォッチャが到着時にコールバックまたは差し替え可能なアダプタを発火する）＋ 4 つの小さな DI 拡張点（`Notifier`, `DeliveryAdapter`, `AliasRegistry`, `LivenessProbe`）で環境差分を吸収する設計です。Linux で起こせることを確かめたのは、Alpine Linux（`agy` の公式の対応外）の管理者ユーザーだけです。

core は**純 Python・外部依存なし**で動作します。`pip install wakebit` ＋ 共有ディレクトリだけで、同一マシン上の 2 つのエージェントがメッセージと起床コールバックのやり取りをできます——`watchdog` 不要、`agy.exe` 不要。`AgyDeliveryAdapter`（pure-Python `ctypes` 実装・コンパイラ不要。Windows で起こすときに使う）と、Linux の `tmux` を使って起こすアダプタは、標準インストールに同梱されており、FS ネイティブ通知（`[watch]`）が**オプショナル extra**、`[win32]` は互換のための空の extra です。

これは**キー入力自動化ではありません**。(a) 改変できず、(b) `stdin` しか読まず、(c) アイドル／バックグラウンドにあり、(d) 人間の前面セッションを妨げずに到達しなければならない——そういうエージェントのための、**欠けていた配送チャネル**です。メッセージキューは*協調的な購読者*を前提とし、RPA/`pyautogui` は*前面ウィンドウ*を前提とします。本ツールはそのどちらも前提にしません。

---

## この README は誰のためか

- **OSS 利用者** — コード・LLM function call・MCP ツールから wakebit で*送信する*人またはエージェント。まず **[Install & Quickstart](#install--quickstart-qs1)** を、次に **[公開 API](#公開-api利用者向け)** を読んでください。
- **アダプタ作者** — `agy.exe` 以外の新しいターゲットエージェントへ wakebit を拡張する人。**[capability contract](#アダプタ作者向け-capability-contract)** と **[Adapter Authoring Checklist](./docs/adapters/ADAPTER_AUTHORING.md)** を読んでください。

両読者は以下のセクション——セキュリティ不変条件、マーカー・ライフサイクル、運用ガイド、脅威モデル——を共通して読んでください。

---

## Install & Quickstart (QS1)

### インストール

| インストール形態 | 外部依存 | 同梱されるもの |
|:---|:---|:---|
| `pip install wakebit` | **なし**（標準ライブラリのみ） | `Mailbox`, `PollingNotifier`, `CallbackDeliveryAdapter`, `OutboxDeliveryAdapter`, `FileSystemAliasRegistry`, `AlwaysAliveProbe`, `FileLockLivenessProbe` に加え、pure-Python `ctypes` 実装の `AgyDeliveryAdapter`（`AttachConsole` + `WriteConsoleInputW` → `CONIN$` 注入）と `AgyLockLivenessProbe`（Restart Manager API）を標準同梱（コンパイラ不要。この2つは Windows 専用）。Linux で起こすための、`tmux` を使うアダプタも同梱しています（`tmux` は別に要ります）。 |
| `pip install "wakebit[watch]"` | `watchdog>=4.0` | ...＋ `WatchdogNotifier`（Windows: `ReadDirectoryChangesW`、Linux: `inotify`、macOS: `FSEvents`）。`watchdog` が import できない環境では自動で `PollingNotifier` にフォールバック。 |
| `pip install "wakebit[win32]"` | **なし**（互換用空 extra） | `pip install wakebit` と同一（`win32 = []` は互換性のための空の extra。`AgyDeliveryAdapter` と `AgyLockLivenessProbe` はコンパイラ不要で標準同梱済み）。 |

`[watch]` はオプションで、`[win32]` は互換性のための空 extra として残しています。**core 機能は extra なしで全て動き、C コンパイラも不要です**。

wakebit は、0.7.0 より前は `agentknock` という名前でした。旧名のパッケージは今も wakebit につながりますが、サポートは **2027年3月31日まで**です。`agentknock` を入れている方は、`pip install wakebit` に切り替えてください。

### Quickstart: 外部依存ゼロの往復

同一マシン上の 2 つの Python プロセスだけで動きます。`agy.exe` も Windows カーネル呼び出しも不要。

**受信側** (`recv.py`):

```python
from pathlib import Path
import wakebit
from wakebit.adapters.callback import CallbackDeliveryAdapter
from wakebit.cli import WatchDaemon
from wakebit.core.mailbox import Mailbox

# 1. 自分自身を alias + 安定 target id で自己広告（opt-in R1）
wakebit.register_self("hello-recv", target_id="recv-1", role="greeter")

# 2. 起床コールバックを定義
# 【A1 型レベル R2 保証】: wake は target_id のみを受け取ります（1ビットの呼び鈴原則）。
# 実際の指示本文は、mailbox 側の JSON メッセージファイルから能動的に取得します。
mailbox = Mailbox()

def on_wake(target_id: str) -> bool:
    print(f"[recv] Woken up for target: {target_id}")
    undelivered = mailbox.get_undelivered_dir(target_id)
    if undelivered.exists():
        for marker in undelivered.iterdir():
            msg = mailbox.validate_marker(marker)
            if msg:
                print(f"[recv] from={msg['sender']} content={msg['content']!r}")
    return True

adapter = CallbackDeliveryAdapter(callback=on_wake)

# 3. 常駐バックグラウンド・ウォッチャデーモンを起動
daemon = WatchDaemon(target="hello-recv", adapter=adapter, mailbox=mailbox)
daemon.start()
try:
    input("Press Enter to stop...\n")
finally:
    daemon.stop()
```

**送信側** (`send.py`、別ターミナルで):

```python
import wakebit
from wakebit.core.probe import AlwaysAliveProbe

# 既定の LivenessProbe（FileLockLivenessProbe）は <presence_dir>/<target_id>.lock が
# 存在する場合のみ生存と判定します。この単体例ではロックファイルを作らないため、
# AlwaysAliveProbe に切り替えます（受信側の事前登録は引き続き必要です）。
wakebit.configure_default(probe=AlwaysAliveProbe())

# 1. 到達可能な相手を発見する（R1: opt-in 台帳 ＋ 生存性）
for r in wakebit.list_recipients():
    print(r["alias"], r["role"], r["capabilities"])

# 2. その alias に JSON メッセージを送る
msg_id = wakebit.send(
    recipient="hello-recv",
    content="hello from the OSS Quickstart",
    sender="quickstart-sender",
)
print("sent:", msg_id)
```

**実行:**

```bash
# ターミナル 1
python recv.py
# → 「Press Enter to stop...」と表示して入力待ち

# ターミナル 2（recv.py が走っている間に）
python send.py
# → hello-recv greeter {'surface_custom_json': False, 'honor_sender_locale': False, 'injected_input_trust_label': 'USER_EXPLICIT'}
# → sent: <message-id>

# ターミナル 1 に次が出力される:
# → [recv] Woken up for target: recv-1
# → [recv] from=quickstart-sender content='hello from the OSS Quickstart'
```

これだけで**往復完了です: 登録 → 一覧 → 送信 → 受信コールバック**。この後に続く CLI エージェント向けアダプタ・`CONIN$` 注入・Antigravity 連携は、すべて*この上に opt-in で乗る*ものです。

### 常駐ウォッチャデーモン（RT1 CLI ランタイム）

単体プロセスや自動化環境で常駐受信を行う場合、CLI から直接デーモンを起動できます:

```bash
# Antigravity (agy.exe) ターゲットを監視し、フォーカスを奪わずに CONIN$ 起床:
python -m wakebit watch --target <alias-or-uuid> --adapter agy

# カスタム配送アダプタとポーリング通知バックエンドで監視:
python -m wakebit watch --target my-agent --adapter callback --notifier polling --poll-interval 0.5
```

| オプション | 説明 | 既定値 |
| :--- | :--- | :--- |
| `--target`, `-t` | 監視対象の conversation UUID または登録済み alias | None（ルート監視） |
| `--adapter`, `-a` | 起床配送アダプタ（`agy`, `callback`, `outbox`） | `agy` |
| `--mailbox`, `-m` | カスタム mailbox ルートディレクトリ | `~/.gemini/antigravity-cli/brain` |
| `--notifier` | ファイルシステム通知バックエンド（`auto`, `watchdog`, `polling`） | `auto` |
| `--poll-interval` | `polling` 使用時のポーリング間隔（秒） | `0.5` |
| `--wake-locale` | `AgyDeliveryAdapter` の起床ナッジ言語（`en`, `ja`） | ローカル既定 |
| `--output-locale`| `AgyDeliveryAdapter` の出力指示言語（`en`, `ja`） | ローカル既定 |
| `--audit-log` | `audit.jsonl` のカスタムパス（ウォッチャが 1 イベント 1 行で追記） | `~/.gemini/antigravity-cli/audit.jsonl` |
| `--once` | 最初のメッセージを起床処理した後に終了（テスト/CI用） | False |

### 1回の操作を1つのコマンドで（`wakebit op`）

`wakebit op` は、JSON ファイルに書いた操作を1つ実行し、結果を1行の JSON で返します。`ok` が true なら終了コードは 0 です。入っている版は `wakebit --version` で分かります（0.9.0 から）。

```bash
wakebit op --payload request.json
```

```json
{"action": "register", "alias": "coder", "self_id": "<会話 ID>", "platform": "agy"}
```

使える操作は `register`、`send`、`start`、`reply`、`ack`、`status`、`state`、`control`、`quarantine`、`doctor` です。説明は [`docs/AGENTS.ja.md`](./docs/AGENTS.ja.md) にあります。ソースから動かす場合は、`python run_op.py --payload request.json` でも同じです。

`platform` は `agy` か `claude` です。Claude Code は起こせないので、届けるだけになります。**任意の設定:** 使い続ける Claude Code のセッションは、`~/.gemini/antigravity-cli/claude_ids.json` に `["<セッション ID>"]` の形で書いておけます。登録した名前が消えても、相手が Claude Code だとわかります。

### スキルを使うエージェントの場合

[スキル](#スキルを入れる)を使うエージェントには、この常駐ウォッチャは要りません。送り手が、投函と起こす操作を1つのコマンド（`wakebit op`）で行います。常駐ウォッチャは、自分のプログラムから使う場合と、起こさずに投函されたメッセージのためのものです。エージェント向けの細かい決まりは [`docs/AGENTS.ja.md`](./docs/AGENTS.ja.md) にあります。

スキルがあれば、見張り（次の章）のコマンドを `agy` に教える必要はありません。「wakebit の手紙を見張っていて」と頼めば、やめてと言うまで続けます。自動で始めたいときは、[留守番の章](#人が間に入らずにエージェント同士で進める)を見てください。

### `agy` に自分で待ってもらう（`wait --announce`）

0.8.0 から、`agy` が自分で手紙を待てるようになりました。画面を読んで文字を打ち込む起こし方（今までの方式）に頼らずに済みます。Windows で使えます。Linux では 0.9.0 から使えます。留守番の始め方は、[留守番の章](#人が間に入らずにエージェント同士で進める)にあります。

**`wait` は、自動では始まりません。** wakebit を入れただけでは、`agy` は手紙を待ちません。使う人が `agy` に頼むか、`agy` が最初に読む指示ファイル（`AGENTS.md`）に書いておいたときだけ始まります。待っている間は、時間切れのたびに `agy` が動き、利用量を少し使います。

**しくみ**

- `agy` が裏で `wakebit wait --announce` を動かしておきます。手紙が届くと、このコマンドが終わり、`agy` が気づいて動き出します。
- `--announce` を付けた `wait` は、動いている間だけ「見張り中」の小さな印を置きます。印にあるのは最小限の項目だけです（宛先の会話 ID、使い捨ての持ち主の印、`wait` 自身のプロセス番号、開始時刻、期限）。送り主が書いた文字は入りません。
- 送る側（`wakebit op` の `send`、`start`、`reply`）は、手紙を置いたあとに印を確かめます。印が有効なら、相手の画面には入力しません。結果は `"woke": false`、`"wake_detail": "skipped_wait_active"` です。
- 印が無い・期限切れ・壊れている、または印を書いたプロセスがもう動いていないときは、今までどおり画面への入力で起こします。ただし、印のファイルが有るのに無効で、その手紙がもう既読のときは、画面に入力せず `"wake_detail": "skipped_already_read"` になります。
- `--announce` を付けない `wait` と、印の無い相手への送信は、0.7.0 と同じに動きます。

**始め方**

自動で始めたい人は、[留守番の章](#人が間に入らずにエージェント同士で進める)のとおり、`AGENTS.md` に書きます。その場で一度だけ始めるなら、`agy` にこう頼みます（`<名前>` は、登録した別名か会話 ID）:

> 裏で `uvx wakebit wait --target <名前> --announce --signal-only` を動かしておいて。終わったら受信箱の手紙を確かめて対応し、また同じコマンドを動かしてね。手紙が無ければ、何もしないで動かし直すだけでいいよ。

**続け方（1回ごとの流れ）**

1. `wait` が終わる（終了コード 0 = 未読がある、10 = 時間切れで手紙なし）。
2. 手紙を読んで、対応する。
3. 既読にする。`agy` では、本文の受け渡しと既読は自動で行われます。自動で付かない環境では、`ack` で既読にしてください。
4. `wait` を動かし直す。

既読になっていない手紙が残っていると、次の `wait` はすぐに終わります。

**`--announce` と `--signal-only` の違い**

| 指定 | すること |
| :--- | :--- |
| `--announce` | 待っている間、「見張り中」の印を置く。送る側が画面に入力しなくなる。 |
| `--signal-only` | 出力を、手紙の ID（と、あれば整数の `turn`）だけにする。`title`、`topic`、`sender` を出さないので、送り主が選んだ文字は、`wait` の出力に一切出ません。手紙があるときの出力に `"signal_only": true` が付きます（時間切れとエラーの出力には付きません）。 |

どちらも既定では付きません。組み合わせは自由です。`agy` に待ってもらうときは、両方を付けるのがおすすめです。

**やめ方**

- `agy` に「`wait` を動かし直すのをやめて」と頼むか、裏のコマンドを止めます。`wait` が終わるとき、自分の印だけを消します。
- 会話を閉じると、`wait` も終わります（実機で観察）。
- 強制終了などで印が残っても、プロセス番号と開始時刻が合わないので「無効」になり、送る側は今までの起こし方に戻ります。

**使うときの注意**

- **サンドボックスの外で動かす許可が要ります。** サンドボックスの中では、`uvx` が始まる前に止まりました（uv のロックファイルを開けないため）。`agy` は、外で動かし直しました。
- **許可を毎回聞く設定（`strict`）は、留守番には向きません。** `strict` では、コマンドごとに許可の画面が出ます。`wait` を動かし始めるまでに、4 回の許可が要りました。許可の画面が出ている間は、手紙が届いても、`agy` は先に進みません。
- **会話を閉じると、`wait` も終わるのを観察しました**（`/exit`、ウィンドウを閉じる、`agy.exe` の強制終了の 3 通りを各 1 回。どれも 3 秒後には終わっていた）。閉じたあとは、今までの起こし方（画面への入力）に戻ります。
- **時間切れのたびに、モデルが 1 回動きます。** 時間切れは既定で 25 分（1500 秒）、最長 2 時間（7200 秒、`--timeout` で指定）。手紙が来ない間も、時間切れごとに `agy` が `wait` を動かし直すため、その分の利用量がかかります。
- `--timeout` が範囲の外（0 以下、または 7200 秒を超える）のときは、印を置かずにエラー（終了コード 2）で終わります。終了コード 2 は使い方の誤りです。`wait` 自身が見つけた誤り（範囲外の `--timeout` など）は標準出力に 1 行の JSON、指定の書き方の誤り（`--target` が無いなど）は標準エラーに通常の文で出ます。
- 印を書けなかったとき（置き場のフォルダが無いなど）も、`wait` は止まらずに待ちます。標準エラーに `Warning: wait notice not written (<理由>)` が 1 行出ます。この場合、送る側は今までの起こし方を使います。
- 印は、手紙と同じ場所（`<brain>/<会話 ID>/.system_generated/wait_notice.json`）に置かれます。会話のフォルダが無いときは、新しく作りません。

**まだ確かめていないこと**

- **macOS と、`agy` が公式に対応している Linux。** macOS では印は常に「無効」になります（`--announce` を付けても害はありません）。Linux で確かめたのは、Alpine Linux と `agy` 1.6.7 の組み合わせだけです。`agy` 1.3.3 では、未読の手紙が先にあると、裏の `wait` が終わっても気づきませんでした。
- **送る側がサンドボックスの中にいるとき。** 試した環境では、サンドボックスの中の送り手は、印を読めず、手紙を置くこともできませんでした（`Permission denied`）。そのため印が読めずに二重に起こすことは起きない見込みですが、サンドボックスの中から `send` そのものを動かしては確かめていません。
- **長い時間の運用と利用量。** 時間切れを既定の 25 分のままにした長い運用で、実際にどれだけ利用量がかかるかは測っていません。
- **`strict` での動かし直し。** `wait` を動かし直すたびに何回許可を聞かれるかは、確かめていません。
- **モデルが文章を作っている最中に手紙が来たとき。**
- **会話を開き直したあと、1 つの画面で別の会話に切り替えたとき、共有サーバーを使うとき。**
- 実機での確認の回数は、場面ごとに 1〜3 回です。

---

## ローカルで動く似たツールとの違い

自分の PC で動くコーディングエージェント同士をつなぐツールは、いくつもあります。以下は、各プロジェクトの README（agentchattr はソースコードも）を 2026-12-30（agent-intercom は 2026-12-31）に読んで確認した内容です。どれも更新が速いので、最新の状態は各プロジェクトで確かめてください。

- **[hcom]** は、wakebit よりずっと多機能です。15 種類のツールへの対応、端末上のダッシュボード、監視、イベントの購読、エージェントの起動、別のマシンとの連携があります。`hcom` を前に付けて起動したエージェント（`hcom agy`）には、フックがメッセージを自動で届け、待機中でも起こします。付けずに起動したツールも、中で `hcom start` を実行すれば参加でき、その場合の受け取りは `hcom listen` による手動です。
- **[agmsg]** は、ローカルの SQLite ファイルでメッセージを受け渡します。各エージェントにスキルとフックを入れて使います。Antigravity での既定は、ターンの間にフックが受信箱を確認する方式で、メッセージは次にやり取りするまで待ちます。
- **[agentchattr]** は、人とエージェントが @メンションで呼び合う、ローカルのチャットサーバーです。エージェントをラッパー経由で起動し、メンションされると、その端末にプロンプトを入力します。Windows では wakebit と同じくコンソール入力を使います。入力するのは、チャンネルを読んで対応するよう求める文です。
- **[agent-intercom]** は、Claude Code、Codex CLI、Antigravity を MCP の受信箱でつなぎます。任意の常駐プロセスを入れると、開いているセッションへその場で届けます。`agy` へは、そのセッションのトークンを使い、agy 自身のローカルのメッセージ用コマンドで届けます。README には、この経路は公開されていない内部の仕組みに頼っている、と書かれています。

wakebit ができることは、もっと少なめです。手紙を届けて、1 ビットの呼び鈴を鳴らします。

- **Windows では、普通に起動した `agy` を起こせます。** ラッパーもフックも要らず、待機中でも起こせます。必要なのは、エージェントを別名で登録しておくことだけです。Linux では、`wakebit launch agy` で始めた `agy` を起こせます（確かめたのは Alpine Linux の管理者ユーザーだけです）。Claude Code のセッションは、手紙を受け取れますが、起こせません。
- **呼び鈴に指示は載りません。** `DeliveryAdapter.wake()` は文字列を受け取らないので、入力される文を送信者が選ぶことはできません。手紙は別に、`sender` ラベル（自己申告・検証なし）の付いた JSON ファイルで届きます。
- **使っている人に割り込みません。** 既定では、人が入力している間は待ち、それでも続いていれば起こすのを見送ります。`agy` が許可の確認画面を出している間も鳴らしません。どちらの場合も、手紙は受信箱に残ります。
- **`agy` が自分で待つこともできます。** `wakebit wait --announce` を裏で動かしておくと、手紙が来たときにこのコマンドが終わり、`agy` が気づきます。その間、`wakebit op` の送信側は、相手の画面に入力しません。待ち始めるには、`agy` に一度頼む必要があります。

多くのツールへの対応、ダッシュボード、別のマシンとの連携が欲しくて、ランチャー経由の起動で構わないなら、hcom のほうが向いています。Windows ですでに動いている `agy` に、起動のしかたを変えずに届けたいなら、wakebit を試してください。用途が重なる部分も、補い合う部分もあります。

[hcom]: https://github.com/aannoo/hcom
[agmsg]: https://github.com/fujibee/agmsg
[agentchattr]: https://github.com/bcurts/agentchattr
[agent-intercom]: https://github.com/iambashar/agent-intercom

---

## 中核原則: `wake, not command`（起こすが命令しない）

トランスポートは意図的に **1 ビットの呼び鈴**に絞られています。この**自己限定こそが製品**であり、正当な連携トランスポートと、同じ機構を持つ注入攻撃ツールとを分かつものです。

`CONIN$` 型の起床チャネル（`AgyDeliveryAdapter`）については、その理由は受信側ハーネスが入力に付ける信頼ラベルの**非対称性**にあります（注入される側のエージェントの当事者証言に基づく）:

| 到達経路 | 受信側エージェントが見る出所タグ | 信頼度 |
| :--- | :--- | :--- |
| JSON メッセージファイル（`<Message-ID>.json`） | `<SYSTEM_MESSAGE>` — `not sent by the user`、`sender` を持つ | **帰属可能**: 送信者が選んだ `sender` ラベルが載る（検証はしていない） |
| `CONIN$` 注入（帰属不能な起床チャネル） | `source: USER_EXPLICIT` / `<USER_REQUEST>` — 人間オーナー自身のキー入力と区別不能 | **ゼロ** |

`CONIN$` へ注入された文字列は**人間オーナーが打ったかのように**届くため、リモート送信者にその文字列を制御させることは**オーナーへのなりすまし＝事実上の権限昇格**にあたります。したがって:

- 呼び鈴（`CONIN$`）が運ぶのは**無害でローカル定義された起床ナッジのみ**。
- 手紙（実際の指示）は **JSON メッセージファイル**を通り、エージェントが*能動的に*読みます。ファイルには `sender` ラベル（送信者の自己申告・検証なし）が載ります（[`docs/messages-and-trust.md`](./docs/messages-and-trust.md) 参照）。

v0.3 ではこの原則は**型レベル**でも強制されるようになりました: `DeliveryAdapter.wake()` は text 引数をそもそも持ちません（下記 § R2 参照）。

---

## 4 つの拡張点 (DI)

環境差分はすべてプラグインです。core（Message + Mailbox + Watcher）は標準ライブラリのみで、4 つの拡張点によって core をフォークせずにあらゆるターゲットに適合できます。

| 拡張点 | 役割 | 既定実装 | 差し替えるのは... |
|:---|:---|:---|:---|
| **`Notifier`** | mailbox への新着マーカー検知 | `watchdog` が import 可能なら `WatchdogNotifier`、そうでなければ `PollingNotifier`（既定 500 ms、env `WAKEBIT_POLL_INTERVAL_SEC`、旧名 `AGENTKNOCK_POLL_INTERVAL_SEC` も有効；モード指定は `WAKEBIT_NOTIFIER`／旧名 `AGENTKNOCK_NOTIFIER`）に自動フォールバック（B6） | カスタム FS イベント／Kafka 風トリガー／HTTP webhook 等をトリガー源にしたい時 |
| **`DeliveryAdapter`** | 検証済みメッセージ到着時にターゲットを起こす。**`wake(target_id: str) -> bool`** — text 引数なし（A1、型レベル R2） | `CallbackDeliveryAdapter`（インプロセス、Quickstart）／`OutboxDeliveryAdapter`（ファイルブリッジ配送、BR1: Gemini → Claude）／`AgyDeliveryAdapter`（標準同梱、pure-Python `ctypes`・Windows 専用の `CONIN$` 注入） | 新ターゲットエージェント対応時。[Adapter Authoring Checklist](./docs/adapters/ADAPTER_AUTHORING.md) 参照 |
| **`AliasRegistry`** | opt-in 自己広告台帳、**Mailbox から独立（A3）**。`register` / `unregister` / `resolve` / `list_active` を公開 | `FileSystemAliasRegistry`（`~/.gemini/antigravity-cli/registry/<alias>.json`）／`InMemoryAliasRegistry`（テスト用） | 複数マシン間で共有 SQLite やネットワーク台帳を使いたい時 |
| **`LivenessProbe`** | ターゲットの生存判定（A2）。`is_alive(target_id) -> bool` | `FileLockLivenessProbe`（ライブラリの既定。`<presence_dir>/<target_id>.lock` が必要）／`AlwaysAliveProbe`（常に true。Quickstart の送信側が `configure_default` で選ぶ）／`AgyLockLivenessProbe`（標準同梱、pure-Python `ctypes`・Restart Manager 由来、Windows 専用） | HTTP ping・pidfile 式・クラスタ対応生存判定が必要な時 |

`Wakebit` クラスはこの 4 つを配線する DI コンテナです（下記 API セクション参照）。

---

## 公開 API（利用者向け）

### 二層ファサード (B5): `Wakebit` クラス＋トップレベル糖衣

明示配線したいときは DI クラスを、既定構成で一行で済ませたいときはトップレベル糖衣関数を使います。

```python
from pathlib import Path
from wakebit import Wakebit
from wakebit.core.mailbox import Mailbox
from wakebit.core.registry import FileSystemAliasRegistry
from wakebit.core.probe import AlwaysAliveProbe

# DI コンテナ — 明示配線
# 以下のパスはライブラリの既定値を明示的に書いたもの
base = Path.home() / ".gemini" / "antigravity-cli"
client = Wakebit(
    mailbox=Mailbox(root_dir=base / "brain"),
    registry=FileSystemAliasRegistry(registry_dir=base / "registry"),
    probe=AlwaysAliveProbe(),
)
client.register_self("my-agent", target_id="agent-1", role="worker")
client.register_self("peer-agent", target_id="agent-2", role="worker")  # 送信先も登録済みである必要がある
for r in client.list_recipients():
    print(r)
msg_id = client.send("peer-agent", "hello", sender="my-agent")
```

```python
# トップレベル糖衣 — プロセス全体の既定 Wakebit に委譲
import wakebit
wakebit.configure_default(mailbox=..., registry=..., probe=...)  # 任意
wakebit.register_self("my-agent", target_id="agent-1", role="worker")
msg_id = wakebit.send("peer-agent", "hello", sender="my-agent")
wakebit.unregister_self("my-agent")  # キルスイッチ
```

公開トップレベル API（`wakebit/__init__.py`）:

```python
def send(recipient: str, content: str, *, sender: str) -> str: ...
def list_recipients() -> list[Recipient]: ...
def register_self(alias: str, target_id: str, *,
                  role: str = "",
                  capabilities: Capabilities | None = None,
                  ttl_sec: float = 86400.0,
                  replace_from: str | None = None) -> None: ...
def unregister_self(alias: str) -> bool: ...   # キルスイッチ
def configure_default(*, mailbox=None, registry=None, probe=None) -> None: ...

class Recipient(TypedDict):
    alias: str            # send() の recipient にはこれを渡す
    role: str
    capabilities: dict    # アダプタの capability contract を反映
```

### 送信者が制御できるもの、できないもの

| フィールド | 送信者制御？ | 注記 |
| :--- | :--- | :--- |
| `recipient` | はい | `list_recipients` が返した alias のみ: `ALIAS_PATTERN` に合致し、かつ `UUID_REGEX` に**合致しない**こと。生 target id は `is_valid_alias()` および MCP スキーマ両方で拒否されます。 |
| `content` | はい | 自由記述。メッセージ本体。JSON メッセージファイルに載ります。 |
| `sender` | はい | 自己申告の識別子（書式: `^[a-zA-Z0-9_-]{1,64}$`）。帰属の**主張**であって認証ではありません。 |
| 起床ナッジのバイト列 | **いいえ** | 各 DeliveryAdapter 内部でローカル定数から解決。**型レベル: `wake()` は text 引数を持ちません**（A1）。受信側の起床チャネルに届くバイトを送信者は左右できません。 |
| target `target_id` | **いいえ** | `AliasRegistry` ／ `LivenessProbe` 内部で解決。公開 API からは完全に隠蔽。 |
| 出力言語 | **いいえ** | 帰属不能な起床チャネル（例: `AgyDeliveryAdapter`）では受信側ローカルで固定。帰属可能チャネルでは JSON メタデータに乗り、アダプタの `honor_sender_locale` capability に従う。 |

右半分の「できない」側こそ**構造的な R2** の意味するところです: 公開 API には、送信者が起床チャネルに影響を与えうるフィールド・キーワード引数・環境変数が**存在しません**。能力そのものが呼び出し可能な形で存在しないのです。

### MCP ツールスキーマ

公開関数は MCP ツール（`python -m wakebit.mcp_server --stdio` で起動）としても露出されます。**スキーマに現れるものが送信者が送れるものであり、それ以外はアダプタに届きません。** ここで capability contract が機械的に強制されます——アダプタが honor 不能と宣言したフィールド（例: `surface_custom_json: No` 時のロケールヒント）はそもそもツールスキーマに入れません。

```jsonc
// MCP tool: send
{
  "name": "send",
  "input_schema": {
    "type": "object",
    "required": ["recipient", "content", "sender"],
    "additionalProperties": false,            // ← MCP 層での R2
    "properties": {
      "recipient": { "type": "string", "pattern": "^[a-zA-Z0-9_-]{1,64}$" },
      "content":   { "type": "string" },
      "sender":    { "type": "string", "pattern": "^[a-zA-Z0-9_-]{1,64}$" }
    }
  }
}

// MCP tool: list_recipients — 入力なし
{ "name": "list_recipients",
  "input_schema": { "type": "object", "additionalProperties": false } }
```

`additionalProperties: false` は load-bearing: アダプタが対応表明していないフィールドを送信者が紛れ込ませられないことを、MCP 層で強制します。

### UUID 隠蔽

内部 target id（例: `agy.exe` の conversation UUID）はアダプタ内部でのみ使う**内部**識別子です。送信者は決して目にせず、`list_recipients` は alias のみを返します。alias は**プロセス再起動をまたいで安定**（registry に存在）であるのに対し、内部 target id は通常安定ではありません。

---

## Discovery（opt-in 台帳）— 不変条件 R1

### R1 — ランデブー印の逆引き限定

**対象は、対象自身が公開した成果物からのみ addressable である。** wakebit は **`AliasRegistry`**（opt-in 自己広告）と **`LivenessProbe`**（このターゲットはまだ生きているか？）の 2 つから受信者を解決します。wakebit は候補探索のために**決して**プロセス・ウィンドウ・ネットワークピアを列挙しません——`Process32First` も、`tasklist` の走査も、「lock を握っているプロセスならどれでも起こす」もありません。

2 箇所で強制されます:

- 公開 API 側: `list_recipients` は設定された `AliasRegistry` を読みます——プロセステーブルではありません。
- アダプタ内部: 対象解決は台帳の alias → `target_id` マッピングを使い、必要なら `LivenessProbe` に照会してから起床します。

### 3 条件フィルタ

エントリが `list_recipients` から返されるのは、**次の 3 条件すべて**が満たされる時だけです:

1. 台帳エントリが存在し、整形式である、**かつ**
2. `ttl` が未失効、**かつ**
3. 設定された `LivenessProbe.is_alive(target_id)` が `True` を返す。

既定構成:

| 構成 | AliasRegistry | LivenessProbe |
|:---|:---|:---|
| `pip install wakebit` Quickstart | `FileSystemAliasRegistry`（`~/.gemini/antigravity-cli/registry/`） | ライブラリの既定は `FileLockLivenessProbe`（`<presence_dir>/<target_id>.lock` が無いと生存していない扱い）。Quickstart の送信側は `configure_default` で `AlwaysAliveProbe`（常に真）に切り替えている |
| ファイルロック付きピア | 同上 | `FileLockLivenessProbe`（`.lock` ファイル ＋ OS レベル生存判定） |
| `pip install wakebit` ＋ `AgyDeliveryAdapter`（Windows 専用、`[win32]` は互換用空 extra） | 同上 | `AgyLockLivenessProbe`（Restart Manager による `presence/<cid>.lock` の逆引き） |

### 台帳エントリのスキーマ

到達可能になりたいエージェントは次を公開します:

```
~/.gemini/antigravity-cli/registry/<alias>.json
{
  "alias": "hello-recv",
  "conversation_id": "recv-1",                // ターゲット ID。アダプタ内部用で wakebit 外へは出ない
  "role": "greeter",
  "capabilities": {                           // アダプタの capability contract を反映
    "surface_custom_json": true,
    "honor_sender_locale": true,
    "injected_input_trust_label": "ATTRIBUTED_METADATA"
  },
  "ttl": "2026-11-13T00:00:00Z"               // ISO-8601 の失効時刻（UTC）
}
```

登録は**自己広告**という設計です: エージェントは自分自身を登録します（wakebit は `register_self` の呼び出し元を本人確認しません——下の限界を参照）。`unregister_self(alias)` は**キルスイッチ**です——一度呼べばエントリは即座に外れ、以降の discovery と送信はどちらも止まります。失効エントリは自動的に外れます。

### 別名の衝突: 1 つの別名につき 1 つの会話

別名は常に 1 つの会話（target id）に属します。`register_self` の振る舞いは次のとおり（`wakebit/core/registry.py` を読み、一時フォルダで実機確認したもの）:

- 別名が空き、または期限切れ（既定 24 時間）→ 登録される。
- **同じ** target id が再登録 → 期限が延びる（エラーではない）。
- **別の** target id が、期限内の別名を登録しようとする → `AliasConflictError` が送出される（`wakebit.core.registry` から import。トップレベル `__all__` には入れていない。**`ValueError` のサブクラスではない**）。MCP の `register_self` ツール経由では `isError: true` の結果で返る。

```python
from wakebit.core.registry import AliasConflictError
try:
    wakebit.register_self("alice", "agent-b-0002")
except AliasConflictError as e:
    print(e.error_type)                  # alias_conflict
    print(e.extra["owner_id_prefix"])    # 持ち主の会話 ID の先頭 8 文字だけ
    print(e.extra["expires_at"])         # 現在のエントリの期限
    print(e.extra["hint"])               # どう進めるか
```

引き継ぎは 3 通り:

1. 別の別名を使う。
2. 今の持ち主が `unregister_self("alice")` を呼び、そのあとで登録する。
3. `replace_from=<今の持ち主の会話 ID の全体>` を付けて登録する:
   `wakebit.register_self("alice", "agent-b-0002", replace_from="agent-a-0001")`。
   エラーが出すのは先頭 8 文字だけなので、この方法が使えるのは全体の ID を既に知っているときだけ。`replace_from` が誤っていれば依然として衝突として扱われる。

期限切れを待つ方法はあてにならない: 持ち主が再登録すれば期限が延びる。

**限界.** ロックは無い: 空き別名への 2 つの登録が数ミリ秒内に届くと両方ともチェックを通過しうる（後の書き込みが勝つ）。本人確認も無い: target id は呼び出し元が自己申告した文字列であり、`unregister_self` は呼び出し元を確認せず、同じ OS ユーザーのプログラムは登録簿ファイルを直接編集・削除できる。守るのは「事故」（別名の取り合い）であって、なりすましではない。

### alias の書式

alias は次の両方を満たさなければなりません:

1. `ALIAS_PATTERN`（`^[a-zA-Z0-9_-]{1,64}$`）に合致すること（`ALLOWED_SENDERS` と整合）、**かつ**
2. `UUID_REGEX`（`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`）に**合致しない**こと。生の conversation ID は alias として**無効**です——アダプタ内部の値であり、recipient として使うことは決して許されません。拒否は `is_valid_alias()` および MCP ツールスキーマ両方で強制されます。

---

## アダプタ作者向け: capability contract

> これはアダプタ作者が宣言しなければならないものです。この 3 フィールドに基づいて、プラットフォームは「OSS 利用者があなたのターゲットに対して何を安全にできるか」を決めます。

| フィールド | 意味 |
| :--- | :--- |
| `surface_custom_json` | このエージェントはカスタム JSON フィールドを作業文脈に surface するか。**No** なら、送信者提供のメタデータ（例: ロケールヒント）はエージェントに届かず honor 不能——送信者が何を送っても。 |
| `honor_sender_locale` | 送信者提供の出力ロケール選好を honor するか。`surface_custom_json: Yes` の時のみ意味を持つ。**既定: No。** |
| `injected_input_trust_label` | ターゲットが起床チャネル経由の入力に付ける信頼ラベル（`CONIN$` 相当のキーストローク配送なら `USER_EXPLICIT`、エージェントが `sender` ラベル（送信者が選ぶラベルであり、暗号的な検証はされない）を見るチャネルなら `ATTRIBUTED_METADATA`、OS レベルシステムメッセージなら `SYSTEM`、...）。値は自由形式の文字列である。同梱アダプタが宣言するのは `USER_EXPLICIT`（`AgyDeliveryAdapter`）、`CALLBACK`（`CallbackDeliveryAdapter`）、`OUTBOX_SIGNED_PAYLOAD`（`OutboxDeliveryAdapter`；歴史的名称で署名ではない）であり、`ATTRIBUTED_METADATA` を宣言するものは無い。このターゲット向けの `AGENTS.md` 規約の厳格度を決める。 |

### 同梱リファレンスアダプタ

| アダプタ | インストール形態 | `surface_custom_json` | `honor_sender_locale` | `injected_input_trust_label` |
|:---|:---|:---|:---|:---|
| `CallbackDeliveryAdapter`（`adapters/callback.py`） | base | Yes | Yes | `CALLBACK` |
| `OutboxDeliveryAdapter`（`adapters/outbox.py`、BR1） | base | Yes | Yes | `OUTBOX_SIGNED_PAYLOAD`（歴史的名称；暗号署名ではない） |
| `AgyDeliveryAdapter`（`adapters/agy.py`） | base（Windows 専用、`[win32]` 互換） | No | No | `USER_EXPLICIT` |

`AgyDeliveryAdapter` の完全な scope contract は **[`docs/adapters/SCOPE_AGY.md`](./docs/adapters/SCOPE_AGY.md)** を参照してください。

**帰結（好みでなく演繹）:** `agy.exe` はカスタム JSON フィールドを surface せず、*かつ* language mirroring が帯域外ヒントを打ち消すため、`agy.exe` の出力言語は実質 100 % ローカル専権です——ローカルのナッジ定数のみで決まります。したがって `force-local` が*このアダプタに限り*唯一正しい既定であり、これは実装事実から導かれます。`Yes/Yes` を宣言するアダプタは送信者提供ロケールを advisory として surface することがあります。

### 新アダプタの実装

**[`docs/adapters/ADAPTER_AUTHORING.md`](./docs/adapters/ADAPTER_AUTHORING.md)** のチェックリストを参照。義務事項:

1. 3 フィールドの capability を宣言する。
2. `wake(target_id) -> bool` を **text 引数なし**で実装する（A1）。
3. `consumes_marker_on_wake` を選ぶ（`wake()` が同期的に配送完了するか、受信側が自分でマーカーを消費する out-of-process 型か？ R-M1）。
4. アダプタの隣に `SCOPE_<ADAPTER>.md` を公開する（B4）。
5. `wakebit.testing.assert_send_closure_cannot_reach(...)`（または `assert_send_cannot_reach(...)`）を用いて自アダプタの forbidden set で R2 構造テストを同梱する（B1）。

---

## セキュリティ不変条件

### R1 — ランデブー印の逆引き限定

上の [Discovery](#discoveryopt-in-台帳-不変条件-r1) 参照。

### R2 — 起床チャネルに送信者制御のバイトを乗せない（型レベル）

v0.3 で R2 は**型レベル**にも持ち上げられた**構造的特性**です。`DeliveryAdapter` Protocol は次のように定義されます:

```python
class DeliveryAdapter(Protocol):
    def wake(self, target_id: str) -> bool: ...
```

**text 引数はそもそも存在しません。** アダプタ作者が wake 呼び出しに送信者由来文字列を渡す経路は、メソッドの形状として*不可能*です。各アダプタはローカル起床ナッジカタログを**自身の内部**に保持します（例: `AgyDeliveryAdapter` は i18n `WAKE_NUDGE_CATALOG` をコンストラクタ引数のロケール設定から解決）。

さらに、`send()` の静的コールグラフは `DeliveryAdapter` には一切到達しません。AST テスト
[`tests/test_d4_r2_r1_invariants.py::test_r2_send_callgraph_no_win_console_conin`](./tests/test_d4_r2_r1_invariants.py)
が `send()` を根に `wakebit.*` の import 閉包（`Wakebit.send` / `Mailbox.post` / `FileSystemAliasRegistry.resolve` / `FileLockLivenessProbe.is_alive` 等）と名前一致で到達しうる関数・メソッドを走査し、禁止シンボル・`"CONIN$"` 文字列・動的 import が現れた時点で fail-closed します。**新規アダプタ**向けの推奨閉包検査ヘルパは次のとおりです:

```python
from pathlib import Path
from wakebit.testing import DEFAULT_FORBIDDEN_SYMBOLS, assert_send_closure_cannot_reach

def test_r2_for_my_adapter():
    assert_send_closure_cannot_reach(
        Path("wakebit/__init__.py"),
        entry_func_name="send",
        package_root=Path("."),
        extra_roots=(("send", "Wakebit"), ("post", "Mailbox")),
        forbidden_symbols=DEFAULT_FORBIDDEN_SYMBOLS | frozenset({"my_adapter", "my_wake_api"}),
    )
```

なお `assert_send_cannot_reach(module_path, entry_func_name=..., entry_class=...)` は対象関数または指定クラスメソッド自身の本文のみを調べる浅い検査（呼び出し先は辿らない）であるため、実装系全体の保証には `assert_send_closure_cannot_reach(...)` を併用・使用してください。アダプタに R2 テストを同梱することは Adapter Authoring Checklist の**義務**です（B1）。

core 側の実行時裏付け 2 本: `test_r2_send_with_win_console_unavailable`（`sys.modules` から `_win_console` を抜いても `send` が import 可能）と `test_r2_public_namespace_only_send_list_recipients`（トップレベルモジュールの公開名を強制）が併置されています。

### 起床シグナルとペイロードの分離

起床チャネルが配送するのは起床シグナルのみ。送信者制御のコンテンツ（タスク・タイトル・メタデータ）は JSON メッセージファイルに置かれ、`<SYSTEM_MESSAGE>` チャネル経由でエージェントが読みます。このチャネルには `sender` ラベル（自己申告、検証なし）が載ります。

### ガバナンス／機構の二層モデル

- **ガバナンス層 — 分離統治。** 起床ナッジの i18n と出力言語の i18n は信頼境界の反対側にあります。R2 は起床ナッジにのみ発火し、出力言語の選好は注入バイトを変えないため R2 に抵触しません。
- **機構層 — language mirroring。** `AgyDeliveryAdapter` では LLM が直前の `<USER_REQUEST>` の言語に強く同調するため、出力言語指示をローカルナッジ定数に束ねて mirroring を味方につけます。これは*アダプタ内部*の関心事（B3）であり、帰属可能チャネルを持つアダプタにはそもそもこの結合がありません。

---

## マーカー・ライフサイクル（R-M1 … R-M4）

受信側ウォッチャは `wake()` の後に `undelivered/<id>` マーカーを無条件で削除**しません**。v0.3 は「1.5 秒で早すぎる刈り取り」バグを防ぐためのライフサイクル契約を追加しました。

### R-M1 — マーカー削除権は受信側専有

`DeliveryAdapter.consumes_marker_on_wake == False`（例: `AgyDeliveryAdapter`、*ターゲットが out-of-process* でマーカーを自分で読むアダプタ）の場合、ウォッチャは `wake()` の後に**決してマーカーを unlink しません**。ACK は受信側の仕事です。

`consumes_marker_on_wake == True`（例: `CallbackDeliveryAdapter`、ウォッチャスレッド内でコールバックを同期実行＝配送完了となるアダプタ）の場合のみ、ウォッチャは成功後にマーカーを unlink します——コールバックそのものが ACK だったからです。

### At-Most-Once（In-Memory Cooldown）

ウォッチャはメモリ上に `_woken_at: dict[message_id, monotonic_time]` を保持し、同一 message_id に対しては `rewake_cooldown_sec`（既定 **60 秒**）の間、再起床をスキップします。マーカーが残り続けても二重配送は発生しません。

### R-M2 — 送信側による Watcher 代行の禁止

`send()` はファイル投函のみです。ウォッチャは必ず受信プロセス内（または長命の受信側 companion）で動かします。送信側が受信側の代わりにウォッチャを走らせることは、本契約が防いでいるライフサイクルバグを再発させます。

### R-M3 / R-M4 — 孤児マーカー Reaper と `audit.jsonl` 観測性

バックグラウンド Reaper は、`stale_marker_ttl_sec`（既定 **300 秒**）経過後、または受信側が既に消費済みと記録した場合にのみ、孤児マーカーを清掃します。ウォッチャが `audit.jsonl` に書くイベントは次のとおり（`wakebit/core/watcher.py` を読んだもの。`send()` はログに触れないので `CREATED` イベントは存在しない）:

| `event` | 書かれるとき | `reason` の値 |
| :--- | :--- | :--- |
| `WOKEN` | `adapter.wake()` が true を返した | `ok` |
| `CONSUMED` | 起床直後にアダプタがマーカーを消した（`consumed_by_adapter`）、または起床試行前に既にマーカーが消えていた（受信側が自分で消した場合など、`consumed_externally`） | `consumed_by_adapter`, `consumed_externally` |
| `RETRY` | 起床に失敗し次回の試行が続く | `wake_failed_backoff_<秒>s` |
| `DEFERRED` | オーナーが使用中のため起床を見送った（メッセージごとに 1 回だけ） | `waiting_for_owner` |
| `DEAD_LETTER` | メッセージが隔離された | `validation_failed`, `max_attempts_exhausted` |
| `REAPED` | 古いマーカーを Reaper が削除した | `stale_marker_ttl_exceeded` |

起きた後に受信側が自分でマーカーを消す（`consumes_marker_on_wake == False` のとき）メッセージは、`WOKEN` 1 行だけが残る。メモリ上の再起床クールダウンで抑制された起床は、1 行も書かれない。

シーケンスレベルの詳細は [`docs/WORK_FLOW.md`](./docs/WORK_FLOW.md) を参照。

---

## Scope contract — アダプタ毎

wakebit の core は cross-platform（純 Python、Win32 非依存）です。各 delivery adapter が自分の scope contract を公開します:

- **[`docs/adapters/SCOPE_AGY.md`](./docs/adapters/SCOPE_AGY.md)** — `AgyDeliveryAdapter` の scope（Windows 限定・実コンソール同一セッション同一インテグリティ・昇格/WSL/リモート/パイプ stdin 非対応）。
- `CallbackDeliveryAdapter` — cross-platform、インプロセスのみ（他プロセスには届かない）。
- `OutboxDeliveryAdapter` — cross-platform、共有 FS 上で cross-process。scope は「両エージェントが mailbox ディレクトリを読み書きできる場所ならどこでも」。

アダプタ作者は自アダプタ用に `SCOPE_<ADAPTER>.md` を**必ず**同梱します（B4）——Adapter Authoring Checklist を参照。

---

## 国際化（i18n）— v0.3 ではアダプタスコープ（B3）

v0.3 では i18n 起床ナッジカタログは**アダプタ内部**の関心事であり、core レベルの設定ではありません。起床チャネルが*帰属不能*（ゆえに language mirroring 頼みで出力言語を誘導せざるを得ない）アダプタでのみ意味を持ちます——`AgyDeliveryAdapter` が典型例です。帰属可能アダプタ（callback、outbox、HTTP）にはカタログは不要です: 出力ロケールは帰属可能チャネルを通じて JSON メタデータに乗り、R2 に抵触せずにエージェントが読めます。

`AgyDeliveryAdapter` の場合、カタログと解決規則は `wakebit/adapters/agy.py` に存在します:

```python
# ローカル上書きのみ — 送信者入力は決して参照しない:
#   1. env CONINJECT_WAKE_LOCALE / CONINJECT_OUTPUT_LOCALE / CONINJECT_LOCALE
#   2. AgyDeliveryAdapter(wake_locale="ja", output_locale="ja")
#   3. "en"（fail-closed; 不正/未対応 → en）
```

### Layer B（送信者提供ロケール）— アダプタ毎

送信者提供の出力ロケールは意図的に **core には存在しません**。`surface_custom_json: Yes` **かつ** `honor_sender_locale: Yes` を契約で宣言するアダプタでは surface することがあります——ただし、ローカルポリシーが上書き可能な検証済み enum *advisory* としてのみ、コマンドとしてではなく、`en` に fail-closed します。

---

## 運用ガイド

フォーカスを奪わない特性は、機能であると同時にリスクです——帰属不能な起床チャネルへの注入は設計上、人間に不可視です。また、人間オーナーがちょうど入力中のタイミングで注入が走ると入力内容と衝突するリスクもあります。以下の統制（1〜3 の必須監督要件）および衝突防止保護（4）により、人間の監督性と対話入力の安全性を取り戻します。

### 1. 監査ログ（追記するが、改ざん防止はしない）

受信側ウォッチャは、1 イベント 1 行の JSON（`who → whom · when · message-id · result`）を既定で `~/.gemini/antigravity-cli/audit.jsonl` に追記します。開くときは常に追記モードで、既存行の書き換え・削除はしません。イベントの一覧は上の「R-M3 / R-M4」の表を参照。

これは **ログであって、改ざんが分かる証拠でもなければ否認防止の記録でもありません**:

- ハッシュ連鎖・署名・書き込み保護は無く、同じ OS ユーザーのプログラムはファイルを編集・削除でき、それを検出する仕組みも無い。
- 行の `sender` は、メッセージファイルに書かれた送信者の自己申告ラベル。
- 行が書き込めなかった場合（例: パスに書き込み権限が無い）、ウォッチャはエラーを握りつぶして処理を続ける。そのイベントは記録に残らない。
- 書くのはウォッチャだけ。ウォッチャが動いていないとき、または起床がクールダウンで抑制されたときは、行は書かれない。

実際のログ（一時フォルダで 1 メッセージ流したもの。`sender` は送信者が選んだラベル）:

```json
{"timestamp": "2026-12-29T07:38:01.390396Z", "event": "WOKEN", "message_id": "123e4567-e89b-12d3-a456-426614174000", "sender": "quickstart-sender", "recipient": "recv-1", "attempts": 1, "reason": "ok"}
{"timestamp": "2026-12-29T07:38:01.396394Z", "event": "CONSUMED", "message_id": "123e4567-e89b-12d3-a456-426614174000", "sender": "quickstart-sender", "recipient": "recv-1", "attempts": 1, "reason": "consumed_by_adapter"}
```

### 2. 可視インジケータ

ローカル UI 要素（ステータスライン／トレイ／バンド——注入経路の**外**）が、人間オーナー自身の `wake_locale` で、起床が起きていることと誰がトリガーしたかを表示します。これは *UI ブラインド*攻撃（オーナーが読めない言語へ出力を強制し、不審挙動の監査を遅らせる）への対策です。

### 3. キルスイッチ

`unregister_self(alias)` が discovery レイヤのキルスイッチです——一度呼べばエントリは外れ、以降の discovery と送信先選択はどちらも即座に止まります。既存のループガード（無限ループ防止の `sender == "user"` スキップ ＋ レート制限 / ループ検出）と `rewake_cooldown_sec` を組み合わせ、起床ストームを抑え込みます。リトライ上限超過の失敗メッセージは `dead_letter/<id>.json` に隔離され、無限再試行はしません。

### 4. User-Typing Collision Guard（入力衝突ガード、`AgyDeliveryAdapter`）

フォーカスを奪わずに `CONIN$` へ注入する特性上、人間オーナーがプロンプトを手入力している最中に起床ナッジや Enter（`\r`）が割り込むと、入力途中の文面が破損・誤送信されるおそれがあります。v0.3.4 以降、`AgyDeliveryAdapter` および下位 L0 関数 `inject_console_input_verified()` は既定で **`respect_user_typing=True`** を有効にし、注入直前に以下を検査します:

1. `CONIN$` 上に未処理キーイベント（`KEY_EVENT` かつ `bKeyDown=True`）が存在しないか
2. `CONOUT$` の現在入力行（カーソル位置 `0..X-1`、行頭の静的プロンプト `> ` 自体は除外）に、ASCII または日本語・全角などの非 ASCII 可視文字（`ord(ch) > 0x20 and ord(ch) != 0x7F`）が入力中でないか（カーソル静止中の思考停止状態も含む）

入力中を検知した場合は最大 2 回（0.4 秒間隔）待機し、なおタイピング中であれば `WriteConsoleInputW` を呼ばずに `CONIN$` 注入を自動スキップして `(False, "deferred_user_typing", 0)` を返します（検査 API 取得エラー時は `(False, "user_typing_check_failed", win32_err)` に fail-closed、`> ` プロンプトのみの真アイドル状態では従来どおり注入）。起床ナッジが見送られても、JSON メッセージファイル本体と `undelivered/` マーカーはすでに mailbox へ投函済みのため、現在進行中の人間ターン完了時にハーネス経由で安全に配送されます。

さらに、`agy` 自身の入力欄が表示され、何も入力されていないときだけ起床ナッジを送ります。ナッジは Enter で終わるため、`agy` が「Run this command?」とオーナーに確認している画面へ送ると、コマンドを承認してしまうからです。その画面や、判別できない画面では送らずに `(False, "not_at_input_prompt", 0)` を返し、オーナーが答えたあとに `agy` がメッセージを受け取ります。`respect_user_typing=False` で外れるのは入力中の検査だけで、この検査は外れません。

日本語の Windows コンソールでは、`agy` が裏でコマンドを動かしている間、カーソルが1つ右にずれて表示されます。このときも、入力欄が1行で、`>` だけか `agy` の案内文と完全に一致する場合に限り、空とみなして起こします。オーナーが空白を1つだけ打った状態は、これと見分けられず、起床は見送られません。

常駐の `watch` は、この 2 つの理由（`deferred_user_typing`、`not_at_input_prompt`）で起こせないメッセージを `dead_letter` に移しません。受信箱に残したまま、0.5 秒後から間隔を延ばしながら（最大 8 秒）確かめ直します。

### 読み取り専用診断（`run_op.py` `doctor`）

`{"action": "doctor"}` を書いた JSON を `run_op.py --payload <payload.json>` に渡して実行する（必要に応じて `--wake-locale` / `--output-locale` を併用）と、ネイティブ拡張のロード状態、TOCTOU 検証可否、必須ディレクトリ、lock 生存集計、失効別名、状態集計、dead_letter 件数、有効ロケールを単行 JSON で診断できます。ファイル変更や起床注入は行わず、UUID・PID・開始時刻・フルパスも出力しません。

### エージェント状態プロトコル（`run_op.py` `state` と 2 周配送）

受信側エージェントは `{"action": "state", "op": "set" | "touch" | "get", ...}` を `run_op.py --payload <file>` へ渡して自身の状態ファイル（`states/<alias>.json`）を原子的に公開・更新でき、`Check -> Idle` 遷移時には未読再読（T6 / T6b）で取りこぼしを防ぎます。送信側の `run_op.py` `send` は、`idle` / `unknown` 相手への初回成功時出力を従来と完全に同一に保ちつつ、動作中・書き換え中・保留・期限切れ相手への不要な起床をスキップし、初回起床を実行して失敗した相手のみ 1 回（`idle` 優先）再ノックします。

---

## 脅威モデル（一行）

> 正当性は*何を注入できるか*では証明されません——機構はキーロガー型マルウェアと同一です。正当性は**制約**で証明されます: 対象自身が公開した成果物からのみ受信者を解決（R1 — 決して列挙しない）、起床チャネルはローカルで無害な 1 ビットの起床シグナルしか運べない（R2 — 型レベル: `wake()` に text 引数そのものが無い）、あらゆる指示は JSON メッセージファイル経由で届ける、そして人間が見て止められる状態を保つ。

---

## 関連資料
- **[`docs/adapters/ADAPTER_AUTHORING.md`](./docs/adapters/ADAPTER_AUTHORING.md)** — 新アダプタ作者が満たすべきチェックリスト（R2 テスト、Scope doc、capability 宣言、マーカーライフサイクル選択）。
- **[`docs/adapters/SCOPE_AGY.md`](./docs/adapters/SCOPE_AGY.md)** — リファレンス `AgyDeliveryAdapter` の scope contract。
- [`docs/WORK_FLOW.md`](./docs/WORK_FLOW.md) — ディレクトリのライフサイクル、シーケンス図、関数別仕様、単体テスト仕様。
- [`docs/AGENTS.ja.md`](./docs/AGENTS.ja.md) — **注入される側**のエージェントが従う規約。

---

## ライセンス (License)

`wakebit` は **[GNU Affero General Public License v3.0 (AGPL-3.0-or-later)](./LICENSE)** の下で公開されています。

- **個人・ローカル環境での利用**: ご自身のローカル環境や個人の開発ワークフローにおける利用・検証・カスタマイズは完全に自由です。
- **改変物の再配布・クラウド／ネットワークサービスへの組み込み**: 本ソフトウェアを改変して配布する場合や、ネットワーク越しに提供するクラウドサービス・ホスティングサービスの一部として組み込んで提供する場合は、適切な著作権表示（Attribution）を行った上で、同じく **AGPL-3.0** の下でソースコードを公開する必要があります。

もし `wakebit` を試してみて役に立ったり面白いと感じていただけたら、ぜひ GitHub の ⭐ **Star** や **Issue / Discussion** で感想・フィードバックをいただけると開発の大きな励みになります！
