# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for `run_op.py doctor` read-only diagnostics (v0.4)."""
from __future__ import annotations

import ast
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests._platform import uses_console_adapter
import run_op  # noqa: E402
from wakebit._contract import AGY_BASE_SUBDIR, REGISTRY_DIRNAME, UUID_REGEX  # noqa: E402
from wakebit.adapters import agy as agy_mod  # noqa: E402
from wakebit.core.registry import FileSystemAliasRegistry  # noqa: E402


_UUID_RE = re.compile(UUID_REGEX)


def _make_fake_env(tmp_path: Path) -> dict[str, Path]:
    fake_home = tmp_path / "secret_home_token_9x7"
    base = fake_home / AGY_BASE_SUBDIR
    brain = base / "brain"
    presence = base / "presence"
    registry = base / REGISTRY_DIRNAME
    states = base / run_op.STATES_DIRNAME
    for d in (base, brain, presence, registry, states):
        d.mkdir(parents=True, exist_ok=True)
    return {
        "home": fake_home,
        "base": base,
        "brain": brain,
        "presence": presence,
        "registry": registry,
        "states": states,
    }


def _seed_healthy_native(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_native = SimpleNamespace(
        _BACKEND="ctypes",
        find_process_by_lock_path=lambda *a, **k: None,
        inject_console_input_verified=lambda *a, **k: (True, "ok", 0),
    )
    monkeypatch.setattr(agy_mod, "_win_console", fake_native)


def _write_lock(presence_dir: Path, cid: str, payload: str = "pid=987654\n") -> Path:
    p = presence_dir / f"{cid}.lock"
    p.write_text(payload, encoding="utf-8")
    return p


def _snapshot_tree(root: Path) -> dict[str, tuple[bytes, int]]:
    snap: dict[str, tuple[bytes, int]] = {}
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root))
        st = p.stat()
        data = p.read_bytes() if p.is_file() else b"<DIR>"
        snap[rel] = (data, st.st_mtime_ns)
    return snap


# ---------------------------------------------------------------------------
# 1. Normal path & schema validation
# ---------------------------------------------------------------------------


def test_doctor_healthy_schema_and_cli_single_line_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = _make_fake_env(tmp_path)
    _seed_healthy_native(monkeypatch)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: env["home"]))
    monkeypatch.delenv(agy_mod.ENV_CONINJECT_LOCALE, raising=False)
    monkeypatch.delenv(agy_mod.ENV_CONINJECT_WAKE_LOCALE, raising=False)
    monkeypatch.delenv(agy_mod.ENV_CONINJECT_OUTPUT_LOCALE, raising=False)

    res = run_op.run_doctor({"action": "doctor"})
    assert res["ok"] is True
    assert res["action"] == "doctor"
    assert res["healthy"] is True
    assert res["problems"] == []

    # ISO-8601 UTC timestamp
    assert res["timestamp"].endswith("Z")
    parsed_ts = datetime.fromisoformat(res["timestamp"].replace("Z", "+00:00"))
    assert parsed_ts.tzinfo is not None

    assert res["native"] == {
        "loaded": True,
        "backend": "ctypes",
        "toctou_hardened": True,
    }
    assert res["directories"] == {
        "base": True,
        "brain": True,
        "presence": True,
        "registry": True,
        "states": True,
    }
    assert res["presence_locks"] == {
        "total": 0,
        "checked": 0,
        "alive": 0,
        "not_alive_reasons": {},
        "skipped_non_uuid": 0,
        "truncated": False,
    }
    assert res["registry"] == {
        "total_entries": 0,
        "active_aliases": [],
        "inactive_aliases": [],
        "stale_aliases": [],
        "invalid_entries": 0,
        "truncated": False,
    }
    assert res["states"] == {
        "total": 0,
        "idle": 0,
        "busy": 0,
        "rewrite": 0,
        "hold": 0,
        "expired": 0,
        "unknown": 0,
        "truncated": False,
    }
    assert res["dead_letter"] == {
        "total": 0,
        "truncated": False,
    }
    assert res["locales"] == {"wake": "en", "output": "en"}

    payload_file = tmp_path / "payload.json"
    payload_file.write_text(json.dumps({"action": "doctor"}), encoding="utf-8")
    exit_code = run_op.main(["--payload", str(payload_file)])
    assert exit_code == 0

    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert len(lines) == 1
    cli_obj = json.loads(lines[0])
    assert cli_obj["ok"] is True
    assert cli_obj["action"] == "doctor"
    assert cli_obj["healthy"] is True
    assert cli_obj["problems"] == []


