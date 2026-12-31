# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Marks for tests that depend on the operating system."""
from __future__ import annotations

import sys

import pytest

# These tests call the console code with fake Win32 functions. On other systems that
# code stops at its first line (`win_console_unavailable`), so there is nothing to test;
# waking on Linux is covered by test_agy_tmux.py.
windows_console_only = pytest.mark.skipif(
    sys.platform != "win32", reason="drives the Windows console code, which is not used here"
)

# These tests check code shared by every system, with a fake put in place of the Windows
# adapter. On Linux wakebit picks the tmux adapter, so the fixture makes the fake apply.
uses_console_adapter = pytest.mark.usefixtures("console_adapter_everywhere")
