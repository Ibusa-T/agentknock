# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
A wake must never answer a question the agent is asking its human owner.

The wake nudge ends with Enter. If the agent is showing "Run this command?"
with "1. Yes" selected, that Enter approves the command. The guard therefore
injects only when the console shows the agent's own input box with nothing
typed in it, and refuses on any screen it does not recognise.

The screens below are transcribed from a real agy 1.6.4 console on Windows.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes

import pytest

from tests._platform import windows_console_only
from wakebit.adapters import _win_console_ctypes as wc
from tests.test_v034_user_typing_guard_and_runner import (
    _FakeKernel32Typing,
    _FakeUser32,
    _VALID_FT,
)

WIDTH = 80
RULE = "─" * WIDTH
SUBMIT_DELAY_SEC = 0.08

IDLE = ([RULE, "> Auto mode: edits & safe commands auto-approved", RULE, "? for shortcuts"], (2, 1))
IDLE_NO_HINT = ([RULE, ">", RULE, "? for shortcuts"], (2, 1))
NUDGE_TYPED = ([RULE, "> wake", RULE, ""], (6, 1))
NUDGE_WRAPPED = ([RULE, "> A new message arrived. Review your", "  inbox and begin.", RULE], (18, 2))
PERMISSION = (
    [
        "Command",
        RULE,
        "Requesting permission for:",
        "   node mk.js",
        "Run this command?",
        "> 1. Yes, run command",
        "  2. No, cancel",
        "  Navigate / tab Amend",
        "esc to cancel",
    ],
    (0, 8),
)
# agy counts "●" as one cell, but a Japanese Windows console draws it two cells
# wide. While such a mark blinks (a background command is running), the cursor
# sits one cell to the right of where agy means to put it.
HINT = "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)"
SHIFTED_HINT = ([RULE, HINT, RULE, "? for shortcuts"], (3, 1))
SHIFTED_NO_HINT = ([RULE, ">", RULE, "  ● [22:18:51] ping running"], (3, 1))
HALF_TYPED = ([RULE, "> half typed", RULE, ""], (12, 1))
PERMISSION_CURSOR_ON_CHOICE = (PERMISSION[0], (2, 5))
BLANK = (["", "", ""], (0, 1))
# Screens that resemble the input box but lack one of its marks.
NO_RULE_BELOW = ([RULE, "> ", "1. Yes, run command", ""], (2, 1))
NO_PROMPT_MARK = ([RULE, "  Confirm?", RULE, ""], (2, 1))
TITLED_RULES = (["─ Command ─", "> ", "─ end ─", ""], (2, 1))


class _ScreenKernel32(_FakeKernel32Typing):
    """Serves whole console screens; moves to the next one on a trigger."""

    def __init__(self, *screens, advance_on: str = "sleep") -> None:
        super().__init__()
        self._screens = list(screens)
        self._advance_on = advance_on
        self.written: list[int] = []
        self.read_error = 0

    def advance(self, trigger: str) -> None:
        if trigger == self._advance_on and len(self._screens) > 1:
            self._screens.pop(0)

    def GetConsoleScreenBufferInfo(self, h, csbi_ptr) -> int:
        csbi = ctypes.cast(
            csbi_ptr, ctypes.POINTER(wc.CONSOLE_SCREEN_BUFFER_INFO)
        ).contents
        rows, (x, y) = self._screens[0]
        csbi.dwSize.X, csbi.dwSize.Y = WIDTH, len(rows)
        csbi.dwCursorPosition.X, csbi.dwCursorPosition.Y = x, y
        return 1

    def ReadConsoleOutputCharacterW(self, h, buf, n, coord, read_ptr) -> int:
        if self.read_error:
            ctypes.set_last_error(self.read_error)
            return 0
        rows, _ = self._screens[0]
        if not 0 <= coord.Y < len(rows):
            return 0
        cells = rows[coord.Y].ljust(WIDTH)[coord.X : coord.X + n]
        for i, ch in enumerate(cells):
            buf[i] = ch
        ctypes.cast(read_ptr, ctypes.POINTER(wintypes.DWORD)).contents.value = len(cells)
        return 1

    def WriteConsoleInputW(self, h, recs, length, written_ptr) -> int:
        self.written.append(length)
        self.advance("write")
        return super().WriteConsoleInputW(h, recs, length, written_ptr)


