# So the checks fail if a type error a test expects (an ignore below) goes away:
# pyright: reportUnnecessaryTypeIgnoreComment=true
import graphlib
import random
import subprocess
import time
from collections.abc import Callable, Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Self, assert_type, cast, override

import pytest

import git_client.client
import git_client.plan.cost
from git_client import (
    Arg,
    ConfigSet,
    ConfigUnset,
    EnvValue,
    Git,
    GitError,
    GitTimeoutError,
    PerformanceRecorder,
    PushDestination,
    PushRef,
    PushRejectedError,
    PushResult,
    PushStatus,
    RemoteError,
)
from git_client.client import Started
from git_client.plan import (
    CONFIG,
    Access,
    ConfigValue,
    Effect,
    ExecutionException,
    LocalRef,
    Map,
    Node,
    NotExecuted,
    Plan,
    Push,
    RemoteRef,
    Resource,
    TrackingRef,
    TypedConfig,
    Value,
    WriteConfig,
    lift,
)
from git_client.plan.config import TrackingRefs
from git_client.plan.pushing import ConflictingPushes, push_failure
from git_client.testing import GitCall, RepoTemplates
from tests.conftest import Changes, make_repo

PUSH = ["-c", "core.abbrev=no", "push", "--porcelain"]


# Cost reductions the optimizer must keep: scenario -> the least share of a plan's initial
# cost it saves, on every profile's weights (COST_REDUCTIONS_BY_PROFILE where a profile's
# differs: none yet, as no node does disk I/O). Each is what the optimizer achieves now less
# a margin of about a tenth of the plan's cost. A node family adds one at least (see
# docs/plan.md, Testing); lowering one says why.
COST_REDUCTIONS = {
    "pushes to one remote": 0.7,  # 5 pushes: 1 process, against 5
    "config reads": 0.7,  # 5 reads: 1 process, against 5
    "reads hoisted over pushes": 0.4,  # 2 reads and 2 pushes: 2 processes, against 4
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


def with_remotes(git: Git) -> None:
    """Bare remotes origin and mirror beside the repository, with branches a and b at main's
    second commit, as the repository has them."""
    git.run("commit", "--allow-empty", "-qm", "second")
    for remote in ("origin", "mirror"):
        git.run("init", "-q", "--bare", f"../{remote}.git")
        git.run("remote", "add", remote, f"../{remote}.git")
        git.run("push", "-q", remote, "main:a", "main:b")
    git.run("branch", "a")
    git.run("branch", "b")


@pytest.fixture
def remotes(repo_from: Callable[[str, Changes], Git]) -> Git:
    return repo_from("plan-remotes", with_remotes)


def remote_tip(git: Git, remote: str, branch: str) -> str:
    return Git(Path(git.directory).parent / f"{remote}.git").run("rev-parse", branch)


def pushes(calls: list[GitCall]) -> list[GitCall]:
    return [call for call in calls if call[:4] == PUSH]


def test_lift_wraps_a_value_and_keeps_a_node() -> None:
    value = lift("x")
    node = ConfigValue("example.key")

    assert_type(value, Node[str])
    assert isinstance(value, Value)
    assert value.get() == "x"
    assert lift(node) is node


def test_get_before_execute_says_so() -> None:
    with pytest.raises(NotExecuted, match="hasn't run"):
        Map(str, Value(1)).get()


def test_types_catch_a_node_of_the_wrong_type() -> None:
    # A config value may be unset (None): a remote needs a default.
    Push(ConfigValue("example.remote"), "a")  # pyright: ignore[reportArgumentType]
    Push(ConfigValue("example.remote").or_default("origin"), "a")
    flag: Node[bool] = ConfigValue("example.flag").as_bool()
    assert_type(flag.get, Callable[[], bool])


def test_graph_crawls_a_diamond_once_and_runs_it_in_order(repo: Git) -> None:
    ran: list[str] = []

    def record(name: str) -> Callable[..., str]:
        def run(*values: object) -> str:
            ran.append(name)
            return f"{name}{values}"

        return run

    base = Value(1)
    left, right = Map(record("left"), base), Map(record("right"), base)
    top = Map(record("top"), left, right)
    plan = Plan(repo)
    plan.add(top)

    assert plan.ops == (top,)  # a tuple: add() is the way to change it
    assert plan.order() == [base, left, right, top]
    plan.execute()
    assert sorted(ran[:2]) == ["left", "right"]
    assert ran[2:] == ["top"]
    assert top.get() == "top('left(1,)', 'right(1,)')"


def test_a_cycle_runs_nothing(repo: Git, git_calls: list[GitCall]) -> None:
    first = Push("origin", "a")
    second = Push("origin", "b", after=[first])
    first.after.append(second)
    plan = Plan(repo)
    plan.add(first)

    with pytest.raises(graphlib.CycleError):
        plan.execute()
    assert git_calls == []


def fail() -> int:
    raise ZeroDivisionError


def test_the_first_failure_halts_the_plan(remotes: Git, git_calls: list[GitCall]) -> None:
    # The failing Map and the read run in the first round, started together: the read is
    # collected. The push, which would run after the reads, never starts.
    git_calls.clear()
    plan = Plan(remotes)
    failing = plan.add(Map(fail))
    read = plan.add(ConfigValue("remote.origin.url"))
    pushed = plan.add(Push("origin", "a"))
    later = plan.add(Map(str, failing))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is failing
    assert raised.value.group == (failing,)
    assert isinstance(raised.value.__cause__, ZeroDivisionError)
    state = raised.value.state
    assert (state.ran, state.not_run) == ((read,), (pushed, later))
    assert dict(state.failed) == {failing: raised.value.__cause__}
    assert read.get() == "../origin.git"
    with pytest.raises(NotExecuted, match="failed"):
        failing.get()
    with pytest.raises(NotExecuted, match="hasn't run"):
        pushed.get()
    assert pushes(git_calls) == []


def test_the_state_says_which_nodes_that_ran_cant_be_undone(remotes: Git) -> None:
    remotes.run("branch", "c")
    plan = Plan(remotes)
    pushed = plan.add(Push("origin", "c"))
    written = plan.add(WriteConfig(ConfigSet("x.y", "1")))
    failing = plan.add(Map(int, pushed, written))  # int() of two arguments fails

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    state = raised.value.state
    assert (state.ran, list(state.failed), state.not_run) == ((pushed, written), [failing], ())
    assert state.irreversible == (pushed,)
    assert plan.state() == state


def test_a_plan_runs_again_what_failed(repo: Git) -> None:
    runs: list[int] = []

    def fail_once() -> int:
        runs.append(len(runs))
        if len(runs) == 1:
            raise ZeroDivisionError
        return len(runs)

    flaky = Map(fail_once)
    dependent = Map(str, flaky)
    plan = Plan(repo)
    plan.add(dependent)
    with pytest.raises(ExecutionException):
        plan.execute()

    plan.execute()

    assert (flaky.get(), dependent.get()) == (2, "2")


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


@pytest.mark.parametrize("hook", ["batch_key", "reads", "writes"])
def test_a_node_whose_question_fails_fails_itself(repo: Git, hook: str) -> None:
    broken = Broken(hook)
    plan = Plan(repo)
    plan.add(broken)
    fine = plan.add(Map(str, Value(1)))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is broken
    assert isinstance(raised.value.__cause__, ZeroDivisionError)
    assert fine.get() == "1"


def test_config_values_are_read_by_one_process(repo: Git, git_calls: list[GitCall]) -> None:
    repo.run("config", "example.key", "first")
    repo.run("config", "--add", "example.key", "last")
    git_calls.clear()
    plan = Plan(repo)
    one, again = plan.add(ConfigValue("example.key")), plan.add(ConfigValue("example.key"))
    unset = plan.add(ConfigValue("example.unset"))

    plan.execute()

    assert git_calls == [["config", "--list", "-z"]]
    assert (one.get(), again.get(), unset.get()) == ("last", "last", None)


def test_as_bool_is_a_node_that_reads_when_the_plan_runs(
    repo: Git, git_calls: list[GitCall]
) -> None:
    repo.run("config", "example.flag", "yes")
    git_calls.clear()
    flag = ConfigValue("example.flag").as_bool()

    assert git_calls == []
    with pytest.raises(NotExecuted):
        flag.get()
    plan = Plan(repo)
    plan.add(flag)
    plan.execute()
    assert flag.get() is True


def test_git_reads_typed_config_with_one_process_per_type(
    repo: Git, git_calls: list[GitCall]
) -> None:
    for name, value in [("yes", "yes"), ("on", "on"), ("one", "1"), ("true", "true")]:
        repo.run("config", f"example.{name}", value)
    repo.run("config", "example.off", "off")
    repo.run("config", "example.size", "1k")
    git_calls.clear()
    plan = Plan(repo)
    truths = [
        plan.add(ConfigValue(f"example.{name}").as_bool())
        for name in ("yes", "on", "one", "true", "yes")
    ]
    off = plan.add(ConfigValue("example.off").as_bool(default=True))
    unset = plan.add(ConfigValue("example.unset").as_bool(default=True))
    size = plan.add(ConfigValue("example.size").as_int())

    plan.execute()

    assert [truth.get() for truth in truths] == [True] * 5
    assert (off.get(), unset.get(), size.get()) == (False, True, 1024)
    bools, ints = sorted(git_calls, key=lambda call: call[2])
    assert bools[:4] == ["config", "-z", "--type=bool", "--get-regexp"]
    assert bools[4].count(r"example\.yes") == 1
    assert ints == ["config", "-z", "--type=int", "--get-regexp", r"^.{0}(example\.size).{0}$"]


def test_a_value_git_cant_type_fails_its_group(repo: Git) -> None:
    # By design: a batched group fails as a whole, where reads one at a time (reorder=False)
    # would fail the bad one alone.
    repo.run("config", "example.bad", "maybe")
    repo.run("config", "example.good", "yes")
    plan = Plan(repo)
    bad = plan.add(ConfigValue("example.bad").as_bool())
    good = plan.add(ConfigValue("example.good").as_bool())

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert set(raised.value.failures) == {bad, good}
    assert isinstance(raised.value.__cause__, GitError)


def test_config_reads_as_every_type_git_reads(repo: Git) -> None:
    for key, value in [("size", "1k"), ("when", "never"), ("both", "7"), ("dir", "~/x")]:
        repo.run("config", f"example.{key}", value)
    plan = Plan(repo)
    size = plan.add(ConfigValue("example.size").as_type("int"))
    when = plan.add(ConfigValue("example.when").as_type("expiry-date"))
    both = plan.add(ConfigValue("example.both").as_type("bool-or-int"))
    path = plan.add(ConfigValue("example.dir").as_type("path"))
    unset = plan.add(ConfigValue("example.unset").as_type("bool-or-str"))

    plan.execute()

    assert (size.get(), when.get(), both.get(), unset.get()) == (1024, 0, 7, None)
    assert path.get() == Path(repo.run("config", "--type=path", "example.dir"))


def test_pushes_to_a_remote_are_one_push_each_branch_alone_and_forced_as_asked(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    remotes.run("branch", "-f", "a", "HEAD~1")
    remotes.run("branch", "-f", "b", "HEAD~1")
    remotes.run("branch", "c")
    git_calls.clear()
    plan = Plan(remotes)
    forced, rejected, created = (
        plan.add(Push("origin", branch, force=branch == "a")) for branch in "abc"
    )
    dependent = plan.add(Push("origin", "c", after=[rejected]))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    (push,) = pushes(git_calls)
    assert push[:6] == [*PUSH, "--", "origin"]
    assert sorted(push[6:]) == [
        "+refs/heads/a:refs/heads/a",
        "refs/heads/b:refs/heads/b",
        "refs/heads/c:refs/heads/c",
    ]
    assert raised.value.node is rejected
    assert set(raised.value.group) == {forced, rejected, created}
    assert isinstance(raised.value.__cause__, PushRejectedError)
    assert [ref.status for ref in forced.get()] == [PushStatus.FORCED]
    assert [ref.status for ref in created.get()] == [PushStatus.CREATED]
    with pytest.raises(NotExecuted, match="hasn't run"):
        dependent.get()
    assert remote_tip(remotes, "origin", "a") == remotes.run("rev-parse", "HEAD~1")
    assert remote_tip(remotes, "origin", "b") == remotes.run("rev-parse", "HEAD")


def test_a_push_waits_for_another_to_the_same_remote_past_reads(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    remotes.run("config", "example.push-with-force", "on")
    remotes.run("branch", "-f", "a", "HEAD~1")
    git_calls.clear()
    plan = Plan(remotes)
    # b is ready at once; a once its config is read, which no push conflicts with.
    forced = plan.add(Push("origin", "a", force=ConfigValue("example.push-with-force").as_bool()))
    plain = plan.add(Push("origin", "b", force=False))

    plan.execute()

    (push,) = pushes(git_calls)
    assert push[4:6] == ["--", "origin"]
    assert sorted(push[6:]) == ["+refs/heads/a:refs/heads/a", "refs/heads/b:refs/heads/b"]
    assert [ref.status for ref in forced.get() + plain.get()] == [
        PushStatus.FORCED,
        PushStatus.UP_TO_DATE,
    ]
    assert remote_tip(remotes, "origin", "a") == remotes.run("rev-parse", "HEAD~1")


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
            node._set(None)


def test_a_push_waits_for_no_node_that_writes_what_it_reads(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    remotes.run("branch", "c")
    remotes.run("branch", "d")
    git_calls.clear()
    plan = Plan(remotes)
    early = plan.add(Push("origin", "c"))
    # Changes where origin pushes to, so c must push before it, as the graph has it.
    moving = SetConfig("remote.origin.pushurl", "../mirror.git", after=[ConfigValue("x.y")])
    late = plan.add(Push("origin", "d", force=ConfigValue("x.z").as_bool(), after=[moving]))

    plan.execute()

    assert [call[-1] for call in git_calls if call[:4] == PUSH or call[0] == "config"][-3:] == [
        "refs/heads/c:refs/heads/c",
        "../mirror.git",
        "refs/heads/d:refs/heads/d",
    ]
    assert [ref.status for ref in early.get() + late.get()] == [PushStatus.CREATED] * 2
    assert remote_tip(remotes, "origin", "c") == remote_tip(remotes, "mirror", "d")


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
            node._set(None)


def test_nothing_moves_past_a_node_that_declares_nothing(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    git_calls.clear()
    plan = Plan(remotes)
    plan.add(Push("origin", "a"))
    plan.add(Undeclared(ConfigValue("x.y")))
    later_force = Map(bool, ConfigValue("x.z").as_bool())
    plan.add(Push("origin", "b", force=later_force))

    plan.execute()

    assert [call[-1] for call in git_calls if call[:4] == PUSH or call == ["version"]] == [
        "refs/heads/a:refs/heads/a",
        "version",
        "refs/heads/b:refs/heads/b",
    ]


def test_an_atomic_push_is_all_or_nothing(remotes: Git, git_calls: list[GitCall]) -> None:
    remotes.run("branch", "-f", "a", "HEAD~1")
    remotes.run("branch", "-f", "b", "HEAD~1")
    git_calls.clear()
    plan = Plan(remotes, atomic_pushes=True)
    forced = plan.add(Push("origin", "a", force=True))
    rejected = plan.add(Push("origin", "b"))
    alone = plan.add(Push("origin", "main", atomic=False))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    atomic, alone_push = sorted(pushes(git_calls), key=lambda call: "--atomic" not in call)
    assert atomic[:7] == [*PUSH, "--atomic", "--", "origin"]
    assert sorted(atomic[7:]) == ["+refs/heads/a:refs/heads/a", "refs/heads/b:refs/heads/b"]
    assert alone_push == [*PUSH, "--", "origin", "refs/heads/main:refs/heads/main"]
    assert set(raised.value.failures) == {forced, rejected}
    assert remote_tip(remotes, "origin", "a") == remotes.run("rev-parse", "HEAD")
    assert [ref.status for ref in alone.get()] == [PushStatus.CREATED]


def test_a_push_with_a_lease_fails_if_the_remote_moved(remotes: Git) -> None:
    remotes.run("branch", "-f", "a", "HEAD~1")
    plan = Plan(remotes)
    stale = plan.add(Push("origin", "a", lease=remotes.run("rev-parse", "HEAD~1")))
    leased = plan.add(Push("origin", "b", lease=remotes.run("rev-parse", "HEAD")))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is stale
    assert isinstance(raised.value.__cause__, PushRejectedError)
    assert [ref.status for ref in leased.get()] == [PushStatus.UP_TO_DATE]


def test_a_config_write_and_read_run_one_at_a_time(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    collecting(events, monkeypatch)
    plan = Plan(StartingGit(repo.directory, events))
    plan.add(SetConfig("example.key", "new", events=events))
    read = plan.add(ConfigValue("example.key"))

    plan.execute()

    assert events == ["start write", "end write", "start --list", "collect"]
    assert read.get() == "new"


def test_a_read_waits_for_an_earlier_write_that_isnt_ready_yet(remotes: Git) -> None:
    # The config write waits for push a, and the read added after it mustn't run first,
    # though the write isn't ready yet (its resources unknown) when the read is.
    remotes.run("config", "example.k", "old")
    plan = Plan(remotes)
    pushed = plan.add(Push("origin", "a"))
    plan.add(SetConfig("example.k", "new", after=[pushed]))
    read = plan.add(ConfigValue(Map(str, Map(str, Value("example.k")))))
    force = Map(bool, Map(bool, Map(bool, ConfigValue("x.z").as_bool())))
    plan.add(Push("origin", "b", force=force))

    plan.execute()

    assert read.get() == "new"


def test_a_ready_map_runs_at_once(repo: Git) -> None:
    ran: list[str] = []

    def record(name: str) -> Callable[[object], str]:
        def run(value: object) -> str:
            ran.append(name)
            return str(value)

        return run

    plan = Plan(repo)
    plan.add(Map(record("early"), Value(1)))
    plan.add(Map(record("late"), Map(record("middle"), Map(record("first"), ConfigValue("x.y")))))

    plan.execute()

    assert ran == ["early", "first", "middle", "late"]


@pytest.mark.parametrize("reorder", [True, False])
def test_identical_pushes_are_one(remotes: Git, git_calls: list[GitCall], reorder: bool) -> None:
    # The second reports the first's report (it created the branch), in program order too.
    remotes.run("branch", "c")
    git_calls.clear()
    plan = Plan(remotes, reorder=reorder)
    first, again = plan.add(Push("origin", "c")), plan.add(Push("origin", "c"))

    plan.execute()

    assert len(pushes(git_calls)) == 1
    assert first.get() == again.get()
    assert [ref.status for ref in again.get()] == [PushStatus.CREATED]


def test_a_ref_pushed_twice_otherwise_is_a_plan_error(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    git_calls.clear()
    plan = Plan(remotes)
    first, forced = plan.add(Push("origin", "a")), plan.add(Push("origin", "a", force=True))

    with pytest.raises(ConflictingPushes) as raised:
        plan.execute()

    assert (raised.value.first, raised.value.second) == (first, forced)
    assert git_calls == []


def test_a_ref_pushed_twice_otherwise_as_config_says_fails_the_second(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    git_calls.clear()
    plan = Plan(remotes)
    first = plan.add(Push("origin", "a"))
    forced = plan.add(Push("origin", "a", force=ConfigValue("x.y").as_bool(default=True)))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is forced
    assert isinstance(raised.value.__cause__, ConflictingPushes)
    assert raised.value.__cause__.first is first
    assert [ref.status for ref in first.get()] == [PushStatus.UP_TO_DATE]
    assert len(pushes(git_calls)) == 1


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
            node._set(None)


def test_a_ref_moved_between_two_pushes_is_pushed_twice(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    remotes.run("branch", "c", "HEAD~1")
    git_calls.clear()
    plan = Plan(remotes)
    first = plan.add(Push("origin", "c"))
    plan.add(MoveRef("refs/heads/c", remotes.run("rev-parse", "HEAD")))
    again = plan.add(Push("origin", "c"))

    plan.execute()

    assert len(pushes(git_calls)) == 2
    assert [ref.status for ref in first.get() + again.get()] == [
        PushStatus.CREATED,
        PushStatus.FAST_FORWARD,
    ]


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
            node._set(node.cells[node.name.get()])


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
            node._set(node.cells.get(node.name, 0))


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
                self._copy_outcome(earlier)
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
            node._set(node.value)


class Barrier(Effect[int]):
    """Declares nothing, so it may conflict with everything: 0."""

    def __init__(self, after: list[Node[object]]) -> None:
        super().__init__(after)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            node._set(0)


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


@pytest.mark.parametrize("profile", COST_PROFILES)
def test_reordering_gives_what_program_order_gives(
    repo: Git, monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    use_profile(monkeypatch, profile)  # for its check that optimized <= initial
    groups: list[str] = []
    for cls in (Put, Take, Stamp):
        run = cls.execute_group

        def counting(
            nodes: Sequence[Node[int]], plan: Plan, run: Callable[..., None] = run
        ) -> None:
            groups.append("")
            run(nodes, plan)

        monkeypatch.setattr(cls, "execute_group", counting)
    fewer = 0
    for seed in range(300):
        groups.clear()
        in_order = run_random_plan(seed, repo, reorder=False)
        in_order_groups = len(groups)
        groups.clear()
        reordered = run_random_plan(seed, repo, reorder=True)

        assert reordered == in_order, seed
        fewer += len(groups) < in_order_groups
    assert fewer  # reordering merged groups in some


def random_git_node(rng: random.Random, nodes: list[Node[object]]) -> Node[object]:
    """A random push (by name, by URL, or to a remote read from config; after an earlier
    node, at times), change of the remote's URL or of the config's remote, move of a
    branch, or config write or read (typed, which a "maybe" fails)."""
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
    if kind < 0.85:
        return ConfigValue("x.k")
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


def test_reordering_gives_what_program_order_gives_with_git(
    repo_templates: RepoTemplates, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def make(directory: Path) -> None:
        make_repo(directory)
        with_remotes(Git(directory / "repo"))
        Git(directory / "repo").run("branch", "c", "HEAD~1")

    def copy(name: str) -> Git:
        return Git(repo_templates.copy("plan-remotes-c", tmp_path / name) / "repo")

    repo_templates.build("plan-remotes-c", make)
    pristine = Path(copy("untouched").directory).parent
    untouched = [Git(pristine / f"{name}.git").run("for-each-ref") for name in ("origin", "mirror")]
    seen = {"compared": 0, "a repeat": 0}
    for seed in range(14):
        reordered = run_random_git_plan(seed, copy(f"{seed}-reordered"), reorder=True)
        with monkeypatch.context() as unsettled:  # program order, as git answers each push
            unsettled.setattr(Push, "settle", never_settles)
            unsettled.setattr(Push, "check", never_checks)
            raw = run_random_git_plan(seed, copy(f"{seed}-raw"), reorder=False)

        if reordered[0][0] == "ConflictingPushes":  # raised before anything ran
            assert reordered[2] == untouched, seed
        if any(reordered[0]) or any(raw[0]):
            continue  # a failure: a batched group fails whole, by design (see Plan)
        # A repeated push reports the first's report: but the remotes end as git leaves
        # them, and every other node's outcome is git's.
        assert reordered[2] == raw[2], seed
        for node, got, expected in zip(reordered[3], reordered[1], raw[1], strict=True):
            if isinstance(node, Push):
                assert kind_of(got) == kind_of(expected), seed
            else:
                assert got == expected, seed
        seen["compared"] += 1
        seen["a repeat"] += reordered[1] != raw[1]
    assert seen["compared"] >= 6 and all(seen.values()), seen


def test_a_read_sees_the_writes_added_before_it_and_none_after(repo: Git) -> None:
    repo.run("config", "example.k", "old")
    plan = Plan(repo)
    before = plan.add(ConfigValue("example.k"))
    plan.add(SetConfig("example.k", "new"))
    after = plan.add(ConfigValue("example.k"))

    plan.execute()

    assert (before.get(), after.get()) == ("old", "new")


def test_pushes_to_two_remotes_run_at_once(remotes: Git, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    collecting(events, monkeypatch)
    remotes.run("config", "example.remote", "mirror")
    plan = Plan(StartingGit(remotes.directory, events))
    # The second's remote is read first: reads run before the pushes, which then run together.
    to_origin = plan.add(Push("origin", "a"))
    to_mirror = plan.add(Push(ConfigValue("example.remote").or_default("origin"), "b"))

    plan.execute()

    assert events[-4:] == ["start origin", "start mirror", "collect", "collect"]
    assert [ref.status for ref in to_origin.get() + to_mirror.get()] == [PushStatus.UP_TO_DATE] * 2


def test_sequence_pushes_one_after_another(remotes: Git, git_calls: list[GitCall]) -> None:
    git_calls.clear()
    plan = Plan(remotes)
    first, second = plan.sequence(Push("origin", "a"), Push("origin", "b"))

    plan.execute()

    assert pushes(git_calls) == [
        [*PUSH, "--", "origin", f"refs/heads/{branch}:refs/heads/{branch}"] for branch in "ab"
    ]
    assert second.after == [first]


def test_a_push_to_a_remote_that_doesnt_exist_fails_every_branch(remotes: Git) -> None:
    plan = Plan(remotes)
    first, second = plan.add(Push("nowhere", "a")), plan.add(Push("nowhere", "b"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert set(raised.value.failures) == {first, second}
    assert all(isinstance(error, RemoteError) for error in raised.value.failures.values())


def test_a_push_that_failed_with_nothing_rejected_fails_its_branch(remotes: Git) -> None:
    # Git stops at the push URL it can't reach, having pushed to the first: every ref it
    # reported is accepted, yet the push failed.
    remotes.run("config", "--add", "remote.origin.pushurl", "../origin.git")
    remotes.run("config", "--add", "remote.origin.pushurl", "../missing.git")
    remotes.run("branch", "c")
    plan = Plan(remotes)
    branch = plan.add(Push("origin", "c"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is branch
    assert isinstance(raised.value.__cause__, RemoteError)
    assert remote_tip(remotes, "origin", "c") == remotes.run("rev-parse", "c")


def test_a_branch_a_destination_didnt_finish_reporting_isnt_pushed() -> None:
    # Real git rejects every ref of a destination that failed outright (e.g. an unpacker
    # error), so this report is made by hand: one that ends early, with the branch accepted.
    accepted = PushRef("refs/heads/a", "refs/heads/a", PushStatus.CREATED, "[new]", None, None)
    rejected = PushRef("refs/heads/b", "refs/heads/b", PushStatus.REJECTED, "[x]", None, None)
    report = PushResult(1, "", "", (PushDestination("A", (accepted, rejected), done=False),))

    assert push_failure(report, "refs/heads/a", ["push"]) is GitError


@pytest.mark.parametrize(
    "destinations",
    [
        (),
        (
            PushDestination(
                "A", (PushRef("b", "refs/heads/b", PushStatus.CREATED, "", None, None),), done=True
            ),
        ),
    ],
    ids=["no destination", "another ref"],
)
def test_a_branch_git_didnt_report_isnt_pushed(destinations: tuple[PushDestination, ...]) -> None:
    # Made by hand: real git reports every ref it was given, or fails.
    report = PushResult(0, "", "", destinations)

    assert push_failure(report, "refs/heads/a", ["push"]) is GitError


def test_typed_config_reads_the_last_value_of_a_key(repo: Git) -> None:
    repo.run("config", "example.flag", "false")
    repo.run("config", "--add", "example.flag", "true")
    plan = Plan(repo)
    flag = plan.add(ConfigValue("example.flag").as_bool())

    plan.execute()

    assert flag.get() is True


def test_what_a_push_writes_conflicts_with() -> None:
    tracking = TrackingRef("origin", "refs/heads/a")
    pushing = Access(frozenset(), frozenset({RemoteRef("origin", "refs/heads/a"), tracking}))

    # Pushes don't conflict, but for one ref, of whichever remote: two may be one repository.
    assert not pushing.conflicts(
        Access(frozenset(), frozenset({RemoteRef("origin", "refs/heads/b"), tracking}))
    )
    assert pushing.conflicts(Access(frozenset(), frozenset({RemoteRef("mirror", "refs/heads/a")})))
    assert pushing.conflicts(Access(frozenset(), frozenset({RemoteRef("origin", "refs/heads/a")})))
    # A remote-tracking ref may be any local ref but a branch or tag.
    assert pushing.conflicts(Access(frozenset({LocalRef("refs/remotes/origin/a")}), frozenset()))
    assert not pushing.conflicts(
        Access(frozenset({LocalRef("refs/heads/a"), LocalRef("refs/tags/a"), CONFIG}), frozenset())
    )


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


def test_independent_groups_start_together_and_are_collected_in_turn(
    remotes: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    collecting(events, monkeypatch)
    plan = Plan(StartingGit(remotes.directory, events))
    plan.add(ConfigValue("x.y"))  # its read tells the plan the remotes' tracking refs
    to_origin, to_mirror = plan.add(Push("origin", "a")), plan.add(Push("mirror", "b"))

    plan.execute()

    # The remotes' tracking refs first, which tell they may push together.
    assert events == [
        "start --list",
        "collect",
        "start origin",
        "start mirror",
        "collect",
        "collect",
    ]
    assert [ref.status for ref in to_origin.get() + to_mirror.get()] == [PushStatus.UP_TO_DATE] * 2


def slow_pushes(git: Git) -> None:
    """Make each push of `git` wait, in its pre-push hook, far longer than a test."""
    hook = Path(git.directory) / ".git" / "hooks" / "pre-push"
    hook.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
    hook.chmod(0o755)


def test_every_started_process_past_its_timeout_fails_its_node(remotes: Git) -> None:
    slow_pushes(remotes)
    events: list[str] = []
    plan = Plan(StartingGit(remotes.directory, events, timeout=0.5))
    plan.add(ConfigValue("x.y"))  # its read tells the plan the pushes may run together
    first, second = plan.add(Push("origin", "a")), plan.add(Push("mirror", "b"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert set(raised.value.failures) == {first, second}
    assert all(isinstance(e, GitTimeoutError) for e in raised.value.failures.values())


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


def test_an_interrupt_stops_every_started_process(
    remotes: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, git = interrupted_plan(remotes, monkeypatch)

    try:
        plan.execute()
    except KeyboardInterrupt:
        # Here, while the plan's frames live: nothing but the plan has stopped them.
        assert [process.poll() is not None for process in git.started] == [True] * 3
    else:
        pytest.fail("no KeyboardInterrupt")


def test_an_interrupt_stops_every_started_process_at_once(
    remotes: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Processes that ignore being asked to stop take the whole grace, which they share
    # when they're stopped together.
    monkeypatch.setattr(git_client.client, "_GRACE", 0.4)
    monkeypatch.setattr(git_client.client, "_ask_to_stop", asked_nothing)
    plan, git = interrupted_plan(remotes, monkeypatch)
    start = time.monotonic()

    with pytest.raises(KeyboardInterrupt):
        plan.execute()

    assert time.monotonic() - start < 0.7
    assert all(process.poll() is not None for process in git.started)


def test_a_second_interrupt_kills_every_started_process(
    remotes: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(git_client.client, "_ask_to_stop", asked_nothing)
    plan, git = interrupted_plan(remotes, monkeypatch)

    def interrupted_again(seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(git_client.client.time, "sleep", interrupted_again)

    with pytest.raises(KeyboardInterrupt):
        plan.execute()

    assert all(process.poll() is not None for process in git.started)


@pytest.mark.parametrize("reorder", [True, False])
def test_a_read_after_the_plans_own_write_asks_git(
    repo: Git, tmp_path: Path, git_calls: list[GitCall], reorder: bool
) -> None:
    # The key the plan sets is set again by a file the plan then includes: git reads that.
    included = tmp_path / "included"
    included.write_text("[x]\n\ty = included\n", encoding="utf-8")
    git_calls.clear()
    plan = Plan(repo, reorder=reorder)
    plan.add(WriteConfig(ConfigSet("x.y", "set")))
    plan.add(WriteConfig(ConfigSet("include.path", included.as_posix())))
    read = plan.add(ConfigValue("x.y"))

    plan.execute()

    assert read.get() == "included"
    assert ["config", "--list", "-z"] in git_calls


def test_a_write_under_an_include_is_read_as_git_reads_it(repo: Git, tmp_path: Path) -> None:
    # The repository includes, after its own x.y, a file that sets x.y: a write of x.y
    # changes the first, and git reads the included one.
    included = tmp_path / "included"
    included.write_text("[x]\n\ty = included\n", encoding="utf-8")
    repo.run("config", "x.y", "old")
    repo.run("config", "include.path", included.as_posix())
    plan = Plan(repo)
    plan.add(WriteConfig(ConfigSet("x.y", "new")))
    read = plan.add(ConfigValue("x.y"))

    plan.execute()

    assert read.get() == "included"


def test_a_performance_recorder_sees_each_plan_process_start_and_end(remotes: Git) -> None:
    recorder = PerformanceRecorder()
    plan = Plan(Git(remotes.directory, performance=recorder))
    plan.add(Push("origin", "a"))
    plan.add(Push("mirror", "b"))

    plan.execute()

    processes = [event for event in recorder.events if "push" in event.args]
    assert len(processes) == 2
    assert all(event.end is not None and not event.persistent for event in processes)


@pytest.mark.parametrize("reorder", [True, False])
def test_a_push_after_its_remote_changes_is_pushed_again(remotes: Git, reorder: bool) -> None:
    remotes.run("branch", "c")
    plan = Plan(remotes, reorder=reorder)
    first = plan.add(Push("origin", "c"))
    plan.add(WriteConfig(ConfigSet("remote.origin.url", "../mirror.git")))
    again = plan.add(Push("origin", "c", force=True))  # no ConflictingPushes: elsewhere

    plan.execute()

    assert [ref.status for ref in first.get() + again.get()] == [PushStatus.CREATED] * 2
    assert remote_tip(remotes, "mirror", "c") == remotes.run("rev-parse", "c")


def test_a_ref_pushed_by_a_remotes_name_and_by_its_url_is_pushed_in_turn(
    remotes: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    collecting(events, monkeypatch)
    url = (Path(remotes.directory).parent / "origin.git").as_posix()
    plan = Plan(StartingGit(remotes.directory, events))
    by_name = plan.add(Push("origin", "a"))
    by_url = plan.add(Push(url, "a", lease=remotes.run("rev-parse", "a")))

    plan.execute()

    assert events == ["start origin", "collect", f"start {url}", "collect"]
    assert [ref.status for ref in by_name.get() + by_url.get()] == [PushStatus.UP_TO_DATE] * 2


def refusing_pushes(git: Git) -> Path:
    """Make each push of `git` fail, in its pre-push hook: the hook, to remove."""
    hook = Path(git.directory) / ".git" / "hooks" / "pre-push"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    return hook


@pytest.mark.parametrize("force", [False, True])
def test_a_push_added_after_a_run_that_moved_its_remote_is_pushed_there(
    remotes: Git, force: bool
) -> None:
    remotes.run("branch", "c")
    plan = Plan(remotes)
    plan.add(Push("origin", "c"))
    plan.add(WriteConfig(ConfigSet("remote.origin.url", "../mirror.git")))
    plan.execute()
    again = plan.add(Push("origin", "c", force=force))  # no ConflictingPushes: elsewhere

    plan.execute()

    assert [ref.status for ref in again.get()] == [PushStatus.CREATED]
    assert remote_tip(remotes, "mirror", "c") == remotes.run("rev-parse", "c")


def test_a_retry_resumes_where_the_plan_halted(remotes: Git, git_calls: list[GitCall]) -> None:
    remotes.run("branch", "c")
    hook = refusing_pushes(remotes)
    plan = Plan(remotes)
    read = plan.add(ConfigValue("remote.origin.url"))
    first = plan.add(Push("origin", "c"))
    moving = plan.add(WriteConfig(ConfigSet("remote.origin.url", "../mirror.git")))
    again = plan.add(Push("origin", "c"))
    with pytest.raises(ExecutionException) as raised:
        plan.execute()
    assert (raised.value.state.ran, raised.value.state.not_run) == ((read,), (moving, again))
    hook.unlink()
    git_calls.clear()

    plan.execute()

    # The first push again, then the rest: a push each, as the write between them says;
    # the read, which succeeded, isn't repeated.
    assert len(pushes(git_calls)) == 2
    assert ["config", "--list", "-z"] not in git_calls
    assert read.get() == "../origin.git"
    assert [ref.status for ref in first.get() + again.get()] == [PushStatus.CREATED] * 2
    assert remote_tip(remotes, "mirror", "c") == remote_tip(remotes, "origin", "c")


def refusing_branch_d(git: Git) -> None:
    """Make a push of d, and so any push with it, fail in the pre-push hook."""
    hook = Path(git.directory) / ".git" / "hooks" / "pre-push"
    hook.write_text(
        '#!/bin/sh\nwhile read lref lsha rref rsha; do\n  case "$rref" in\n'
        "    refs/heads/d) exit 1;;\n  esac\ndone\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)


@pytest.mark.parametrize("bad", ["missing", "refused"])
def test_a_branch_that_fails_a_push_whole_fails_its_group(remotes: Git, bad: str) -> None:
    # By design: the batched push fails as a whole, where a push each (reorder=False)
    # would push c and fail the bad branch alone.
    remotes.run("branch", "c")
    remotes.run("branch", "d")
    if bad == "refused":
        refusing_branch_d(remotes)
    plan = Plan(remotes)
    good = plan.add(Push("origin", "c"))
    failing = plan.add(Push("origin", "nope" if bad == "missing" else "d"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert set(raised.value.failures) == {good, failing}


def test_a_node_that_declares_nothing_between_two_pushes_makes_them_two(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    remotes.run("branch", "c")
    git_calls.clear()
    plan = Plan(remotes)
    plan.add(Push("origin", "c"))
    plan.add(Undeclared(Value(None)))  # it may have changed the remote's URL, say
    plan.add(Push("origin", "c"))

    plan.execute()

    assert len(pushes(git_calls)) == 2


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
            node._set(None)


@pytest.mark.parametrize("reorder", [True, False])
def test_a_config_read_after_head_moves_reads_the_new_branchs_includes(
    repo: Git, tmp_path: Path, reorder: bool
) -> None:
    included = tmp_path / "on-other"
    included.write_text("[x]\n\ty = other\n", encoding="utf-8")
    repo.run("config", "x.y", "main")
    repo.run("config", "includeIf.onbranch:other.path", included.as_posix())
    repo.run("branch", "other")
    plan = Plan(repo, reorder=reorder)
    plan.add(SwitchHead("other"))
    read = plan.add(ConfigValue("x.y"))
    flag = plan.add(ConfigValue("x.y").as_type("bool-or-str"))

    plan.execute()

    assert (read.get(), flag.get()) == ("other", "other")


@pytest.mark.parametrize("safe_hooks", [True, False])
def test_a_node_that_runs_hooks_is_a_barrier_unless_hooks_are_safe(
    remotes: Git, git_calls: list[GitCall], safe_hooks: bool
) -> None:
    git_calls.clear()
    plan = Plan(remotes, safe_hooks=safe_hooks)
    plan.add(Push("origin", "a"))  # its pre-push hook may read or write anything, unless safe
    plan.add(ConfigValue("x.y"))  # declares nothing a push writes

    plan.execute()

    commands = [call[2] if call[:2] == ["-c", "core.abbrev=no"] else call[0] for call in git_calls]
    assert commands == (["config", "push"] if safe_hooks else ["push", "config"])


@pytest.mark.parametrize("safe_hooks", [True, False])
def test_pushes_batch_and_commute_among_themselves_whatever_the_hooks(
    remotes: Git, git_calls: list[GitCall], safe_hooks: bool
) -> None:
    # A push runs hooks, but another push is no different from it batched: one git push,
    # whose pre-push hook runs once.
    remotes.run("branch", "c")
    remotes.run("branch", "d")
    git_calls.clear()
    plan = Plan(remotes, safe_hooks=safe_hooks)
    plan.add(ConfigValue("x.y"))  # its read tells the plan the remotes' tracking refs
    plan.add(Push("origin", "c"))
    plan.add(Push("mirror", "a"))  # between them, another push: they commute
    plan.add(Push("origin", "d"))

    plan.execute()

    to_origin = [call for call in pushes(git_calls) if call[5] == "origin"]
    assert [sorted(call[6:]) for call in to_origin] == [
        ["refs/heads/c:refs/heads/c", "refs/heads/d:refs/heads/d"]
    ]


def test_which_nodes_run_hooks() -> None:
    assert Push.runs_hooks
    assert not (WriteConfig.runs_hooks or ConfigValue.runs_hooks or TypedConfig.runs_hooks)
    assert not (Map.runs_hooks or Value.runs_hooks)


def test_a_retry_pushes_only_the_branches_a_failed_push_didnt(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    remotes.run("branch", "c")
    remotes.run("branch", "-f", "b", "HEAD~1")  # behind origin's: rejected
    plan = Plan(remotes)
    created = plan.add(Push("origin", "c"))
    rejected = plan.add(Push("origin", "b"))
    with pytest.raises(ExecutionException):
        plan.execute()
    remotes.run("branch", "-f", "b", "HEAD")
    git_calls.clear()

    plan.execute()

    assert pushes(git_calls) == [[*PUSH, "--", "origin", "refs/heads/b:refs/heads/b"]]
    assert [ref.status for ref in created.get() + rejected.get()] == [
        PushStatus.CREATED,
        PushStatus.UP_TO_DATE,
    ]


def test_no_tracking_refs_are_read_where_no_push_could_move(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    remotes.run("branch", "c")
    git_calls.clear()
    plan = Plan(remotes)
    to_origin = plan.add(Push("origin", "c"))
    plan.add(Push("origin", "a"))  # one remote: no question
    plan.add(Push("mirror", "c", after=[to_origin]))  # in turn anyway: no question

    plan.execute()

    assert ["config", "--list", "-z"] not in git_calls


def interleaved_pushes(git: Git) -> Plan:
    """A plan of pushes to origin and mirror, in turn: c, x, d, y, e."""
    for branch in "cdexy":
        git.run("branch", branch)
    plan = Plan(git)
    for remote, branch in zip("omomo", "cxdye", strict=True):
        plan.add(Push("origin" if remote == "o" else "mirror", branch))
    return plan


@pytest.mark.parametrize("profile", COST_PROFILES)
def test_the_remotes_tracking_refs_are_read_where_that_saves_processes(
    remotes: Git, git_calls: list[GitCall], monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    # Known apart, the pushes are 2 (origin's 3 in one, mirror's 2 in one), against 5 in
    # turn: the read pays for itself, on every profile's weights.
    use_profile(monkeypatch, profile)
    git_calls.clear()

    interleaved_pushes(remotes).execute()

    assert git_calls.count(GitCall(["config", "--list", "-z"], "")) == 1
    assert len(pushes(git_calls)) == 2


@pytest.mark.parametrize("profile", COST_PROFILES)
def test_the_remotes_tracking_refs_arent_read_where_that_saves_at_most_a_process(
    remotes: Git, git_calls: list[GitCall], monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    use_profile(monkeypatch, profile)
    for branch in "cdx":
        remotes.run("branch", branch)
    git_calls.clear()
    plan = Plan(remotes)
    plan.add(Push("origin", "c"))
    plan.add(Push("mirror", "x"))
    plan.add(Push("origin", "d"))  # known apart: 2 pushes and a read, against 3

    plan.execute()

    assert ["config", "--list", "-z"] not in git_calls
    assert len(pushes(git_calls)) == 3


def test_pushes_to_remotes_that_share_tracking_refs_stay_in_turn(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    remotes.run("config", "remote.mirror.fetch", "+refs/heads/*:refs/remotes/origin/*")
    git_calls.clear()

    plan = interleaved_pushes(remotes)
    plan.execute()

    assert git_calls.count(GitCall(["config", "--list", "-z"], "")) == 1
    assert len(pushes(git_calls)) == 5
    assert plan.report().probes == TrackingRefs().weight()  # it didn't pay off, this time
    assert_cost_reduced(plan, 0)


def test_pushes_to_two_remotes_run_at_once_once_a_config_read_told_their_tracking_refs(
    remotes: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    collecting(events, monkeypatch)
    plan = Plan(StartingGit(remotes.directory, events))
    plan.add(ConfigValue("x.y"))  # its read tells the remotes' tracking refs too: free
    plan.add(Push("origin", "a"))
    plan.add(Push("mirror", "b"))

    plan.execute()

    assert events == [
        "start --list",
        "collect",
        "start origin",
        "start mirror",
        "collect",
        "collect",
    ]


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
    elif name == "reads hoisted over pushes":
        for branch in "cd":
            plan.add(Push("origin", branch))
            plan.add(ConfigValue(f"x.{branch}"))
    else:
        plan.add(Push(ConfigValue("x.remote").or_default("origin"), "c"))
    return plan


@pytest.mark.parametrize("profile", COST_PROFILES)
@pytest.mark.parametrize("scenario", COST_REDUCTIONS)
def test_the_optimizer_keeps_its_cost_reductions(
    remotes: Git, monkeypatch: pytest.MonkeyPatch, scenario: str, profile: str
) -> None:
    use_profile(monkeypatch, profile)
    plan = cost_scenario(scenario, remotes)
    estimate = plan.report()

    plan.execute()

    at_least = COST_REDUCTIONS_BY_PROFILE.get((scenario, profile), COST_REDUCTIONS[scenario])
    assert_cost_reduced(plan, at_least)
    assert estimate.initial == plan.initial_cost
    assert estimate.optimized >= plan.optimized_cost  # known keys only, before running


def test_a_plan_that_could_batch_but_didnt_is_flagged(remotes: Git) -> None:
    batched, in_order = Plan(remotes), Plan(remotes, reorder=False)
    for plan in (batched, in_order):
        for branch in "ab":
            plan.add(Push("origin", branch))
        plan.execute()

    assert not batched.report().suspicious
    assert in_order.report().suspicious  # 2 processes, which one could have been
