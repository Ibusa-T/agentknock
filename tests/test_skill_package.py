# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The plugin manifests, the skill and its guides agree with the shipped code."""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys
import tempfile
from typing import Iterator

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wakebit import ops
from wakebit._contract import AGY_BASE_SUBDIR
from wakebit.core.registry import FileSystemAliasRegistry

SKILL_DIR = ROOT / "skills" / "wakebit"
REFERENCES = SKILL_DIR / "references"
MANIFESTS = (
    ROOT / ".claude-plugin" / "plugin.json",
    ROOT / ".claude-plugin" / "marketplace.json",
    ROOT / ".antigravity-plugin" / "plugin.json",
)
ME = "aaaaaaaa-0000-4000-8000-0000000000a1"
PEER = "bbbbbbbb-0000-4000-8000-0000000000c1"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _skill_files() -> list[Path]:
    files = sorted(SKILL_DIR.rglob("*.md"))
    assert len(files) == 3
    return files


def _examples(name: str) -> list[dict]:
    blocks = re.findall(r"^```json\n(.*?)^```", _read(REFERENCES / name), re.S | re.M)
    return [json.loads(block) for block in blocks]


def test_manifests_carry_one_plugin_version():
    # The plugin has its own version: installed users only get an update when it changes.
    claude, market, agy = (json.loads(_read(path)) for path in MANIFESTS)
    found = {claude["version"], market["plugins"][0]["version"], agy["version"]}
    assert len(found) == 1
    assert re.fullmatch(r"\d+\.\d+\.\d+", found.pop())


def test_pinned_library_version_matches_pyproject():
    version = re.search(r'^version = "([^"]+)"', _read(ROOT / "pyproject.toml"), re.M)[1]
    found = []
    for path in _skill_files():
        found += re.findall(r"wakebit==([^\s`]+)", _read(path))
    assert found
    assert set(found) == {version}


def test_manifests_name_the_same_plugin():
    claude, market, agy = (json.loads(_read(path)) for path in MANIFESTS)
    entry = market["plugins"][0]
    assert {claude["name"], entry["name"], agy["name"], market["name"]} == {"wakebit"}
    assert entry["source"] == "./"
    assert claude["description"] == entry["description"] == agy["description"]


def test_skill_frontmatter():
    text = _read(SKILL_DIR / "SKILL.md")
    head = re.match(r"---\n(.*?)\n---\n", text, re.S)[1]
    meta = dict(line.split(": ", 1) for line in head.splitlines())
    assert meta["name"] == "wakebit"
    assert 0 < len(meta["description"]) <= 1024
    assert len(text.splitlines()) <= 60


def test_description_matches_what_a_woken_agent_sees():
    """The nudge has no product name, so the skill must trigger on its words."""
    from wakebit.adapters.agy import WAKE_BODY_CATALOG
    from wakebit.topics import format_topic_header

    line = re.search(r"^description: (.*)$", _read(SKILL_DIR / "SKILL.md"), re.M)[1]
    for words in ("new message arrived", "review your inbox"):
        assert words in WAKE_BODY_CATALOG["en"].lower()
        assert words in line.lower()
    assert format_topic_header("t", 1, 6, "m").startswith("[topic=")
    assert "[topic=" in line and "[agentknock topic=...]" in line
    # Either of these would break the unquoted YAML value.
    assert ": " not in line and " #" not in line


def test_linked_references_exist():
    links = set(re.findall(r"references/[\w-]+\.md", _read(SKILL_DIR / "SKILL.md")))
    assert links == {"references/from-agy.md", "references/from-claude.md"}
    for link in links:
        assert len(_read(SKILL_DIR / link).splitlines()) in range(20, 121)


def test_skill_has_no_private_strings():
    for path in [*_skill_files(), *MANIFESTS]:
        text = _read(path)
        assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-", text), path
    # The READMEs may show a sample ID, but no address and no user path.
    for path in [*_skill_files(), *MANIFESTS, ROOT / "README.md", ROOT / "README.ja.md"]:
        text = _read(path)
        assert not re.search(r"[\w.]+@[\w-]+\.\w+", text), path
        assert "Users\\" not in text and "/Users/" not in text, path


def test_guides_use_only_commands_that_exist(capsys):
    from wakebit import cli

    used = set()
    for path in _skill_files():
        used |= set(re.findall(r"wakebit==\S+ wakebit ([a-z]+)", _read(path)))
    assert "op" in used
    for command in used:
        with pytest.raises(SystemExit) as stop:
            cli.main([command, "--help"])
        assert stop.value.code == 0
    capsys.readouterr()


