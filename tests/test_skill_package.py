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
    assert len(files) == 4
    return files


def _commands(text: str) -> list[str]:
    """What follows `wakebit ` in each command shown, in a code block or in backticks."""
    code = re.findall(r"^```\n(.*?)^```", text, re.S | re.M) + re.findall(r"`([^`\n]+)`", text)
    return re.findall(r"^(?:uvx --from wakebit==\S+ )?wakebit (\S.*)$", "\n".join(code), re.M)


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
    assert links == {"references/from-agy.md", "references/from-claude.md", "references/watch.md"}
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
        used |= {line.split()[0] for line in _commands(_read(path))} - {"...", "--version"}
    assert used >= {"op", "wait"}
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


@pytest.mark.parametrize("guide", ["from-agy.md", "from-claude.md", "watch.md"])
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
    assert "claude plugin marketplace add Ibusa-T/wakebit@skill" in text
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
    line = re.search(r"^wakebit (wait .*)$", _read(REFERENCES / "from-claude.md"), re.M)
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


# --- `wait` as agy runs it (watch.md, "Keep watch for mail") ---

needs_wait_notice = pytest.mark.skipif(
    sys.platform not in ("win32", "linux"),
    reason="the notice that `--announce` leaves exists on Windows and Linux only",
)


def _agy_wait_argv() -> list[str]:
    """The arguments of the one `wait` line in the watch guide, as written there."""
    lines = re.findall(r"^wakebit (wait .*)$", _read(REFERENCES / "watch.md"), re.M)
    assert len(lines) == 1
    return lines[0].replace("<your-id>", ME).split()


def _run_wait(argv: list[str], capsys) -> tuple[int, str]:
    from wakebit import cli

    try:
        code = cli.main(argv) or 0
    except SystemExit as stop:
        code = stop.code
    return code, capsys.readouterr().out


@pytest.fixture
def agy_me(home, monkeypatch) -> Path:
    """`ME` is a live agy that must never be woken; returns its `.system_generated`."""
    monkeypatch.setattr(ops.FileLockLivenessProbe, "is_alive", lambda self, tid: True)
    for adapter in (ops.AgyDeliveryAdapter, ops.AgyTmuxDeliveryAdapter):
        monkeypatch.setattr(adapter, "wake", lambda self, tid: pytest.fail("must not be woken"))
    registry = FileSystemAliasRegistry(home / AGY_BASE_SUBDIR / "registry")
    registry.register("my-alias", ME, platform="agy")
    folder = home / AGY_BASE_SUBDIR / "brain" / ME / ".system_generated"
    folder.mkdir(parents=True)
    return folder


def _post_to_me(action: str, **extra) -> dict:
    target = {"alias": "my-alias", "target_id": ME, "content": "SENDER-WORDS", **extra}
    out = ops.dispatch({"action": action, "sender": PEER, "targets": [target]})
    assert out["ok"] is True, out
    return out["results"][0]


def test_agy_guide_watches_for_mail_as_it_says(home, agy_me, capsys):
    """Follow the watch guide: nothing, mail, read, `ack`, start again."""
    from wakebit.core.wait import DEFAULT_WAIT_TIMEOUT_SEC

    text = _flat("watch.md")
    argv = _agy_wait_argv()
    short = [*argv, "--timeout", "0.05"]

    code, out = _run_wait(short, capsys)
    assert code == 10 and "Exit code 10: nothing in 25 minutes" in text
    assert json.loads(out)["result"] == "timeout"
    assert DEFAULT_WAIT_TIMEOUT_SEC == 25 * 60

    sent = _post_to_me("start", wake=False)
    code, out = _run_wait(argv, capsys)
    assert code == 0 and "Exit code 0: mail" in text
    assert json.loads(out)["unread"] == [{"message_id": sent["msg_id"], "turn": sent["turn"]}]

    # The same mail without `--signal-only` does show what the sender chose.
    _, plain = _run_wait(["wait", "--target", ME], capsys)
    item = json.loads(plain)["unread"][0]
    assert item["topic"] == sent["topic"]
    for words in (item["sender"], item["title"], '"topic"', "SENDER-WORDS"):
        assert words not in out

    path = re.search(r"`~/(\S+/<message-id>\.json)`", text)[1]
    path = path.replace("<your-id>", ME).replace("<message-id>", sent["msg_id"])
    message = json.loads(_read(home / path))
    assert message["sender"] == PEER and "SENDER-WORDS" in message["content"]

    # Without the `ack` it ends at once again; after it, there is nothing to report.
    assert _run_wait(short, capsys)[0] == 0
    [ack] = [example for example in _examples("watch.md") if example["action"] == "ack"]
    ack = json.loads(
        json.dumps(ack).replace("<your-id>", ME).replace("<message-id>", sent["msg_id"])
    )
    for _ in range(2):  # the second one is for a message that is already read
        assert ops.dispatch(ack)["ok"] is True
        assert _run_wait(short, capsys)[0] == 10


