"""Fake nodes, plans and checks the plan's tests share."""

import contextlib
import functools
import random
from collections.abc import Hashable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self, cast, override

import pytest

import git_client.plan.cost
from git_client import (
    Ancestor,
    CommitPatches,
    ConfigSet,
    ConfigUnset,
    CreateBranch,
    Git,
    Head,
    Patch,
    PushUpdate,
    RefUpdate,
    Revisions,
    for_each_ref,
    parse_revision,
    rev_parse,
    switch,
    update_ref,
)
from git_client.plan import (
    ApplyPatches,
    BranchDelete,
    Commit,
    ConfigValue,
    ConflictingPushes,
    DiffTree,
    ExecutionException,
    Fetch,
    ForEachRef,
    IsAncestor,
    LsRemote,
    Map,
    MergeTree,
    Node,
    NotExecuted,
    PatchId,
    Plan,
    Push,
    PushReport,
    Reflog,
    RevParse,
    Status,
    Switch,
    UpdateRef,
    Value,
    VerifyRefs,
    WriteConfig,
)
from git_client.plan.nodes import Effect
from git_client.plan.refs import rev_reads
from git_client.plan.resources import LocalRef, Resource
from git_client.testing import GitCall

PUSH = ["-c", "core.abbrev=no", "push", "--porcelain"]
"""What every push of the plan's starts with."""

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
    "pushes to one remote": 0.7,  # 5 pushes: 1 process, against 5
    # 3 pushes, the last forced as a typed config read says: the read first, then 1 push,
    # against 4 (without hoisting the read first: the read and 2 pushes, then 1: 3)
    "a read hoisted over pushes": 0.4,
    # a push to the remote a config read names: a push and an in-process read either way
    "a push it reads the remote of": 0.0,
    "ref lists in one process": 0.7,  # 5 for-each-refs alike: 1 process, against 5
    # 5 names, libgit2's (Backend.SMART): the repository opened once, against 5 times
    "names in one read": 0.3,
    # 3 ancestry questions: in-process each (libgit2 opens the repository for each)
    "ancestry reads each alone": 0.0,
    "reflogs in one git": 0.7,  # 5 reflogs: 1 process, against 5
    "patch ids in one patch-id": 0.25,  # 3 walks: 3 logs and 1 patch-id, against 6
    "merge trees in one git": 0.7,  # 5 merges: 1 process, against 5
    "diff trees in one git": 0.7,  # 5 diffs: 1 diff-tree (names in-process), against 5
    "statuses in one git": 0.7,  # 5 statuses alike: 1 git status, against 5
    # a switch, a commit and a switch back: one git each, and the reads of what each did
    "porcelain writes each alone": 0.0,
    "ref updates in one transaction": 0.7,  # 5 updates: 1 update-ref, against 5
    "forced branch deletes in one git": 0.7,  # 5 deletes: 1 git branch -D, against 5
    "ref checks in one transaction": 0.7,  # 5 checks: 1 update-ref, against 5
    "fetches in one git": 0.4,  # 2 fetches alike: 1 process, against 2
    "ls-remotes alike in one git": 0.7,  # 5 of one remote alike: 1 process, against 5
    # 3 replays of a patch each (a read-tree, a rev-parse, an apply and a write-tree), their
    # diffs in 1 diff-tree: 13 processes, against 15
    "replays alone, their diffs in one git": 0.1,
}

COST_REDUCTIONS_BY_PROFILE: dict[tuple[str, str], float] = {
    # A disk read as cheap as a node's own work: sharing it saves less (0.4 of the plan).
    ("in-process reads", "spawn:io 10000:1"): 0.3,
    ("config reads in one read", "spawn:io 10000:1"): 0.5,  # 0.6 of the plan
    ("names in one read", "spawn:io 10000:1"): 0.2,  # 0.27 of the plan
}

# The weights the tests use: each system's, and two extremes of a process start against a
# disk read (spawn:io), with Linux's thread start, set by use_profile.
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
        thread = git_client.plan.cost.thread_start_cost["linux"]
        monkeypatch.setitem(git_client.plan.cost.thread_start_cost, profile, thread)
    monkeypatch.setattr(git_client.plan.cost, "system", profile)


