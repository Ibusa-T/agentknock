"""
S1: P1 / P2 防御の専用テストと、R2 推移閉包検査器 (assert_send_closure_cannot_reach) の否定テスト。

- P1: content が str でない / 空白のみ -> ValueError (AgentKnock.send と Mailbox.post の入口)。
- P2: core 層の「安全な単一パス識別子検証＋境界検査」。UUID 厳格一致は core に入れない
  （非 UUID の "target-123" 等が正規仕様）。brain / presence / registry 外への脱出を封鎖する。
- 検査器の否定テスト: 一時パッケージに違反を仕込み、検査が確実に落ちること（空振りしないこと）。
"""
import json
import textwrap
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentknock import AgentKnock
from agentknock.core.mailbox import Mailbox
from agentknock.core.pathsafe import ensure_within_root, is_safe_path_id
from agentknock.core.probe import AlwaysAliveProbe, FileLockLivenessProbe
from agentknock.core.registry import FileSystemAliasRegistry
from agentknock.testing import (
    assert_send_closure_cannot_reach,
    assert_send_cannot_reach,
)

_UNSAFE_IDS = [
    "../evil",
    "..",
    ".",
    "a/b",
    "a\\b",
    "a b",
    "a\x00b",
    "a\nb",
    "",
    "x" * 129,
    "..\\..\\evil",
    "C:evil",
    "ok\n",  # `$` 末尾改行すり抜けの回帰
]


def _client(tmp_path):
    mailbox = Mailbox(root_dir=tmp_path / "brain")
    registry = FileSystemAliasRegistry(registry_dir=tmp_path / "registry")
    return AgentKnock(mailbox=mailbox, registry=registry, probe=AlwaysAliveProbe()), mailbox, registry


# ---------------------------------------------------------------------------
# P1: 空 / 空白のみ / 非 str の content
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["", "   ", "\n\t ", None, 123, b"bytes", ["x"]])
def test_p1_agentknock_send_rejects_bad_content(tmp_path, bad):
    client, mailbox, registry = _client(tmp_path)
    client.register_self("peer-a", str(uuid.uuid4()))
    with pytest.raises(ValueError):
        client.send("peer-a", bad, sender="orchestrator")  # type: ignore[arg-type]
    assert not (tmp_path / "brain").exists() or not any((tmp_path / "brain").rglob("*.json"))


@pytest.mark.parametrize("bad", ["", "   ", "\n\t ", None, 123])
def test_p1_mailbox_post_rejects_bad_content(tmp_path, bad):
    mailbox = Mailbox(root_dir=tmp_path / "brain")
    with pytest.raises(ValueError):
        mailbox.post(str(uuid.uuid4()), bad, sender="orchestrator")  # type: ignore[arg-type]
    assert not (tmp_path / "brain").exists() or not any((tmp_path / "brain").rglob("*"))


def test_p1_valid_content_still_accepted(tmp_path):
    """正常系の挙動は変えない（先頭/末尾に空白があっても本文があれば通る）。"""
    client, mailbox, _ = _client(tmp_path)
    cid = str(uuid.uuid4())
    client.register_self("peer-a", cid)
    mid = client.send("peer-a", "  hello  ", sender="orchestrator")
    data = mailbox.read_message(cid, mid)
    assert data is not None and data["content"] == "  hello  "


# ---------------------------------------------------------------------------
# P2: 安全な単一パス識別子 + 境界検査
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", _UNSAFE_IDS)
def test_p2_is_safe_path_id_rejects_unsafe(bad):
    assert is_safe_path_id(bad) is False


@pytest.mark.parametrize("good", ["target-123", "claude", str(uuid.uuid4()), "A_b-9", "x" * 128])
def test_p2_is_safe_path_id_accepts_non_uuid_and_uuid(good):
    """core 層は UUID 厳格一致を要求しない（"target-123" 等は正規仕様）。"""
    assert is_safe_path_id(good) is True