def test_agy_guide_names_the_failure_of_wait(agy_me, capsys):
    code, out = _run_wait([*_agy_wait_argv(), "--timeout", "99999"], capsys)
    assert code == 2 and "Exit code 1 or 2: it failed. Tell your user the `message`" in _flat(
        "watch.md"
    )
    assert json.loads(out)["message"]


@needs_wait_notice
def test_senders_do_not_wake_an_agy_that_keeps_watch(agy_me, monkeypatch, capsys):
    """Mail sent while the guide's own `wait` runs gives the detail both guides name."""
    from wakebit import cli

    real_wait = cli.wait_for_unread
    rows, notices = [], []

    def wait_and_get_mail(target, **options):
        from wakebit.core.waitnotice import check_wait_notice, notice_path

        brain = options["brain_dir"]
        notices.append(notice_path(target, brain_dir=brain))
        assert notices[0].is_file()
        assert check_wait_notice(target, brain_dir=brain) == {"active": True, "reason": "ok"}
        rows.extend([_post_to_me("send"), _post_to_me("start")])
        return real_wait(target, **options)

    monkeypatch.setattr(cli, "wait_for_unread", wait_and_get_mail)
    code, out = _run_wait(_agy_wait_argv(), capsys)
    assert code == 0
    assert [(row["woke"], row["wake_detail"]) for row in rows] == [
        (False, "skipped_wait_active")
    ] * 2
    assert {item["message_id"] for item in json.loads(out)["unread"]} == {
        row["msg_id"] for row in rows
    }
    assert not notices[0].exists()
    for name in ("from-agy.md", "from-claude.md"):
        assert "`skipped_wait_active`" in _flat(name)


@needs_wait_notice
def test_senders_do_not_wake_an_agy_that_has_read_the_message(agy_me, monkeypatch, capsys):
    """An old notice is left behind and the message is read before the sender would wake."""
    from wakebit import cli

    real_wait, real_state = cli.wait_for_unread, ops.read_peer_state
    left = {}

    def wait_and_keep_notice(target, **options):
        from wakebit.core.waitnotice import notice_path

        left["path"] = notice_path(target, brain_dir=options["brain_dir"])
        left["notice"] = json.loads(_read(left["path"]))
        return real_wait(target, **options)

    monkeypatch.setattr(cli, "wait_for_unread", wait_and_keep_notice)
    code, _ = _run_wait([*_agy_wait_argv(), "--timeout", "0.05"], capsys)
    assert code == 10
    old = {"started_at": "2020-01-01T00:00:00Z", "expires_at": "2020-01-01T00:25:00Z"}
    left["path"].write_text(json.dumps({**left["notice"], **old}), encoding="utf-8")

    def read_first(alias, **options):
        # Runs after the message is posted and before the sender decides to wake.
        unread = [path.name for path in (agy_me / "messages" / "undelivered").iterdir()]
        assert len(unread) == 1
        ops.dispatch({"action": "ack", "self_id": ME, "message_ids": unread})
        return real_state(alias, **options)

    monkeypatch.setattr(ops, "read_peer_state", read_first)
    for action in ("send", "start"):
        row = _post_to_me(action)
        assert (row["woke"], row["wake_detail"]) == (False, "skipped_already_read")
    for name in ("from-agy.md", "from-claude.md"):
        assert "`skipped_already_read`" in _flat(name)


# --- Which command to run (SKILL.md, "The one command") ---


