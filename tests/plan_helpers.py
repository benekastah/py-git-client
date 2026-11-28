"""Fake nodes, plans and checks the plan's tests share."""

import random
import subprocess
import time
from collections.abc import Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Self, cast, override

import pytest

import git_client.plan.cost
from git_client import (
    Arg,
    ConfigSet,
    ConfigUnset,
    EnvValue,
    Git,
    PushRef,
)
from git_client.client import Started
from git_client.plan import (
    CONFIG,
    ConfigValue,
    Effect,
    ExecutionException,
    LocalRef,
    Map,
    Node,
    NotExecuted,
    Plan,
    Push,
    Resource,
    Value,
    WriteConfig,
)
from git_client.plan.pushing import ConflictingPushes
from git_client.testing import GitCall

PUSH = ["-c", "core.abbrev=no", "push", "--porcelain"]


# Cost reductions the optimizer must keep: scenario -> the least share of a plan's initial
# cost it saves, on every profile's weights (COST_REDUCTIONS_BY_PROFILE where a profile's
# differs: none yet, as no node does disk I/O). Each is what the optimizer achieves now less
# a margin of about a tenth of the plan's cost. A node family adds one at least (see
# docs/plan.md, Testing); lowering one says why.
COST_REDUCTIONS = {
    "pushes to one remote": 0.7,  # 5 pushes: 1 process, against 5
    "config reads": 0.7,  # 5 reads: 1 process, against 5
    # 3 pushes, the last forced as a read says: the read first, then 1 push, against 4
    # (without hoisting reads first, the read and 2 pushes, then 1: 3)
    "a read hoisted over pushes": 0.4,
    "nothing to batch": 0.0,  # a push, a read it needs: 2 processes either way
}


COST_REDUCTIONS_BY_PROFILE: dict[tuple[str, str], float] = {}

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


def remote_tip(git: Git, remote: str, branch: str) -> str:
    return Git(Path(git.directory).parent / f"{remote}.git").run("rev-parse", branch)


def pushes(calls: list[GitCall]) -> list[GitCall]:
    return [call for call in calls if call[:4] == PUSH]


def fail() -> int:
    raise ZeroDivisionError


class Broken(Map[int]):
    """A Map whose `hook` raises when the plan asks it."""

    def __init__(self, hook: str) -> None:
        super().__init__(int)
        self.hook = hook

    def _ask(self, name: str) -> None:
        if name == self.hook:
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


class SetConfig(Effect[None]):
    """Sets a config key, noting in `events` when it starts and ends: declares that it
    writes config."""

    def __init__(
        self,
        key: str,
        value: str,
        *,
        after: Iterable[Node[object]] = (),
        events: list[str] | None = None,
    ) -> None:
        super().__init__(after)
        self.key, self.value = key, value
        self.events = [] if events is None else events

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return (CONFIG,)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            node.events.append("start write")
            time.sleep(0.05)  # so a read started meanwhile would show
            plan.git.run("config", node.key, node.value)
            node.events.append("end write")
            plan.set_result(node, None)


class Undeclared(Node[None]):
    """Runs `git version` after `input`, declaring nothing of what it reads or writes."""

    def __init__(self, input: Node[object]) -> None:
        self.input = input

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.input,)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            plan.git.run("version")
            plan.set_result(node, None)


class MoveRef(Effect[None]):
    """Points a ref of the repository at `to`: declares that it writes it."""

    def __init__(self, ref: str, to: str, after: Iterable[Node[object]] = ()) -> None:
        super().__init__(after)
        self.ref, self.to = ref, to

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return (LocalRef(self.ref),)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            plan.git.run("update-ref", node.ref, node.to)
            plan.set_result(node, None)


@dataclass(frozen=True)
class Cell(Resource):
    """A cell of a test's Cells."""

    name: str


