# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
wakebit __main__ entry point.

Allows running `python -m wakebit op` and `python -m wakebit watch` from the command line.
"""
from wakebit.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