def test_skill_says_how_to_choose_the_command(capsys):
    from wakebit import cli

    text = " ".join(_read(SKILL_DIR / "SKILL.md").split())
    version = re.search(r'^version = "([^"]+)"', _read(ROOT / "pyproject.toml"), re.M)[1]
    assert "Run `wakebit --version` once first" in text
    with pytest.raises(SystemExit) as stop:
        cli.main(["--version"])
    assert stop.value.code == 0
    assert capsys.readouterr().out == f"wakebit {version}\n"

    cases = [
        # The oldest version that fits the guides: `--version` came with it.
        "`0.9.0` or later: use `wakebit ...` for everything, never `uvx`",
        "Permission refused: tell your user. Do not switch to `uvx`",
        f"Command not found: put `uvx --from wakebit=={version}` in front",
        "Stop here, run no other `wakebit` command, and ask your user to update it the way they "
        "installed it, such as `uv tool upgrade wakebit`",
    ]
    assert [text.count(case) for case in cases] == [1] * 4
    assert "`CLAUDE.md` or `AGENTS.md`" in text


@pytest.mark.parametrize("name", ["from-agy.md", "from-claude.md", "watch.md"])
def test_guides_show_the_plain_command_and_point_to_the_choice(name):
    text = _read(REFERENCES / name)
    assert "wakebit==" not in text
    assert _commands(text)
    assert "SKILL.md" in text


def test_claude_guide_says_how_to_handle_files_without_being_refused():
    text = _flat("from-claude.md")
    assert "scratch folder" not in text
    for words in ("with Write", "inside your working folder", "Do not commit it", "with Read"):
        assert words in text
    assert "one command at a time" in text and "heredoc" in text


# --- Start watching automatically (watch.md) ---


def _instructions_blocks(text: str) -> list[str]:
    """The ```markdown blocks for `AGENTS.md`, without the indent they have in a list."""
    found = re.findall(r"^( *)```markdown\n(.*?)^\1```", text, re.S | re.M)
    blocks = [re.sub(f"^{indent}", "", block, flags=re.M) for indent, block in found]
    return [block for block in blocks if "ANTIGRAVITY_CONVERSATION_ID" in block]


def test_watch_guide_has_the_same_instructions_as_the_readmes():
    readmes = [_instructions_blocks(_read(ROOT / name)) for name in ("README.md", "README.ja.md")]
    assert [len(blocks) for blocks in readmes] == [1, 1]
    assert _instructions_blocks(_read(REFERENCES / "watch.md")) == readmes[0] + readmes[1]


@pytest.mark.parametrize("index", [0, 1])
def test_wait_line_of_the_instructions_runs(agy_me, monkeypatch, capsys, index):
    from wakebit import cli

    real_wait, timeouts = cli.wait_for_unread, []

    def short_wait(target, **options):
        timeouts.append(options["timeout_sec"])
        return real_wait(target, **{**options, "timeout_sec": 0.05})

    monkeypatch.setattr(cli, "wait_for_unread", short_wait)
    block = _instructions_blocks(_read(REFERENCES / "watch.md"))[index]
    [line] = re.findall(r"wakebit (wait --.*)<[^<>]*ANTIGRAVITY_CONVERSATION_ID[^<>]*>$", block, re.M)
    code, out = _run_wait([*line.split(), ME], capsys)
    assert code == 10 and json.loads(out)["result"] == "timeout"
    assert timeouts == [7200]


def test_watch_guide_starts_and_changes_nothing_by_itself():
    text = _flat("watch.md")
    assert "Installing the skill starts nothing" in text
    assert "only when your user asks" in text
    assert "Never change permission settings yourself" in text
    assert "`command(wakebit)`" in text


# --- The language of the wake text ---


@pytest.mark.parametrize("name", ["from-agy.md", "from-claude.md"])
def test_wake_locale_of_the_guides_gives_the_japanese_nudge(home, agy_me, monkeypatch, name):
    from wakebit.adapters import agy

    for variable in ("CONINJECT_WAKE_LOCALE", "CONINJECT_OUTPUT_LOCALE", "CONINJECT_LOCALE"):
        monkeypatch.delenv(variable, raising=False)
    nudges = []

    def wake(adapter, target_id):
        nudges.append(
            agy.resolve_wake_prompt(
                wake_locale=adapter.wake_locale, output_locale=adapter.output_locale
            )
        )
        return True

    monkeypatch.setattr(ops, "create_agy_adapter", lambda **options: ops.AgyDeliveryAdapter(**options))
    monkeypatch.setattr(ops.AgyDeliveryAdapter, "wake", wake)
    [shown] = set(re.findall(r'`("wake_locale": "\w+")`', _flat(name)))
    added = json.loads("{" + shown + "}")

    target = {"alias": "my-alias", "target_id": ME, "content": "hi"}
    registry = FileSystemAliasRegistry(home / AGY_BASE_SUBDIR / "registry")
    registry.register("their-alias", PEER, platform="claude")
    for extra in ({}, added):
        opened = ops.dispatch(
            {
                "action": "start",
                "sender": ME,
                "targets": [{"alias": "their-alias", "target_id": PEER, "content": "hi"}],
            }
        )["results"][0]
        for action, more in (("send", {}), ("start", {}), ("reply", {"topic": opened["topic"]})):
            payload = {"action": action, "sender": PEER, "targets": [{**target, **more}], **extra}
            assert ops.dispatch(payload)["results"][0]["woke"] is True
    assert nudges == [agy.WAKE_NUDGE_CATALOG["en"]] * 3 + [agy.WAKE_NUDGE_CATALOG["ja"]] * 3