# ---------------------------------------------------------------------------
# 2. Failure cases (`problems` fixed codes)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("missing_key", "expected_code"),
    [
        ("base", "base_dir_missing"),
        ("brain", "brain_dir_missing"),
        ("presence", "presence_dir_missing"),
        ("registry", "registry_dir_missing"),
        ("states", "state_dir_missing"),
    ],
)
def test_doctor_missing_directories_report_fixed_problem_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing_key: str,
    expected_code: str,
) -> None:
    env = _make_fake_env(tmp_path)
    _seed_healthy_native(monkeypatch)

    target_dir = env[missing_key]
    if missing_key == "base":
        # Remove whole fake base tree so base is missing.
        for sub in (
            env["brain"],
            env["presence"],
            env["registry"],
            env["states"],
            env["base"],
        ):
            if sub.exists():
                sub.rmdir()
    else:
        target_dir.rmdir()

    res = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=env["base"],
        brain_dir=env["brain"],
        presence_dir=env["presence"],
        registry_dir=env["registry"],
    )
    assert res["ok"] is True
    assert res["healthy"] is False
    assert res["directories"][missing_key] is False
    assert expected_code in res["problems"]


def test_doctor_native_unavailable_and_toctou_not_hardened(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_fake_env(tmp_path)

    # Case A: native extension unavailable
    monkeypatch.setattr(agy_mod, "_win_console", None)
    res_none = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=env["base"],
        brain_dir=env["brain"],
        presence_dir=env["presence"],
        registry_dir=env["registry"],
    )
    assert res_none["healthy"] is False
    assert "native_extension_unavailable" in res_none["problems"]
    assert res_none["native"] == {
        "loaded": False,
        "backend": None,
        "toctou_hardened": False,
    }

    # Case B: loaded module lacks TOCTOU verification symbol
    weak_native = SimpleNamespace(
        _BACKEND="weak_console_mod",
        inject_console_input=lambda *a, **k: True,
    )
    monkeypatch.setattr(agy_mod, "_win_console", weak_native)
    res_weak = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=env["base"],
        brain_dir=env["brain"],
        presence_dir=env["presence"],
        registry_dir=env["registry"],
    )
    assert res_weak["healthy"] is False
    assert "toctou_not_hardened" in res_weak["problems"]
    assert res_weak["native"] == {
        "loaded": True,
        "backend": "weak_console_mod",
        "toctou_hardened": False,
    }


