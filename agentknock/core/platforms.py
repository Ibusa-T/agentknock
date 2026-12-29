# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
agentknock core.platforms — is this conversation Claude Code?

Claude Code holds no presence lock and must never be woken: it is mailbox-only.
Which conversations are Claude Code is local data, never part of the code:

1. a registry entry with `"platform": "claude"` (written by the agent itself), or
2. `~/.gemini/antigravity-cli/claude_ids.json`, an optional JSON array of IDs.

An expired registry entry still counts, because a conversation does not change
from one platform to another when its registration lapses.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Final, Optional

from agentknock._contract import AGY_BASE_SUBDIR, REGISTRY_DIRNAME
from agentknock.core.registry import FileSystemAliasRegistry

CLAUDE_IDS_FILENAME: Final[str] = "claude_ids.json"


def _listed_ids(path: Path) -> frozenset[str]:
    """IDs in the local file; missing, broken or unexpected content lists none."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return frozenset()
    if not isinstance(data, list):
        return frozenset()
    return frozenset(item.lower() for item in data if isinstance(item, str))


def is_claude_id(conversation_id: str, *, base_dir: Optional[Path] = None) -> bool:
    """Return True iff `conversation_id` is known to be a Claude Code conversation."""
    if not isinstance(conversation_id, str) or not conversation_id:
        return False
    base = base_dir if base_dir is not None else Path.home() / AGY_BASE_SUBDIR
    if conversation_id.lower() in _listed_ids(base / CLAUDE_IDS_FILENAME):
        return True
    registry = FileSystemAliasRegistry(base / REGISTRY_DIRNAME)
    return registry.is_marked_claude(conversation_id)
