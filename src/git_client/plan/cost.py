"""What a plan's nodes weigh, for its cost reports and the tests that check them: about a
microsecond for work in memory (1), plus what starting a process and disk I/O add.

Placeholders, to calibrate from measured durations of each kind of node (from a
PerformanceRecorder): starting git takes about 1 ms on Linux, 4-7 ms on macOS and about
24 ms on GitHub's Windows runners (see AGENTS.md); disk I/O in-process (pygit2) is
unmeasured. Only a process dominating matters to the plan's own decisions.
"""

import sys

PROCESS_START: dict[str, float] = {"linux": 1000.0, "darwin": 5000.0, "win32": 24000.0}
"""Starting a process, by `sys.platform`."""

DISK_IO = 100.0
"""Disk I/O in-process (pygit2): unmeasured."""

MEMORY = 1.0
"""Work in memory, with no process and no I/O: what every node adds."""

platform = sys.platform
"""The system whose weights apply (tests set it to compare systems)."""


def process_start() -> float:
    """What starting a process weighs on `platform` (Linux's, elsewhere)."""
    return PROCESS_START.get(platform, PROCESS_START["linux"])
