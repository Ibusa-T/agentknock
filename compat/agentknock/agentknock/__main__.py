# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Entry point for `python -m agentknock` forwarding to `wakebit`."""
from __future__ import annotations

from agentknock._compat_cli import main

if __name__ == "__main__":
    raise SystemExit(main())
