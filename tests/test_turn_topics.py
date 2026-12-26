# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Turn-limit, topic-tree, `is_registered_id`, and mutant-killer tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
import uuid

import pytest

from agentknock import AgentKnock
from agentknock.core.mailbox import Mailbox
from agentknock.core.probe import AlwaysAliveProbe, CallableLivenessProbe
from agentknock.core.registry import FileSystemAliasRegistry, InMemoryAliasRegistry
import agentknock.topics as topics_mod
from agentknock.topics import (
    DEFAULT_MAX_TURNS,
    ReplyToNotice,
    TURN_LIMIT_NOTICE_TEXT,
    TopicAmbiguous,
    TopicClosed,
    TopicNotFound,
    TurnLimitReached,
    render_injected,
)

_TEXT_HEADER_RE = re.compile(r"^\[agentknock topic=([a-z0-9]+)\b", re.MULTILINE)


class _StepClock:
    """Strictly monotonic UTC clock for deterministic arrival timestamps."""

    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 12, 24, 0, 0, 0, tzinfo=timezone.utc)

    def tick(self) -> datetime:
        self.now = self.now + timedelta(seconds=1)
        return self.now


class _Env:
    """Multi-agent test harness inside tmp_path."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        short_seq: list[str] | None = None,
        use_in_memory_registry: bool = False,
    ) -> None:
        self.brain = tmp_path / "brain"
        self.registry: Any = (
            InMemoryAliasRegistry()
            if use_in_memory_registry
            else FileSystemAliasRegistry(registry_dir=tmp_path / "registry")
        )
        self.mailbox = Mailbox(root_dir=self.brain)
        self.probe = AlwaysAliveProbe()
        self.clock = _StepClock()
        self._shorts = list(short_seq) if short_seq is not None else []
        self._short_idx = 0
        self.ids: dict[str, str] = {}

        def _short_gen() -> str:
            if self._short_idx < len(self._shorts):
                val = self._shorts[self._short_idx]
                self._short_idx += 1
                return val
            return topics_mod.default_short_generator()

        self.client = AgentKnock(
            mailbox=self.mailbox,
            registry=self.registry,
            probe=self.probe,
            short_generator=_short_gen if short_seq is not None else None,
            clock=self.clock.tick,
        )

    def register(self, alias: str) -> str:
        uid = str(uuid.uuid4())
        self.ids[alias] = uid
        self.client.register_self(alias, uid, role="Worker", ttl_sec=3600.0)
        return uid

    def read_json(self, alias: str, msg_id: str) -> dict[str, Any]:
        uid = self.ids[alias]
        p = self.mailbox.get_messages_dir(uid) / f"{msg_id}.json"
        return json.loads(p.read_text(encoding="utf-8"))

    def all_messages(self, alias: str) -> list[dict[str, Any]]:
        uid = self.ids[alias]
        d = self.mailbox.get_messages_dir(uid)
        if not d.is_dir():
            return []
        out: list[dict[str, Any]] = []
        for p in sorted(d.glob("*.json")):
            if p.name == "read.json" or p.name.startswith("."):
                continue
            out.append(json.loads(p.read_text(encoding="utf-8")))
        out.sort(key=lambda m: (m["timestamp"], m["id"]))
        return out

    def extract_text_header_topic(self, msg_json: dict[str, Any]) -> str:
        """Simulate a text-only runtime: reads only render_injected text and parses line 1."""
        rendered = render_injected(msg_json)
        assert "chain" not in rendered
        assert '"id"' not in rendered
        first_line = msg_json["content"].splitlines()[0]
        m = _TEXT_HEADER_RE.match(first_line)
        assert m is not None, f"Line-1 topic header missing in rendered text: {rendered!r}"
        return m.group(1)


# ---------------------------------------------------------------------------
# 0. AliasRegistry.is_registered_id (D6)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("use_memory", [False, True])
def test_00_registry_is_registered_id_contract(tmp_path: Path, use_memory: bool) -> None:
    alive_ids: set[str] = set()
    probe = CallableLivenessProbe(lambda tid: tid in alive_ids)
    reg: Any = (
        InMemoryAliasRegistry()
        if use_memory
        else FileSystemAliasRegistry(registry_dir=tmp_path / "registry")
    )

    uid_alive = str(uuid.uuid4())
    uid_dead = str(uuid.uuid4())
    uid_expired = str(uuid.uuid4())
    alive_ids.add(uid_alive)

    # Empty / missing registry
    assert reg.is_registered_id(uid_alive, probe=probe) is False

    reg.register("peer-alive", uid_alive, ttl_sec=3600.0)
    reg.register("peer-dead", uid_dead, ttl_sec=3600.0)
    reg.register("peer-exp", uid_expired, ttl_sec=0.01)
    time.sleep(0.05)

    res_alive = reg.is_registered_id(uid_alive, probe=probe)
    assert type(res_alive) is bool and res_alive is True
    assert reg.is_registered_id(uid_alive) is True
    assert reg.is_registered_id(uid_dead, probe=probe) is False
    assert reg.is_registered_id(uid_dead) is True
    assert reg.is_registered_id(uid_expired) is False
    assert reg.is_registered_id(str(uuid.uuid4())) is False

    for bad_id in ("", "   ", "../evil", "a/b"):
        assert reg.is_registered_id(bad_id, probe=probe) is False

    assert reg.unregister("peer-alive") is True
    assert reg.is_registered_id(uid_alive, probe=probe) is False


# ---------------------------------------------------------------------------
# 1. Two-party ping-pong (max_turns=6): explicit header, explicit id, omit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["explicit_header_topic", "explicit_message_id", "omit_topic"])
def test_01_two_party_ping_pong_stops_at_max_turns(tmp_path: Path, mode: str) -> None:
    env = _Env(tmp_path)
    env.register("alice")
    env.register("bob")

    sent_ids: list[str] = []
    first_id = env.client.start("bob", "msg 0", sender="alice", max_turns=6)
    sent_ids.append(first_id)
    last_msg = env.read_json("bob", first_id)

    peers = [("bob", "alice"), ("alice", "bob")]
    for step in range(1, 7):
        sender_alias, recip_alias = peers[(step - 1) % 2]
        if mode == "explicit_header_topic":
            t_short = env.extract_text_header_topic(last_msg)
            mid = env.client.reply(recip_alias, f"msg {step}", sender=sender_alias, topic=t_short)
        elif mode == "explicit_message_id":
            mid = env.client.reply(
                recip_alias, f"msg {step}", sender=sender_alias, in_reply_to=last_msg["id"]
            )
        else:
            mid = env.client.reply(recip_alias, f"msg {step}", sender=sender_alias)

        sent_ids.append(mid)
        last_msg = env.read_json(recip_alias, mid)
        assert last_msg["chain"]["turn"] == step

    assert len(sent_ids) == 7  # 1 start (turn=0) + 6 replies (turn=1..6)

    with pytest.raises(TurnLimitReached):
        if mode == "explicit_header_topic":
            t_short = env.extract_text_header_topic(last_msg)
            env.client.reply("alice", "msg 7", sender="bob", topic=t_short)
        elif mode == "explicit_message_id":
            env.client.reply("alice", "msg 7", sender="bob", in_reply_to=last_msg["id"])
        else:
            env.client.reply("alice", "msg 7", sender="bob")

    alice_msgs = env.all_messages("alice")
    notices = [m for m in alice_msgs if m.get("chain", {}).get("notice") is True]
    assert len(notices) == 1
    assert notices[0]["content"] == TURN_LIMIT_NOTICE_TEXT
    with pytest.raises(ReplyToNotice):
        env.client.reply("bob", "reply to notice", sender="alice", in_reply_to=notices[0]["id"])
    with pytest.raises(TopicClosed):
        env.client.reply("bob", "after notice", sender="alice", topic=notices[0]["chain"]["short"])


# ---------------------------------------------------------------------------
# 2. Three-party ring (A -> B -> C -> A, B -> C is forward) stops at max_turns
# ---------------------------------------------------------------------------


def test_02_three_party_ring_forwarding_stops_at_max_turns(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.register("alice")
    env.register("bob")
    env.register("carol")

    m0 = env.client.start("bob", "ring 0", sender="alice", max_turns=6)
    turns_seen = [env.read_json("bob", m0)["chain"]["turn"]]
    topic_id = env.read_json("bob", m0)["chain"]["topic"]

    hops = [("bob", "carol"), ("carol", "alice"), ("alice", "bob")]
    for step in range(1, 7):
        s, r = hops[(step - 1) % 3]
        mid = env.client.reply(r, f"ring {step}", sender=s)
        msg = env.read_json(r, mid)
        assert msg["chain"]["topic"] == topic_id
        turns_seen.append(msg["chain"]["turn"])

    assert turns_seen == [0, 1, 2, 3, 4, 5, 6]

    with pytest.raises(TurnLimitReached):
        env.client.reply("carol", "ring 7", sender="bob")


# ---------------------------------------------------------------------------
# 3. A alternating replies to B and C (both B->C and C->B; separate & shared)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("order", ["BC", "CB"])
def test_03a_alternating_two_peers_separate_topics_both_stop(tmp_path: Path, order: str) -> None:
    env = _Env(tmp_path)
    env.register("alice")
    env.register("bob")
    env.register("carol")

    m_b0 = env.client.start("alice", "topic B 0", sender="bob", max_turns=4)
    m_c0 = env.client.start("alice", "topic C 0", sender="carol", max_turns=4)
    t_b = env.read_json("alice", m_b0)["chain"]["topic"]
    t_c = env.read_json("alice", m_c0)["chain"]["topic"]
    assert t_b != t_c

    first, second = ("bob", "carol") if order == "BC" else ("carol", "bob")

    for pair_turn in (1, 3):
        id_1 = env.client.reply(first, f"r{pair_turn}", sender="alice")
        id_2 = env.client.reply(second, f"r{pair_turn}", sender="alice")
        assert env.read_json(first, id_1)["chain"]["turn"] == pair_turn
        assert env.read_json(second, id_2)["chain"]["turn"] == pair_turn

        b_id = env.client.reply("alice", f"r{pair_turn + 1}", sender=first)
        c_id = env.client.reply("alice", f"r{pair_turn + 1}", sender=second)
        assert env.read_json("alice", b_id)["chain"]["turn"] == pair_turn + 1
        assert env.read_json("alice", c_id)["chain"]["turn"] == pair_turn + 1

    with pytest.raises(TurnLimitReached):
        env.client.reply(first, "over first", sender="alice")
    with pytest.raises(TurnLimitReached):
        env.client.reply(second, "over second", sender="alice")


@pytest.mark.parametrize("order", ["BC", "CB"])
def test_03b_alternating_two_peers_shared_topic_both_stop(tmp_path: Path, order: str) -> None:
    """Shared topic joined by B and C: closing on 1st peer also stops 2nd peer."""
    env = _Env(tmp_path)
    env.register("alice")
    env.register("bob")
    env.register("carol")

    m_b0 = env.client.start("alice", "shared 0 from B", sender="bob", max_turns=4)
    shared_short = env.read_json("alice", m_b0)["chain"]["short"]
    shared_topic = env.read_json("alice", m_b0)["chain"]["topic"]
    env.client.reply("carol", "invite C", sender="alice", topic=shared_short)
    m_c2 = env.client.reply("alice", "C joined at turn 2", sender="carol", topic=shared_short)
    assert env.read_json("alice", m_c2)["chain"]["topic"] == shared_topic
    assert env.read_json("alice", m_c2)["chain"]["turn"] == 2

    m_a3 = env.client.reply("bob", "to B turn 3", sender="alice")
    assert env.read_json("bob", m_a3)["chain"]["turn"] == 3
    m_b4 = env.client.reply("alice", "from B turn 4", sender="bob")
    assert env.read_json("alice", m_b4)["chain"]["turn"] == 4

    first, second = ("bob", "carol") if order == "BC" else ("carol", "bob")

    with pytest.raises(TurnLimitReached):
        env.client.reply(first, "over 1", sender="alice")

    with pytest.raises(TopicClosed):
        env.client.reply(second, "over 2", sender="alice", topic=shared_short)
    with pytest.raises(TopicClosed):
        env.client.reply(second, "over 2 omit", sender="alice")


# ---------------------------------------------------------------------------
# 4. Interim & final report + known_limit: 100 consecutive replies stay turn=1
# ---------------------------------------------------------------------------


def test_04_interim_and_final_report_reply_keeps_topic(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.register("alice")
    env.register("bob")

    m0 = env.client.start("bob", "please report twice", sender="alice", max_turns=6)
    root_topic = env.read_json("bob", m0)["chain"]["topic"]

    r1 = env.client.reply("alice", "interim report", sender="bob")
    msg1 = env.read_json("alice", r1)
    assert msg1["chain"]["topic"] == root_topic
    assert msg1["chain"]["turn"] == 1

    r2 = env.client.reply("alice", "final report", sender="bob")
    msg2 = env.read_json("alice", r2)
    assert msg2["chain"]["topic"] == root_topic
    assert msg2["chain"]["turn"] == 1


def test_04_known_limit_consecutive_replies_without_peer_answer_stay_at_same_turn(
    tmp_path: Path,
) -> None:
    """Known limit: 100 consecutive replies to same parent all stay at turn = parent + 1."""
    env = _Env(tmp_path)
    env.register("alice")
    env.register("bob")

    m0 = env.client.start("bob", "root task", sender="alice", max_turns=6)
    root_topic = env.read_json("bob", m0)["chain"]["topic"]

    turns: list[int] = []
    for i in range(100):
        rid = env.client.reply("alice", f"consecutive {i}", sender="bob")
        ch = env.read_json("alice", rid)["chain"]
        assert ch["topic"] == root_topic
        turns.append(ch["turn"])

    assert turns == [1] * 100


# ---------------------------------------------------------------------------
# 5. Forward to multiple recipients (C and D) preserves topic & turn count
# ---------------------------------------------------------------------------


def test_05_forward_to_multiple_recipients(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.register("alice")
    env.register("bob")
    env.register("carol")
    env.register("dave")

    m0 = env.client.start("bob", "broadcast seed", sender="alice", max_turns=6)
    root = env.read_json("bob", m0)["chain"]

    mc = env.client.reply("carol", "fwd to carol", sender="bob")
    md = env.client.reply("dave", "fwd to dave", sender="bob", topic=root["short"])

    msg_c = env.read_json("carol", mc)["chain"]
    msg_d = env.read_json("dave", md)["chain"]
    assert msg_c["topic"] == root["topic"] and msg_c["turn"] == 1
    assert msg_d["topic"] == root["topic"] and msg_d["turn"] == 1

    mc2 = env.client.reply("bob", "carol reply", sender="carol")
    md2 = env.client.reply("bob", "dave reply", sender="dave")
    assert env.read_json("bob", mc2)["chain"]["turn"] == 2
    assert env.read_json("bob", md2)["chain"]["turn"] == 2


# ---------------------------------------------------------------------------
# 6. Closed topic behavior (reply blocked, start/other peers allowed, send plain)
# ---------------------------------------------------------------------------


def test_06_closed_topic_blocks_reply_allows_start_and_other_peers(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.register("alice")
    env.register("bob")
    env.register("carol")

    m0 = env.client.start("bob", "t0", sender="alice", max_turns=2)
    t1_short = env.read_json("bob", m0)["chain"]["short"]
    env.client.reply("alice", "t1", sender="bob")
    m2 = env.client.reply("bob", "t2", sender="alice")

    with pytest.raises(TurnLimitReached):
        env.client.reply("alice", "t3", sender="bob")

    with pytest.raises(TopicClosed):
        env.client.reply("alice", "closed omit", sender="bob")
    with pytest.raises(TopicClosed):
        env.client.reply("alice", "closed short", sender="bob", topic=t1_short)
    with pytest.raises(TopicClosed):
        env.client.reply("alice", "closed id", sender="bob", in_reply_to=m2)

    b2_id = env.client.start("alice", "fresh topic", sender="bob", max_turns=4)
    t2_topic = env.read_json("alice", b2_id)["chain"]["topic"]
    assert env.read_json("alice", b2_id)["chain"]["turn"] == 0

    legacy_id = env.client.send("alice", "plain legacy note", sender="bob")
    legacy_msg = env.read_json("alice", legacy_id)
    assert "chain" not in legacy_msg
    assert legacy_msg["content"] == "plain legacy note"

    c_start_id = env.client.start("carol", "hi carol", sender="bob", max_turns=4)
    assert env.read_json("carol", c_start_id)["chain"]["turn"] == 0

    alice_r1 = env.client.reply("bob", "reply on new topic", sender="alice")
    assert env.read_json("bob", alice_r1)["chain"]["topic"] == t2_topic
    assert env.read_json("bob", alice_r1)["chain"]["turn"] == 1
    bob_r2 = env.client.reply("alice", "reply 2 on new topic", sender="bob")
    assert env.read_json("alice", bob_r2)["chain"]["topic"] == t2_topic
    assert env.read_json("alice", bob_r2)["chain"]["turn"] == 2


# ---------------------------------------------------------------------------
# 7. known_limit: start-only alternating loop runs 200 times without stopping
# ---------------------------------------------------------------------------


def test_07_known_limit_start_only_loop_runs_200(tmp_path: Path) -> None:
    """Known limit: two peers calling `start()` repeatedly create 200 topics (turn=0)."""
    env = _Env(tmp_path)
    env.register("alice")
    env.register("bob")
    topics_created: set[str] = set()
    for i in range(200):
        s, r = ("alice", "bob") if i % 2 == 0 else ("bob", "alice")
        mid = env.client.start(r, f"loop msg {i}", sender=s, max_turns=6)
        ch = env.read_json(r, mid)["chain"]
        assert ch["turn"] == 0
        topics_created.add(ch["topic"])
    assert len(topics_created) == 200


# ---------------------------------------------------------------------------
# 8. Old deep unreplied topic from another peer does not interfere
# ---------------------------------------------------------------------------


def test_08_old_deep_unreplied_topic_does_not_affect_new_peer(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    alice_id = env.register("alice")
    env.register("carol")
    env.register("bob")

    old_id, _ = env.mailbox.post(
        alice_id,
        "[agentknock topic=old40000 turn=40/50 id=00000000-0000-4000-8000-000000000040]\nold task",
        sender="carol",
        now=env.clock.tick(),
        chain={
            "topic": str(uuid.uuid4()),
            "short": "old40000",
            "parent": str(uuid.uuid4()),
            "turn": 40,
            "max_turns": 50,
        },
    )
    assert env.read_json("alice", old_id)["chain"]["turn"] == 40

    b_start_id = env.client.start("bob", "fresh work via start", sender="alice")
    assert env.read_json("bob", b_start_id)["chain"]["turn"] == 0
    b_legacy_id = env.client.send("bob", "plain work via send", sender="alice")
    assert "chain" not in env.read_json("bob", b_legacy_id)


# ---------------------------------------------------------------------------
# 9. Spoofing, malformed chains, and huge turn isolation (plus UUID sender)
# ---------------------------------------------------------------------------


def test_09_malformed_huge_turn_and_unregistered_sender_handling(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    alice_id = env.register("alice")
    bob_id = env.register("bob")
    env.register("carol")

    good_id = env.client.start("alice", "valid carol topic", sender="carol", max_turns=6)
    good_topic = env.read_json("alice", good_id)["chain"]["topic"]

    # Verified peer sending with raw UUID sender uses `AliasRegistry.is_registered_id`
    uuid_sender_mid = env.client.start("alice", "uuid-sender topic", sender=bob_id, max_turns=6)
    assert env.read_json("alice", uuid_sender_mid)["chain"]["turn"] == 0
    uuid_reply_id = env.client.reply(
        "bob",
        "reply to uuid sender",
        sender=alice_id,
        in_reply_to=uuid_sender_mid,
    )
    assert env.read_json("bob", uuid_reply_id)["chain"]["turn"] == 1

    huge_topic = str(uuid.uuid4())
    env.mailbox.post(
        alice_id,
        "huge turn payload",
        sender="bob",
        now=env.clock.tick(),
        chain={
            "topic": huge_topic,
            "short": "hugeturn",
            "parent": None,
            "turn": 999999,
            "max_turns": 5,
        },
    )
    for bad_chain in (
        {"topic": huge_topic, "short": "bad1", "parent": None, "turn": "NaN", "max_turns": 5},
        {"topic": huge_topic, "short": "bad2", "parent": None, "turn": -3, "max_turns": 5},
        {"topic": huge_topic, "short": "bad3", "parent": None, "turn": 1, "max_turns": -1},
    ):
        env.mailbox.post(
            alice_id,
            "malformed chain",
            sender="bob",
            now=env.clock.tick(),
            chain=bad_chain,  # type: ignore[arg-type]
        )
    non_dict_id = str(uuid.uuid4())
    msg_dir = env.mailbox.get_messages_dir(alice_id)
    (msg_dir / f"{non_dict_id}.json").write_text(
        json.dumps(
            {
                "id": non_dict_id,
                "recipient": alice_id,
                "sender": "bob",
                "priority": "MESSAGE_PRIORITY_HIGH",
                "timestamp": env.clock.tick().strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "renderDetails": {"messageTitle": "bad"},
                "content": "non-dict chain body",
                "chain": "not-a-dict",
            }
        ),
        encoding="utf-8",
    )

    forge_topic = str(uuid.uuid4())
    env.mailbox.post(
        alice_id,
        "forged msg",
        sender="evil-unregistered",
        now=env.clock.tick(),
        chain={
            "topic": forge_topic,
            "short": "forged01",
            "parent": None,
            "turn": 0,
            "max_turns": 10,
        },
    )
    env.mailbox.post(
        alice_id,
        "forged notice",
        sender="evil-unregistered",
        now=env.clock.tick(),
        chain={
            "topic": good_topic,
            "short": "anything",
            "parent": good_id,
            "turn": 0,
            "max_turns": 6,
            "notice": True,
        },
    )

    with pytest.raises(TurnLimitReached):
        env.client.reply("bob", "try reply huge", sender="alice")

    ok_id = env.client.reply("carol", "reply carol", sender="alice")
    ok_msg = env.read_json("carol", ok_id)
    assert ok_msg["chain"]["topic"] == good_topic
    assert ok_msg["chain"]["turn"] == 1

    with pytest.raises(TopicNotFound):
        env.client.reply("carol", "try forged", sender="alice", topic="forged01")


# ---------------------------------------------------------------------------
# 10. Short random token collision resolution
# ---------------------------------------------------------------------------


def test_10_short_collision_narrows_by_peer_else_ambiguous(tmp_path: Path) -> None:
    env = _Env(tmp_path, short_seq=["same8chr", "same8chr", "same8chr"])
    env.register("alice")
    env.register("bob")
    env.register("carol")

    m_bob = env.client.start("alice", "from bob 1", sender="bob", max_turns=6)
    m_carol = env.client.start("alice", "from carol 1", sender="carol", max_turns=6)
    t_bob = env.read_json("alice", m_bob)["chain"]["topic"]
    t_carol = env.read_json("alice", m_carol)["chain"]["topic"]
    assert t_bob != t_carol

    r_bob = env.client.reply("bob", "to bob", sender="alice", topic="same8chr")
    assert env.read_json("bob", r_bob)["chain"]["topic"] == t_bob

    env.client.start("alice", "from bob 2", sender="bob", max_turns=6)
    with pytest.raises(TopicAmbiguous):
        env.client.reply("bob", "ambiguous!", sender="alice", topic="same8chr")


# ---------------------------------------------------------------------------
# 11. Legacy `send` completely unchanged (no header, no chain, no private files)
# ---------------------------------------------------------------------------


def test_11_legacy_send_completely_unchanged(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    alice_id = env.register("alice")
    bob_id = env.register("bob")

    msg_id = env.client.send("bob", "  legacy compatible body  ", sender="alice")
    assert isinstance(msg_id, str) and str(uuid.UUID(msg_id)) == msg_id

    payload = env.read_json("bob", msg_id)
    assert set(payload.keys()) == {
        "id",
        "recipient",
        "sender",
        "priority",
        "timestamp",
        "renderDetails",
        "content",
    }
    assert payload["content"] == "  legacy compatible body  "
    assert not (env.brain / alice_id / ".system_generated" / "chain_private").exists()
    assert not (env.brain / bob_id / ".system_generated" / "chain_private").exists()


# ---------------------------------------------------------------------------
# 12. Concurrency: answered/<id>, closed_topics.json, single notice
# ---------------------------------------------------------------------------


def test_12_concurrent_replies_keep_private_state_valid_and_single_notice(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    alice_id = env.register("alice")
    bob_id = env.register("bob")

    # Pre-create recipient's messages directory to avoid a pre-existing concurrent mkdir vs Path.resolve() race on Windows.
    env.mailbox.get_messages_dir(alice_id).mkdir(parents=True, exist_ok=True)
    m0 = env.client.start("bob", "seed 0", sender="alice", max_turns=6)

    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def _worker(idx: int) -> None:
        try:
            barrier.wait(timeout=2.0)
            env.client.reply("alice", f"concurrent reply {idx}", sender="bob")
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert not errors, f"Concurrent replies failed: {errors}"

    priv = env.mailbox.get_messages_dir(bob_id).parent / "chain_private"
    assert (priv / "answered" / m0).is_file()
    assert not (priv / "last_send_to.json").exists()

    env2 = _Env(tmp_path / "conc_limit")
    a2_id = env2.register("alice")
    b2_id = env2.register("bob")
    env2.mailbox.get_messages_dir(a2_id).mkdir(parents=True, exist_ok=True)
    m_lim = env2.client.start("bob", "at limit", sender="alice", max_turns=0)

    limit_errors: list[BaseException] = []
    barrier2 = threading.Barrier(2)

    def _worker_limit(idx: int) -> None:
        try:
            barrier2.wait(timeout=2.0)
            env2.client.reply("alice", f"over {idx}", sender="bob", in_reply_to=m_lim)
        except BaseException as exc:
            limit_errors.append(exc)

    t2 = [threading.Thread(target=_worker_limit, args=(i,)) for i in range(2)]
    for t in t2:
        t.start()
    for t in t2:
        t.join(timeout=5.0)

    assert len(limit_errors) == 2
    # Depending on scheduling, the second thread may either hit the turn limit simultaneously
    # or observe the closed_topics.json entry written by the first thread and raise TopicClosed.
    assert any(isinstance(e, TurnLimitReached) for e in limit_errors)
    assert all(isinstance(e, (TurnLimitReached, TopicClosed)) for e in limit_errors)

    priv2 = env2.mailbox.get_messages_dir(b2_id).parent / "chain_private"
    closed_data = json.loads((priv2 / "closed_topics.json").read_text(encoding="utf-8"))
    assert m_lim in closed_data["closed"]
    notices = [m for m in env2.all_messages("alice") if m.get("chain", {}).get("notice") is True]
    assert len(notices) == 1
    assert notices[0]["recipient"] == a2_id
    over_limit_replies = [
        m
        for m in env2.all_messages("alice")
        if not m.get("chain", {}).get("notice") and m.get("chain", {}).get("turn", 0) >= 1
    ]
    assert over_limit_replies == []


# ---------------------------------------------------------------------------
# 13. System `<id>/task-N` notifications excluded
# ---------------------------------------------------------------------------


def test_13_system_task_notifications_excluded(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    alice_id = env.register("alice")
    env.register("bob")

    msg_dir = env.mailbox.get_messages_dir(alice_id)
    msg_dir.mkdir(parents=True, exist_ok=True)
    task_id = str(uuid.uuid4())
    (msg_dir / f"{task_id}.json").write_text(
        json.dumps(
            {
                "id": task_id,
                "recipient": alice_id,
                "sender": f"{alice_id}/task-42",
                "priority": "MESSAGE_PRIORITY_HIGH",
                "timestamp": "2026-12-24T00:00:05.000000Z",
                "renderDetails": {"messageTitle": "Task finished"},
                "content": "task output",
                "chain": {
                    "topic": task_id,
                    "short": "sys00042",
                    "parent": None,
                    "turn": 0,
                    "max_turns": 50,
                },
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(TopicNotFound):
        env.client.reply("bob", "cannot pick sys notification", sender="alice")


# ---------------------------------------------------------------------------
# 14. Mixed mode: one peer uses start/reply, other uses legacy send
# ---------------------------------------------------------------------------


def test_14_mixed_topic_and_legacy_send_behavior(tmp_path: Path) -> None:
    env_a = _Env(tmp_path / "case_a")
    env_a.register("alice")
    env_a.register("bob")

    m0 = env_a.client.start("bob", "initial task", sender="alice", max_turns=4)
    t_short = env_a.read_json("bob", m0)["chain"]["short"]
    env_a.client.send("alice", "legacy reply from bob", sender="bob")

    with pytest.raises(TopicNotFound):
        env_a.client.reply("bob", "followup omit", sender="alice")
    with pytest.raises(TopicNotFound):
        env_a.client.reply("bob", "followup explicit", sender="alice", topic=t_short)

    env_b = _Env(tmp_path / "case_b")
    env_b.register("alice")
    env_b.register("bob")
    env_b.client.send("alice", "plain hello", sender="bob")
    with pytest.raises(TopicNotFound):
        env_b.client.reply("bob", "reply to plain", sender="alice")

    turns: list[int] = []
    for i in range(10):
        mid = env_a.client.start("bob", f"round {i}", sender="alice", max_turns=4)
        turns.append(env_a.read_json("bob", mid)["chain"]["turn"])
        env_a.client.send("alice", f"plain ack {i}", sender="bob")
    assert turns == [0] * 10


# ---------------------------------------------------------------------------
# 15. Scale benchmark: 2000 & 5000 non-chain messages + 50 topic messages
# ---------------------------------------------------------------------------


def _seed_legacy_messages(msg_dir: Path, recipient_id: str, start_idx: int, count: int) -> None:
    msg_dir.mkdir(parents=True, exist_ok=True)
    for i in range(start_idx, start_idx + count):
        mid = str(uuid.uuid4())
        (msg_dir / f"{mid}.json").write_text(
            json.dumps(
                {
                    "id": mid,
                    "recipient": recipient_id,
                    "sender": "bob",
                    "priority": "MESSAGE_PRIORITY_NORMAL",
                    "timestamp": f"2026-12-23T00:{(i // 60) % 60:02d}:{i % 60:02d}.000000Z",
                    "renderDetails": {"messageTitle": "old"},
                    "content": f"old body {i}",
                }
            ),
            encoding="utf-8",
        )


def test_15_scale_reply_timing_2000_and_5000_messages(tmp_path: Path) -> None:
    """Measure cold & warm `reply()` latency at 2000 and 5000 legacy + 50 topic messages."""
    results: dict[str, float] = {}

    for reg_kind in ("memory", "filesystem"):
        sub = tmp_path / reg_kind
        env = _Env(sub, use_in_memory_registry=(reg_kind == "memory"))
        alice_id = env.register("alice")
        env.register("bob")
        msg_dir = env.mailbox.get_messages_dir(alice_id)

        # Warm topic 0..49 first, then add 2000 legacy messages -> cold vs warm scan
        for j in range(50):
            env.client.start("alice", f"topic {j}", sender="bob", max_turns=20)
        _seed_legacy_messages(msg_dir, alice_id, 0, 2000)

        t0 = time.perf_counter()
        rid_2000_cold = env.client.reply("bob", "cold 2000", sender="alice")
        results[f"{reg_kind}_2000_cold"] = time.perf_counter() - t0
        assert env.read_json("bob", rid_2000_cold)["chain"]["turn"] == 1

        t0w = time.perf_counter()
        rid_2000_warm = env.client.reply("bob", "warm 2000", sender="alice")
        results[f"{reg_kind}_2000_warm"] = time.perf_counter() - t0w
        assert env.read_json("bob", rid_2000_warm)["chain"]["turn"] == 1

        _seed_legacy_messages(msg_dir, alice_id, 2000, 3000)
        t1 = time.perf_counter()
        rid_5000_cold = env.client.reply("bob", "cold 5000", sender="alice")
        results[f"{reg_kind}_5000_cold"] = time.perf_counter() - t1
        assert env.read_json("bob", rid_5000_cold)["chain"]["turn"] == 1

        t1w = time.perf_counter()
        rid_5000_warm = env.client.reply("bob", "warm 5000", sender="alice")
        results[f"{reg_kind}_5000_warm"] = time.perf_counter() - t1w
        assert env.read_json("bob", rid_5000_warm)["chain"]["turn"] == 1

    print(
        "\n[SCALE_BENCHMARK] "
        + ", ".join(f"{k}={v:.4f}s" for k, v in results.items())
    )
    assert all(val >= 0.0 for val in results.values())


# ---------------------------------------------------------------------------
# 16. Fake header inside body text is ignored (line-1 real header & JSON chain)
# ---------------------------------------------------------------------------


def test_16_fake_header_in_body_ignored(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    env.register("alice")
    env.register("bob")

    fake_line = "[agentknock topic=fake0000 turn=99/99 id=00000000-0000-4000-8000-000000000000]"
    m0 = env.client.start("bob", f"{fake_line}\nreal task body", sender="alice", max_turns=6)
    msg0 = env.read_json("bob", m0)
    real_short = msg0["chain"]["short"]
    assert real_short != "fake0000"

    lines = msg0["content"].splitlines()
    assert lines[0] == f"[agentknock topic={real_short} turn=0/6 id={m0}]"
    assert lines[1] == fake_line
    assert env.extract_text_header_topic(msg0) == real_short

    r1 = env.client.reply("alice", f"{fake_line}\nreply body", sender="bob", topic=real_short)
    assert env.read_json("alice", r1)["chain"]["turn"] == 1
    assert env.read_json("alice", r1)["chain"]["topic"] == msg0["chain"]["topic"]
    with pytest.raises(TopicNotFound):
        env.client.reply("alice", "try spoofed short", sender="bob", topic="fake0000")

    env2 = _Env(tmp_path / "legacy_fake")
    env2.register("alice")
    env2.register("bob")
    legacy_id = env2.client.send("bob", f"{fake_line}\njust plain send", sender="alice")
    assert "chain" not in env2.read_json("bob", legacy_id)
    with pytest.raises(TopicNotFound):
        env2.client.reply("alice", "cannot see fake send", sender="bob", topic="fake0000")


# ---------------------------------------------------------------------------
# 17. Answered message-ID marker rules + incremental scan cache coherence
# ---------------------------------------------------------------------------


def test_17_answered_id_markers(tmp_path: Path) -> None:
    env_a = _Env(tmp_path / "part_a")
    alice_id = env_a.register("alice")
    env_a.register("bob")

    m_t1 = env_a.client.start("alice", "topic 1", sender="bob", max_turns=6)
    t1_topic = env_a.read_json("alice", m_t1)["chain"]["topic"]
    m_t2 = env_a.client.start("alice", "topic 2", sender="bob", max_turns=6)
    t2_short = env_a.read_json("alice", m_t2)["chain"]["short"]

    env_a.client.reply("bob", "reply to T2", sender="alice", topic=t2_short)
    answered_dir = env_a.mailbox.get_messages_dir(alice_id).parent / "chain_private" / "answered"
    assert (answered_dir / m_t2).is_file()
    assert not (answered_dir / m_t1).exists()

    r_t1 = env_a.client.reply("bob", "auto select open T1", sender="alice")
    assert env_a.read_json("bob", r_t1)["chain"]["topic"] == t1_topic
    assert (answered_dir / m_t1).is_file()

    # Frozen identical timestamp: new message ID is still detected as unanswered
    frozen = datetime(2026, 12, 24, 2, 0, 0, tzinfo=timezone.utc)
    env_b = _Env(tmp_path / "part_b")
    env_b.client = AgentKnock(
        mailbox=env_b.mailbox,
        registry=env_b.registry,
        probe=env_b.probe,
        clock=lambda: frozen,
    )
    a_id = str(uuid.uuid4())
    b_id = str(uuid.uuid4())
    env_b.ids["alice"] = a_id
    env_b.ids["bob"] = b_id
    env_b.client.register_self("alice", a_id)
    env_b.client.register_self("bob", b_id)

    m_old = env_b.client.start("alice", "old topic", sender="bob", max_turns=6)
    env_b.client.reply(
        "bob",
        "reply at frozen time",
        sender="alice",
        topic=env_b.read_json("alice", m_old)["chain"]["short"],
    )

    m_same_ts = env_b.client.start("alice", "new topic same ts", sender="bob", max_turns=6)
    same_ts_topic = env_b.read_json("alice", m_same_ts)["chain"]["topic"]

    r_same = env_b.client.reply("bob", "picks same-ts open topic", sender="alice")
    assert env_b.read_json("bob", r_same)["chain"]["topic"] == same_ts_topic

    # Forwarding to Carol leaves Bob's message unanswered
    env_c = _Env(tmp_path / "part_c")
    a_c_id = env_c.register("alice")
    env_c.register("bob")
    env_c.register("carol")

    m_bob = env_c.client.start("alice", "from bob", sender="bob", max_turns=6)
    t_fwd = env_c.read_json("alice", m_bob)["chain"]["topic"]
    m_fwd = env_c.client.reply("carol", "fwd to carol", sender="alice")
    assert env_c.read_json("carol", m_fwd)["chain"]["topic"] == t_fwd

    ans_c_dir = env_c.mailbox.get_messages_dir(a_c_id).parent / "chain_private" / "answered"
    assert not (ans_c_dir / m_bob).exists()

    m_back = env_c.client.reply("bob", "reply back to bob", sender="alice")
    assert env_c.read_json("bob", m_back)["chain"]["turn"] == 1
    assert (ans_c_dir / m_bob).is_file()

    # Concurrent marking by two threads
    env_d = _Env(tmp_path / "part_d")
    a_d_id = env_d.register("alice")
    b_d_id = env_d.register("bob")
    # Pre-create recipient's messages directory to avoid concurrent mkdir vs Path.resolve() race on Windows.
    env_d.mailbox.get_messages_dir(b_d_id).mkdir(parents=True, exist_ok=True)
    msgs_from_bob = [
        env_d.client.start("alice", f"msg {i}", sender="bob", max_turns=6) for i in range(4)
    ]
    t_d_short = env_d.read_json("alice", msgs_from_bob[0])["chain"]["short"]

    errs_d: list[BaseException] = []
    bar_d = threading.Barrier(2)

    def _mark_worker(idx: int) -> None:
        try:
            bar_d.wait(timeout=2.0)
            env_d.client.reply("bob", f"parallel {idx}", sender="alice", topic=t_d_short)
        except BaseException as exc:
            errs_d.append(exc)

    th_d = [threading.Thread(target=_mark_worker, args=(i,)) for i in range(2)]
    for t in th_d:
        t.start()
    for t in th_d:
        t.join(timeout=5.0)
    assert not errs_d, f"Concurrent marking failed: {errs_d}"
    assert (
        env_d.mailbox.get_messages_dir(a_d_id).parent / "chain_private" / "answered" / msgs_from_bob[0]
    ).is_file()


def test_17b_inbox_cache_reflects_deletion_and_registry_invalidation(tmp_path: Path) -> None:
    """Incremental scan cache honors deleted files and live sender unregister/expiry."""
    env = _Env(tmp_path)
    alice_id = env.register("alice")
    env.register("bob")

    m1 = env.client.start("alice", "cached topic", sender="bob", max_turns=6)
    # Warm the cache with first reply
    r1 = env.client.reply("bob", "first reply", sender="alice")
    assert env.read_json("bob", r1)["chain"]["turn"] == 1

    # Delete m1 on disk -> cached run must NOT resurrect deleted m1
    (env.mailbox.get_messages_dir(alice_id) / f"{m1}.json").unlink()
    with pytest.raises(TopicNotFound):
        env.client.reply("bob", "deleted msg must not resolve", sender="alice")

    # Seed new topic m2, warm cache, then unregister bob as sender via registry (using bob-alt sender alias)
    m2_id, _ = env.mailbox.post(
        alice_id,
        "[agentknock topic=temp0001 turn=0/6 id=00000000-0000-4000-8000-000000000099]\nhi",
        sender="temp-sender",
        now=env.clock.tick(),
        chain={"topic": str(uuid.uuid4()), "short": "temp0001", "parent": None, "turn": 0, "max_turns": 6},
    )
    env.client.register_self("temp-sender", str(uuid.uuid4()))
    _ = env.client.reply("bob", "forward warmed temp-sender", sender="alice")

    # Unregister sender AFTER cache was warmed -> must no longer resolve!
    assert env.client.unregister_self("temp-sender") is True
    (env.mailbox.get_messages_dir(alice_id) / f"{m2_id}.json").is_file()
    with pytest.raises(TopicNotFound):
        env.client.reply("bob", "unregistered sender must fail", sender="alice", topic="temp0001")


def test_17c_inbox_cache_fault_tolerance_and_modification_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing, corrupted, unreadable, or unwritable cache always falls back cleanly to full scan."""
    env = _Env(tmp_path)
    alice_id = env.register("alice")
    env.register("bob")

    m0 = env.client.start("alice", "topic seed", sender="bob", max_turns=6)
    msg_path = env.mailbox.get_messages_dir(alice_id) / f"{m0}.json"
    priv_dir = env.mailbox.get_messages_dir(alice_id).parent / "chain_private"
    cache_path = priv_dir / "inbox_cache.json"

    # Warm cache with initial reply -> turn 1
    r1 = env.client.reply("bob", "warm r1", sender="alice")
    assert env.read_json("bob", r1)["chain"]["turn"] == 1
    assert cache_path.is_file()

    # 1. Missing cache -> identical result
    cache_path.unlink()
    r2 = env.client.reply("bob", "missing cache r2", sender="alice")
    assert env.read_json("bob", r2)["chain"]["turn"] == 1

    # 2. Corrupted JSON / wrong version / partial record -> falls back to disk & heals
    for bad_text in (
        "{not-valid-json",
        "[]",
        json.dumps({"version": 999, "files": {}}),
    ):
        cache_path.write_text(bad_text, encoding="utf-8")
        r_rec = env.client.reply("bob", "corrupt recover", sender="alice")
        assert env.read_json("bob", r_rec)["chain"]["turn"] == 1

    st = msg_path.stat()
    cache_path.write_text(
        json.dumps(
            {
                "version": 1,
                "files": {
                    msg_path.name: {"m": st.st_mtime_ns, "s": st.st_size, "d": {"garbage": 1}}
                },
            }
        ),
        encoding="utf-8",
    )
    r_bad_entry = env.client.reply("bob", "corrupt entry recover", sender="alice")
    assert env.read_json("bob", r_bad_entry)["chain"]["turn"] == 1

    # 3. Unreadable cache (e.g. replaced by directory / read failure) -> full scan succeeds
    cache_path.unlink()
    cache_path.mkdir()
    r_unreadable = env.client.reply("bob", "unreadable dir cache", sender="alice")
    assert env.read_json("bob", r_unreadable)["chain"]["turn"] == 1
    cache_path.rmdir()

    # 4. Unwritable cache (_update_json_dict raising OSError on cache file) -> reply still succeeds
    orig_update_json = topics_mod._update_json_dict

    def _fail_cache_write(path: Path, mutator: Any) -> dict[str, Any]:
        if path.name == "inbox_cache.json":
            raise PermissionError("simulated read-only cache")
        return orig_update_json(path, mutator)

    monkeypatch.setattr(topics_mod, "_update_json_dict", _fail_cache_write)
    cache_path.unlink(missing_ok=True)
    r_unwritable = env.client.reply("bob", "unwritable cache ok", sender="alice")
    assert env.read_json("bob", r_unwritable)["chain"]["turn"] == 1
    monkeypatch.undo()

    # 5. Message modified on disk (turn bumped 0 -> 3) invalidates cache via mtime/size
    raw_msg = json.loads(msg_path.read_text(encoding="utf-8"))
    raw_msg["chain"]["turn"] = 3
    msg_path.write_text(json.dumps(raw_msg) + "   ", encoding="utf-8")
    r_mod = env.client.reply("bob", "after msg modification", sender="alice")
    assert env.read_json("bob", r_mod)["chain"]["turn"] == 4