# --- Linux ---


def test_guides_name_the_linux_wake_reasons_that_the_code_returns(monkeypatch):
    from wakebit.adapters import agy_tmux

    pid = 4242
    monkeypatch.setattr(agy_tmux._linux_proc, "find_lock_holder", lambda path: ((pid, 1), "ok"))
    monkeypatch.setattr(agy_tmux, "_sockets_to_search", lambda deadline: ["wakebit-test"])
    screens = {"no_pane": "", "unmarked_pane": f"%0 {pid}  \n"}

    def reason() -> str:
        adapter = agy_tmux.AgyTmuxDeliveryAdapter()
        assert adapter.wake(ME) is False
        return adapter.last_wake_detail["reason"]

    monkeypatch.setattr(agy_tmux.shutil, "which", lambda name: "/usr/bin/tmux")
    for expected, out in screens.items():
        monkeypatch.setattr(agy_tmux, "_tmux", lambda *args, **options: out)
        assert reason() == expected
    monkeypatch.setattr(agy_tmux.shutil, "which", lambda name: None)
    assert reason() == "tmux_unavailable"

    for name in ("from-agy.md", "from-claude.md"):
        text = _flat(name)
        assert "`reason` in `wake_detail` is `no_pane` or `unmarked_pane`" in text
        # The code gives these reasons in rarer cases too, so the guides must not be certain.
        assert "was probably not started with `wakebit launch agy`" in text
        assert "`tmux_unavailable` usually means that tmux is missing" in text
        assert "Never install tmux or restart an agent yourself" in text


def test_launch_command_of_the_guides_is_accepted(monkeypatch):
    from wakebit import cli

    started = []
    monkeypatch.setattr(cli, "launch_agy", lambda args: started.append(args) or 0)
    for path in (SKILL_DIR / "SKILL.md", REFERENCES / "from-agy.md", REFERENCES / "from-claude.md"):
        shown = {line for line in _commands(_read(path)) if line.startswith("launch")}
        assert shown == {"launch agy"}, path
        assert not cli.main(shown.pop().split())
    assert started == [[], [], []]


def test_skill_says_where_it_works():
    from wakebit.adapters.agy_tmux import WAIT_NOTICE_MIN_AGY_VERSION

    oldest = ".".join(map(str, WAIT_NOTICE_MIN_AGY_VERSION))
    skill = " ".join(_read(SKILL_DIR / "SKILL.md").split())
    for text in (skill, _flat("watch.md")):
        assert "Windows only" not in text
        assert "Alpine Linux" in text and f"agy {oldest} or later" in text
    assert "It works on Windows and Linux" in skill
    assert "On macOS" in skill


@pytest.mark.parametrize(
    "name,link",
    [("README.md", "(#on-linux)"), ("README.ja.md", "(#linux-で使うとき)")],
)
def test_readme_uses_the_skill_branch(name, link):
    text = _read(ROOT / name)
    assert re.findall(r"marketplace add Ibusa-T/wakebit@(\S+)", text) == ["skill"]
    assert re.findall(r"git clone -b (\S+) https://github.com/Ibusa-T/wakebit", text) == ["skill"]
    assert set(re.findall(r"github\.com/Ibusa-T/wakebit/tree/([\w./-]+)", text)) == {"skill"}
    # People who installed from the old branch name are told how to switch.
    assert text.count("`skil-windows`") == 1
    assert "`claude plugin marketplace remove wakebit`" in text
    section = re.split(r"^## ", text, flags=re.M)[1]
    assert link in section and "Windows only" not in section
