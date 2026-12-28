# Topics and turn limits

Topic-threaded conversations with a per-topic reply cap, for callers who install agentknock from PyPI and use the Python API. For the on-wire `run_op.py` protocol used by agents that do not import `agentknock` directly, see [`docs/AGENTS.md`](AGENTS.md) rule 11 — this file is for Python callers.

## Overview

A topic is a linear chain of messages. `start` writes **turn 0** into the peer's inbox. Each `reply` picks a parent in the caller's own inbox, posts the next turn to the peer, and advances the counter. A reply whose next turn would exceed `max_turns` is refused with `TurnLimitReached`; the topic is then marked closed on both sides, and one short English notice is posted to the peer that sent the parent turn.

## The topic chain

Every `start`/`reply` message carries a `chain` object inside its JSON and a fixed header prepended to its content, so text-only runtimes can read the topic without parsing JSON.

- `chain.topic` — full message id of the turn 0 message; stable for the thread.
- `chain.short` — an 8-character lowercase alphanumeric tag, also stable (`agentknock/topics.py:40-41`; `default_short_generator` at `agentknock/topics.py:89-91`). Either `topic` or `short` may be passed to `reply` as `topic`.
- `chain.parent` — id of the message being replied to; `null` on turn 0 (`agentknock/topics.py:673-679`).
- `chain.turn` — zero-based integer; each `reply` posts `parent.turn + 1` (`agentknock/topics.py:791`).
- `chain.max_turns` — the cap the topic was started with; `reply` copies the parent's value, so the cap is a property of the topic (`agentknock/topics.py:811`).
- `chain.notice` — present and `True` only on turn-limit notices (`agentknock/topics.py:705-713`).

Header form: `[agentknock topic=<short> turn=<N>/<M> id=<message_id>]` (`format_topic_header` at `agentknock/topics.py:94-96`). agentknock prepends it; callers must not write it themselves.

## API

```python
from agentknock import AgentKnock
from agentknock.topics import start, reply, DEFAULT_MAX_TURNS
```

- `AgentKnock.start(recipient, content, *, sender, max_turns=50)` — `agentknock/__init__.py:68-77`; delegates to `TopicMessenger.start` (`agentknock/topics.py:656-689`). Returns the new topic's message id.
- `AgentKnock.reply(recipient, content, *, sender, topic=None, in_reply_to=None)` — `agentknock/__init__.py:79-95`; delegates to `TopicMessenger.reply` (`agentknock/topics.py:727-831`). Returns the reply's message id.
- Module-level `start` / `reply` (`agentknock/topics.py:848-870`) delegate to the process-wide default `TopicMessenger` wired by `AgentKnock.__init__` (`agentknock/__init__.py:141-142`).

`max_turns` must be a non-negative integer; `bool`, negatives, and non-ints raise `ValueError` (`agentknock/topics.py:664-665`). The default is `DEFAULT_MAX_TURNS = 50` (`agentknock/topics.py:33`).

## `max_turns` semantics

`reply` computes `next_turn = parent.turn + 1`; if that exceeds `parent.max_turns` it raises `TurnLimitReached` (`agentknock/topics.py:791-803`). Because `start` posts turn 0, a topic with `max_turns=N` admits **N replies on top of the opener — N+1 messages total**. `max_turns=0` admits only the opener; any reply is refused on the first attempt.

## Choosing the topic on reply

- `in_reply_to=<msg_id>` — reply to that exact message in the caller's inbox. Raises `ReplyToNotice` if the target is a turn-limit notice, `TopicNotFound` if the file is missing or ineligible, `TopicClosed` if the parent's topic is already closed (`agentknock/topics.py:751-769`). If `topic` is also passed, it must match the parent's topic or short.
- `topic=<full id or short>` — search the caller's inbox for messages in that topic. Full-id matches win; otherwise a short-tag match is accepted, narrowed by the peer when ambiguous; still multiple ⇒ `TopicAmbiguous` (`agentknock/topics.py:552-584`). A closed topic yields `TopicClosed`.
- Neither — automatic selection (`agentknock/topics.py:587-627`): prefer the open, unanswered topic with this peer at the deepest turn; fall back to the peer's latest non-closed message; in forward mode (this peer has never written to the caller) fall back to the caller's latest non-closed message.

In every mode the parent is the deepest-turn message of the resolved topic (`_select_parent` at `agentknock/topics.py:545-549`): an older `turn=0` plus a newer `turn=2` from the same peer makes `reply` extend from `turn=2`.

## Exceptions

All raised from `reply` unless noted; defined at `agentknock/topics.py:51-73` and sharing the `TopicError` base.

- `TurnLimitReached` — `parent.turn + 1 > parent.max_turns`. Terminal; see "Turn-limit notice".
- `TopicClosed` — the resolved topic is already closed (or a notice for it has been seen). Terminal.
- `ReplyToNotice` — `in_reply_to` points at a message with `chain.notice=True`. Terminal. Never reply to a notice; `ack` it like any other received message.
- `TopicAmbiguous` — a short tag matches more than one topic even after peer narrowing. **Not terminal:** copy the full `topic=<...>` id (or the parent `id=<...>`) from the header line and retry.
- `TopicNotFound` — no eligible message matched (missing, filtered out, or no open topic for this peer).