def fail() -> int:
    raise ZeroDivisionError


class Broken(Map[int]):
    """A Map (int of its input, if any) whose `hook` raises when the plan asks it, or that
    settles as failed, for the hook "settle": each time, or with `once`, the first time
    only. A read, whose failure fails it alone; with `write`, a write (not `pure`), whose
    failure halts the plan. `asks` counts the times the plan reached the hook, failing or
    not, so a test can say how many attempts a node was given."""

    def __init__(
        self, hook: str, *inputs: Node[int], once: bool = False, write: bool = False
    ) -> None:
        super().__init__(int, *inputs)
        # A node of questions that fail, not one that may add nodes, which reads hoist past
        # though its inputs haven't run: its settle failing there would halt before them.
        self.adds = None
        self.pure = not write
        self.hook = hook
        self.once = once
        self.failed = False
        self.asks = 0

    def _fails(self, name: str) -> bool:
        if name != self.hook:
            return False
        self.asks += 1
        if self.once and self.failed:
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
    """A cell's value; takes run as one group (a process, as far as costs go). A read (an
    Effect only to take `after`): a dry run runs it."""

    pure = True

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


def expansion(
    cells: dict[str, int], kind: str, name: str, existing: Node[object] | None, value: int
) -> list[Node[object]]:
    """What a random expanding Map adds (see random_node): nothing for an odd value; else a
    take of the cell `name`, a Map that does this of it ("nested"), a put of the value to it,
    a stamp of it, or `existing`, a node in the plan already, before the Map or after it
    ("existing", "existing read")."""
    if value % 2:
        return []
    if kind.startswith("existing"):
        return [] if existing is None else [existing]
    if kind == "take":
        return [Take(cells, name)]
    if kind == "nested":
        adding = functools.partial(expansion, cells, "take", name, None)
        return [Map(adding, Take(cells, name))]
    if kind == "put":
        return [Put(cells, Value(name), Value(value))]
    return [Stamp(cells, name, value % 3)]


def random_node(
    rng: random.Random,
    cells: dict[str, int],
    nodes: list[Node[object]],
    numbers: list[Node[int]],
    *,
    expanding: bool = False,
) -> None:
    """Add to `nodes` a random put (to a cell named by an earlier node, at times), take,
    stamp, barrier, or node that fails once as the plan asks it, after earlier nodes at
    times; and with `expanding`, at times a Map of an earlier node that adds some (see
    expansion), writes too where it may."""
    name = rng.choice("xy")
    if expanding and rng.random() < 0.3:
        kind = rng.choice(["take", "nested", "put", "stamp", "existing", "existing read"])
        source = rng.choice(numbers) if numbers else Value(rng.randrange(4))
        # A node made before the Map, so it can't read it: a take ordered after nothing, for
        # a Map that may add only reads, which a node it moves must be, with its `after`.
        if kind == "existing read":
            found = [node for node in nodes if type(node) is Take and not node.after]
        else:
            found = [node for node in nodes if type(node) in (Put, Stamp, Take)]
        existing = rng.choice(found) if found else None
        adding = functools.partial(expansion, cells, kind, name, existing)
        writes = kind in ("put", "stamp", "existing")
        nodes.append(Map(adding, source, adds_writes=writes))
        return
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
        # A read's failure fails it alone, and what needs it; a write's halts the plan.
        node = Broken(hook, *inputs, once=True, write=rng.random() < 0.5)
    nodes.append(node)
    numbers.append(node)


type RandomRuns = tuple[list[str], dict[str, int]]


def run_random_plan(seed: int, git: Git, optimize: bool, *, expanding: bool = False) -> RandomRuns:
    """A plan of random nodes (with `expanding`, Maps that add some among them: see
    random_node), added in a random order, run, then given more and run again (which runs
    again what failed): each node's outcome and the cells after each run."""
    return _random_plan_runs(seed, git, optimize=optimize, dry_first=False, expanding=expanding)[0]


