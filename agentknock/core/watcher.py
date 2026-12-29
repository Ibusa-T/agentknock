# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
agentknock core.watcher — Resident Watcher with In-Memory Cooldown & Safe Marker Lifecycle.

Implements R-M1〜R-M4 Lifecycle Invariants:
- R-M1: If `adapter.consumes_marker_on_wake == False`, Watcher NEVER unlinks
  `undelivered/<id>` after wake(); the receiving agent process owns dequeue/unlink.
  Only if `adapter.consumes_marker_on_wake == True`, Watcher unlinks after wake().
- In-Memory Cooldown: `_woken_at[message_id]` suppresses duplicate wake() calls
  for `rewake_cooldown_sec` (default 60s) without deleting the disk marker.
- Exponential Backoff: Retries transient wake failures with capped exponential delay,
  then quarantines exhausted or malformed messages via `mailbox.dead_letter_store`.
- Owner Busy: While the adapter withholds the wake for the agent's human owner
  (`OWNER_BUSY_WAKE_REASONS`), the message is never quarantined. It stays in the
  inbox and the worker checks again after the same backoff delays, without
  sleeping, so other messages are not held up.
- R-M3/R-M4: Structured audit events (`WOKEN`, `CONSUMED`, `RETRY`, `DEFERRED`, `DEAD_LETTER`, `REAPED`)
  written to `audit.jsonl`, plus a stale marker reaper.
- Non-blocking Dispatch Queue: `enqueue(marker_path)` decouples Notifier event loops
  from adapter execution.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import queue
import threading
import time
from typing import Any, Callable, Dict, NamedTuple, Optional, Set

from agentknock._contract import (
    AGY_BASE_SUBDIR,
    DeliveryAdapter,
    Notifier,
)
from agentknock.core.mailbox import Mailbox
from agentknock.core.pathsafe import is_safe_path_id

# `last_wake_detail["reason"]` values that mean the agent is alive but its owner has
# to finish something first: answer a question on screen, or stop typing.
OWNER_BUSY_WAKE_REASONS = frozenset({"not_at_input_prompt", "deferred_user_typing"})


class _Deferred(NamedTuple):
    marker: Path
    due: float  # monotonic time of the next check
    checks: int


