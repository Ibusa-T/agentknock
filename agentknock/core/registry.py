# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
agentknock core.registry — Opt-in Discovery Registry (A3 / R1 Invariant).

Implements AliasRegistry:
- FileSystemAliasRegistry: Filesystem-backed opt-in self-advertisement registry.
- InMemoryAliasRegistry: Fast dictionary-backed registry for testing and memory-only agents.
- R1 (Rendezvous Secrecy): `list_active()` filters by (valid ∧ unexpired ∧ probe.is_alive)
  and NEVER surfaces `target_id` / `conversation_id`.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import threading
from typing import Final, Optional
import uuid

from agentknock._contract import (
    AGY_BASE_SUBDIR,
    ALIAS_PATTERN,
    REGISTRY_DIRNAME,
    UUID_REGEX,
    AliasRegistry,
    Capabilities,
    LivenessProbe,
    Recipient,
    RegistryEntry,
)
from agentknock.core.pathsafe import is_safe_path_id, require_safe_path_id

_ALIAS_RE: Final[re.Pattern[str]] = re.compile(ALIAS_PATTERN)
_UUID_RE: Final[re.Pattern[str]] = re.compile(UUID_REGEX, re.IGNORECASE)

DEFAULT_TTL_SEC: Final[float] = 86400.0  # 24 hours
_OWNER_ID_PREFIX_LEN: Final[int] = 8
_PLATFORMS: Final[tuple[str, ...]] = ("agy", "claude")
DEFAULT_AGY_REGISTRY_DIR: Final[Path] = (
    Path.home() / AGY_BASE_SUBDIR / REGISTRY_DIRNAME
)

DEFAULT_CAPABILITIES: Final[Capabilities] = {
    "surface_custom_json": False,
    "honor_sender_locale": False,
    "injected_input_trust_label": "USER_EXPLICIT",
}


def is_valid_alias(alias: object) -> bool:
    """
    Validate that alias matches ALIAS_PATTERN (^[a-zA-Z0-9_-]{1,64}$)
    AND is NOT a raw UUID (prevents raw conversation_id leakage as an alias).
    """
    if not isinstance(alias, str):
        return False
    if not _ALIAS_RE.fullmatch(alias):
        return False
    if _UUID_RE.fullmatch(alias):
        return False
    return True


def _parse_iso_utc(ttl_str: object) -> Optional[datetime]:
    if not isinstance(ttl_str, str) or not ttl_str.strip():
        return None
    normalized = ttl_str.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class AliasConflictError(Exception):
    """Raised when registering an alias already held by another active conversation.

    Intentionally does NOT inherit from `ValueError` so invalid-argument handling
    cannot swallow active-alias conflict errors. Full owner conversation IDs are
    never placed in the message or `extra` payload (only `owner_id_prefix`).
    """

    def __init__(
        self,
        *,
        alias: str,
        owner_id_prefix: str,
        expires_at: Optional[str] = None,
        hint: str,
        message: Optional[str] = None,
    ) -> None:
        self.error_type = "alias_conflict"
        self.extra: dict[str, str] = {
            "alias": alias,
            "owner_id_prefix": owner_id_prefix,
            "hint": hint,
        }
        if expires_at is not None:
            self.extra["expires_at"] = expires_at
        default_msg = (
            f"Alias {alias!r} is actively registered to another conversation "
            f"(owner={owner_id_prefix}..., expires_at={expires_at})"
            if expires_at is not None
            else f"Alias {alias!r} has conflicting conversation_ids (owner={owner_id_prefix}...)"
        )
        super().__init__(message or default_msg)


def _validate_replace_from(replace_from: Optional[str]) -> Optional[str]:
    if replace_from is None:
        return None
    if not isinstance(replace_from, str) or not replace_from.strip():
        raise ValueError("replace_from must be a non-empty string when provided")
    return replace_from


def _build_conflict_hint(alias: str, expires_at: str) -> str:
    return (
        f"Alias {alias!r} is actively registered to another conversation "
        f"(expires {expires_at}). Use a different alias, ask the current owner "
        f"to call unregister_self({alias!r}), or pass replace_from with the "
        "current owner's conversation_id."
    )