def dry_run_random_plan(seed: int, git: Git, *, expanding: bool = False) -> RandomRuns | None:
    """run_random_plan's (reordered), each run a dry run first, which must change no cell:
    None if a node that fails once failed as the dry run ran or asked it (it then succeeds
    in the real run, where a run without the dry run fails it)."""
    runs, failed = _random_plan_runs(seed, git, optimize=True, dry_first=True, expanding=expanding)
    return None if failed else runs


def _random_plan_runs(
    seed: int, git: Git, *, optimize: bool, dry_first: bool, expanding: bool
) -> tuple[RandomRuns, bool]:
    rng = random.Random(seed)
    cells: dict[str, int] = {}
    nodes: list[Node[object]] = []
    numbers: list[Node[int]] = []
    plan = Plan(git, optimize=optimize)
    dry_failed = False
    # Built in two goes, as the nodes of the second read those of the first, but run once: a
    # plan takes one real run (see Plan.execute), so growing one between runs is no longer a
    # thing to cover. What a node adds while the plan runs is `expanding`'s.
    for count in (12, 4):
        added = len(nodes)
        for _ in range(count):
            random_node(rng, cells, nodes, numbers, expanding=expanding)
        for node in rng.sample(nodes[added:], len(nodes) - added):
            plan.add(node)
    if dry_first:
        before = dict(cells)
        broken = [node for node in nodes if isinstance(node, Broken) and not node.failed]
        try:
            plan.execute(dry_run=True)
        except ExecutionException:
            dry_failed = True
        # A question that raised once as the dry run asked it, which a run without it
        # would ask.
        dry_failed = dry_failed or any(node.failed for node in broken)
        assert cells == before, seed
    with contextlib.suppress(ExecutionException):
        plan.execute()
    # A dry run's reads and the real run's add up.
    assert dry_first or plan.optimized_cost <= plan.initial_cost, seed
    return ([outcome(node) for node in nodes], dict(cells)), dry_failed


def outcome(node: Node[object]) -> str:
    """What became of a node: its result (a push's statuses), its error, or that it didn't
    run."""
    try:
        result = node.get()
    except NotExecuted as failed:
        return f"failed: {type(failed.__cause__).__name__}" if failed.__cause__ else "not run"
    if isinstance(node, Push):
        report = cast(PushReport, result)
        return repr([ref.status for place in report.destinations for ref in place.refs])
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
    """The plan of a COST_REDUCTIONS scenario: of fake nodes, or of real ones, on `git`
    (with_remotes' repository, for pushes)."""
    cells: dict[str, int] = {}
    for branch in "cde":
        git_branch(git, branch)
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
    elif name == "pushes to one remote":
        for branch in "abcde":
            plan.add(Push("origin", branch))
    elif name == "a read hoisted over pushes":
        plan.add(Push("origin", "c"))
        plan.add(Push("origin", "d"))
        plan.add(Push("origin", "e", force=ConfigValue("x.force").as_bool()))
    elif name == "a push it reads the remote of":
        plan.add(Push(ConfigValue("x.remote").or_default("origin"), "c"))
    elif name == "ref lists in one process":
        for _ in range(5):
            plan.add(ForEachRef("refs/heads/", track=True))
    elif name == "names in one read":
        for branch in "abcde":
            plan.add(RevParse(branch))
    elif name == "ancestry reads each alone":
        for branch in "cde":
            plan.add(IsAncestor(branch, "main"))
    elif name == "reflogs in one git":
        for branch in "abcde":
            plan.add(Reflog(f"refs/heads/{branch}"))
    elif name == "patch ids in one patch-id":
        for branch in "cde":
            plan.add(PatchId(CommitPatches(Revisions(branch, exclude=Ancestor(branch, 1)))))
    elif name == "merge trees in one git":
        [main, first] = rev_parse(git, "main", Ancestor("main", 1))
        assert main is not None and first is not None
        for _ in range(5):
            plan.add(MergeTree((main, first)))
    elif name == "diff trees in one git":
        for branch in "abcde":
            plan.add(DiffTree(branch))
    elif name == "statuses in one git":
        for _ in range(5):
            plan.add(Status())
    elif name == "porcelain writes each alone":
        plan.add(Switch(create=CreateBranch("new", Head())))
        plan.add(Commit("empty", allow_empty=True))
        plan.add(Switch("main"))
    elif name == "ref updates in one transaction":
        for branch in "abcde":
            plan.add(UpdateRef(RefUpdate(f"refs/heads/{branch}", Ancestor("main", 1))))
    elif name == "forced branch deletes in one git":
        for branch in "abcde":
            git_branch(git, branch)
            plan.add(BranchDelete(branch, force=True))
    elif name == "ref checks in one transaction":
        for branch in "abcde":
            plan.add(VerifyRefs({f"refs/heads/{branch}": "main"}))
    elif name == "fetches in one git":
        plan.add(Fetch("origin"))
        plan.add(Fetch("mirror"))
    elif name == "ls-remotes alike in one git":
        for _ in range(5):
            plan.add(LsRemote("origin", heads=True))
    elif name == "replays alone, their diffs in one git":
        for branch in "cde":
            plan.add(ApplyPatches(None, [DiffTree(branch, output=Patch(binary=True))]))
    else:
        plan.add(Put(cells, Value("c"), Take(cells, "x")))
    return plan


