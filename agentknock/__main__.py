# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
agentknock __main__ entry point.

Allows running `python -m agentknock op` and `python -m agentknock watch` from the command line.
"""
from agentknock.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