def test_doctor_registry_unreadable_on_permission_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_fake_env(tmp_path)
    _seed_healthy_native(monkeypatch)
    reg = FileSystemAliasRegistry(registry_dir=env["registry"])
    reg.register("worker-a", "11111111-1111-4111-8111-111111111111", ttl_sec=3600)

    # Case A: os.scandir raises PermissionError on registry_dir
    orig_scandir = os.scandir

    def _deny_registry_scandir(path: Any = ".") -> Any:
        if Path(path) == env["registry"]:
            raise PermissionError("simulated scandir denial on registry")
        return orig_scandir(path)

    monkeypatch.setattr(os, "scandir", _deny_registry_scandir)
    res_reg_scandir = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=env["base"],
        brain_dir=env["brain"],
        presence_dir=env["presence"],
        registry_dir=env["registry"],
    )
    assert res_reg_scandir["healthy"] is False
    assert "registry_unreadable" in res_reg_scandir["problems"]
    assert "registry_dir_missing" not in res_reg_scandir["problems"]
    monkeypatch.undo()

    # Case B: os.scandir raises PermissionError on presence_dir
    _seed_healthy_native(monkeypatch)

    def _deny_presence_scandir(path: Any = ".") -> Any:
        if Path(path) == env["presence"]:
            raise PermissionError("simulated scandir denial on presence")
        return orig_scandir(path)

    monkeypatch.setattr(os, "scandir", _deny_presence_scandir)
    res_pres_scandir = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=env["base"],
        brain_dir=env["brain"],
        presence_dir=env["presence"],
        registry_dir=env["registry"],
    )
    assert res_pres_scandir["healthy"] is False
    assert "presence_unreadable" in res_pres_scandir["problems"]
    assert "presence_dir_missing" not in res_pres_scandir["problems"]
    monkeypatch.undo()

    # Case C: PermissionError on is_dir() itself for registry & presence
    _seed_healthy_native(monkeypatch)
    orig_is_dir = Path.is_dir

    def _deny_dirs_isdir(self: Path) -> bool:
        if self in (env["registry"], env["presence"]):
            raise PermissionError("simulated dir stat denial")
        return orig_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", _deny_dirs_isdir)
    res_dir = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=env["base"],
        brain_dir=env["brain"],
        presence_dir=env["presence"],
        registry_dir=env["registry"],
    )
    assert res_dir["healthy"] is False
    assert "registry_unreadable" in res_dir["problems"]
    assert "presence_unreadable" in res_dir["problems"]
    assert "registry_dir_missing" not in res_dir["problems"]
    assert "presence_dir_missing" not in res_dir["problems"]
    monkeypatch.undo()

    # Case D: entry unreadable (os.access returns False and _load_entry returns None)
    _seed_healthy_native(monkeypatch)
    (env["registry"] / "unreadable-worker.json").write_text("{bad json", encoding="utf-8")
    orig_access = os.access

    def _deny_entry_access(path: Any, mode: int, **_kw: Any) -> bool:
        if Path(path).name == "unreadable-worker.json" and mode == os.R_OK:
            return False
        return orig_access(path, mode)

    monkeypatch.setattr(os, "access", _deny_entry_access)
    res_access = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=env["base"],
        brain_dir=env["brain"],
        presence_dir=env["presence"],
        registry_dir=env["registry"],
    )
    assert res_access["healthy"] is False
    assert "registry_unreadable" in res_access["problems"]


# ---------------------------------------------------------------------------
# 3. Liveness consistency with `run_status`
# ---------------------------------------------------------------------------


@uses_console_adapter
def test_doctor_liveness_matches_run_status_and_detects_stale_aliases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_fake_env(tmp_path)
    _seed_healthy_native(monkeypatch)

    alive_cid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    dead_cid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    missing_cid = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"

    _write_lock(env["presence"], alive_cid)
    _write_lock(env["presence"], dead_cid)
    _write_lock(env["presence"], "not-a-uuid-session")

    reg = FileSystemAliasRegistry(registry_dir=env["registry"])
    reg.register("alive-agent", alive_cid, ttl_sec=3600)
    reg.register("stale-agent", dead_cid, ttl_sec=3600)
    reg.register("missing-lock-agent", missing_cid, ttl_sec=3600)

    def _mock_find_process(lock_path: str, **_kwargs: Any) -> tuple[int, int] | None:
        if Path(lock_path).stem == alive_cid:
            return (42424, 1700000001234)
        return None

    monkeypatch.setattr(
        run_op._win_console_ctypes,
        "find_process_by_lock_path",
        _mock_find_process,
    )

    doc = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=env["base"],
        brain_dir=env["brain"],
        presence_dir=env["presence"],
        registry_dir=env["registry"],
    )
    status = run_op.run_status(
        {
            "action": "status",
            "targets": [
                {"alias": "alive-agent", "target_id": alive_cid},
                {"alias": "stale-agent", "target_id": dead_cid},
                {"alias": "missing-lock-agent", "target_id": missing_cid},
            ],
        },
        presence_dir=env["presence"],
    )

    # Dead lock / stale alias alone does not mark the installation unhealthy.
    assert doc["healthy"] is True
    assert doc["problems"] == []

    assert doc["presence_locks"]["total"] == 2
    assert doc["presence_locks"]["checked"] == 2
    assert doc["presence_locks"]["alive"] == 1
    assert doc["presence_locks"]["skipped_non_uuid"] == 1
    assert doc["presence_locks"]["not_alive_reasons"] == {
        "process_not_found_or_ambiguous": 1
    }

    assert doc["registry"]["active_aliases"] == ["alive-agent", "stale-agent"]
    assert doc["registry"]["inactive_aliases"] == ["missing-lock-agent"]
    assert doc["registry"]["stale_aliases"] == ["stale-agent"]

    by_alias = {item["alias"]: item for item in status["results"]}
    assert by_alias["alive-agent"]["alive"] is True
    assert by_alias["stale-agent"]["alive"] is False
    assert by_alias["stale-agent"]["reason"] == "process_not_found_or_ambiguous"
    assert by_alias["missing-lock-agent"]["alive"] is False
    assert by_alias["missing-lock-agent"]["reason"] == "lock_missing"

    # Toggle dead_cid to alive and confirm consistency
    monkeypatch.setattr(
        run_op._win_console_ctypes,
        "find_process_by_lock_path",
        lambda lock_path, **_kw: (51515, 1700000009999)
        if Path(lock_path).stem in (alive_cid, dead_cid)
        else None,
    )
    doc2 = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=env["base"],
        brain_dir=env["brain"],
        presence_dir=env["presence"],
        registry_dir=env["registry"],
    )
    status2 = run_op.run_status(
        {
            "action": "status",
            "targets": [{"alias": "stale-agent", "target_id": dead_cid}],
        },
        presence_dir=env["presence"],
    )
    assert doc2["presence_locks"]["alive"] == 2
    assert doc2["presence_locks"]["not_alive_reasons"] == {}
    assert doc2["registry"]["stale_aliases"] == []
    assert status2["results"][0]["alive"] is True


