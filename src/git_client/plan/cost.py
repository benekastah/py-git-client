"""What a plan's nodes weigh, in nanoseconds, for its cost reports and the tests that check
them: rough numbers, meant to be calibrated from measured durations of each kind of node (a
PerformanceRecorder's). Only a process start dominating matters to the plan's own decisions.
"""

import sys

process_spawn_cost: dict[str, int] = {
    "linux": 1_000_000,  # measured here: `git rev-parse HEAD` 1.0 ms, `for-each-ref` 2 ms
    "macos": 5_000_000,  # 4-7 ms (AGENTS.md)
    "windows": 24_000_000,  # about 24 ms on GitHub's runners (AGENTS.md)
}
"""Starting one ordinary git process, by system."""

disk_io_cost: dict[str, int] = {
    "linux": 20_000,  # unmeasured: a small read, page-cached, through Python
    "macos": 50_000,  # unmeasured
    "windows": 100_000,  # unmeasured
}
"""One small ordinary disk read in-process (libgit2's: a read the client's backend answers
without git), by system."""

thread_start_cost: dict[str, int] = {
    "linux": 60_000,  # unmeasured
    "macos": 80_000,  # unmeasured
    "windows": 120_000,  # unmeasured
}
"""Starting one Python thread and getting it running, by system: what a round's groups must
save by overlapping, for each thread, for the plan to run them in threads (see Plan)."""

node_base_cost = 100
"""What every node weighs besides: a Python-level operation, about 100 ns."""

system = {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux")
"""The system whose weights apply (tests set it to compare profiles)."""


def process_start() -> int:
    """What starting a process weighs on `system`."""
    return process_spawn_cost[system]


def disk_io() -> int:
    """What a small disk read weighs on `system`."""
    return disk_io_cost[system]


def thread_start() -> int:
    """What starting a thread weighs on `system`."""
    return thread_start_cost[system]
