# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""CLI forwarding shim for the deprecated `agentknock` command."""
from __future__ import annotations

import sys
from typing import Optional, Sequence

from agentknock.cli import main as _wakebit_main


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Print a short rename notice to stderr and forward to `wakebit.cli.main`."""
    print(
        "agentknock は wakebit に改名されました（旧名のサポートは 2027-03-31 まで）\n"
        "agentknock was renamed to wakebit (support for the old name ends on 2027-03-31)",
        file=sys.stderr,
        flush=True,
    )
    return _wakebit_main(argv)
