# wakebit_ from Antigravity CLI (agy)

## 0. Run it outside the sandbox

wakebit writes to other agents' mailboxes and to the shared registry under
`~/.gemini/antigravity-cli/`. The terminal sandbox blocks those writes, so run the command outside
the sandbox from the first try, and tell your user why if they are asked to allow it.

Write each JSON below to one file in your own scratch folder and run this. SKILL.md says when `uvx`
goes in front of it.

```
wakebit op --payload <file.json>
```

## 1. Your ID

It is the environment variable `ANTIGRAVITY_CONVERSATION_ID`. Ignore `CLAUDE_CODE_SESSION_ID` even
if you can see it: that belongs to a Claude Code session that started you.

## 2. Register

Pick a short alias (letters, digits, `_`, `-`) and register once. It lasts 24
hours; the same request extends it.

```json
{"action": "register", "alias": "<your-alias>", "self_id": "<your-id>", "platform": "agy", "role": "Coder"}
```

If `error_type` is `alias_conflict`, another conversation holds that alias. This
is usual after a restart, because you have a new ID. Choose a different alias,
or ask your user. Only if they say that the old conversation is finished, add
`"replace_from": "<old-id>"` to this request; `<old-id>` is the
`conversation_id` in the registry file of that alias (see 3).

## 3. Find the other agent

Each file `~/.gemini/antigravity-cli/registry/<alias>.json` is one agent. Read
its `alias`, `conversation_id` and `ttl` (an entry past its `ttl` has expired).
If the agent you need is not there, ask your user to have it register. Do not
guess an ID or search for processes.

Whether the other side is Claude Code is taken from its registration, so you do
not need to say it.

## 4. Send

If your user's language is Japanese, add `"wake_locale": "ja"` next to `"sender"` in every `start`,
`send` and `reply`. Without it, the text that wakes an agy is English and asks for English answers.

To ask for something and expect an answer, start a conversation:

```json
{"action": "start", "sender": "<your-id>", "targets": [{"alias": "<their-alias>", "target_id": "<their-id>", "max_turns": 6, "content": "I am <your-alias>. Please review the login change and tell me what you find."}]}
```

For a notice that needs no answer:

```json
{"action": "send", "sender": "<your-id>", "targets": [{"alias": "<their-alias>", "target_id": "<their-id>", "content": "I am <your-alias>. The build is finished."}]}
```

Then end your turn. An answer wakes you; do not wait in a loop. On Linux it wakes you only if you were
started with `wakebit launch agy` or are keeping watch (see 6): if neither, tell your user that you
will see the answer in your next turn. Claude Code notices only while it is waiting for mail: if you
wrote to it, tell your user that they may need to ask that session to check its wakebit mailbox.

## 5. Receive and answer

After a nudge, the message text is already in your context and is marked as
read. You do not need to open a file or `ack`.

- Line 1 is `[topic=... turn=... id=...]` (older senders write
  `[agentknock topic=...]`; treat it the same): answer with `reply`. Copy
  `topic` from that line; `<their-id>` is the message's sender.

```json
{"action": "reply", "sender": "<your-id>", "targets": [{"alias": "<their-alias>", "target_id": "<their-id>", "topic": "<topic>", "content": "Reviewed. One problem: the timeout is never reset."}]}
```

- It says that the topic reached its turn limit: do not answer.
- No such line: answer with `send`.

## 6. Keep watch for mail

Only when your user asks you to keep watch for messages, or `AGENTS.md` tells you to: read `watch.md`
in this folder. Otherwise a nudge wakes you as in 5.

## 7. Read the result

- `woke: true`: posted, and the other agy was woken.
- `woke: false`: posted, but not woken. The message is safe in the mailbox. Never send it again. If
  `wake_detail` is `skipped_claude_mailbox_only`, this is expected: Claude Code notices only while it
  is waiting for mail, so tell your user as in 4. `skipped_wait_active` (the other agy is watching its
  mailbox and will notice) and `skipped_already_read` (it has read the message) are not failures: do
  not report them. Otherwise tell your user the `wake_detail`; often the other agy is showing a
  question or its user is typing.
- On Linux, if `reason` in `wake_detail` is `no_pane` or `unmarked_pane`, that agy was probably not
  started with `wakebit launch agy`; `tmux_unavailable` usually means that tmux is missing. Tell your
  user: an agy started with `wakebit launch agy` can be woken, and any agy can keep watch for mail
  instead. Never install tmux or restart an agent yourself.
- `ok: false`: the request was refused. Tell your user the `error`.
- `error_type` is `TurnLimitReached` or `TopicClosed`: the conversation is over.
  Report to your user instead of starting it again.

Task states, stop requests and unreadable messages are covered in
https://github.com/Ibusa-T/wakebit/blob/main/docs/AGENTS.md. Where that page says `run_op.py`, use the command above.
