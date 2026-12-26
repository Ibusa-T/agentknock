# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
agentknock core.pathsafe — Safe single-path-component identifier validation (P2).

core 層は UUID 厳格一致を要求しない（OSS API / 既存テストは "target-123" 等の
非 UUID 識別子を正規仕様として使う）。代わりに、識別子が「単一のパス要素」として
安全であること（`/` `\\` `..` 制御文字を含まない）と、組み立てたパスが root 配下に
収まること（境界検査）を保証し、`../` による brain 外書込みを封鎖する。

UUID 厳格一致は Antigravity 専用境界（AgyDeliveryAdapter / AgyLockLivenessProbe /
mcp_server スキーマ）の責務であり、ここには入れない。
"""
from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Final

SAFE_ID_REGEX: Final[re.Pattern[str]] = re.compile(r"[a-zA-Z0-9_-]{1,128}")


def is_safe_path_id(value: object) -> bool:
    """`value` が安全な単一パス識別子 (^[a-zA-Z0-9_-]{1,128}$ 完全一致) なら True。"""
    return isinstance(value, str) and SAFE_ID_REGEX.fullmatch(value) is not None


def require_safe_path_id(value: object, *, what: str = "identifier") -> str:
    """安全でなければ ValueError。安全なら値をそのまま返す。"""
    if not is_safe_path_id(value):
        raise ValueError(
            f"Unsafe {what} (must match [a-zA-Z0-9_-]{{1,128}}): {value!r}"
        )
    return value  # type: ignore[return-value]


def _normalize_win_extended_prefix(path: Path) -> Path:
    """Normalize standard Windows `\\\\?\\X:\\` and `\\\\?\\UNC\\` prefixes for relative checks."""
    if os.name != "nt":
        return path
    raw = os.fspath(path)
    if raw.startswith(("\\\\?\\UNC\\", "\\\\?\\unc\\")):
        return Path("\\\\" + raw[8:])
    if (
        len(raw) >= 7
        and raw.startswith("\\\\?\\")
        and raw[4].isascii()
        and raw[4].isalpha()
        and raw[5:7] == ":\\"
    ):
        return Path(raw[4:])
    return path


def ensure_within_root(root: Path, path: Path, *, what: str = "path") -> Path:
    """`path` を resolve した結果が `root` を resolve した配下に無ければ ValueError。"""
    resolved_root = _normalize_win_extended_prefix(root.resolve())
    resolved_path = _normalize_win_extended_prefix(path.resolve())
    if not resolved_path.is_relative_to(resolved_root):
        raise ValueError(f"{what} escapes root directory: {str(path)!r}")
    return path
