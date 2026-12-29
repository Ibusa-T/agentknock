# Topics and turn limits

Topic-threaded conversations with a per-topic reply cap, for callers who install agentknock from PyPI and use the Python API. `run_op.py` lives at the repository root but is not shipped in the PyPI wheel (the `[tool.setuptools]` block in `pyproject.toml` declares only `agentknock`, `agentknock.core`, and `agentknock.adapters` as packages, with `py-modules = []` and no `[project.scripts]` entry) and is not listed in `MANIFEST.in`, so pip users cannot invoke it. For the on-wire `run_op.py` protocol used by agents that do not import `agentknock` directly, see [`docs/AGENTS.md`](AGENTS.md) rule 11 — this file is for Python callers.

## Overview

A topic is a linear chain of messages. `start` writes **turn 0** into the peer's inbox. Each `reply` picks a parent in the caller's own inbox, posts the next turn to the peer, and advances the counter. A reply whose next turn would exceed `max_turns` is refused with `TurnLimitReached`; the topic is then marked closed on both sides, and one short English notice is posted to the peer that sent the parent turn.

## The topic chain

Each `start`/`reply` message carries a `chain` object inside its JSON and a fixed header prepended to its content, so text-only runtimes can read the topic without parsing JSON.

- `chain.topic` — full message id of the turn 0 message; stable for the thread.
- `chain.short` — an 8-character lowercase alphanumeric tag, also stable (`default_short_generator` in `agentknock/topics.py`). It is **not** globally unique; two independent topics can share a `short`. See `TopicAmbiguous` below for how to resolve collisions.
- `chain.parent` — id of the message being replied to; `null` on turn 0.
- `chain.turn` — zero-based integer; each `reply` computes `parent.turn + 1`.
- `chain.max_turns` — the cap the topic was started with; `reply` copies the parent's value, so the cap is a property of the topic.
- `chain.notice` — present and `True` only on turn-limit notices.

Header form: `[agentknock topic=<short> turn=<N>/<M> id=<message_id>]` (`format_topic_header` in `agentknock/topics.py`). `topic=` in the header is the short tag; the full topic id is only in the JSON `chain.topic`. agentknock prepends the header; callers must not write it themselves.

## API

```python
from agentknock import AgentKnock, configure_default
from agentknock.topics import start, reply, DEFAULT_MAX_TURNS
```

- `AgentKnock.start(recipient, content, *, sender, max_turns=50)` (`agentknock/__init__.py`) delegates to `TopicMessenger.start` (`agentknock/topics.py`). Returns the new topic's message id.
- `AgentKnock.reply(recipient, content, *, sender, topic=None, in_reply_to=None)` (`agentknock/__init__.py`) delegates to `TopicMessenger.reply` (`agentknock/topics.py`). Returns the reply's message id.
- Module-level `start` / `reply` in `agentknock.topics` delegate to a single process-wide default `TopicMessenger`. That default is wired once at import time from an implicit `AgentKnock()` using default locations (`_default_client` in `agentknock/__init__.py`), and rewired only by `configure_default(...)`. Constructing your own `AgentKnock(mailbox=..., registry=..., probe=...)` does **not** change what `agentknock.topics.start` / `reply` route to: call `ak.start` / `ak.reply` on your own instance, or pass your mailbox/registry/probe to `configure_default(...)` to replace the default.

`max_turns` must be a non-negative integer; `bool`, negatives, and non-ints raise `ValueError` (checked by `TopicMessenger.start`). The default is `DEFAULT_MAX_TURNS = 50` (`agentknock/topics.py`).

## `max_turns` semantics

`reply` computes `next_turn = parent.turn + 1`; if that exceeds `parent.max_turns` it raises `TurnLimitReached` (`TopicMessenger.reply` in `agentknock/topics.py`). `max_turns=N` is a cap on the **chain depth**, not on the total message count. When two peers alternate, depth advances by 1 per message and a topic with `max_turns=N` carries `N+1` messages (turns `0..N`). When one side sends several replies in a row before the other answers, those replies pick the same parent and post as siblings at the same turn (see Known limits 4), so the chain can carry many more than `N+1` messages while never raising `TurnLimitReached`. `max_turns=0` lets `start` post turn 0; the first `reply` is refused because `1 > 0`.

## Choosing the topic on reply

- `in_reply_to=<msg_id>` — reply to that exact message in the caller's inbox. The named message becomes the parent directly: posting `in_reply_to=<turn 0 id>` on a topic already at `turn=2` yields a sibling at `turn=1`. Raises `ReplyToNotice` if the target is a turn-limit notice, `TopicNotFound` if the file is missing or ineligible, `TopicClosed` if the parent's topic is already closed (`TopicMessenger.reply` in `agentknock/topics.py`). If `topic` is also passed, it must match the parent's topic or short.
- `topic=<full id or short>` — search the caller's inbox for messages in that topic. Full-id matches win; otherwise a short-tag match is accepted, narrowed by the peer when ambiguous; still multiple ⇒ `TopicAmbiguous` (`_resolve_explicit_topic` in `agentknock/topics.py`). A closed topic yields `TopicClosed`. Parent selection is the deepest-turn message of the resolved topic (`_select_parent` in `agentknock/topics.py`), so an older `turn=0` plus a newer `turn=2` from the same peer makes `reply` extend from `turn=2`.
- Neither — automatic selection (`_select_topic_auto` in `agentknock/topics.py`): prefer the open, unanswered topic with this peer at the deepest turn; fall back to the peer's latest non-closed message; in forward mode (this peer has never written to the caller) fall back to the caller's latest non-closed message. Parent is again the deepest-turn message of the resolved topic.