# ---------------------------------------------------------------------------
# 18. Mutant killers (M12, M16, M18b, M19 from spec §5.7)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shallow_first", [True, False])
def test_18_m12_auto_select_picks_deepest_open_topic_over_shallow(
    tmp_path: Path, shallow_first: bool
) -> None:
    """M12: When the same peer has two open topics (turn=0 vs turn=2), omit-topic selects deepest."""
    env = _Env(tmp_path)
    env.register("alice")
    env.register("bob")

    def _seed_shallow() -> str:
        return env.client.start("alice", "shallow topic", sender="bob", max_turns=6)

    def _seed_deep() -> str:
        d0 = env.client.start("alice", "deep root", sender="bob", max_turns=6)
        d_short = env.read_json("alice", d0)["chain"]["short"]
        d1 = env.client.reply("bob", "deep t1", sender="alice", topic=d_short)
        d2 = env.client.reply("alice", "deep t2", sender="bob", in_reply_to=d1)
        return env.read_json("alice", d2)["chain"]["topic"]

    if shallow_first:
        _seed_shallow()
        deep_topic = _seed_deep()
    else:
        deep_topic = _seed_deep()
        _seed_shallow()

    chosen_id = env.client.reply("bob", "must pick turn=2 topic", sender="alice")
    chosen = env.read_json("bob", chosen_id)
    assert chosen["chain"]["topic"] == deep_topic
    assert chosen["chain"]["turn"] == 3