def _raise_alias_conflict(*, alias: str, owner_id: str, expires_at: str) -> None:
    raise AliasConflictError(
        alias=alias,
        owner_id_prefix=owner_id[:_OWNER_ID_PREFIX_LEN],
        expires_at=expires_at,
        hint=_build_conflict_hint(alias, expires_at),
    )


class FileSystemAliasRegistry(AliasRegistry):
    """Filesystem-backed registry under `~/.gemini/antigravity-cli/registry/<alias>.json`.

    Concurrency limitation (Plan B, lock-free): `register()` performs a pre-write
    ownership check to prevent accidental overwrites of active aliases, without
    cross-process locking. If two processes concurrently register the same previously
    free or expired alias with different IDs, a millisecond check-to-write race
    window remains. This mechanism prevents accidental overwrites, not adversarial races.
    """

    def __init__(
        self,
        registry_dir: Optional[Path] = None,
        *,
        default_ttl_sec: float = DEFAULT_TTL_SEC,
    ) -> None:
        self.registry_dir = registry_dir or DEFAULT_AGY_REGISTRY_DIR
        self.default_ttl_sec = default_ttl_sec

    def check_registration_conflict(
        self,
        alias: str,
        target_id: str,
        *,
        replace_from: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> Optional[RegistryEntry]:
        """Inspect `alias` ownership read-only and raise `AliasConflictError` on conflict."""
        cur_now = now if now is not None else datetime.now(timezone.utc)
        final_path = self.registry_dir / f"{alias}.json"
        if not final_path.is_file():
            return None
        existing = self._load_entry(final_path, cur_now)
        if existing is None:
            return None
        owner_id = existing["conversation_id"]
        if owner_id != target_id:
            if replace_from is not None and replace_from == owner_id:
                return existing
            _raise_alias_conflict(
                alias=alias,
                owner_id=owner_id,
                expires_at=existing["ttl"],
            )
        return existing

    def register(
        self,
        alias: str,
        target_id: str,
        *,
        role: str = "",
        capabilities: Optional[Capabilities] = None,
        ttl_sec: float = DEFAULT_TTL_SEC,
        replace_from: Optional[str] = None,
        platform: Optional[str] = None,
    ) -> None:
        """Register or refresh `alias` for `target_id`.

        `platform` ("agy" or "claude") is what the agent says it is. When omitted,
        as when a sender refreshes the entry, the same conversation keeps the
        platform it declared, even if that registration had expired.

        Refuses with `AliasConflictError` if `alias` is actively held by another
        `conversation_id` unless `replace_from` matches that owner's ID.
        Concurrency limitation (Plan B, lock-free): guards against accidental
        overwrites, not simultaneous races on a free alias.
        """
        if not is_valid_alias(alias):
            raise ValueError(
                f"Invalid alias (must match {ALIAS_PATTERN} and not be a UUID): {alias!r}"
            )
        if not isinstance(target_id, str) or not target_id.strip():
            raise ValueError("target_id must be a non-empty string")
        # P2: target_id は後段でパス要素として使われるため安全な単一識別子のみ許可する。
        require_safe_path_id(target_id, what="target_id")
        if not isinstance(role, str):
            role = str(role)

        if ttl_sec <= 0:
            raise ValueError("ttl_sec must be positive")
        if platform is not None and platform not in _PLATFORMS:
            raise ValueError(f"platform must be 'agy' or 'claude': {platform!r}")
        checked_replace_from = _validate_replace_from(replace_from)

        now = datetime.now(timezone.utc)
        self.check_registration_conflict(
            alias,
            target_id,
            replace_from=checked_replace_from,
            now=now,
        )
        expiry_dt = now + timedelta(seconds=ttl_sec)
        expiry_str = expiry_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        caps = capabilities if capabilities is not None else dict(DEFAULT_CAPABILITIES)

        entry: RegistryEntry = {
            "alias": alias,
            "conversation_id": target_id,
            "role": role.strip(),
            "capabilities": caps,  # type: ignore[typeddict-item]
            "ttl": expiry_str,
        }
        final_path = self.registry_dir / f"{alias}.json"
        if platform is None:
            previous = self._read_entry(final_path)
            if previous is not None and previous["conversation_id"] == target_id:
                platform = previous.get("platform")
        if platform is not None:
            entry["platform"] = platform  # type: ignore[typeddict-item]

        self.registry_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = self.registry_dir / f".{alias}.{uuid.uuid4().hex}.tmp"

        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(entry, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, final_path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def unregister(self, alias: str) -> bool:
        if not is_valid_alias(alias):
            return False
        entry_path = self.registry_dir / f"{alias}.json"
        try:
            entry_path.unlink()
            return True
        except FileNotFoundError:
            return False

    def registered_role(self, alias: str, target_id: str) -> Optional[str]:
        """Role stored for this alias and conversation, expired or not; None if none."""
        if not is_valid_alias(alias):
            return None
        entry = self._read_entry(self.registry_dir / f"{alias}.json")
        if entry is None or entry["conversation_id"] != target_id:
            return None
        return entry["role"] or None

    def is_marked_claude(self, target_id: str) -> bool:
        """Return True iff an entry for `target_id`, expired or not, says "claude"."""
        wanted = target_id.lower()
        try:
            paths = sorted(self.registry_dir.glob("*.json"))
        except OSError:
            return False
        for entry_path in paths:
            entry = self._read_entry(entry_path)
            if (
                entry is not None
                and entry.get("platform") == "claude"
                and entry["conversation_id"].lower() == wanted
            ):
                return True
        return False

    def _load_entry(self, entry_path: Path, now: datetime) -> Optional[RegistryEntry]:
        """Read a valid, unexpired entry."""
        entry = self._read_entry(entry_path)
        if entry is None:
            return None
        expiry = _parse_iso_utc(entry["ttl"])
        if expiry is None or expiry <= now:
            return None
        return entry

    def _read_entry(self, entry_path: Path) -> Optional[RegistryEntry]:
        """Read a valid entry without checking whether it has expired."""
        expected_alias = entry_path.stem
        if not is_valid_alias(expected_alias):
            return None
        try:
            raw = entry_path.read_bytes()
            if raw.startswith(b"\xef\xbb\xbf"):
                raw = raw[3:]
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            return None

        if not isinstance(data, dict):
            return None

        alias = data.get("alias")
        conv_id = data.get("conversation_id")
        role = data.get("role", "")
        capabilities = data.get("capabilities", {})
        ttl_str = data.get("ttl")

        if alias != expected_alias or not is_valid_alias(alias):
            return None
        if not isinstance(conv_id, str) or not conv_id.strip():
            return None
        if not is_safe_path_id(conv_id):  # P2: 不正な識別子を持つ台帳エントリは無視
            return None

        entry: RegistryEntry = {
            "alias": alias,
            "conversation_id": conv_id,
            "role": str(role),
            "capabilities": capabilities,  # type: ignore[typeddict-item]
            "ttl": str(ttl_str),
        }
        platform = data.get("platform")
        if isinstance(platform, str) and platform in _PLATFORMS:
            entry["platform"] = platform  # type: ignore[typeddict-item]
        return entry

    def resolve(
        self,
        alias: str,
        *,
        probe: Optional[LivenessProbe] = None,
    ) -> Optional[str]:
        if not is_valid_alias(alias):
            return None
        entry_path = self.registry_dir / f"{alias}.json"
        if not entry_path.is_file():
            return None

        now = datetime.now(timezone.utc)
        entry = self._load_entry(entry_path, now)
        if entry is None:
            return None

        target_id = entry["conversation_id"]
        if probe is not None and not probe.is_alive(target_id):
            return None

        return target_id

    def list_active(
        self,
        *,
        probe: Optional[LivenessProbe] = None,
    ) -> list[Recipient]:
        if not self.registry_dir.is_dir():
            return []

        now = datetime.now(timezone.utc)
        recipients: list[Recipient] = []

        for entry_path in sorted(self.registry_dir.glob("*.json")):
            if entry_path.name.startswith("."):
                continue
            entry = self._load_entry(entry_path, now)
            if entry is None:
                continue

            target_id = entry["conversation_id"]
            if probe is not None and not probe.is_alive(target_id):
                continue

            recipients.append(
                {
                    "alias": entry["alias"],
                    "role": entry["role"],
                    "capabilities": dict(entry["capabilities"]),  # type: ignore[typeddict-item]
                }
            )

        return recipients

    def is_registered_id(
        self,
        target_id: str,
        *,
        probe: Optional[LivenessProbe] = None,
    ) -> bool:
        """Return True iff `target_id` has an active, unexpired entry and passes `probe`."""
        if not isinstance(target_id, str) or not target_id.strip():
            return False
        if not is_safe_path_id(target_id):
            return False
        if not self.registry_dir.is_dir():
            return False

        now = datetime.now(timezone.utc)
        for entry_path in sorted(self.registry_dir.glob("*.json")):
            if entry_path.name.startswith("."):
                continue
            entry = self._load_entry(entry_path, now)
            if entry is None:
                continue
            if entry["conversation_id"] == target_id:
                return True if probe is None else bool(probe.is_alive(target_id))
        return False


class InMemoryAliasRegistry(AliasRegistry):
    """Thread-safe in-memory alias registry for testing and standalone usage."""

    def __init__(self, *, default_ttl_sec: float = DEFAULT_TTL_SEC) -> None:
        self.default_ttl_sec = default_ttl_sec
        self._entries: dict[str, tuple[str, str, Capabilities, float]] = {}  # alias -> (target_id, role, caps, expiry_ts)
        self._lock = threading.Lock()

    def register(
        self,
        alias: str,
        target_id: str,
        *,
        role: str = "",
        capabilities: Optional[Capabilities] = None,
        ttl_sec: float = DEFAULT_TTL_SEC,
        replace_from: Optional[str] = None,
    ) -> None:
        if not is_valid_alias(alias):
            raise ValueError(
                f"Invalid alias (must match {ALIAS_PATTERN} and not be a UUID): {alias!r}"
            )
        if not isinstance(target_id, str) or not target_id.strip():
            raise ValueError("target_id must be a non-empty string")
        if ttl_sec <= 0:
            raise ValueError("ttl_sec must be positive")
        checked_replace_from = _validate_replace_from(replace_from)

        now = datetime.now(timezone.utc).timestamp()
        caps = capabilities if capabilities is not None else dict(DEFAULT_CAPABILITIES)

        with self._lock:
            existing = self._entries.get(alias)
            if existing is not None and existing[3] > now:
                owner_id, _role, _caps, expiry_ts = existing
                if owner_id != target_id and (
                    checked_replace_from is None or checked_replace_from != owner_id
                ):
                    expires_at = datetime.fromtimestamp(
                        expiry_ts, tz=timezone.utc
                    ).strftime("%Y-%m-%dT%H:%M:%SZ")
                    _raise_alias_conflict(
                        alias=alias,
                        owner_id=owner_id,
                        expires_at=expires_at,
                    )
            self._entries[alias] = (target_id, role, caps, now + ttl_sec)

    def unregister(self, alias: str) -> bool:
        with self._lock:
            return self._entries.pop(alias, None) is not None

    def resolve(
        self,
        alias: str,
        *,
        probe: Optional[LivenessProbe] = None,
    ) -> Optional[str]:
        now = datetime.now(timezone.utc).timestamp()
        with self._lock:
            entry = self._entries.get(alias)
            if entry is None:
                return None
            target_id, _, _, expiry_ts = entry
            if expiry_ts <= now:
                return None

        if probe is not None and not probe.is_alive(target_id):
            return None

        return target_id

    def list_active(
        self,
        *,
        probe: Optional[LivenessProbe] = None,
    ) -> list[Recipient]:
        now = datetime.now(timezone.utc).timestamp()
        recipients: list[Recipient] = []

        with self._lock:
            items = list(self._entries.items())

        for alias, (target_id, role, caps, expiry_ts) in items:
            if expiry_ts <= now:
                continue
            if probe is not None and not probe.is_alive(target_id):
                continue
            recipients.append(
                {
                    "alias": alias,
                    "role": role,
                    "capabilities": dict(caps),
                }
            )

        return sorted(recipients, key=lambda r: r["alias"])

    def is_registered_id(
        self,
        target_id: str,
        *,
        probe: Optional[LivenessProbe] = None,
    ) -> bool:
        """Return True iff `target_id` has an active, unexpired entry and passes `probe`."""
        if not isinstance(target_id, str) or not target_id.strip():
            return False
        if not is_safe_path_id(target_id):
            return False

        now_ts = datetime.now(timezone.utc).timestamp()
        matched = False
        with self._lock:
            for tid, _role, _caps, expiry_ts in self._entries.values():
                if tid == target_id and expiry_ts > now_ts:
                    matched = True
                    break
        if not matched:
            return False
        return True if probe is None else bool(probe.is_alive(target_id))