class ResidentWatcher:
    """
    Receiver-side resident watcher managing the notification-to-wake pipeline.
    """

    def __init__(
        self,
        mailbox: Mailbox,
        adapter: DeliveryAdapter,
        notifier: Optional[Notifier] = None,
        *,
        audit_log_path: Optional[Path] = None,
        rewake_cooldown_sec: float = 60.0,
        base_backoff_sec: float = 0.5,
        backoff_factor: float = 2.0,
        max_backoff_sec: float = 8.0,
        max_attempts: int = 5,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.mailbox = mailbox
        self.adapter = adapter
        self.notifier = notifier

        self.audit_log_path = audit_log_path or (
            Path.home() / AGY_BASE_SUBDIR / "audit.jsonl"
        )
        self.rewake_cooldown_sec = max(0.0, rewake_cooldown_sec)
        self.base_backoff_sec = max(0.0, base_backoff_sec)
        self.backoff_factor = max(1.0, backoff_factor)
        self.max_backoff_sec = max(0.0, max_backoff_sec)
        self.max_attempts = max(1, max_attempts)
        self._clock = clock
        self._sleep = sleep_fn

        self._lock = threading.Lock()
        self._in_flight: Set[str] = set()
        self._woken_at: Dict[str, float] = {}  # message_id -> monotonic timestamp
        self._deferred: Dict[str, _Deferred] = {}  # messages waiting for the owner

        # Asynchronous dispatch queue
        self._queue: queue.Queue[Path] = queue.Queue()
        self._running = False
        self._worker_thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """Start the background dispatch worker thread."""
        with self._lock:
            if self._running:
                return
            self._running = True
            self._worker_thread = threading.Thread(
                target=self._worker_loop,
                name="agentknock-watcher-worker",
                daemon=True,
            )
            self._worker_thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Stop the background dispatch worker thread."""
        with self._lock:
            if not self._running:
                return
            self._running = False

        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=timeout)

    def enqueue(self, marker_path: Path | str) -> None:
        """
        Non-blocking enqueue for Notifier callbacks.
        If the worker thread is running, the marker is pushed to the queue;
        otherwise, it is processed synchronously on_undelivered().
        """
        p = Path(marker_path)
        with self._lock:
            running = self._running

        if running:
            self._queue.put(p)
        else:
            self.on_undelivered(p)

    def _worker_loop(self) -> None:
        while True:
            with self._lock:
                if not self._running and self._queue.empty():
                    break
                if self._running:
                    self._enqueue_due_messages()
            try:
                marker = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue

            try:
                self.on_undelivered(marker)
            except Exception:
                pass
            finally:
                self._queue.task_done()

    def _enqueue_due_messages(self) -> None:
        """Queue the waiting messages whose next check is due. Caller holds `_lock`."""
        now = self._clock()
        for message_id, waiting in self._deferred.items():
            if now >= waiting.due:
                self._deferred[message_id] = waiting._replace(due=float("inf"))
                self._queue.put(waiting.marker)

    def _append_audit(
        self,
        *,
        event: str,
        message_id: str,
        sender: str = "",
        recipient: str = "",
        attempts: int = 0,
        reason: str = "",
        tier: Optional[str] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        record: Dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "event": event,
            "message_id": message_id,
            "sender": sender,
            "recipient": recipient,
            "attempts": attempts,
            "reason": reason,
        }
        if tier is not None:
            record["tier"] = tier
        if extra:
            record.update(extra)

        try:
            self.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.audit_log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _compute_backoff(self, attempt: int) -> float:
        try:
            delay = self.base_backoff_sec * (self.backoff_factor ** max(0, attempt - 1))
        except OverflowError:  # an owner who has been away for hours
            return self.max_backoff_sec
        return min(delay, self.max_backoff_sec)

    def _quarantine_validation_failed(self, marker: Path, message_id: str) -> bool:
        dl_path, tier = self.mailbox.dead_letter_store.quarantine(
            marker,
            message_id=message_id,
            recipient_id="",
            sender_id="",
            attempts=1,
            reason="validation_failed",
        )
        self._append_audit(
            event="DEAD_LETTER",
            message_id=message_id,
            attempts=1,
            reason="validation_failed",
            tier=tier,
            extra={"dead_letter_path": str(dl_path)},
        )
        return False

    def on_undelivered(self, marker_path: Path | str) -> bool:
        """
        Main pipeline entry point triggered when an `undelivered/<Message-ID>` marker is created.
        """
        marker = Path(marker_path)
        message_id = marker.name.removesuffix(".json")

        with self._lock:
            # 1. At-most-once cooldown: check if this message was recently woken
            now = self._clock()
            last_woken = self._woken_at.get(message_id)
            if last_woken is not None and (now - last_woken) < self.rewake_cooldown_sec:
                return True  # Suppressed by in-memory cooldown (no duplicate wake)

            # 2. Concurrency lock: do not process the same message in parallel
            if message_id in self._in_flight:
                return False
            self._in_flight.add(message_id)
            waiting = self._deferred.pop(message_id, None)

        defer = False
        try:
            if not marker.exists():
                if waiting is None:
                    return False
                self._append_audit(
                    event="CONSUMED",
                    message_id=message_id,
                    reason="consumed_externally",
                )
                return True

            # Validate message payload (Layer 1: mailbox, Layer 2: watcher recipient check)
            msg_data = self.mailbox.validate_marker(marker)
            if not msg_data or not isinstance(msg_data, dict):
                return self._quarantine_validation_failed(marker, message_id)

            raw_recipient = msg_data.get("recipient")
            if not is_safe_path_id(raw_recipient):
                return self._quarantine_validation_failed(marker, message_id)

            recipient_id = str(raw_recipient)
            sender_id = str(msg_data.get("sender", ""))

            # Retry loop with exponential backoff
            for attempt in range(1, self.max_attempts + 1):
                if not marker.exists():
                    # Consumed by receiver process while waiting for retry
                    with self._lock:
                        self._woken_at[message_id] = self._clock()
                    self._append_audit(
                        event="CONSUMED",
                        message_id=message_id,
                        sender=sender_id,
                        recipient=recipient_id,
                        attempts=attempt,
                        reason="consumed_externally",
                    )
                    return True

                # Dispatch wake() — Note: wake takes ONLY target_id (A1 / R2)
                woken = self.adapter.wake(recipient_id)
                if woken:
                    with self._lock:
                        self._woken_at[message_id] = self._clock()

                    self._append_audit(
                        event="WOKEN",
                        message_id=message_id,
                        sender=sender_id,
                        recipient=recipient_id,
                        attempts=attempt,
                        reason="ok",
                    )

                    # R-M1: Marker consumption contract
                    if self.adapter.consumes_marker_on_wake:
                        try:
                            if marker.exists():
                                marker.unlink()
                        except OSError:
                            pass
                        self._append_audit(
                            event="CONSUMED",
                            message_id=message_id,
                            sender=sender_id,
                            recipient=recipient_id,
                            attempts=attempt,
                            reason="consumed_by_adapter",
                        )
                    else:
                        # R-M1: DO NOT UNLINK! The receiving process owns dequeue.
                        pass

                    return True

                # Wake failed; prepare for retry
                wake_detail = getattr(self.adapter, "last_wake_detail", None)
                wake_extra: Optional[Dict[str, Any]] = None
                if isinstance(wake_detail, dict) and wake_detail.get("reason"):
                    wake_extra = {
                        "wake_reason": str(wake_detail["reason"]),
                        "win32_error": int(wake_detail.get("win32_error", 0)),
                    }

                if wake_extra and wake_extra["wake_reason"] in OWNER_BUSY_WAKE_REASONS:
                    defer = True
                    if waiting is None:
                        self._append_audit(
                            event="DEFERRED",
                            message_id=message_id,
                            sender=sender_id,
                            recipient=recipient_id,
                            attempts=attempt,
                            reason="waiting_for_owner",
                            extra=wake_extra,
                        )
                    return False

                if attempt < self.max_attempts:
                    backoff = self._compute_backoff(attempt)
                    self._append_audit(
                        event="RETRY",
                        message_id=message_id,
                        sender=sender_id,
                        recipient=recipient_id,
                        attempts=attempt,
                        reason=f"wake_failed_backoff_{backoff:.2f}s",
                        extra=wake_extra,
                    )
                    if backoff > 0.0:
                        self._sleep(backoff)

            # Max attempts exhausted -> quarantine to dead letter
            last_detail = getattr(self.adapter, "last_wake_detail", None)
            dl_extra: Dict[str, Any] = {}
            if isinstance(last_detail, dict) and last_detail.get("reason"):
                dl_extra["wake_reason"] = str(last_detail["reason"])
                dl_extra["win32_error"] = int(last_detail.get("win32_error", 0))

            dl_path, tier = self.mailbox.dead_letter_store.quarantine(
                marker,
                message_id=message_id,
                recipient_id=recipient_id,
                sender_id=sender_id,
                attempts=self.max_attempts,
                reason="max_attempts_exhausted",
            )
            dl_extra["dead_letter_path"] = str(dl_path)
            self._append_audit(
                event="DEAD_LETTER",
                message_id=message_id,
                sender=sender_id,
                recipient=recipient_id,
                attempts=self.max_attempts,
                reason="max_attempts_exhausted",
                tier=tier,
                extra=dl_extra,
            )
            return False

        except Exception:
            # An unexpected error must not end the wait for the owner.
            defer = waiting is not None
            raise

        finally:
            with self._lock:
                self._in_flight.discard(message_id)
                if defer:
                    checks = waiting.checks + 1 if waiting else 1
                    due = self._clock() + self._compute_backoff(checks)
                    self._deferred[message_id] = _Deferred(marker, due, checks)

    def reap_stale_markers(
        self,
        undelivered_dir: Path,
        *,
        stale_marker_ttl_sec: float = 300.0,
    ) -> list[str]:
        """
        R-M3/R-M4: Clean up orphan markers that have exceeded stale_marker_ttl_sec.
        Messages waiting for the agent's owner are not orphans and are kept.
        Returns list of reaped message IDs.
        """
        if not undelivered_dir.is_dir():
            return []

        reaped: list[str] = []
        now = time.time()
        with self._lock:
            waiting = set(self._deferred) | self._in_flight

        for marker in undelivered_dir.iterdir():
            if not marker.is_file() or marker.name.startswith("."):
                continue
            if marker.name.removesuffix(".json") in waiting:
                continue
            try:
                mtime = marker.stat().st_mtime
                if (now - mtime) > stale_marker_ttl_sec:
                    mid = marker.name
                    marker.unlink()
                    reaped.append(mid)
                    self._append_audit(
                        event="REAPED",
                        message_id=mid,
                        reason="stale_marker_ttl_exceeded",
                    )
            except OSError:
                pass

        return reaped
