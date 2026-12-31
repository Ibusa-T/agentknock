# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""`wakebit --version` prints one line, exits with 0, and follows pyproject.toml."""
from __future__ import annotations

from pathlib import Path
import re

import pytest

from wakebit import cli

ROOT = Path(__file__).resolve().parent.parent


def test_version_option_prints_the_declared_version(capsys: pytest.CaptureFixture[str]) -> None:
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    declared = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    assert declared is not None
    with pytest.raises(SystemExit) as stopped:
        cli.main(["--version"])
    assert stopped.value.code == 0
    captured = capsys.readouterr()
    assert captured.out == f"wakebit {declared.group(1)}\n"
    assert captured.err == ""
