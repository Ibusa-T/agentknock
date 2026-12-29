#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fixed-path entry to `agentknock.ops` for running from a source checkout.

The command line, JSON output and exit codes are those of `agentknock op`.
Importing this module gives the `agentknock.ops` module itself, so a name
patched on `run_op` is patched where the code runs.
"""
from __future__ import annotations

from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agentknock import ops as _ops  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(_ops.main(prog="run_op.py"))

sys.modules[__name__] = _ops