def test_p2_ensure_within_root_blocks_escape(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    ensure_within_root(root, root / "a" / "b")  # 配下は OK
    with pytest.raises(ValueError):
        ensure_within_root(root, root / ".." / "outside")
    with pytest.raises(ValueError):
        ensure_within_root(root, tmp_path / "other")


@pytest.mark.parametrize("bad", _UNSAFE_IDS)
def test_p2_mailbox_rejects_unsafe_recipient_and_writes_nothing(tmp_path, bad):
    mailbox = Mailbox(root_dir=tmp_path / "brain")
    with pytest.raises(ValueError):
        mailbox.get_messages_dir(bad)
    with pytest.raises(ValueError):
        mailbox.post(bad, "hello", sender="orchestrator")
    with pytest.raises(ValueError):
        mailbox.read_message(bad, str(uuid.uuid4()))
    # brain の外にも中にも何も書かれていない
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []


@pytest.mark.parametrize("bad", [b for b in _UNSAFE_IDS if b])
def test_p2_mailbox_read_message_rejects_unsafe_message_id(tmp_path, bad):
    mailbox = Mailbox(root_dir=tmp_path / "brain")
    with pytest.raises(ValueError):
        mailbox.read_message(str(uuid.uuid4()), bad)


def test_p2_traversal_recipient_cannot_write_outside_brain(tmp_path):
    """brain の兄弟ディレクトリへ `../` で書き込めないこと（元の指摘の再現）。"""
    mailbox = Mailbox(root_dir=tmp_path / "brain")
    with pytest.raises(ValueError):
        mailbox.post("../escaped", "hello", sender="orchestrator")
    assert not (tmp_path / "escaped").exists()


def test_p2_validate_marker_returns_none_for_unsafe_marker_name(tmp_path):
    """watcher は None を validation_failed として隔離する（例外でスレッドを落とさない）。"""
    mailbox = Mailbox(root_dir=tmp_path / "brain")
    und = tmp_path / "brain" / "r1" / ".system_generated" / "messages" / "undelivered"
    und.mkdir(parents=True)
    bad_marker = und / "bad name"
    bad_marker.touch()
    assert mailbox.validate_marker(bad_marker) is None


def test_p2_registry_register_rejects_unsafe_target_id(tmp_path):
    registry = FileSystemAliasRegistry(registry_dir=tmp_path / "registry")
    for bad in ["../evil", "a/b", "a\\b", "", "   ", "x" * 129]:
        with pytest.raises(ValueError):
            registry.register("peer-a", bad)
    assert not list((tmp_path / "registry").glob("*.json")) if (tmp_path / "registry").exists() else True


def test_p2_registry_accepts_non_uuid_target_id(tmp_path):
    registry = FileSystemAliasRegistry(registry_dir=tmp_path / "registry")
    registry.register("peer-a", "target-123")
    assert registry.resolve("peer-a") == "target-123"


def test_p2_registry_load_entry_ignores_unsafe_conversation_id(tmp_path):
    """台帳 JSON を直接書き換えられても（信頼境界の内側）、不正な識別子は無視される。"""
    reg_dir = tmp_path / "registry"
    reg_dir.mkdir()
    expiry = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    (reg_dir / "evil-peer.json").write_text(
        json.dumps(
            {
                "alias": "evil-peer",
                "conversation_id": "../../outside",
                "role": "x",
                "capabilities": {},
                "ttl": expiry,
            }
        ),
        encoding="utf-8",
    )
    registry = FileSystemAliasRegistry(registry_dir=reg_dir)
    assert registry.resolve("evil-peer") is None
    assert registry.list_active() == []


def test_p2_end_to_end_send_to_poisoned_registry_entry_fails_closed(tmp_path):
    reg_dir = tmp_path / "registry"
    reg_dir.mkdir()
    expiry = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    (reg_dir / "evil-peer.json").write_text(
        json.dumps(
            {
                "alias": "evil-peer",
                "conversation_id": "../escaped",
                "role": "x",
                "capabilities": {},
                "ttl": expiry,
            }
        ),
        encoding="utf-8",
    )
    client = AgentKnock(
        mailbox=Mailbox(root_dir=tmp_path / "brain"),
        registry=FileSystemAliasRegistry(registry_dir=reg_dir),
        probe=AlwaysAliveProbe(),
    )
    with pytest.raises(LookupError):
        client.send("evil-peer", "hello", sender="orchestrator")
    assert not (tmp_path / "escaped").exists()


def test_p2_probe_unsafe_id_is_not_alive_even_if_file_exists_outside(tmp_path):
    presence = tmp_path / "presence"
    presence.mkdir()
    (tmp_path / "outside.lock").write_text("x", encoding="utf-8")
    probe = FileLockLivenessProbe(presence_dir=presence)
    assert probe.is_alive("../outside") is False
    assert probe.is_alive("a/b") is False
    (presence / "target-123.lock").write_text("x", encoding="utf-8")
    assert probe.is_alive("target-123") is True


# ---------------------------------------------------------------------------
# 検査器 (assert_send_closure_cannot_reach) の否定テスト: 違反を確実に検出する
# ---------------------------------------------------------------------------

def _make_pkg(tmp_path: Path, files: dict[str, str]) -> Path:
    root = tmp_path / "pkgroot"
    for rel, body in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(body), encoding="utf-8")
    return root


