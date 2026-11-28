"""What a plan's nodes cost, in process equivalents: a git process is 1.

Heuristic placeholders, not measurements of this machine: starting git costs about 1 ms on
Linux, 4-7 ms on macOS and about 24 ms on GitHub's Windows runners (see AGENTS.md), and a
Python operation in memory about 0.0001 ms. Only their order of magnitude matters to the
plan (a process dwarfs the rest); measured durations of each kind of node (from a
PerformanceRecorder) could calibrate them later.
"""

PROCESS = 1.0
"""A git process."""

IN_PROCESS_IO = 0.05
"""Work in-process that reads or writes the disk (pygit2): unmeasured."""

MEMORY = 0.001
"""Work in memory, with no process and no I/O (a Map, a Value, an answer the plan knew)."""

BATCH_MEMBER = 0.01
"""What each node adds to a group's one process: so a batch is cheaper than a process each,
but not free."""
