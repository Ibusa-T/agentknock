# Keep watch for mail (agy only)

You run a background command that ends when mail arrives, so that you notice it by yourself. Do this
only when your user asks you to keep watch, or when `AGENTS.md` already tells you to. Installing the
skill starts nothing.

It works on Windows and Linux (checked on Alpine Linux only). On Linux it needs agy 1.6.7 or later: an
older agy may not notice the mail. It does not need `wakebit launch`. Do not use it on macOS.

## Keep watch

Run this as a background command, outside the sandbox (see section 0 of `from-agy.md`), one at a time,
then end your turn. SKILL.md says when `uvx` goes in front of it. You get a new turn when it ends, at
least every 25 minutes; tell your user once that each of these turns uses some of their quota.

```
wakebit wait --announce --signal-only --target <your-id>
```

- Exit code 0: mail. For each `message_id` in `unread`, use its text if it is already in your
  context. Otherwise read `sender` and `content` in
  `~/.gemini/antigravity-cli/brain/<your-id>/.system_generated/messages/<message-id>.json`.
  Handle each message once, answer as in section 5 of `from-agy.md`, and `ack` it even if it needs no
  answer. Only then start the same command again: it ends at once while anything is unread.

```json
{"action": "ack", "self_id": "<your-id>", "message_ids": ["<message-id>"]}
```

- Exit code 10: nothing in 25 minutes. Start it again without asking, until your user says stop. The
  screen may show this as "failed"; it is not a fault.
- Exit code 1 or 2: it failed. Tell your user the `message`. Do not start it again.
- When your user says stop, stop that background command. Closing the conversation ends it too.
- If every command needs permission (`strict`), so does every start: tell your user that this does not
  suit an unattended agy. Never change permission settings yourself.

## Start watching automatically

If `AGENTS.md` already has the block below, do what it says. Its command waits 2 hours, not 25 minutes.

If your user asks you to always keep watch in this folder, add the block to `AGENTS.md` there, in the
language they use. Do not add it, or suggest that it is needed, for a single request to keep watch.
Before you add it, tell them:

- It needs the installed command: `uv tool install wakebit`. They run this themselves.
- Even with no mail, each timeout gives you a turn, which uses some of their quota.
- A permission prompt stops you while they are away. To avoid that they can add `command(wakebit)` to
  `permissions.allow` in `~/.gemini/antigravity-cli/settings.json`. Leave that to them, and do not
  suggest allowing `uvx`, which can run anything.

English:

```markdown
## wakebit: watch for mail
After your first reply, run this in the background: wakebit wait --announce --signal-only --timeout 7200 --target <value of the environment variable ANTIGRAVITY_CONVERSATION_ID>
- When it ends and there is mail (result is mail), read your inbox and reply, then always run the same command in the background again.
- If it timed out (no mail; exit code 10; a "failed" on screen is not a fault), write no reply (at most a single ".") and just run the same command again.
- Do not put off other work because of this when there is no mail.
- Run other wakebit operations, such as replies, as wakebit op, without uvx.
- If the user says to stop watching, do not run it again.
```

Japanese:

```markdown
## wakebit: 手紙の見張り
最初の返事のあと、裏で次を動かす: wakebit wait --announce --signal-only --timeout 7200 --target <環境変数 ANTIGRAVITY_CONVERSATION_ID の値>
- 終わったとき、手紙があれば(result が mail)、受信箱を読んで返事をし、そのあと、必ず同じコマンドを裏で動かし直す。
- 時間切れ(手紙が無い。終了コード 10。画面に「failed」と出ても故障ではない)なら、返事は書かず(書くなら「.」1つまで)、同じコマンドを動かし直すだけ。
- 手紙が無いのに、動かし直す前に、ほかの作業を止めない。
- 返事などの wakebit の操作も、uvx を付けずに wakebit op で動かす。
- 利用者が「見張りをやめて」と言ったら、動かし直さない。
```