def test_examples_cover_the_main_actions():
    agy = {example["action"] for example in _examples("from-agy.md")}
    claude = {example["action"] for example in _examples("from-claude.md")}
    assert agy >= {"register", "send", "start", "reply"}
    assert claude >= {"register", "send", "start", "reply", "ack"}


@pytest.fixture
def home(monkeypatch) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="ak_") as folder:
        monkeypatch.setattr(Path, "home", staticmethod(lambda: Path(folder)))
        yield Path(folder)


@pytest.mark.parametrize("guide", ["from-agy.md", "from-claude.md"])
def test_every_example_payload_is_accepted(home, monkeypatch, guide):
    """Follow the guide top to bottom with a mailbox-only peer."""
    monkeypatch.setattr(
        ops.AgyDeliveryAdapter, "wake", lambda self, tid: pytest.fail("nothing to wake here")
    )
    registry = FileSystemAliasRegistry(home / AGY_BASE_SUBDIR / "registry")
    registry.register("their-alias", PEER, platform="claude")
    examples = _examples(guide)
    assert examples
    values = {
        "<your-alias>": "my-alias",
        "<your-id>": ME,
        "<their-alias>": "their-alias",
        "<their-id>": PEER,
    }
    for example in examples:
        if example["action"] in ("ack", "reply") and "<topic>" not in values:
            # The peer writes first; this conversation then answers on that topic.
            registry.register("my-alias", ME, platform="claude")
            started = ops.dispatch(
                {
                    "action": "start",
                    "sender": PEER,
                    "targets": [{"alias": "my-alias", "target_id": ME, "content": "hi"}],
                }
            )["results"][0]
            values["<topic>"] = started["topic"]
            values["<message-id>"] = started["msg_id"]
        text = json.dumps(example)
        for placeholder, value in values.items():
            text = text.replace(placeholder, value)
        out = ops.dispatch(json.loads(text))
        assert out["ok"] is True, out


@pytest.mark.parametrize(
    "name,heading,mac",
    [
        ("README.md", "## Install the skill", "macOS and Linux"),
        ("README.ja.md", "## スキルを入れる", "macOS と Linux"),
    ],
)
def test_readme_leads_with_the_skill(name, heading, mac):
    text = _read(ROOT / name)
    first = re.search(r"^## .*$", text, re.M)
    assert first[0] == heading
    section = text[first.end():].split("\n## ", 1)[0]
    assert "uv" in section and mac in section
    assert "claude plugin" in section and "agy plugin" in section


@pytest.mark.parametrize("name", ["README.md", "README.ja.md"])
def test_readme_says_how_to_remove_the_old_plugin(name):
    text = _read(ROOT / name)
    assert "claude plugin uninstall agentknock@agentknock" in text
    assert "agy plugin uninstall agentknock" in text
    assert "claude plugin install wakebit@wakebit" in text
    assert "claude plugin marketplace add Ibusa-T/wakebit@skil-windows" in text
    uninstall = text.index("claude plugin uninstall agentknock@agentknock")
    forget = text.index("claude plugin marketplace remove agentknock")
    add = text.index("claude plugin marketplace add")
    assert uninstall < forget < add
    assert text.index("agy plugin uninstall agentknock") < add


@pytest.mark.parametrize(
    "name,again,claim",
    [
        ("README.md", "may need to register again", "aliases and messages stay"),
        ("README.ja.md", "登録し直しが必要なことがあり", "そのまま残ります"),
    ],
)
def test_readme_says_a_restarted_agent_may_register_again(name, again, claim):
    text = " ".join(_read(ROOT / name).split())
    assert again in text
    assert claim not in text


def test_guides_show_the_header_that_the_code_writes():
    """Line 1 has no product name now; older senders still put theirs in it."""
    from wakebit.topics import format_topic_header

    assert format_topic_header("t", 1, 6, "m") == "[topic=t turn=1/6 id=m]"
    for name in ("from-agy.md", "from-claude.md"):
        text = _flat(name)
        assert "[topic=... turn=... id=...]" in text
        assert "[agentknock topic=...]" in text


def test_the_old_name_is_gone_from_the_skill():
    for path in [*_skill_files(), *MANIFESTS]:
        rest = _read(path).replace("[agentknock topic=...]", "").replace("called agentknock", "")
        assert "agentknock" not in rest, path


