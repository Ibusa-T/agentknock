import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

# Python 3.10 has no tomllib; pytest installs tomli there, which is the same parser.
if sys.version_info < (3, 11):
    import tomli

    sys.modules.setdefault("tomllib", tomli)

# run_op.py 等リポジトリ直下のモジュールを import 可能にするため tools ディレクトリを sys.path に追加
_TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))


@pytest.fixture
def console_adapter_everywhere(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let shared code use the Windows adapter names, which the test replaces with fakes."""
    from wakebit import ops

    if not sys.platform.startswith("linux"):
        return

    def find_process(lock_path: str) -> object:
        return ops._win_console_ctypes.find_process_by_lock_path(
            lock_path, allowed_images=("agy.exe",), same_session_only=False
        )

    monkeypatch.setattr(ops, "create_agy_adapter", lambda **kwargs: ops.AgyDeliveryAdapter(**kwargs))
    monkeypatch.setattr(ops, "_linux_proc", SimpleNamespace(find_process_by_lock_path=find_process))