def remote_tip(git: Git, remote: str, branch: str) -> str:
    """The object id of `branch` at the bare remote `remote` beside `git`'s repository."""
    [tip] = rev_parse(Git(Path(git.directory).parent / f"{remote}.git"), f"refs/heads/{branch}")
    assert tip is not None
    return tip


def pushes(calls: list[GitCall]) -> list[GitCall]:
    """The pushes among git_calls'."""
    return [call for call in calls if call[:4] == PUSH]


class MoveRef(Effect[None]):
    """Points a ref of the repository at `to` (git's syntax, e.g. "HEAD~1"): declares that
    it writes the ref, and reads what `to` reads (e.g. another branch it names)."""

    def __init__(self, ref: str, to: str, after: Iterable[Node[object]] = ()) -> None:
        super().__init__(after)
        self.ref, self.to = ref, to

    @override
    def reads(self, plan: Plan) -> Iterable[Resource] | None:
        return rev_reads(parse_revision(self.to))

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return (LocalRef(self.ref),)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            update_ref(plan.git, [RefUpdate(node.ref, parse_revision(node.to))])
            plan.set_result(node, None)


class ReadRef(Node[str | None]):
    """A ref's object id (`rev_parse`), or None: declares that it reads the ref."""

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
        for node, found in zip(nodes, rev_parse(plan.git, *(n.ref for n in nodes)), strict=True):
            plan.set_result(node, found)


class Undeclared(Node[None]):
    """Reads HEAD after `input`, declaring nothing of what it reads or writes."""

    def __init__(self, input: Node[object]) -> None:
        self.input = input

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.input,)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            rev_parse(plan.git, "HEAD")
            plan.set_result(node, None)