# ---------------------------------------------------------------------------
# 4. Strict read-only invariant (runtime + AST static check)
# ---------------------------------------------------------------------------


def test_doctor_is_strictly_read_only_and_never_calls_wake_or_injection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_fake_env(tmp_path)
    cid = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
    (env["brain"] / cid / "messages" / "undelivered").mkdir(parents=True)
    (env["brain"] / cid / "messages" / "undelivered" / "msg-1").write_text(
        "marker", encoding="utf-8"
    )
    _write_lock(env["presence"], cid)
    reg = FileSystemAliasRegistry(registry_dir=env["registry"])
    reg.register("ro-worker", cid, ttl_sec=3600)

    def _forbid(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("forbidden wake/injection API called during doctor")

    poisoned_native = SimpleNamespace(
        __name__="wakebit.adapters._win_console_ctypes",
        find_process_by_lock_path=lambda *_a, **_kw: (77777, 1700000000001),
        inject_console_input=_forbid,
        inject_console_input_verified=_forbid,
    )
    monkeypatch.setattr(agy_mod, "_win_console", poisoned_native)
    monkeypatch.setattr(run_op.AgyDeliveryAdapter, "wake", _forbid)

    before = _snapshot_tree(env["base"])
    res = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=env["base"],
        brain_dir=env["brain"],
        presence_dir=env["presence"],
        registry_dir=env["registry"],
    )
    after = _snapshot_tree(env["base"])

    assert res["ok"] is True
    assert after == before


def test_doctor_ast_contains_no_injection_or_wake_symbols() -> None:
    source = (REPO_ROOT / "wakebit" / "ops.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden = {
        "inject_console_input",
        "inject_console_input_verified",
        "AttachConsole",
        "WriteConsoleInputW",
        "wake",
    }

    target_funcs = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and node.name in ("run_doctor", "_check_dir_status", "_count_json_dir_bounded")
    ]
    assert len(target_funcs) == 3

    found_refs: set[str] = set()
    for fn in target_funcs:
        for node in ast.walk(fn):
            if isinstance(node, ast.Name) and node.id in forbidden:
                found_refs.add(node.id)
            elif isinstance(node, ast.Attribute):
                if node.attr in forbidden:
                    found_refs.add(node.attr)
                # Ensure Path.glob is never used in run_doctor (swallows PermissionError on Py3.14)
                assert node.attr != "glob"

    assert found_refs == set()