def _inject(
    monkeypatch, *screens, text="wake", advance_on="sleep", read_error=0, **options
):
    fake = _ScreenKernel32(*screens, advance_on=advance_on)
    fake.read_error = read_error
    monkeypatch.setattr(wc, "_kernel32", fake)
    monkeypatch.setattr(wc, "_user32", _FakeUser32())

    def sleep(seconds: float) -> None:
        if seconds == wc.TYPING_RETRY_DELAY_SEC:
            fake.advance("sleep")
        elif seconds == SUBMIT_DELAY_SEC:
            fake.advance("submit")

    monkeypatch.setattr(wc.time, "sleep", sleep)
    result = wc.inject_console_input_verified(
        4242,
        _VALID_FT,
        text,
        submit_delay_sec=SUBMIT_DELAY_SEC,
        allowed_images=("agy.exe",),
        **options,
    )
    return result, fake


@windows_console_only
@pytest.mark.parametrize(
    "screen",
    [PERMISSION, PERMISSION_CURSOR_ON_CHOICE, BLANK],
    ids=["permission", "permission-cursor-on-choice", "unrecognised-blank"],
)
def test_nothing_is_typed_unless_the_input_box_is_showing(monkeypatch, screen):
    result, fake = _inject(monkeypatch, screen)
    assert result == (False, "not_at_input_prompt", 0)
    assert fake.written == []


@windows_console_only
@pytest.mark.parametrize("screen", [IDLE, IDLE_NO_HINT], ids=["hint", "no-hint"])
def test_empty_input_box_is_woken(monkeypatch, screen):
    result, fake = _inject(monkeypatch, screen, NUDGE_TYPED, advance_on="write")
    assert result == (True, "ok", 0)
    assert fake.written == [len("wake") * 2, 2]


@windows_console_only
@pytest.mark.parametrize(
    "screen", [SHIFTED_HINT, SHIFTED_NO_HINT], ids=["hint", "no-hint"]
)
def test_empty_input_box_is_woken_when_the_cursor_is_drawn_one_cell_off(
    monkeypatch, screen
):
    result, fake = _inject(monkeypatch, screen, NUDGE_TYPED, advance_on="write")
    assert result == (True, "ok", 0)
    assert fake.written == [len("wake") * 2, 2]


@windows_console_only
@pytest.mark.parametrize(
    "rows, cursor",
    [
        ([RULE, "> a", RULE, ""], (3, 1)),
        ([RULE, "> A", RULE, ""], (3, 1)),
        ([RULE, "> Aa", RULE, ""], (4, 1)),
        ([RULE, HINT + ".", RULE, ""], (3, 1)),
        ([RULE, HINT[:-1], RULE, ""], (3, 1)),
        ([RULE, HINT, RULE, ""], (4, 1)),
        ([RULE, ">", RULE, ""], (4, 1)),
        ([RULE, ">", "  second line", RULE], (3, 2)),
        ([RULE, ">", "", RULE], (3, 2)),
        ([RULE, ">", "  second line", RULE], (3, 1)),
        ([RULE, HINT, "  second line", RULE], (3, 1)),
    ],
    ids=[
        "one-letter", "one-capital", "two-letters", "longer-than-hint",
        "shorter-than-hint", "hint-two-off", "empty-two-off", "on-second-row",
        "on-empty-second-row", "text-below", "text-below-hint",
    ],
)
def test_a_shifted_cursor_is_not_taken_for_an_empty_box_when_text_may_be_there(
    monkeypatch, rows, cursor
):
    result, fake = _inject(monkeypatch, (rows, cursor))
    assert result[0] is False
    assert result[1] in ("deferred_user_typing", "not_at_input_prompt")
    assert fake.written == []