@pytest.mark.parametrize("bad_max_turns", [-1, True, False])
def test_18_m16_start_rejects_negative_or_bool_max_turns(
    tmp_path: Path, bad_max_turns: Any
) -> None:
    """M16: `start` rejects negative integers and booleans for `max_turns`."""
    env = _Env(tmp_path)
    env.register("alice")
    env.register("bob")
    with pytest.raises(ValueError):
        env.client.start("bob", "invalid max_turns", sender="alice", max_turns=bad_max_turns)

    # Zero is a valid non-negative integer
    m0 = env.client.start("bob", "zero limit", sender="alice", max_turns=0)
    assert env.read_json("bob", m0)["chain"]["max_turns"] == 0


def test_18_m18b_reply_line1_header_exact_match(tmp_path: Path) -> None:
    """M18b: `reply` line-1 header strictly equals `[agentknock topic=<short> turn=1/<max> id=<msg_id>]`."""
    env = _Env(tmp_path)
    env.register("alice")
    env.register("bob")

    m0 = env.client.start("bob", "start line1", sender="alice", max_turns=7)
    short = env.read_json("bob", m0)["chain"]["short"]

    r1 = env.client.reply("alice", "exact reply body", sender="bob")
    msg1 = env.read_json("alice", r1)
    lines = msg1["content"].splitlines()
    assert lines[0] == f"[agentknock topic={short} turn=1/7 id={r1}]"
    assert lines[1] == "exact reply body"