_CLEAN = {
    "agentknock/__init__.py": """
        from agentknock.core.box import Box

        class Client:
            def send(self, x):
                return Box().post(x)

        _c = Client()

        def send(x):
            return _c.send(x)
    """,
    "agentknock/core/__init__.py": "",
    "agentknock/core/box.py": """
        class Box:
            def post(self, x):
                return x
    """,
}


def _check(root: Path, **kw):
    return assert_send_closure_cannot_reach(
        root / "agentknock" / "__init__.py",
        "send",
        package_root=root,
        extra_roots=(("send", "Client"), ("post", "Box")),
        **kw,
    )


def test_checker_passes_clean_package(tmp_path):
    root = _make_pkg(tmp_path, _CLEAN)
    closure = _check(root)
    assert {"agentknock", "agentknock.core.box"} <= closure


def test_checker_shallow_delegate_would_miss_but_closure_catches_method_violation(tmp_path):
    """薄い委譲 send は浅い検査をすり抜けるが、クラス内メソッドの違反は閉包検査で検出される。"""
    files = dict(_CLEAN)
    files["agentknock/__init__.py"] = """
        from agentknock.core.box import Box

        class Client:
            def send(self, x):
                import _win_console
                return _win_console.inject(x)

        _c = Client()

        def send(x):
            return _c.send(x)
    """
    root = _make_pkg(tmp_path, files)
    # 旧来の浅い検査は（委譲ラッパーしか見ないため）空振りで通ってしまう
    assert_send_cannot_reach(root / "agentknock" / "__init__.py", "send")
    with pytest.raises(AssertionError):
        assert_send_closure_cannot_reach(
            root / "agentknock" / "__init__.py", "send", package_root=root
        )
    with pytest.raises(AssertionError):
        assert_send_cannot_reach(
            root / "agentknock" / "__init__.py", "send", entry_class="Client"
        )


def test_checker_detects_violation_in_transitively_imported_module_function(tmp_path):
    files = dict(_CLEAN)
    files["agentknock/core/box.py"] = """
        class Box:
            def post(self, x):
                return AttachConsole(x)
    """
    root = _make_pkg(tmp_path, files)
    with pytest.raises(AssertionError, match="AttachConsole"):
        _check(root)


def test_checker_detects_forbidden_module_level_import_in_closure_module(tmp_path):
    files = dict(_CLEAN)
    files["agentknock/core/box.py"] = """
        import agentknock._adapter

        class Box:
            def post(self, x):
                return x
    """
    root = _make_pkg(tmp_path, files)
    with pytest.raises(AssertionError, match="_adapter"):
        _check(root)


@pytest.mark.parametrize(
    "snippet",
    [
        "importlib.import_module('x')",
        "__import__('x')",
        "import_module('x')",
    ],
)
def test_checker_detects_dynamic_import(tmp_path, snippet):
    files = dict(_CLEAN)
    files["agentknock/core/box.py"] = f"""
        import importlib
        from importlib import import_module

        class Box:
            def post(self, x):
                return {snippet}
    """
    root = _make_pkg(tmp_path, files)
    with pytest.raises(AssertionError):
        _check(root)


def test_checker_detects_conin_string_literal(tmp_path):
    files = dict(_CLEAN)
    files["agentknock/core/box.py"] = """
        class Box:
            def post(self, x):
                return open("\\\\\\\\.\\\\CONIN$", "w")
    """
    root = _make_pkg(tmp_path, files)
    with pytest.raises(AssertionError, match="CONIN"):
        _check(root)


def test_checker_ignores_forbidden_words_only_in_docstrings(tmp_path):
    files = dict(_CLEAN)
    files["agentknock/core/box.py"] = '''
        """docstring mentions CONIN$ and _win_console but never executes them."""

        class Box:
            def post(self, x):
                """does not touch CONIN$"""
                return x
    '''
    root = _make_pkg(tmp_path, files)
    _check(root)


