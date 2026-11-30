"""Fake nodes, plans and checks the plan's tests share."""

import contextlib
import random
from collections.abc import Hashable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Self, override

import pytest

import git_client.plan.cost
from git_client import Git, switch
from git_client.plan import (
    ConfigValue,
    Effect,
    ExecutionException,
    LocalRef,
    Map,
    Node,
    NotExecuted,
    Plan,
    Resource,
    Value,
)

# Cost reductions the optimizer must keep: scenario -> the least share of a plan's initial
# cost it saves, on every profile's weights (COST_REDUCTIONS_BY_PROFILE where a profile's
# differs). Each is what the optimizer achieves now less a margin of about a tenth of the
# plan's cost. A node family adds one at least (see docs/plan.md, Testing); lowering one
# says why.
COST_REDUCTIONS = {
    "reads in one process": 0.7,  # 5 reads: 1 process, against 5
    # 3 writes, the last after a read: the read first, then 1 write, against 4 (without
    # hoisting the read first: the read and 2 writes, then 1: 3)
    "a read hoisted over writes": 0.4,
    "nothing to batch": 0.0,  # a write, a read it needs: 2 processes either way
    # 5 in-process reads, which share their disk read: 1 against 5, with no process saved
    "in-process reads": 0.7,
    # 5 config reads, libgit2's (Backend.SMART): one read of the config files, against 5
    "config reads in one read": 0.7,
}

COST_REDUCTIONS_BY_PROFILE: dict[tuple[str, str], float] = {
    # A disk read as cheap as a node's own work: sharing it saves less (0.4 of the plan).
    ("in-process reads", "spawn:io 10000:1"): 0.3,
    ("config reads in one read", "spawn:io 10000:1"): 0.5,  # 0.6 of the plan
}

# The weights the tests use: each system's, and two extremes of a process start against a
# disk read (spawn:io), set by use_profile.
COST_PROFILES = {
    "linux": None,
    "macos": None,
    "windows": None,
    "spawn:io 10:1": (1_000_000, 100_000),
    "spawn:io 10000:1": (1_000_000, 100),
}


def use_profile(monkeypatch: pytest.MonkeyPatch, profile: str) -> None:
    """Weigh the plan's nodes as COST_PROFILES' `profile` says."""
    weights = COST_PROFILES[profile]
    if weights is not None:
        spawn, io = weights
        monkeypatch.setitem(git_client.plan.cost.process_spawn_cost, profile, spawn)
        monkeypatch.setitem(git_client.plan.cost.disk_io_cost, profile, io)
    monkeypatch.setattr(git_client.plan.cost, "system", profile)


def fail() -> int:
    raise ZeroDivisionError


class Broken(Map[int]):
    """A Map (int of its input, if any) whose `hook` raises when the plan asks it, or that
    settles as failed, for the hook "settle": each time, or with `once`, the first time
    only."""

    def __init__(self, hook: str, *inputs: Node[int], once: bool = False) -> None:
        super().__init__(int, *inputs)
        self.hook = hook
        self.once = once
        self.failed = False

    def _fails(self, name: str) -> bool:
        if name != self.hook or (self.once and self.failed):
            return False
        self.failed = True
        return True

    def _ask(self, name: str) -> None:
        if self._fails(name):
            raise ZeroDivisionError(name)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        self._ask("batch_key")
        return super().batch_key(plan)

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        self._ask("reads")
        return super().reads(plan)

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        self._ask("writes")
        return super().writes(plan)

    @override
    def settle(self, plan: Plan, before: Sequence[Node[object]]) -> bool:
        if not self._fails("settle"):
            return False
        plan.fail(self, ZeroDivisionError("settle"))
        return True


@dataclass(frozen=True)
class Cell(Resource):
    """A cell of a test's cells."""

    name: str


class Put(Effect[int]):
    """Sets a cell, named by a node's value (so what it writes is known only once that
    has run), to its source's value plus one; puts run as one group (a process, as far as
    costs go)."""

    def __init__(
        self,
        cells: dict[str, int],
        name: Node[str],
        source: Node[int],
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(after)
        self.cells, self.name, self.source = cells, name, source

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.name, self.source)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return "put"

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return (Cell(self.name.get()),)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            node.cells[node.name.get()] = node.source.get() + 1
            plan.set_result(node, node.cells[node.name.get()])


class Take(Effect[int]):
    """A cell's value; takes run as one group (a process, as far as costs go)."""

    def __init__(
        self, cells: dict[str, int], name: str, after: Iterable[Node[object]] = ()
    ) -> None:
        super().__init__(after)
        self.cells, self.name = cells, name

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return "take"

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return (Cell(self.name),)

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            plan.set_result(node, node.cells.get(node.name, 0))


class Peek(Take):
    """A Take answered in-process: no process, one disk read for its whole group (as a
    config read libgit2 answers)."""

    @override
    @classmethod
    def starts_process(cls, plan: Plan) -> bool:
        return False

    @override
    @classmethod
    def disk_reads(cls, nodes: Sequence[Node[object]], plan: Plan) -> int:
        return 1


class Stamp(Effect[int]):
    """Sets a cell to `value`: a repeat of an earlier stamp of the cell, with nothing between
    that writes it, settles as that one (as a repeated push does)."""

    def __init__(
        self, cells: dict[str, int], name: str, value: int, after: Iterable[Node[object]] = ()
    ) -> None:
        super().__init__(after)
        self.cells, self.name, self.value = cells, name, value

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return (Cell(self.name),)

    @override
    def settle(self, plan: Plan, before: Sequence[Node[object]]) -> bool:
        for earlier in reversed(before):
            if isinstance(earlier, Stamp) and (earlier.name, earlier.value) == (
                self.name,
                self.value,
            ):
                plan.copy_outcome(self, earlier)
                return True
            between = plan.access(earlier)
            if between is None or Cell(self.name) in between.writes:
                return False
        return False

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            node.cells[node.name] = node.value
            plan.set_result(node, node.value)