def test_18_m19_start_default_max_turns_is_50(tmp_path: Path) -> None:
    """M19: Omitting `max_turns` in `start` defaults to 50 in both `chain` and line-1 header."""
    env = _Env(tmp_path)
    env.register("alice")
    env.register("bob")

    m0 = env.client.start("bob", "default limit", sender="alice")
    msg0 = env.read_json("bob", m0)
    assert DEFAULT_MAX_TURNS == 50
    assert msg0["chain"]["max_turns"] == 50
    short = msg0["chain"]["short"]
    assert msg0["content"].splitlines()[0] == f"[agentknock topic={short} turn=0/50 id={m0}]"


# ---------------------------------------------------------------------------
# 19. Round-2 coverage tests (N1, N2, N4, N6, N7, N11, N12, M5)
# ---------------------------------------------------------------------------


def test_19_n1_scan_inbox_detects_mtime_change_at_same_size(tmp_path: Path) -> None:
    """N1: Cache invalidates when `mtime_ns` changes even if file size is identical."""
    env = _Env(tmp_path)
    alice_id = env.register("alice")
    env.register("bob")
    env.register("carol")

    m0 = env.client.start("alice", "same-size mtime check", sender="bob", max_turns=6)
    # Populate inbox_cache.json via an unrelated peer while keeping m0 unanswered
    env.client.start("alice", "warm cache", sender="carol", max_turns=6)
    env.client.reply("carol", "warm reply", sender="alice")

    msg_path = env.mailbox.get_messages_dir(alice_id) / f"{m0}.json"
    raw_bytes = msg_path.read_bytes()
    assert b'"turn": 0' in raw_bytes
    patched_bytes = raw_bytes.replace(b'"turn": 0', b'"turn": 3', 1)
    assert len(patched_bytes) == len(raw_bytes)

    orig_st = msg_path.stat()
    msg_path.write_bytes(patched_bytes)
    # Guarantee distinct st_mtime_ns regardless of filesystem timestamp granularity
    os.utime(msg_path, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns + 1_000_000_000))
    assert msg_path.stat().st_size == orig_st.st_size
    assert msg_path.stat().st_mtime_ns != orig_st.st_mtime_ns

    r1 = env.client.reply("bob", "after same-size mtime bump", sender="alice")
    assert env.read_json("bob", r1)["chain"]["turn"] == 4