def test_checker_reaches_through_name_matched_calls_only(tmp_path):
    """send から呼ばれない関数の違反は対象外（過検出しない）が、呼ばれれば検出する。"""
    files = dict(_CLEAN)
    files["agentknock/core/box.py"] = """
        class Box:
            def post(self, x):
                return x

            def wake(self, x):
                return AttachConsole(x)
    """
    root = _make_pkg(tmp_path, files)
    _check(root)  # wake は send から到達しない -> OK

    files["agentknock/core/box.py"] = """
        class Box:
            def post(self, x):
                return self.helper(x)

            def helper(self, x):
                return AttachConsole(x)
    """
    root2 = _make_pkg(tmp_path / "second", files)
    with pytest.raises(AssertionError, match="AttachConsole"):
        _check(root2)


# ---------------------------------------------------------------------------
# run_op.py send: 成功系の入出力は不変、不正入力は既存の ok:false + error_type 経路
# ---------------------------------------------------------------------------

class _NoWakeAdapter:
    """run_op の AgyDeliveryAdapter 差し替え（実コンソールへ触れない）。"""

    def __init__(self, **kwargs):
        self.last_wake_detail = {"reason": "ok", "win32_error": 0}

    def wake(self, target_id):
        return True


@pytest.fixture
def short_home(monkeypatch):
    """Windows MAX_PATH 回避のため短いパスを home に差し替える。"""
    import shutil
    import tempfile

    home = Path(tempfile.mkdtemp(prefix="s1"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    (home / ".gemini" / "antigravity-cli" / "presence").mkdir(parents=True)
    yield home
    shutil.rmtree(home, ignore_errors=True)


def _run_op_send(run_op, tmp_path, capsys, targets):
    payload_file = tmp_path / "payload.json"
    payload_file.write_text(
        json.dumps({"action": "send", "sender": "orchestrator", "targets": targets}),
        encoding="utf-8",
    )
    rc = run_op.main(["--payload", str(payload_file)])
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    return rc, out


@pytest.fixture
def run_op_mod(monkeypatch):
    import importlib

    mod = importlib.import_module("run_op")
    monkeypatch.setattr(mod, "AgyDeliveryAdapter", _NoWakeAdapter)
    return mod


def _lock(home: Path, cid: str) -> None:
    (home / ".gemini" / "antigravity-cli" / "presence" / f"{cid}.lock").write_text("x")


def test_run_op_send_success_shape_unchanged(run_op_mod, short_home, tmp_path, capsys):
    cid = str(uuid.uuid4())
    _lock(short_home, cid)
    rc, out = _run_op_send(
        run_op_mod, tmp_path, capsys,
        [{"alias": "peer-a", "target_id": cid, "content": "hello"}],
    )
    assert rc == 0
    assert out["ok"] is True and out["action"] == "send"
    r = out["results"][0]
    assert set(r) == {"alias", "target_id", "msg_id", "woke", "wake_detail"}
    assert r["woke"] is True and r["alias"] == "peer-a" and r["target_id"] == cid


@pytest.mark.parametrize("bad_content", ["", "   ", "\n"])
def test_run_op_send_p1_empty_content_is_ok_false_valueerror(
    run_op_mod, short_home, tmp_path, capsys, bad_content
):
    cid = str(uuid.uuid4())
    _lock(short_home, cid)
    rc, out = _run_op_send(
        run_op_mod, tmp_path, capsys,
        [{"alias": "peer-a", "target_id": cid, "content": bad_content}],
    )
    assert rc == 1
    assert out["ok"] is False and out["error_type"] == "ValueError"


def test_run_op_send_p2_traversal_target_is_ok_false_valueerror(
    run_op_mod, short_home, tmp_path, capsys
):
    rc, out = _run_op_send(
        run_op_mod, tmp_path, capsys,
        [{"alias": "peer-a", "target_id": "../escaped", "content": "hello"}],
    )
    assert rc == 1
    assert out["ok"] is False and out["error_type"] == "ValueError"
    assert not (short_home / ".gemini" / "antigravity-cli" / "escaped").exists()
    assert not (short_home / ".gemini" / "escaped").exists()


# ---------------------------------------------------------------------------
# 変異確認で生き残りやすい箇所を直接固定するテスト（入口ガードの順序・境界検査・入れ子パス）
# ---------------------------------------------------------------------------

def _make_dir_link(link: Path, target: Path) -> None:
    """symlink、不可なら Windows ジャンクションで link -> target を作る。作れなければ skip。"""
    try:
        link.symlink_to(target, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    try:
        import _winapi  # type: ignore[import-not-found]

        _winapi.CreateJunction(str(target), str(link))
    except Exception:  # pragma: no cover - 環境依存
        pytest.skip("directory link/junction を作成できない環境")


def test_p1_entry_guard_precedes_recipient_resolution(tmp_path):
    """入口の P1 ガードは宛先解決より前: 未知 alias + 空 content でも ValueError（LookupError ではない）。"""
    client, _, _ = _client(tmp_path)
    with pytest.raises(ValueError):
        client.send("no-such-peer", "   ", sender="orchestrator")


def test_p2_boundary_check_blocks_link_escape_in_mailbox(tmp_path):
    """識別子が安全でも、リンクで root 外へ解決されるなら境界検査で拒否される。"""
    brain = tmp_path / "brain"
    brain.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    _make_dir_link(brain / "linkdir", outside)
    mailbox = Mailbox(root_dir=brain)
    with pytest.raises(ValueError):
        mailbox.post("linkdir", "hello", sender="orchestrator")
    assert list(outside.rglob("*")) == []


def test_p2_boundary_check_blocks_link_escape_in_probe(tmp_path):
    presence = tmp_path / "presence"
    presence.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "victim.lock").write_text("x", encoding="utf-8")
    # presence/victim.lock 自体が root 外を指すリンクでも、境界検査で not alive
    try:
        (presence / "victim.lock").symlink_to(outside / "victim.lock")
    except (OSError, NotImplementedError):
        pytest.skip("file symlink を作成できない環境")
    assert FileLockLivenessProbe(presence_dir=presence).is_alive("victim") is False


def test_p2_probe_rejects_nested_path_inside_presence(tmp_path):
    """presence 配下の入れ子パス (sub/x) は、安全な単一識別子でないので生存扱いにしない。"""
    presence = tmp_path / "presence"
    (presence / "sub").mkdir(parents=True)
    (presence / "sub" / "x.lock").write_text("x", encoding="utf-8")
    assert FileLockLivenessProbe(presence_dir=presence).is_alive("sub/x") is False


def test_p2_probe_boundary_check_blocks_escape_via_lock_extension(tmp_path):
    """lock_extension 経由で presence 外へ解決される構成でも、境界検査で not alive（symlink 不要の検証）。"""
    presence = tmp_path / "presence"
    (presence / "ok").mkdir(parents=True)  # `ok/../..` を resolve 可能にする
    (tmp_path / "outside.lock").write_text("x", encoding="utf-8")
    probe = FileLockLivenessProbe(presence_dir=presence, lock_extension="/../../outside.lock")
    assert probe.is_alive("ok") is False


def test_p2_validate_marker_rejects_unsafe_name_even_when_json_exists(tmp_path):
    """安全でない名前の marker は、対応する <name>.json が実在して正しい内容でも読み込まない。"""
    mailbox = Mailbox(root_dir=tmp_path / "brain")
    msgs = tmp_path / "brain" / "r1" / ".system_generated" / "messages"
    und = msgs / "undelivered"
    und.mkdir(parents=True)
    payload = {
        "id": "x",
        "recipient": "r1",
        "sender": "orchestrator",
        "priority": "MESSAGE_PRIORITY_HIGH",
        "timestamp": "2026-01-01T00:00:00.000000Z",
        "renderDetails": {"messageTitle": "t"},
        "content": "body",
    }
    (msgs / "weird name.json").write_text(json.dumps(payload), encoding="utf-8")
    marker = und / "weird name"
    marker.touch()
    assert mailbox.validate_marker(marker) is None
    # 対照: 安全な名前なら同じ内容が読める
    (msgs / "good-name.json").write_text(json.dumps(payload), encoding="utf-8")
    good = und / "good-name"
    good.touch()
    assert mailbox.validate_marker(good) is not None


def test_p2_read_message_boundary_check_blocks_file_link_escape(tmp_path):
    """<message_id>.json 自体が root 外を指すリンクなら read_message は ValueError（symlink 可能環境のみ）。"""
    brain = tmp_path / "brain"
    mailbox = Mailbox(root_dir=brain)
    cid = "r1"
    msgs = mailbox.get_messages_dir(cid)
    msgs.mkdir(parents=True)
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"content": "x"}), encoding="utf-8")
    try:
        (msgs / "mid1.json").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("file symlink を作成できない環境")
    with pytest.raises(ValueError):
        mailbox.read_message(cid, "mid1")