## Exceptions

All raised from `reply` unless noted; defined in `agentknock/topics.py` and sharing the `TopicError` base.

- `TurnLimitReached` — `parent.turn + 1 > parent.max_turns`. Terminal; see "Turn-limit notice".
- `TopicClosed` — the resolved topic is already closed (or a notice for it has been seen). Terminal.
- `ReplyToNotice` — `in_reply_to` points at a message with `chain.notice=True`. Terminal. Do not reply to a notice; `ack` it like any other received message.
- `TopicAmbiguous` — a short tag matches more than one topic even after peer narrowing. **Not terminal.** The header line only exposes the short tag and the message id, and the short tag is what was ambiguous — passing the same short back is not a fix. Resolve either by reading the received message's JSON and passing `chain.topic` (the full topic id) as `topic=<full id>`, or by passing the header's `id=<message_id>` as `in_reply_to=<message_id>`.
- `TopicNotFound` — no eligible message matched (missing, filtered out, or no open topic for this peer).

A syntactically invalid recipient alias raises `ValueError` from `_resolve_target` (`agentknock/topics.py`); a syntactically valid alias that is not currently registered (or whose entry has expired) raises `LookupError` from the same function. Neither becomes `TopicNotFound`.

## Turn-limit notice

When `reply` raises `TurnLimitReached`, agentknock also posts one turn-limit notice to the peer who sent the parent message, unless that peer id equals the caller's own id (`_send_turn_limit_notice` in `agentknock/topics.py`). A per-parent flag file (`notices_sent/<parent_id>`) guarantees a single notice per parent.

The notice carries the fixed English content `TURN_LIMIT_NOTICE_TEXT` (`agentknock/topics.py`), has `chain.notice=True` with `chain.turn` equal to the parent's turn and `chain.max_turns` equal to the topic's cap, and is not replyable: a caller that passes its id as `in_reply_to` receives `ReplyToNotice`.

## Known limits

Verified from the source (and `docs/AGENTS.md` rule 11 for the cross-protocol notes):

1. **Alias entries expire after 24 hours by default** (`DEFAULT_TTL_SEC` in `agentknock/core/registry.py`; `_load_entry` drops any entry with `expiry <= now`). If the **recipient** alias has expired, `_resolve_target` raises `LookupError` before any topic work. If the **peer that sent a past message** can no longer be resolved by `AliasRegistry.resolve` or `is_registered_id` (`_resolve_msg_sender` in `agentknock/topics.py`; `is_registered_id` in `agentknock/core/registry.py`), that message is filtered out of the inbox scan (`_meta_to_entry` in `agentknock/topics.py`). A short-topic or auto selection that needed it then raises `TopicNotFound`; an `in_reply_to` pointing at it raises `TopicNotFound` with `"Parent message ineligible or unreadable"`. Re-registering the peer refreshes the 24-hour TTL.
2. **Alias conflicts are refused, but there is no lock and no identity check.** Before writing, `FileSystemAliasRegistry.register` calls `check_registration_conflict` (`agentknock/core/registry.py`): if the alias is already held by a different `conversation_id` whose TTL has not expired, it raises `AliasConflictError` (`error_type="alias_conflict"`, with `alias`, `expires_at`, `owner_id_prefix` — the first 8 characters of the owner's conversation id — and `hint`). `AliasConflictError` is **not** a subclass of `ValueError`, so a bare `except ValueError` will not swallow it. Three ways to hand the alias over: (a) pick a different alias; (b) ask the current owner to call `unregister_self(alias)`; (c) pass `replace_from=<the current owner's full conversation id>` to `register` — the error only exposes the 8-character prefix, so the handover party must already know the full id. Two limits remain: (i) **no cross-process lock** — two processes racing for a free or just-expired alias can both pass the read-only check in the millisecond window before the second `os.replace`, and the later writer wins; (ii) **no identity verification** — the owner's `conversation_id` is self-declared, and any program running as the same OS user can edit or delete `<alias>.json` directly. What is guarded is accidental overwrite (two cooperating processes picking the same alias), not an adversary on the same account.
3. **The cap only binds callers who use `start` / `reply`.** A peer that answers a started topic with `send()` instead of `reply()` writes no `chain` into the JSON, so the subsequent `reply()` from the started side has no parent to extend and raises `TopicNotFound` (`_select_parent` and `_select_topic_auto` in `agentknock/topics.py`). See also `docs/AGENTS.md` rule 11 "Known limits".
4. **Consecutive replies before an answer stay siblings.** Each `reply` picks the deepest-turn parent for the topic; if no answer has arrived, that parent does not change, and the counter does not advance. The depth cap therefore does not stop a caller that keeps resending without awaiting a response.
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

The example uses `AlwaysAliveProbe` (`agentknock/core/probe.py`) so resolution does not look for presence lock files, and explicit `Mailbox(root_dir=...)` / `FileSystemAliasRegistry(registry_dir=...)` so no entry lands in the shared default locations. Because the example calls `ak.start` / `ak.reply` on its own instance, it also bypasses the process-wide default `TopicMessenger` and does not touch anything a prior `configure_default(...)` may have wired.