class Barrier(Effect[int]):
    """Declares nothing, so it may conflict with everything: 0, or, given cells, sets cell x
    to cell y's value plus 10 (so a node moved past it reads or writes the wrong value)."""

    def __init__(
        self, cells: dict[str, int] | None = None, after: Iterable[Node[object]] = ()
    ) -> None:
        super().__init__(after)
        self.cells = cells

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            if node.cells is None:
                plan.set_result(node, 0)
            else:
                node.cells["x"] = node.cells.get("y", 0) + 10
                plan.set_result(node, node.cells["x"])


class Lasting(Barrier):
    """A Barrier that can't be undone."""

    irreversible = True


class Interrupting(Lasting):
    """A Barrier that can't be undone, interrupted (Ctrl-C) as it first runs."""

    def __init__(self) -> None:
        super().__init__()
        self.interrupts = True

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Any], plan: Plan) -> None:
        if any(node.interrupts for node in nodes):
            for node in nodes:
                node.interrupts = False
            raise KeyboardInterrupt
        super().execute_group(nodes, plan)


class FailingWrite(Effect[None]):
    """Fails at once, declaring that it writes a cell no other node uses."""

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return (Cell("plan-test-failing"),)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        raise ZeroDivisionError


class SwitchHead(Effect[None]):
    """Switches to another branch (`switch`): declares that it writes HEAD."""

    def __init__(self, branch: str) -> None:
        super().__init__()
        self.branch = branch

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return (LocalRef("HEAD"),)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            switch(plan.git, node.branch, quiet=True)
            plan.set_result(node, None)


def cell_of(number: int) -> str:
    return "xy"[number % 2]


def random_node(
    rng: random.Random, cells: dict[str, int], nodes: list[Node[object]], numbers: list[Node[int]]
) -> None:
    """Add to `nodes` a random put (to a cell named by an earlier node, at times), take,
    stamp, barrier, or node that fails once as the plan asks it, after earlier nodes at
    times."""
    name = rng.choice("xy")
    after: list[Node[object]] = [node for node in nodes if rng.random() < 0.2]
    kind = rng.random()
    node: Node[int]
    if kind < 0.3:
        named: Node[str] = Value(name)
        if numbers and rng.random() < 0.5:
            named = Map(cell_of, rng.choice(numbers))
            nodes.append(named)
        node = Put(cells, named, rng.choice([*numbers, Value(rng.randrange(10))]), after)
    elif kind < 0.6:
        node = Take(cells, name, after)
    elif kind < 0.85:
        node = Stamp(cells, name, rng.randrange(2), after)
    elif kind < 0.95:
        node = Barrier(cells, after)
    else:
        hook = rng.choice(["batch_key", "reads", "writes", "settle"])
        inputs = [rng.choice(numbers)] if numbers and rng.random() < 0.5 else []
        node = Broken(hook, *inputs, once=True)
    nodes.append(node)
    numbers.append(node)


def run_random_plan(
    seed: int, git: Git, reorder: bool
) -> tuple[list[str], dict[str, int], list[str], dict[str, int]]:
    """A plan of random nodes, added in a random order, run, then given more and run again
    (which runs again what failed): each node's outcome and the cells after each run."""
    rng = random.Random(seed)
    cells: dict[str, int] = {}
    nodes: list[Node[object]] = []
    numbers: list[Node[int]] = []
    plan = Plan(git, reorder=reorder)
    runs: list[tuple[list[str], dict[str, int]]] = []
    for count in (12, 4):
        added = len(nodes)
        for _ in range(count):
            random_node(rng, cells, nodes, numbers)
        for node in rng.sample(nodes[added:], len(nodes) - added):
            plan.add(node)
        with contextlib.suppress(ExecutionException):
            plan.execute()
        assert plan.optimized_cost <= plan.initial_cost, seed
        runs.append(([outcome(node) for node in nodes], dict(cells)))
    return runs[0][0], runs[0][1], runs[1][0], runs[1][1]


def outcome(node: Node[object]) -> str:
    """What became of a node: its result, its error, or that it didn't run."""
    try:
        result = node.get()
    except NotExecuted as failed:
        return f"failed: {type(failed.__cause__).__name__}" if failed.__cause__ else "not run"
    return repr(result)


def assert_cost_reduced(plan: Plan, at_least: float) -> None:
    """Assert that the plan, once run, cost at most what its nodes do run each alone, and
    saved at least `at_least` of it: exactly nothing where `at_least` is 0."""
    report = plan.report()
    assert report.optimized <= report.initial, report
    if at_least:
        assert 1 - report.ratio >= at_least, report
    else:
        assert report.ratio == 1, report


def cost_scenario(name: str, git: Git) -> Plan:
    """The plan of a COST_REDUCTIONS scenario: of fake nodes, or of real ones, on `git`."""
    cells: dict[str, int] = {}
    plan = Plan(git)
    if name == "reads in one process":
        for cell in "abcde":
            plan.add(Take(cells, cell))
    elif name == "a read hoisted over writes":
        plan.add(Put(cells, Value("c"), Value(0)))
        plan.add(Put(cells, Value("d"), Value(0)))
        plan.add(Put(cells, Value("e"), Take(cells, "x")))
    elif name == "in-process reads":
        for cell in "abcde":
            plan.add(Peek(cells, cell))
    elif name == "config reads in one read":
        for key in "abcde":
            plan.add(ConfigValue(f"example.{key}"))
    else:
        plan.add(Put(cells, Value("c"), Take(cells, "x")))
    return plan