def test_windows_and_linux_agree_on_what_an_empty_input_box_shows():
    from wakebit.adapters import agy_tmux

    assert wc.EMPTY_INPUT_BOX_ROWS == agy_tmux._EMPTY_PROMPT_ROWS


@windows_console_only
def test_a_pending_key_still_defers_when_the_cursor_is_drawn_one_cell_off(monkeypatch):
    monkeypatch.setattr(wc, "_has_pending_console_key_input", lambda h: (True, 0))
    result, fake = _inject(monkeypatch, SHIFTED_HINT)
    assert result == (False, "deferred_user_typing", 0)
    assert fake.written == []


@windows_console_only
def test_wake_goes_through_once_the_owner_has_answered(monkeypatch):
    result, _ = _inject(monkeypatch, PERMISSION, IDLE)
    assert result == (True, "ok", 0)


@windows_console_only
def test_enter_is_withheld_if_a_question_appears_after_the_text(monkeypatch):
    result, fake = _inject(monkeypatch, IDLE, PERMISSION, advance_on="write")
    assert result == (False, "not_at_input_prompt", 0)
    assert fake.written == [len("wake") * 2]


@windows_console_only
def test_enter_is_sent_when_the_nudge_wraps_in_a_narrow_window(monkeypatch):
    result, fake = _inject(monkeypatch, IDLE, NUDGE_WRAPPED, advance_on="write")
    assert result == (True, "ok", 0)
    assert len(fake.written) == 2


@windows_console_only
def test_opting_out_of_the_typing_check_still_never_answers_a_question(monkeypatch):
    result, fake = _inject(monkeypatch, PERMISSION, respect_user_typing=False)
    assert result == (False, "not_at_input_prompt", 0)
    assert fake.written == []


@windows_console_only
def test_opting_out_withholds_enter_if_a_question_appears_after_the_text(monkeypatch):
    result, fake = _inject(
        monkeypatch, IDLE, PERMISSION, advance_on="write", respect_user_typing=False
    )
    assert result == (False, "not_at_input_prompt", 0)
    assert fake.written == [len("wake") * 2]


@windows_console_only
def test_opting_out_still_wakes_over_a_half_typed_line(monkeypatch):
    result, fake = _inject(monkeypatch, HALF_TYPED, respect_user_typing=False)
    assert result == (True, "ok", 0)
    assert len(fake.written) == 2


@pytest.mark.parametrize("respect_user_typing", [True, False])
@pytest.mark.parametrize(
    "screen",
    [NO_RULE_BELOW, NO_PROMPT_MARK, TITLED_RULES],
    ids=["no-rule-below", "no-prompt-mark", "titled-rules"],
)
def test_a_screen_that_only_resembles_the_input_box_is_refused(
    monkeypatch, screen, respect_user_typing
):
    result, fake = _inject(monkeypatch, screen, respect_user_typing=respect_user_typing)
    assert result[0] is False
    assert fake.written == []


@windows_console_only
@pytest.mark.parametrize("respect_user_typing", [True, False])
def test_enter_without_text_never_answers_a_question(monkeypatch, respect_user_typing):
    result, fake = _inject(
        monkeypatch, PERMISSION, text="", respect_user_typing=respect_user_typing
    )
    assert result == (False, "not_at_input_prompt", 0)
    assert fake.written == []


@windows_console_only
@pytest.mark.parametrize("respect_user_typing", [True, False])
def test_enter_without_text_is_withheld_if_a_question_appears_first(
    monkeypatch, respect_user_typing
):
    result, fake = _inject(
        monkeypatch,
        IDLE,
        PERMISSION,
        text="",
        advance_on="submit",
        respect_user_typing=respect_user_typing,
    )
    assert result == (False, "not_at_input_prompt", 0)
    assert fake.written == []


@windows_console_only
def test_an_unreadable_screen_is_reported_as_a_failed_check(monkeypatch):
    result, fake = _inject(monkeypatch, IDLE, read_error=5, respect_user_typing=False)
    assert result == (False, "user_typing_check_failed", 5)
    assert fake.written == []