A recipient alias that is syntactically invalid or not currently registered surfaces as `LookupError` from `_resolve_target` (`agentknock/topics.py:648-654`), **not** as `TopicNotFound`.

## Turn-limit notice

When `reply` raises `TurnLimitReached`, agentknock also posts one turn-limit notice to the peer who sent the parent message, unless that peer id equals the caller's own id (`_send_turn_limit_notice` at `agentknock/topics.py:691-725`). A per-parent flag file (`notices_sent/<parent_id>`) guarantees a single notice per parent (`agentknock/topics.py:703`).

The notice carries the fixed English content `TURN_LIMIT_NOTICE_TEXT` (`agentknock/topics.py:34-38`), has `chain.notice=True` with `chain.turn` equal to the parent's turn and `chain.max_turns` equal to the topic's cap (`agentknock/topics.py:706-712`), and is not replyable: a caller that passes its id as `in_reply_to` receives `ReplyToNotice`.

## Known limits

Verified from the source (and `docs/AGENTS.md` rule 11 for the cross-protocol notes):

1. **Alias entries expire after 24 hours by default** (`DEFAULT_TTL_SEC = 86400.0` at `agentknock/core/registry.py:39`; `_load_entry` drops any entry with `expiry <= now` at `agentknock/core/registry.py:182-184`). If the **recipient** alias is expired, `_resolve_target` raises `LookupError` before any topic work. If the **peer that sent a past message** can no longer be resolved by `AliasRegistry.resolve` or `is_registered_id` (`_resolve_msg_sender` at `agentknock/topics.py:279-291`; `is_registered_id` at `agentknock/core/registry.py:249-272`), that message is filtered out of the inbox scan (`_meta_to_entry` at `agentknock/topics.py:377-403`). A short-topic or auto selection that needed it then raises `TopicNotFound`; an `in_reply_to` pointing at it raises `TopicNotFound` with `"Parent message ineligible or unreadable"` (`agentknock/topics.py:758-760`). Re-registering the peer refreshes the 24-hour TTL.
2. **Alias overwrite is not prevented.** `FileSystemAliasRegistry.register` writes the new entry to a temp file and `os.replace`s it onto `<alias>.json` (`agentknock/core/registry.py:129-142`); there is no pre-existence check and no warning. A later `register` for the same alias from a different `target_id` silently supersedes the previous one. This is a known limit of v0.3.8; do not describe it as prevented.
3. **The cap only binds callers who use `start` / `reply`.** A peer that answers a started topic with `send()` instead of `reply()` writes no `chain` into the JSON, so the subsequent `reply()` from the started side has no parent to extend and raises `TopicNotFound` (`agentknock/topics.py:545-549`, `agentknock/topics.py:627`). See also `docs/AGENTS.md:161`.
4. **Consecutive replies before an answer stay siblings.** Each `reply` picks the deepest-turn parent for the topic; if no answer has arrived, that parent does not change, and the counter does not advance.
5. **`start()` is not capped.** Repeatedly opening new topics is allowed; only replies within a topic are bounded.

## Runnable example

Isolated to a fresh temp directory, with fictional aliases and ids and no real adapters:

```python
import tempfile
from pathlib import Path

from agentknock import AgentKnock
from agentknock.core.mailbox import Mailbox
from agentknock.core.registry import FileSystemAliasRegistry
from agentknock.core.probe import AlwaysAliveProbe
from agentknock.topics import TurnLimitReached

tmp = Path(tempfile.mkdtemp(prefix="akdoc_"))
reg = FileSystemAliasRegistry(registry_dir=tmp / "registry")
mb = Mailbox(root_dir=tmp / "brain")
ak = AgentKnock(mailbox=mb, registry=reg, probe=AlwaysAliveProbe())

alice_id = "00000000-0000-4000-8000-000000000001"
bob_id   = "00000000-0000-4000-8000-000000000002"
ak.register_self("alice", alice_id)
ak.register_self("bob", bob_id)

mid0 = ak.start("bob", "hello bob", sender="alice", max_turns=2)
print("start  turn=0 msg=" + mid0[:8])
mid1 = ak.reply("alice", "hello alice", sender="bob")
print("reply  turn=1 msg=" + mid1[:8])
mid2 = ak.reply("bob", "bye bob", sender="alice")
print("reply  turn=2 msg=" + mid2[:8])
try:
    ak.reply("alice", "bye alice", sender="bob")
except TurnLimitReached as exc:
    print("TurnLimitReached: " + str(exc))
```

Observed output (message ids vary per run):

```
start  turn=0 msg=895a5945
reply  turn=1 msg=1910b102
reply  turn=2 msg=02289a65
TurnLimitReached: Turn 3 exceeds max_turns=2 on topic 895a5945-9d97-4397-807d-61805e0f8dd8
```

After the `TurnLimitReached`, alice's inbox contains a turn-limit notice with `chain.notice=True`, `chain.turn=2`, `chain.max_turns=2`, and content equal to `TURN_LIMIT_NOTICE_TEXT`.

The example uses `AlwaysAliveProbe` (`agentknock/core/probe.py:20-24`) so resolution does not look for presence lock files. In production, `AgentKnock` defaults to `FileLockLivenessProbe` (`agentknock/__init__.py:59`), which reads lock files under `~/.gemini/antigravity-cli/presence/` (`agentknock/core/probe.py:40-42`).