# ---------------------------------------------------------------------------
# 5. Confidentiality invariant (no UUID / PID / start_time / full path leak)
# ---------------------------------------------------------------------------


def test_doctor_never_leaks_uuid_pid_start_time_or_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_fake_env(tmp_path)
    _seed_healthy_native(monkeypatch)

    secret_cid = "99999999-8888-4777-8666-555555555555"
    secret_pid = 876543
    secret_start = 1337133798765

    _write_lock(
        env["presence"],
        secret_cid,
        payload=f"pid={secret_pid}\nstart_time={secret_start}\npath={env['presence']}\n",
    )
    (env["brain"] / secret_cid).mkdir(parents=True, exist_ok=True)
    reg = FileSystemAliasRegistry(registry_dir=env["registry"])
    reg.register("public-alias", secret_cid, ttl_sec=3600)

    monkeypatch.setattr(
        run_op._win_console_ctypes,
        "find_process_by_lock_path",
        lambda *_a, **_kw: (secret_pid, secret_start),
    )

    res = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=env["base"],
        brain_dir=env["brain"],
        presence_dir=env["presence"],
        registry_dir=env["registry"],
    )
    serialized = json.dumps(res, ensure_ascii=False)

    assert _UUID_RE.search(serialized) is None
    assert secret_cid not in serialized
    assert str(secret_pid) not in serialized
    assert str(secret_start) not in serialized
    assert "secret_home_token_9x7" not in serialized
    assert str(env["base"]) not in serialized
    assert str(env["presence"]) not in serialized
    assert str(env["registry"]) not in serialized
    assert res["registry"]["active_aliases"] == ["public-alias"]


# ---------------------------------------------------------------------------
# 6. Input validation & truncation limits
# ---------------------------------------------------------------------------


def test_doctor_invalid_registry_names_and_truncation_limits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_fake_env(tmp_path)
    _seed_healthy_native(monkeypatch)
    monkeypatch.setattr(
        run_op._win_console_ctypes,
        "find_process_by_lock_path",
        lambda *_a, **_kw: None,
    )

    # Create 205 UUID lock files (exceeds default max_locks=200)
    for i in range(205):
        cid = f"{i:08x}-0000-4000-8000-000000000000"
        _write_lock(env["presence"], cid)

    # Create invalid registry filenames that must be counted, not listed
    (env["registry"] / "bad alias.json").write_text("{}", encoding="utf-8")
    (env["registry"] / "11111111-2222-4333-8444-555555555555.json").write_text(
        "{}", encoding="utf-8"
    )

    # Create 105 valid registry entries (exceeds default max_registry_items=100)
    reg = FileSystemAliasRegistry(registry_dir=env["registry"])
    for i in range(105):
        reg.register(f"agent-{i:03d}", f"{i:08x}-1111-4111-8111-000000000000", ttl_sec=3600)

    res = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=env["base"],
        brain_dir=env["brain"],
        presence_dir=env["presence"],
        registry_dir=env["registry"],
    )

    assert res["presence_locks"]["total"] == 205
    assert res["presence_locks"]["checked"] == 200
    assert res["presence_locks"]["truncated"] is True

    assert res["registry"]["invalid_entries"] == 2
    assert res["registry"]["total_entries"] == 107
    assert res["registry"]["truncated"] is True
    assert len(res["registry"]["inactive_aliases"]) == 100
    for bad in ("bad alias", "11111111-2222-4333-8444-555555555555"):
        assert bad not in res["registry"]["active_aliases"]
        assert bad not in res["registry"]["inactive_aliases"]
        assert bad not in res["registry"]["stale_aliases"]