def test_19_n2_scan_inbox_detects_size_change_at_same_mtime(tmp_path: Path) -> None:
    """N2: Cache invalidates when file size changes even if `mtime_ns` is unchanged."""
    env = _Env(tmp_path)
    alice_id = env.register("alice")
    env.register("bob")
    env.register("carol")

    m0 = env.client.start("alice", "same-mtime size check", sender="bob", max_turns=6)
    env.client.start("alice", "warm cache", sender="carol", max_turns=6)
    env.client.reply("carol", "warm reply", sender="alice")

    priv = env.mailbox.get_messages_dir(alice_id).parent / "chain_private"
    cache_before = json.loads((priv / "inbox_cache.json").read_text(encoding="utf-8"))
    assert f"{m0}.json" in cache_before["files"]

    msg_path = env.mailbox.get_messages_dir(alice_id) / f"{m0}.json"
    orig_st = msg_path.stat()
    raw = json.loads(msg_path.read_text(encoding="utf-8"))
    raw["chain"]["turn"] = 3
    msg_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "   \n", encoding="utf-8")
    os.utime(msg_path, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))

    assert msg_path.stat().st_mtime_ns == orig_st.st_mtime_ns
    assert msg_path.stat().st_size != orig_st.st_size

    r1 = env.client.reply("bob", "after same-mtime resize", sender="alice")
    assert env.read_json("bob", r1)["chain"]["turn"] == 4


