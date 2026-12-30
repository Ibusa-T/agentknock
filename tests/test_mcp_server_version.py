# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The version the MCP server reports must follow pyproject.toml."""
from __future__ import annotations

from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent.parent


def test_mcp_server_info_version_matches_pyproject() -> None:
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    declared = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    assert declared is not None
    source = (ROOT / "wakebit" / "mcp_server.py").read_text(encoding="utf-8")
    reported = re.search(r'"serverInfo":\s*\{[^}]*"version":\s*"([^"]+)"', source)
    assert reported is not None
    assert reported.group(1) == declared.group(1)