def test_doctor_registry_scan_cap_500_and_no_double_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_fake_env(tmp_path)
    _seed_healthy_native(monkeypatch)
    monkeypatch.setattr(
        run_op._win_console_ctypes,
        "find_process_by_lock_path",
        lambda *_a, **_kw: None,
    )

    # Create 501 valid registry entries directly to keep setup fast
    for i in range(501):
        alias = f"agent-{i:03d}"
        entry = {
            "alias": alias,
            "conversation_id": f"{i:08x}-2222-4222-8222-000000000000",
            "role": "Worker",
            "capabilities": {},
            "ttl": "2099-01-01T00:00:00Z",
        }
        (env["registry"] / f"{alias}.json").write_text(json.dumps(entry), encoding="utf-8")

    # Count read_bytes calls on registry entries to prove both 500-file cap and single-pass read
    read_calls = 0
    orig_read_bytes = Path.read_bytes

    def _counting_read_bytes(self: Path) -> bytes:
        nonlocal read_calls
        if self.parent == env["registry"]:
            read_calls += 1
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _counting_read_bytes)

    # Pass max_registry_items=1000 so truncated=True is strictly caused by the 500-file scan cap
    res = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=env["base"],
        brain_dir=env["brain"],
        presence_dir=env["presence"],
        registry_dir=env["registry"],
        max_registry_items=1000,
    )

    assert res["ok"] is True
    assert res["registry"]["truncated"] is True
    assert res["registry"]["total_entries"] == 500
    assert read_calls == 500
    assert len(res["registry"]["inactive_aliases"]) == 500
    assert "agent-500" not in res["registry"]["inactive_aliases"]

    # Also verify no double-read when mixing valid + expired entries under the cap
    for i in range(501):
        (env["registry"] / f"agent-{i:03d}.json").unlink()
    for i in range(5):
        alias = f"valid-{i}"
        (env["registry"] / f"{alias}.json").write_text(
            json.dumps(
                {
                    "alias": alias,
                    "conversation_id": f"{i:08x}-3333-4333-8333-000000000000",
                    "role": "Worker",
                    "capabilities": {},
                    "ttl": "2099-01-01T00:00:00Z",
                }
            ),
            encoding="utf-8",
        )
    for i in range(2):
        alias = f"expired-{i}"
        (env["registry"] / f"{alias}.json").write_text(
            json.dumps(
                {
                    "alias": alias,
                    "conversation_id": f"{i:08x}-4444-4444-8444-000000000000",
                    "role": "Worker",
                    "capabilities": {},
                    "ttl": "2000-01-01T00:00:00Z",
                }
            ),
            encoding="utf-8",
        )

    read_calls = 0
    res_small = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=env["base"],
        brain_dir=env["brain"],
        presence_dir=env["presence"],
        registry_dir=env["registry"],
    )
    assert res_small["registry"]["total_entries"] == 7
    assert res_small["registry"]["truncated"] is False
    assert read_calls == 7


# ---------------------------------------------------------------------------
# 7. Regression, locale equivalence, error handling & isolation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("env_common", [None, "ja"])
@pytest.mark.parametrize("env_wake", [None, "", "ja", "EN", "ja-JP", "fr"])
@pytest.mark.parametrize("env_out", [None, "", "ja", "EN", "ja_JP", "de"])
@pytest.mark.parametrize("arg_wake", [None, "", "en", "ja", "ja-JP", "es"])
@pytest.mark.parametrize("arg_out", [None, "", "en", "ja", "ja_JP", "pt"])
def test_resolve_effective_locales_and_wake_prompt_equivalence(
    monkeypatch: pytest.MonkeyPatch,
    env_common: str | None,
    env_wake: str | None,
    env_out: str | None,
    arg_wake: str | None,
    arg_out: str | None,
) -> None:
    if env_common is None:
        monkeypatch.delenv(agy_mod.ENV_CONINJECT_LOCALE, raising=False)
    else:
        monkeypatch.setenv(agy_mod.ENV_CONINJECT_LOCALE, env_common)
    if env_wake is None:
        monkeypatch.delenv(agy_mod.ENV_CONINJECT_WAKE_LOCALE, raising=False)
    else:
        monkeypatch.setenv(agy_mod.ENV_CONINJECT_WAKE_LOCALE, env_wake)
    if env_out is None:
        monkeypatch.delenv(agy_mod.ENV_CONINJECT_OUTPUT_LOCALE, raising=False)
    else:
        monkeypatch.setenv(agy_mod.ENV_CONINJECT_OUTPUT_LOCALE, env_out)

    def _expected_norm(val: str | None) -> str | None:
        if val and isinstance(val, str):
            base = val.strip().lower().replace("_", "-").split("-", 1)[0]
            if base in agy_mod.SUPPORTED_LOCALES:
                return base
        return None

    exp_w = (
        _expected_norm(os.environ.get(agy_mod.ENV_CONINJECT_WAKE_LOCALE))
        or _expected_norm(os.environ.get(agy_mod.ENV_CONINJECT_LOCALE))
        or _expected_norm(arg_wake)
        or agy_mod.DEFAULT_LOCALE
    )
    exp_o = (
        _expected_norm(os.environ.get(agy_mod.ENV_CONINJECT_OUTPUT_LOCALE))
        or _expected_norm(os.environ.get(agy_mod.ENV_CONINJECT_LOCALE))
        or _expected_norm(arg_out)
        or exp_w
    )

    got_w, got_o = agy_mod.resolve_effective_locales(
        wake_locale=arg_wake,
        output_locale=arg_out,
    )
    assert (got_w, got_o) == (exp_w, exp_o)

    if exp_w == exp_o:
        expected_prompt = agy_mod.WAKE_NUDGE_CATALOG[exp_w]
    else:
        expected_prompt = (
            f"{agy_mod.WAKE_BODY_CATALOG[exp_w]} "
            f"{agy_mod.OUTPUT_DIRECTIVE_CATALOG[exp_o]}"
        )
    assert (
        agy_mod.resolve_wake_prompt(wake_locale=arg_wake, output_locale=arg_out)
        == expected_prompt
    )