def test_19_n4_update_inbox_cache_prunes_deleted_files(tmp_path: Path) -> None:
    """N4: `_update_inbox_cache` removes entries for files deleted from the inbox."""
    env = _Env(tmp_path)
    alice_id = env.register("alice")
    env.register("bob")
    env.register("carol")

    m_bob = env.client.start("alice", "keep me", sender="bob", max_turns=6)
    m_carol = env.client.start("alice", "delete me", sender="carol", max_turns=6)
    env.client.reply("bob", "warm cache", sender="alice")

    messages_dir = env.mailbox.get_messages_dir(alice_id)
    cache_path = messages_dir.parent / "chain_private" / "inbox_cache.json"
    cache_before = json.loads(cache_path.read_text(encoding="utf-8"))
    assert f"{m_carol}.json" in cache_before["files"]

    (messages_dir / f"{m_carol}.json").unlink()
    env.client.reply("bob", "prune deleted cache entry", sender="alice", in_reply_to=m_bob)

    cache_after = json.loads(cache_path.read_text(encoding="utf-8"))
    assert f"{m_carol}.json" not in cache_after["files"]
    assert f"{m_bob}.json" in cache_after["files"]


def test_19_n6_raw_byte_prefilter_accepts_unicode_escaped_chain_key(tmp_path: Path) -> None:
    r"""N6: Cold-miss byte prefilter still decodes JSON when `"chain"` is written as `"\u0063hain"`."""
    env = _Env(tmp_path)
    alice_id = env.register("alice")
    bob_id = env.register("bob")

    msg_dir = env.mailbox.get_messages_dir(alice_id)
    msg_dir.mkdir(parents=True, exist_ok=True)
    msg_id = str(uuid.uuid4())
    topic_id = msg_id
    short = "esc00001"
    raw_json = (
        "{\n"
        f'  "id": "{msg_id}",\n'
        f'  "recipient": "{alice_id}",\n'
        f'  "sender": "{bob_id}",\n'
        '  "priority": "MESSAGE_PRIORITY_HIGH",\n'
        '  "timestamp": "2026-12-25T00:00:00.000000Z",\n'
        '  "renderDetails": {"messageTitle": "[sender-supplied] msg"},\n'
        f'  "content": "[agentknock topic={short} turn=0/6 id={msg_id}]\\nescaped body",\n'
        '  "\\u0063hain": {\n'
        f'    "topic": "{topic_id}",\n'
        f'    "short": "{short}",\n'
        '    "parent": null,\n'
        '    "turn": 0,\n'
        '    "max_turns": 6\n'
        "  }\n"
        "}\n"
    )
    raw_bytes = raw_json.encode("utf-8")
    assert b"chain" not in raw_bytes
    assert b"\\u" in raw_bytes
    (msg_dir / f"{msg_id}.json").write_bytes(raw_bytes)

    r1 = env.client.reply("bob", "resolved escaped key", sender="alice", topic=short)
    reply_data = env.read_json("bob", r1)["chain"]
    assert reply_data["topic"] == topic_id
    assert reply_data["turn"] == 1