def refusing_branch_d(git: Git) -> None:
    """Make a push of d, and so any push with it, fail in the pre-push hook (which git runs
    in its sh on every system)."""
    hook = Path(git.directory) / ".git" / "hooks" / "pre-push"
    hook.write_text(
        '#!/bin/sh\nwhile read lref lsha rref rsha; do\n  case "$rref" in\n'
        "    refs/heads/d) exit 1;;\n  esac\ndone\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)


def interleaved_pushes_nodes() -> list[Node[object]]:
    """Pushes to origin and mirror, in turn: c, x, d, y, e."""
    return [
        Push("origin" if remote == "o" else "mirror", branch)
        for remote, branch in zip("omomo", "cxdye", strict=True)
    ]


def interleaved_pushes(git: Git) -> Plan:
    """A plan of interleaved_pushes_nodes(), with their branches."""
    for name in "cdexy":
        git_branch(git, name)
    plan = Plan(git)
    for node in interleaved_pushes_nodes():
        plan.add(node)
    return plan


def git_branch(git: Git, name: str, at: str = "HEAD") -> None:
    """Point the branch `name` at `at` (git's syntax), making it if need be."""
    update_ref(git, [RefUpdate(f"refs/heads/{name}", parse_revision(at))])


def random_git_node(rng: random.Random, nodes: list[Node[object]]) -> Node[object]:
    """A random push (of a branch, of one ref to another, or a delete; by name, by URL, or to
    a remote read from config; atomic, setting upstreams or skipping hooks, and after an
    earlier node, at times), change of the remote's URL or of the config's remote, move of a
    branch or of origin's tracking ref, read of that ref, or config write or read (typed,
    which a "maybe" fails)."""
    after: list[Node[object]] = [n for n in nodes if isinstance(n, Effect) and rng.random() < 0.15]
    kind = rng.random()
    if kind < 0.35:
        remote: str | Node[str] = rng.choice(
            ["origin", "origin", "origin", "mirror", "../origin.git"]
        )
        if rng.random() < 0.25:
            remote = ConfigValue("x.remote").or_default("origin")
        force, shape = rng.random() < 0.3, rng.random()
        atomic, set_upstream, no_verify = (rng.random() < 0.15 for _ in range(3))
        update: str | PushUpdate = rng.choice("acc")
        if shape < 0.15:
            update = PushUpdate("refs/heads/c", None)
        elif shape < 0.35:
            target, source = (f"refs/heads/{rng.choice(name)}" for name in ("ct", "ac"))
            update = PushUpdate(target, source, force=force)
        return Push(
            remote,
            update,
            force=force and isinstance(update, str),
            atomic=atomic,
            set_upstream=set_upstream,
            no_verify=no_verify,
            after=after,
        )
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
    seed: int, git: Git, optimize: bool
) -> tuple[list[str | None], list[str], list[list[tuple[str, str]]], list[Node[object]]]:
    """A random plan of random_git_node, run once: what the run raised, each node's outcome,
    the remotes' refs, and the nodes. Built in two goes, as the later nodes read the earlier,
    but run once: a plan takes one real run (see Plan.execute)."""
    rng = random.Random(seed)
    plan = Plan(git, optimize=optimize)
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
    return raised, [outcome(node) for node in nodes], remote_refs(git), nodes


def remote_refs(git: Git) -> list[list[tuple[str, str]]]:
    """Each of the bare remotes origin and mirror's refs, and where they point."""
    return [
        [
            (ref.name, ref.object)
            for ref in for_each_ref(Git(Path(git.directory).parent / f"{name}.git")).values()
        ]
        for name in ("origin", "mirror")
    ]


def kind_of(outcome: str) -> str:
    """Whether an outcome() is a result, a failure or a skip."""
    return next((kind for kind in ("failed", "not run") if outcome.startswith(kind)), "result")


def never_settles(node: Node[object], plan: Plan, before: Sequence[Node[object]]) -> bool:
    return False


def never_checks(node: Node[object], plan: Plan, before: Sequence[Node[object]]) -> None:
    pass


def known_inputs_plan(seed: int, git: Git, optimize: bool) -> Plan:
    """A plan of 12 random puts, takes (some in-process) and barriers, after earlier nodes at
    times, whose every input is a Value, and none of which settles: the plan can tell up
    front how it will run it."""
    rng = random.Random(seed)
    cells: dict[str, int] = {}
    nodes: list[Node[object]] = []
    plan = Plan(git, optimize=optimize)
    for _ in range(12):
        after = [node for node in nodes if rng.random() < 0.2]
        kind, name = rng.random(), rng.choice("xy")
        node: Node[object]
        if kind < 0.35:
            node = Put(cells, Value(name), Value(rng.randrange(10)), after)
        elif kind < 0.7:
            node = Take(cells, name, after)
        elif kind < 0.85:
            node = Peek(cells, name, after)
        else:
            node = Barrier(cells, after)
        nodes.append(plan.add(node))
    return plan