def test_doctor_locale_precedence_env_over_cli_over_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_fake_env(tmp_path)
    _seed_healthy_native(monkeypatch)
    monkeypatch.delenv(agy_mod.ENV_CONINJECT_LOCALE, raising=False)
    monkeypatch.setenv(agy_mod.ENV_CONINJECT_WAKE_LOCALE, "ja")
    monkeypatch.delenv(agy_mod.ENV_CONINJECT_OUTPUT_LOCALE, raising=False)

    # Local env sets wake=ja and output falls back to wake (ja), matching resolve_wake_prompt.
    res_env = run_op.run_doctor(
        {"action": "doctor"},
        base_dir=env["base"],
        brain_dir=env["brain"],
        presence_dir=env["presence"],
        registry_dir=env["registry"],
    )
    assert res_env["locales"] == {"wake": "ja", "output": "ja"}

    # Env vars take precedence over CLI arguments (local-policy authority invariant).
    res_env_override = run_op.run_doctor(
        {"action": "doctor"},
        cli_wake_locale="en",
        cli_output_locale="en",
        base_dir=env["base"],
        brain_dir=env["brain"],
        presence_dir=env["presence"],
        registry_dir=env["registry"],
    )
    assert res_env_override["locales"] == {"wake": "ja", "output": "en"}

    # Without env vars, CLI args override default ("en").
    monkeypatch.delenv(agy_mod.ENV_CONINJECT_WAKE_LOCALE, raising=False)
    res_cli = run_op.run_doctor(
        {"action": "doctor"},
        cli_wake_locale="en",
        cli_output_locale="ja",
        base_dir=env["base"],
        brain_dir=env["brain"],
        presence_dir=env["presence"],
        registry_dir=env["registry"],
    )
    assert res_cli["locales"] == {"wake": "en", "output": "ja"}


def test_unknown_action_and_core_isolation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(ValueError, match="Unsupported or missing action"):
        run_op.dispatch({"action": "unknown_action"})

    bad_payload = tmp_path / "bad.json"
    bad_payload.write_text(json.dumps({"action": "unknown_action"}), encoding="utf-8")
    exit_code = run_op.main(["--payload", str(bad_payload)])
    assert exit_code == 1
    out = json.loads(capsys.readouterr().out.strip())
    assert out["ok"] is False
    assert out["action"] == "unknown_action"
    assert out["error_type"] == "ValueError"

    # R2 / core isolation: package files under wakebit/ never import run_op
    pkg_dir = REPO_ROOT / "wakebit"
    for py_file in pkg_dir.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name != "run_op" for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.module != "run_op"