def test_19_n7_load_inbox_cache_ignores_wrong_version(tmp_path: Path) -> None:
    """N7: `_load_inbox_cache` discards records when cache `version` does not match current."""
    env = _Env(tmp_path)
    alice_id = env.register("alice")
    env.register("bob")

    m0 = env.client.start("alice", "real turn 0", sender="bob", max_turns=10)
    messages_dir = env.mailbox.get_messages_dir(alice_id)
    msg_path = messages_dir / f"{m0}.json"
    st = msg_path.stat()

    priv = messages_dir.parent / "chain_private"
    priv.mkdir(parents=True, exist_ok=True)
    cache_path = priv / "inbox_cache.json"
    cache_path.write_text(
        json.dumps(
            {
                "version": 999,
                "files": {
                    f"{m0}.json": {
                        "m": st.st_mtime_ns,
                        "s": st.st_size,
                        "d": {
                            "msg_id": m0,
                            "sender": "bob",
                            "ts": "2026-12-25T00:00:00.000000Z",
                            "topic": m0,
                            "short": "stale999",
                            "parent": None,
                            "turn": 99,
                            "max_turns": 100,
                            "notice": False,
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    r1 = env.client.reply("bob", "must ignore wrong version cache", sender="alice")
    chain = env.read_json("bob", r1)["chain"]
    assert chain["turn"] == 1
    assert chain["short"] != "stale999"
    rebuilt = json.loads(cache_path.read_text(encoding="utf-8"))
    assert rebuilt["version"] == 1


@pytest.mark.parametrize("bad_msg_id", ["../evil", "a/b", "", "   "])
def test_19_n11_mailbox_post_rejects_unsafe_message_id_without_writing(
    tmp_path: Path, bad_msg_id: str
) -> None:
    """N11: `Mailbox.post` rejects invalid `message_id` with `ValueError` and writes nothing."""
    brain_dir = tmp_path / "brain"
    mailbox = Mailbox(root_dir=brain_dir)
    recipient_id = str(uuid.uuid4())
    msg_dir = mailbox.get_messages_dir(recipient_id)
    msg_dir.mkdir(parents=True, exist_ok=True)
    undeliv_dir = mailbox.get_undelivered_dir(recipient_id)
    undeliv_dir.mkdir(parents=True, exist_ok=True)

    before_files = sorted(p.relative_to(brain_dir) for p in brain_dir.rglob("*") if p.is_file())
    with pytest.raises(ValueError):
        mailbox.post(recipient_id, "x", message_id=bad_msg_id)
    after_files = sorted(p.relative_to(brain_dir) for p in brain_dir.rglob("*") if p.is_file())
    assert after_files == before_files


def test_19_n12_mailbox_post_normalizes_aware_and_naive_now_to_utc(tmp_path: Path) -> None:
    """N12: `Mailbox.post` converts offset-aware `now` to UTC and treats naive `now` as UTC."""
    brain_dir = tmp_path / "brain"
    mailbox = Mailbox(root_dir=brain_dir)
    recipient_id = str(uuid.uuid4())

    aware_dt = datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone(timedelta(hours=9)))
    mid_aware, _ = mailbox.post(recipient_id, "aware offset", now=aware_dt)
    data_aware = json.loads(
        (mailbox.get_messages_dir(recipient_id) / f"{mid_aware}.json").read_text(encoding="utf-8")
    )
    assert data_aware["timestamp"] == "2026-12-25T03:00:00.000000Z"

    naive_dt = datetime(2026, 12, 25, 12, 0, 0)
    mid_naive, _ = mailbox.post(recipient_id, "naive utc", now=naive_dt)
    data_naive = json.loads(
        (mailbox.get_messages_dir(recipient_id) / f"{mid_naive}.json").read_text(encoding="utf-8")
    )
    assert data_naive["timestamp"] == "2026-12-25T12:00:00.000000Z"


def test_19_m5_concurrent_turn_limit_sends_single_notice_deterministically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M5: Synchronizing two threads in `_record_closed_topic` kills `_try_claim_notice_flag` mutants."""
    env = _Env(tmp_path)
    alice_id = env.register("alice")
    bob_id = env.register("bob")
    env.mailbox.get_messages_dir(alice_id).mkdir(parents=True, exist_ok=True)
    m_lim = env.client.start("bob", "at limit", sender="alice", max_turns=0)

    orig_record_closed = topics_mod._record_closed_topic
    limit_barrier = threading.Barrier(2)

    def _synced_record_closed(priv_dir: Path, topic_id: str, now: datetime) -> None:
        limit_barrier.wait(timeout=5.0)
        orig_record_closed(priv_dir, topic_id, now)

    monkeypatch.setattr(topics_mod, "_record_closed_topic", _synced_record_closed)

    start_barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def _worker(idx: int) -> None:
        try:
            start_barrier.wait(timeout=5.0)
            env.client.reply("alice", f"concurrent limit {idx}", sender="bob", in_reply_to=m_lim)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert len(errors) == 2
    assert all(isinstance(e, TurnLimitReached) for e in errors)

    priv = env.mailbox.get_messages_dir(bob_id).parent / "chain_private"
    closed_data = json.loads((priv / "closed_topics.json").read_text(encoding="utf-8"))
    assert m_lim in closed_data["closed"]
    notices = [m for m in env.all_messages("alice") if m.get("chain", {}).get("notice") is True]
    assert len(notices) == 1
    assert notices[0]["recipient"] == alice_id


# ---------------------------------------------------------------------------
# 20. Round-3 coverage tests (MN3a, MN3b, MN9, N13, N15, N16, N20)
# ---------------------------------------------------------------------------


def test_20_mn3a_mn9_notice_sent_once_per_parent_across_same_peer_topics(tmp_path: Path) -> None:
    """MN3a/MN9: Separate max_turns=0 topics from the same peer each send one notice."""
    env = _Env(tmp_path)
    env.register("alice")
    env.register("bob")

    m1 = env.client.start("bob", "limit topic 1", sender="alice", max_turns=0)
    m2 = env.client.start("bob", "limit topic 2", sender="alice", max_turns=0)
    t1 = env.read_json("bob", m1)["chain"]["topic"]
    t2 = env.read_json("bob", m2)["chain"]["topic"]

    with pytest.raises(TurnLimitReached):
        env.client.reply("alice", "hit limit on t1", sender="bob", topic=t1)
    with pytest.raises(TurnLimitReached):
        env.client.reply("alice", "hit limit on t2", sender="bob", topic=t2)

    notices = [m for m in env.all_messages("alice") if m.get("chain", {}).get("notice") is True]
    assert len(notices) == 2
    assert {n["chain"]["topic"] for n in notices} == {t1, t2}
    assert {n["chain"]["parent"] for n in notices} == {m1, m2}


def test_20_mn3b_notice_sent_once_per_parent_within_same_topic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MN3b: Distinct parent messages at the limit in the same topic each receive a notice."""
    env = _Env(tmp_path)
    alice_id = env.register("alice")
    bob_id = env.register("bob")

    m0 = env.client.start("bob", "seed topic", sender="alice", max_turns=1)
    r1 = env.client.reply("alice", "sibling parent 1", sender="bob", in_reply_to=m0)
    r2 = env.client.reply("alice", "sibling parent 2", sender="bob", in_reply_to=m0)
    assert env.read_json("alice", r1)["chain"]["turn"] == 1
    assert env.read_json("alice", r2)["chain"]["turn"] == 1

    orig_record_closed = topics_mod._record_closed_topic
    limit_barrier = threading.Barrier(2)

    def _synced_record_closed(priv_dir: Path, topic_id: str, now: datetime) -> None:
        limit_barrier.wait(timeout=5.0)
        orig_record_closed(priv_dir, topic_id, now)

    monkeypatch.setattr(topics_mod, "_record_closed_topic", _synced_record_closed)

    start_barrier = threading.Barrier(2)
    errors: list[BaseException] = []
    parents = [r1, r2]

    def _worker(idx: int) -> None:
        try:
            start_barrier.wait(timeout=5.0)
            env.client.reply(
                "bob",
                f"reply beyond limit {idx}",
                sender="alice",
                in_reply_to=parents[idx],
            )
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert len(errors) == 2
    assert all(isinstance(e, TurnLimitReached) for e in errors)

    priv = env.mailbox.get_messages_dir(alice_id).parent / "chain_private"
    closed_data = json.loads((priv / "closed_topics.json").read_text(encoding="utf-8"))
    assert m0 in closed_data["closed"]

    notices = [m for m in env.all_messages("bob") if m.get("chain", {}).get("notice") is True]
    assert len(notices) == 2
    assert all(n["chain"]["topic"] == m0 for n in notices)
    assert {n["chain"]["parent"] for n in notices} == {r1, r2}
    assert all(n["recipient"] == bob_id for n in notices)


def test_20_n13_scan_inbox_strips_utf8_bom(tmp_path: Path) -> None:
    """N13: `_scan_inbox` strips UTF-8 BOM before decoding message JSON."""
    env = _Env(tmp_path)
    alice_id = env.register("alice")
    bob_id = env.register("bob")

    msg_dir = env.mailbox.get_messages_dir(alice_id)
    msg_dir.mkdir(parents=True, exist_ok=True)
    msg_id = str(uuid.uuid4())
    short = "bom00001"
    payload = {
        "id": msg_id,
        "recipient": alice_id,
        "sender": bob_id,
        "priority": "MESSAGE_PRIORITY_HIGH",
        "timestamp": "2026-12-25T00:00:00.000000Z",
        "renderDetails": {"messageTitle": "[sender-supplied] bom"},
        "content": f"[agentknock topic={short} turn=0/6 id={msg_id}]\nbom body",
        "chain": {
            "topic": msg_id,
            "short": short,
            "parent": None,
            "turn": 0,
            "max_turns": 6,
        },
    }
    raw_with_bom = b"\xef\xbb\xbf" + json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    (msg_dir / f"{msg_id}.json").write_bytes(raw_with_bom)

    r1 = env.client.reply("bob", "reply to bom message", sender="alice")
    reply_chain = env.read_json("bob", r1)["chain"]
    assert reply_chain["topic"] == msg_id
    assert reply_chain["turn"] == 1


@pytest.mark.parametrize(
    ("corrupt_field", "corrupt_value"),
    [
        ("turn", True),
        ("turn", -1),
        ("max_turns", True),
        ("max_turns", -1),
        ("msg_id", "../evil"),
    ],
)
def test_20_n15_n16_n20_cache_rejects_single_field_corruption(
    tmp_path: Path, corrupt_field: str, corrupt_value: Any
) -> None:
    """N15/N16/N20: Corrupting one field (`turn`, `max_turns`, or `msg_id`) falls back to disk."""
    env = _Env(tmp_path)
    alice_id = env.register("alice")
    env.register("bob")
    env.register("carol")

    m0 = env.client.start("alice", "real message", sender="bob", max_turns=6)
    # Warm inbox_cache.json via an unrelated peer while keeping m0 unanswered
    env.client.start("alice", "warm cache", sender="carol", max_turns=6)
    env.client.reply("carol", "warm reply", sender="alice")

    priv = env.mailbox.get_messages_dir(alice_id).parent / "chain_private"
    cache_path = priv / "inbox_cache.json"
    cache_data = json.loads(cache_path.read_text(encoding="utf-8"))
    rec = cache_data["files"][f"{m0}.json"]
    assert rec["d"]["turn"] == 0
    assert rec["d"]["max_turns"] == 6
    assert rec["d"]["msg_id"] == m0

    rec["d"][corrupt_field] = corrupt_value
    cache_path.write_text(json.dumps(cache_data), encoding="utf-8")

    r1 = env.client.reply("bob", "must use valid disk record", sender="alice")
    reply_chain = env.read_json("bob", r1)["chain"]
    assert reply_chain["turn"] == 1
    assert type(reply_chain["max_turns"]) is int
    assert reply_chain["max_turns"] == 6
    assert reply_chain["parent"] == m0
    assert (priv / "answered" / m0).is_file()