class Put(Effect[int]):
    """Sets a cell, named by a node's value (so what it writes is known only once that
    has run), to its source's value plus one; puts run as one group."""

    def __init__(
        self, cells: dict[str, int], name: Node[str], source: Node[int], after: list[Node[object]]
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
    """A cell's value; takes run as one group."""

    def __init__(self, cells: dict[str, int], name: str, after: list[Node[object]]) -> None:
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


class Stamp(Effect[int]):
    """Sets a cell to `value`, counting in `stamps` each time it runs: a repeat of an
    earlier stamp of the cell, with nothing between that writes it, settles as that one
    (as a repeated Push does)."""

    def __init__(
        self, cells: dict[str, int], name: str, value: int, after: list[Node[object]]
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
    """Declares nothing, so it may conflict with everything: 0."""

    def __init__(self, after: list[Node[object]]) -> None:
        super().__init__(after)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            plan.set_result(node, 0)


def cell_of(number: int) -> str:
    return "xy"[number % 2]


def random_node(
    rng: random.Random, cells: dict[str, int], nodes: list[Node[object]], numbers: list[Node[int]]
) -> None:
    """Add to `nodes` a random put (to a cell named by an earlier node, at times), take,
    stamp or barrier, after earlier nodes at times."""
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
    elif kind < 0.9:
        node = Stamp(cells, name, rng.randrange(2), after)
    else:
        node = Barrier(after)
    nodes.append(node)
    numbers.append(node)


def run_random_plan(
    seed: int, git: Git, reorder: bool
) -> tuple[list[str], dict[str, int], list[str], dict[str, int]]:
    """A plan of random nodes, added in a random order, run, then given more and run again:
    each node's outcome and the cells after each run."""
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
        plan.execute()
        assert plan.optimized_cost <= plan.initial_cost, seed
        runs.append(([outcome(node, nodes) for node in nodes], dict(cells)))
    return runs[0][0], runs[0][1], runs[1][0], runs[1][1]


def outcome(node: Node[object], nodes: Sequence[Node[object]]) -> str:
    """What became of a node: its result, its error, or that it didn't run."""
    try:
        result = node.get()
    except NotExecuted as failed:
        return f"failed: {type(failed.__cause__).__name__}" if failed.__cause__ else "not run"
    if isinstance(node, Push):
        return repr([ref.status for ref in cast(tuple[PushRef, ...], result)])
    return repr(result)


def random_git_node(rng: random.Random, nodes: list[Node[object]]) -> Node[object]:
    """A random push (by name, by URL, or to a remote read from config; after an earlier
    node, at times), change of the remote's URL or of the config's remote, move of a
    branch or of origin's tracking ref, read of that ref, or config write or read (typed,
    which a "maybe" fails)."""
    after: list[Node[object]] = [n for n in nodes if isinstance(n, Effect) and rng.random() < 0.15]
    kind = rng.random()
    if kind < 0.35:
        remote: str | Node[str] = rng.choice(["origin", "origin", "../origin.git"])
        if rng.random() < 0.25:
            remote = ConfigValue("x.remote").or_default("origin")
        return Push(remote, rng.choice("acc"), force=rng.random() < 0.3, after=after)
    if kind < 0.5:
        url = rng.choice(["../origin.git", "../mirror.git"])
        return WriteConfig(ConfigSet("remote.origin.url", url), after=after)
    if kind < 0.55:
        return WriteConfig(ConfigSet("x.remote", rng.choice(["origin", "mirror"])), after=after)
    if kind < 0.65:
        return MoveRef("refs/heads/c", rng.choice(["HEAD", "HEAD~1"]), after=after)
    if kind < 0.75:
        value = rng.choice(["yes", "no", "no", "maybe"])
        return WriteConfig(ConfigSet("x.k", value), after=after)
    if kind < 0.8:
        return WriteConfig(ConfigUnset("x.k"), after=after)
    if kind < 0.83:
        return ConfigValue("x.k")
    if kind < 0.87:  # a push sets it again, even one with nothing to push
        return MoveRef("refs/remotes/origin/c", rng.choice(["HEAD", "HEAD~1"]), after=after)
    if kind < 0.91:
        return ReadRef("refs/remotes/origin/c", after=after)
    return ConfigValue("x.k").as_bool()


def run_random_git_plan(
    seed: int, git: Git, reorder: bool
) -> tuple[list[str | None], list[str], list[str], list[Node[object]]]:
    """A random plan of random_git_node, run, then given more nodes and run again: what
    each run raised, each node's outcome, the remotes' refs, and the nodes."""
    rng = random.Random(seed)
    plan = Plan(git, reorder=reorder)
    nodes: list[Node[object]] = []
    raised: list[str | None] = []
    for count in (7, 3):
        for _ in range(count):
            nodes.append(plan.add(random_git_node(rng, nodes)))
        try:
            plan.execute()
            raised.append(None)
        except (ExecutionException, ConflictingPushes) as error:
            raised.append(type(error).__name__)
        if not any(raised):
            assert plan.optimized_cost <= plan.initial_cost, seed
    remotes = [
        Git(Path(git.directory).parent / f"{name}.git").run("for-each-ref")
        for name in ("origin", "mirror")
    ]
    return raised, [outcome(node, nodes) for node in nodes], remotes, nodes


def kind_of(outcome: str) -> str:
    """Whether an outcome() is a result, a failure or a skip."""
    return next((kind for kind in ("failed", "not run") if outcome.startswith(kind)), "result")


def never_settles(node: Node[object], plan: Plan, before: Sequence[Node[object]]) -> bool:
    return False


def never_checks(node: Node[object], plan: Plan, before: Sequence[Node[object]]) -> None:
    pass


class StartingGit(Git):
    """A Git that notes each process it starts with `popen`, as a plan's are, and keeps
    them: a subclass sees the plan's processes there."""

    def __init__(self, directory: str, events: list[str], timeout: float | None = None) -> None:
        super().__init__(directory, timeout=timeout)
        self.events = events
        self.started: list[subprocess.Popen[bytes]] = []

    @override
    def popen(
        self,
        *args: Arg,
        env: Mapping[str, EnvValue] | None = None,
        stderr: int | IO[bytes] = subprocess.DEVNULL,
    ) -> subprocess.Popen[bytes]:
        process = super().popen(*args, env=env, stderr=stderr)
        self.events.append(f"start {args[-2]}")
        self.started.append(process)
        return process


def collecting(events: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """Note in `events` each process the plan collects."""
    result = Started.result

    def noting(self: Started) -> subprocess.CompletedProcess[bytes]:
        events.append("collect")
        return result(self)

    monkeypatch.setattr(Started, "result", noting)


def slow_pushes(git: Git) -> None:
    """Make each push of `git` wait, in its pre-push hook, far longer than a test."""
    hook = Path(git.directory) / ".git" / "hooks" / "pre-push"
    hook.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
    hook.chmod(0o755)


def interrupted_plan(remotes: Git, monkeypatch: pytest.MonkeyPatch) -> tuple[Plan, StartingGit]:
    """A plan of two slow pushes, interrupted (Ctrl-C) as it collects the first."""
    slow_pushes(remotes)
    result = Started.result

    def interrupted(self: Started) -> subprocess.CompletedProcess[bytes]:
        if "push" not in self._args:  # pyright: ignore[reportPrivateUsage]
            return result(self)  # the remotes' fetch refspecs, read first
        raise KeyboardInterrupt

    monkeypatch.setattr(Started, "result", interrupted)
    git = StartingGit(remotes.directory, [])
    plan = Plan(git)
    plan.add(ConfigValue("x.y"))  # its read tells the plan the pushes may run together
    plan.add(Push("origin", "a"))
    plan.add(Push("mirror", "b"))
    return plan, git


def asked_nothing(process: subprocess.Popen[bytes], own_group: bool) -> None:
    """In place of asking a process to stop: so it takes the whole grace."""


def refusing_pushes(git: Git) -> Path:
    """Make each push of `git` fail, in its pre-push hook: the hook, to remove."""
    hook = Path(git.directory) / ".git" / "hooks" / "pre-push"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    return hook


def refusing_branch_d(git: Git) -> None:
    """Make a push of d, and so any push with it, fail in the pre-push hook."""
    hook = Path(git.directory) / ".git" / "hooks" / "pre-push"
    hook.write_text(
        '#!/bin/sh\nwhile read lref lsha rref rsha; do\n  case "$rref" in\n'
        "    refs/heads/d) exit 1;;\n  esac\ndone\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)


class SwitchHead(Effect[None]):
    """Points HEAD at another branch (as a switch does, but for the index and worktree):
    declares that it writes HEAD."""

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
            plan.git.run("symbolic-ref", "HEAD", f"refs/heads/{node.branch}")
            plan.set_result(node, None)


def interleaved_pushes_nodes() -> list[Node[object]]:
    """Pushes to origin and mirror, in turn: c, x, d, y, e."""
    return [
        Push("origin" if remote == "o" else "mirror", branch)
        for remote, branch in zip("omomo", "cxdye", strict=True)
    ]


def interleaved_pushes(git: Git) -> Plan:
    """A plan of interleaved_pushes_nodes(), with their branches."""
    for branch in "cdexy":
        git.run("branch", branch)
    plan = Plan(git)
    for node in interleaved_pushes_nodes():
        plan.add(node)
    return plan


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
    """The plan of a COST_REDUCTIONS scenario."""
    for branch in "cdefg":
        git.run("branch", branch)
    plan = Plan(git)
    if name == "pushes to one remote":
        for branch in "cdefg":
            plan.add(Push("origin", branch))
    elif name == "config reads":
        for key in "abcde":
            plan.add(ConfigValue(f"x.{key}"))
    elif name == "a read hoisted over pushes":
        plan.add(Push("origin", "c"))
        plan.add(Push("origin", "d"))
        plan.add(Push("origin", "e", force=ConfigValue("x.force").as_bool()))
    else:
        plan.add(Push(ConfigValue("x.remote").or_default("origin"), "c"))
    return plan


class ReadRef(Node[str]):
    """A ref's object id (rev-parse), declaring that it reads the ref."""

    def __init__(self, ref: str, after: Iterable[Node[object]] = ()) -> None:
        self.ref, self._after = ref, tuple(after)

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return self._after

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return (LocalRef(self.ref),)

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            plan.set_result(node, plan.git.run("rev-parse", "--verify", "--quiet", node.ref))


class FailingWrite(Effect[None]):
    """Fails at once (no process), declaring that it writes a ref no other node uses."""

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return (LocalRef("refs/heads/plan-test-failing"),)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        raise ZeroDivisionError