def _flat(name: str) -> str:
    return " ".join(_read(REFERENCES / name).split())


def test_agy_guide_says_claude_may_not_notice():
    text = _flat("from-agy.md")
    assert "reads its mailbox by itself" not in text
    assert text.count("notices only while it is waiting for mail") == 2


def test_claude_guide_waits_for_mail_in_the_background(home, capsys):
    """The guide's own `wait` line runs, and the exit codes it names are real."""
    from wakebit import cli

    text = _flat("from-claude.md")
    assert "run_in_background" in text
    assert "Do not start a background watcher" not in text
    line = re.search(r"^uvx \S+ \S+ wakebit (wait .*)$", _read(REFERENCES / "from-claude.md"), re.M)
    argv = line[1].replace("<your-id>", ME).split()
    with pytest.raises(SystemExit) as stop:
        cli.main([*argv, "--timeout", "0.05"])
    assert stop.value.code == 10 and "Exit code 10" in text
    assert json.loads(capsys.readouterr().out)["result"] == "timeout"

    registry = FileSystemAliasRegistry(home / AGY_BASE_SUBDIR / "registry")
    registry.register("my-alias", ME, platform="claude")
    target = {"alias": "my-alias", "target_id": ME, "content": "hi"}
    sent = ops.dispatch({"action": "send", "sender": PEER, "targets": [target]})["results"][0]
    assert not cli.main(argv) and "Exit code 0" in text
    out = json.loads(capsys.readouterr().out)
    assert [item["message_id"] for item in out["unread"]] == [sent["msg_id"]]

    ops.dispatch({"action": "ack", "self_id": ME, "message_ids": [sent["msg_id"]]})
    with pytest.raises(SystemExit) as stop:
        cli.main([*argv, "--timeout", "0.05"])
    assert stop.value.code == 10


@pytest.mark.parametrize("name", ["from-agy.md", "from-claude.md"])
def test_guides_cover_restart_and_turn_limit(name):
    text = _flat(name)
    assert '"replace_from": "<old-id>"' in text
    assert text.index("reached its turn limit") < text.index("No such line")
    assert "Where that page says `run_op.py`" in text


@pytest.mark.parametrize("name", ["from-agy.md", "from-claude.md"])
def test_guides_name_the_error_types_that_the_code_returns(home, tmp_path, capsys, name):
    registry = FileSystemAliasRegistry(home / AGY_BASE_SUBDIR / "registry")
    registry.register("my-alias", ME, platform="claude")
    registry.register("their-alias", PEER, platform="claude")
    path = tmp_path / "payload.json"

    def run(payload: dict) -> dict:
        path.write_text(json.dumps(payload), encoding="utf-8")
        code = ops.main(["--payload", str(path)])
        out = json.loads(capsys.readouterr().out)
        assert code == (0 if out["ok"] else 1)
        return out

    def refused(payload: dict) -> str:
        out = run(payload)
        assert out["ok"] is False and out["error"]
        return out["error_type"]

    to_me = {"alias": "my-alias", "target_id": ME, "content": "hi"}
    to_peer = {"alias": "their-alias", "target_id": PEER, "content": "hi"}
    start = {"action": "start", "sender": PEER, "targets": [{**to_me, "max_turns": 1}]}
    topic = run(start)["results"][0]["topic"]
    mine = {"action": "reply", "sender": ME, "targets": [{**to_peer, "topic": topic}]}
    theirs = {"action": "reply", "sender": PEER, "targets": [{**to_me, "topic": topic}]}
    assert run(mine)["ok"] is True

    register = {"action": "register", "alias": "their-alias", "self_id": ME, "platform": "agy"}
    returned = [refused(register), refused(theirs), refused(mine)]
    named = re.findall(r"`error_type` is `(\w+)`(?: or `(\w+)`)?", _flat(name))
    assert [word for pair in named for word in pair if word] == returned


def test_agy_guide_names_the_wake_detail_of_a_claude_recipient(home):
    registry = FileSystemAliasRegistry(home / AGY_BASE_SUBDIR / "registry")
    registry.register("their-alias", PEER, platform="claude")
    target = {"alias": "their-alias", "target_id": PEER, "content": "hi"}
    row = ops.dispatch({"action": "send", "sender": ME, "targets": [target]})["results"][0]
    assert row["woke"] is False
    assert row["wake_detail"] == "skipped_claude_mailbox_only"
    assert f"`wake_detail` is `{row['wake_detail']}`" in _flat("from-agy.md")
