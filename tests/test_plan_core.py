# So the checks fail if a type error a test expects (an ignore below) goes away:
# pyright: reportUnnecessaryTypeIgnoreComment=true
import annotationlib
import dataclasses
import graphlib
import math
import subprocess
import sys
from collections.abc import Callable, Hashable, Iterable, Sequence
from pathlib import Path
from typing import Any, assert_type, cast, override

import pytest
from conftest import rev

import git_client
import git_client.plan
import git_client.plan.cost
import git_client.plan.running
from git_client import Backend, Git, Head, RefUpdate, commit, worktree_add
from git_client import update_ref as _update_ref
from git_client.current import head_branch
from git_client.plan import (
    LONGEST_WAIT,
    Commit,
    ConfigList,
    ConfigValue,
    ErrorBoundary,
    ExecutionException,
    Map,
    Node,
    NotExecuted,
    Plan,
    PlanError,
    PlanState,
    RefTransaction,
    Retry,
    RetryPolicy,
    RevParse,
    Switch,
    UpdateRef,
    Value,
    Wait,
    WithGit,
    exponential_backoff,
    lift,
    linear_backoff,
)
from git_client.plan.resources import Resource
from git_client.testing import GitCall
from tests.plan_helpers import (
    Barrier,
    Broken,
    Cell,
    FailingWrite,
    Interrupting,
    Lasting,
    Put,
    Take,
    fail,
)


def test_lift_wraps_a_value_and_keeps_a_node() -> None:
    value = lift("x")
    node = Map(str, Value(1))

    assert_type(value, Node[str])
    assert isinstance(value, Value)
    assert value.get() == "x"
    assert lift(node) is node


def test_get_before_execute_says_so() -> None:
    with pytest.raises(NotExecuted, match="hasn't run"):
        Map(str, Value(1)).get()


def test_types_catch_a_node_of_the_wrong_type() -> None:
    cells: dict[str, int] = {}
    Put(cells, Map(str, Value(1)), Map(str, Value(1)))  # pyright: ignore[reportArgumentType]
    Put(cells, Map(str, Value(1)), Map(int, Value("1")))
    number: Node[int] = Take(cells, "x")
    assert_type(number.get, Callable[[], int])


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


def test_a_cycle_runs_nothing(repo: Git) -> None:
    cells: dict[str, int] = {}
    first = Put(cells, Value("x"), Value(1))
    second = Put(cells, Value("y"), Value(1), after=[first])
    first.after.append(second)
    plan = Plan(repo)
    plan.add(first)

    with pytest.raises(graphlib.CycleError):
        plan.execute()
    assert cells == {}

    # A cycle costs the plan nothing: it is the one real run it has only once it ran (see
    # Plan.execute), so the caller may break the cycle and run it.
    first.after.remove(second)
    plan.add(second)  # it was only reachable through the cycle

    plan.execute()

    assert cells == {"x": 2, "y": 2}


def test_sequence_runs_effects_one_after_another(repo: Git) -> None:
    cells: dict[str, int] = {}
    plan = Plan(repo)
    groups: list[int] = []

    class Counted(Put):
        @override
        @classmethod
        def execute_group(cls, nodes: Sequence[Any], plan: Plan) -> None:
            groups.append(len(nodes))
            super().execute_group(nodes, plan)

    first, second = plan.sequence(
        Counted(cells, Value("x"), Value(0)), Counted(cells, Value("y"), Value(0))
    )

    plan.execute()

    assert groups == [1, 1]  # never one group
    assert second.after == [first]


def test_a_tools_test_builds_an_execution_exception_as_a_plan_raises_it(repo: Git) -> None:
    plan = Plan(repo)
    failing = plan.add(Map(fail))
    with pytest.raises(ExecutionException) as raised:
        plan.execute()
    node = RevParse("main")  # never run
    error = ZeroDivisionError("division by zero")

    built = ExecutionException(node, [node], PlanState(ran=(), failed={node: error}, not_run=()))

    assert (built.node, built.group, built.failures) == (node, (node,), {node: error})
    assert built.__cause__ is error
    assert raised.value.__cause__ is raised.value.state.failed[failing]
    assert str(built) == f"{node!r} failed: {error}"
    with pytest.raises(KeyError):
        ExecutionException(node, [node], PlanState(ran=(), failed={}, not_run=()))


@pytest.mark.parametrize("optimize", [True, False])
def test_a_failed_read_fails_alone_leaving_what_needs_it(repo: Git, optimize: bool) -> None:
    # The failing Map is a read: the nodes that don't need its result run, a write too, as
    # they would without it; those that need it, directly, through a Map or as `after`, are
    # left. execute() still raises, for the failure.
    cells: dict[str, int] = {}
    plan = Plan(repo, optimize=optimize)
    failing = plan.add(Map(fail))
    read = plan.add(Take(cells, "x"))
    written = plan.add(Put(cells, Value("y"), Value(1)))
    later = plan.add(Map(str, failing))
    needing = plan.add(Put(cells, Value("z"), Map(len, later)))
    ordered = plan.add(Put(cells, Value("w"), Value(1), after=[failing]))
    last = plan.add(Take(cells, "y"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is failing
    assert raised.value.group == (failing,)
    assert isinstance(raised.value.__cause__, ZeroDivisionError)
    state = raised.value.state
    assert (state.ran, state.not_run) == (
        (read, written, last),
        (later, needing.source, needing, ordered),
    )
    assert dict(state.failed) == {failing: raised.value.__cause__}
    with pytest.raises(NotExecuted, match="failed"):
        failing.get()
    with pytest.raises(NotExecuted, match="hasn't run"):
        needing.get()
    assert (cells, last.get()) == ({"y": 2}, 2)
    assert str(plan).endswith(
        "  Map str(<Map fail()>): not run, needs Map fail()\n"
        "  Map len(<Map str(<Map fail()>)>): not run, needs Map str(<Map fail()>)\n"
        "  Put z <Map len(<Map str(<Map fail()>)>)>: not run, needs Map len(<Map str(<Map"
        " fail()>)>)\n"
        "  Put w 1: not run, needs Map fail()"
    )


def test_a_failed_write_halts_the_plan_after_a_failed_read(repo: Git) -> None:
    # The read fails alone in the first round; the write fails in the second, and nothing
    # after it runs. The exception names the first failure in program order.
    plan = Plan(repo)
    read = plan.add(Map(fail))
    write = plan.add(FailingWrite())
    after = plan.add(Barrier())

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is read
    state = raised.value.state
    assert (list(state.failed), state.ran, state.not_run) == ([read, write], (), (after,))


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_map_whose_added_node_needs_a_failed_read_is_left_with_what_needs_it(
    repo: Git, dry_run: bool
) -> None:
    # The Map runs, adding a node that needs the failed read: that node is left, then the
    # Map, needing it, then the write after the Map; the independent write runs (or, in a
    # dry run, would).
    cells: dict[str, int] = {}
    plan = Plan(repo)
    failing = plan.add(Map(fail))

    def add(_: int) -> Node[str]:
        return Map(str, failing)

    mapped = plan.add(Map(add, Value(0)))
    needing = plan.add(Put(cells, Value("z"), Value(1), after=[mapped]))
    independent = plan.add(Put(cells, Value("y"), Value(1)))

    with pytest.raises(ExecutionException) as raised:
        plan.execute(dry_run=dry_run)

    assert raised.value.node is failing
    assert mapped.added is not None
    [added] = mapped.added
    state = plan.state()
    assert state.not_run == (added, mapped, needing)
    assert (state.would_run, cells) == (((independent,), {}) if dry_run else ((), {"y": 2}))
    # The Map ran in the first round, with the failed read: shown there, with what it added.
    name = f"Map {add.__qualname__}(0)"
    assert str(plan) == "\n".join(
        [
            "Plan (dry run)" if dry_run else "Plan",
            "  Map fail(): failed: ZeroDivisionError",
            f"  {name}: 1 node: not run, needs Map str(<Map fail()>)",
            "    Map str(<Map fail()>)",
            f"  Put y 1: {'would run' if dry_run else 'ok'}",
            "  Map str(<Map fail()>): not run, needs Map fail()",
            f"  Put z 1: not run, needs {name}",
        ]
    )


def test_a_read_failing_with_a_plan_error_halts_the_plan(repo: Git) -> None:
    # A PlanError is a bug in the caller's plan, not an answer: it halts, as a write's would.
    cells: dict[str, int] = {}

    def misuse() -> int:
        raise PlanError("misused")

    plan = Plan(repo)
    plan.add(Put(cells, Value("x"), Value(1)))
    plan.add(Barrier())
    failing = plan.add(Map(misuse))
    later = plan.add(Put(cells, Value("y"), Value(1), after=[plan.add(Barrier())]))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is failing
    assert later in raised.value.state.not_run
    assert "y" not in cells


def test_the_state_says_which_nodes_that_ran_cant_be_undone(repo: Git) -> None:
    cells: dict[str, int] = {}
    plan = Plan(repo)
    lasting = plan.add(Lasting())
    written = plan.add(Put(cells, Value("x"), Value(1)))
    failing = plan.add(Map(int, lasting, written))  # int() of 0 and 2 fails

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    state = raised.value.state
    assert (state.ran, list(state.failed), state.not_run) == ((lasting, written), [failing], ())
    assert state.irreversible == (lasting,)
    assert plan.state() == state


@pytest.mark.parametrize("write", [False, True])
@pytest.mark.parametrize("hook", ["batch_key", "reads", "writes"])
def test_a_node_whose_question_fails_fails_itself(repo: Git, hook: str, write: bool) -> None:
    broken = Broken(hook, write=write)
    plan = Plan(repo)
    plan.add(broken)
    fine = plan.add(Map(str, Value(1)))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is broken
    assert isinstance(raised.value.__cause__, ZeroDivisionError)
    # After it: a write's failure halts first; a read's fails it alone.
    assert raised.value.state.not_run == ((fine,) if write else ())


@pytest.mark.parametrize("hook", ["batch_key", "reads", "writes"])
def test_asking_the_state_changes_nothing(repo: Git, hook: str) -> None:
    plan = Plan(repo)
    broken = plan.add(Broken(hook))
    plan.add(Map(str, Value(1)))

    first, second = plan.state(), plan.state()

    assert first == second
    assert broken in first.not_run


def test_nothing_moves_past_a_node_that_declares_nothing(repo: Git) -> None:
    cells: dict[str, int] = {}
    plan = Plan(repo)
    plan.add(Put(cells, Value("x"), Value(1)))
    plan.add(Barrier())
    read = plan.add(Take(cells, "y"))  # would run first, but for the barrier
    plan.add(Put(cells, Value("y"), Value(5)))

    plan.execute()

    assert read.get() == 0


def test_a_read_waits_for_an_earlier_write_that_isnt_ready_yet(repo: Git) -> None:
    # The write waits for another, and the read added after it mustn't run first, though
    # the write isn't ready yet (its resources unknown) when the read is.
    cells: dict[str, int] = {}
    plan = Plan(repo)
    first = plan.add(Put(cells, Value("z"), Value(0)))
    plan.add(Put(cells, Map(str, Map(str, Value("x"))), Value(5), after=[first]))
    read = plan.add(Take(cells, "x"))

    plan.execute()

    assert read.get() == 6


@pytest.mark.parametrize("threads", [False, True])
def test_a_group_failing_starts_no_later_group_of_its_round_in_the_calling_thread(
    repo: Git, monkeypatch: pytest.MonkeyPatch, threads: bool
) -> None:
    # In threads, the round's groups started together: the failure halts the later rounds.
    if not threads:
        system = git_client.plan.cost.system
        monkeypatch.setitem(git_client.plan.cost.thread_start_cost, system, 10**12)
    cells: dict[str, int] = {}
    plan = Plan(repo)
    failing = plan.add(FailingWrite())
    written = plan.add(Put(cells, Value("x"), Value(1)))  # same round: nothing between them
    later = plan.add(Put(cells, Value("y"), Value(1), after=[written]))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is failing
    state = raised.value.state
    assert (state.ran, state.not_run) == (
        ((written,), (later,)) if threads else ((), (written, later))
    )
    assert cells == ({"x": 2} if threads else {})


@pytest.mark.parametrize("hook", ["batch_key", "reads", "writes"])
def test_a_write_whose_question_fails_runs_nothing_after_it(repo: Git, hook: str) -> None:
    cells: dict[str, int] = {}
    plan = Plan(repo)
    broken = plan.add(Broken(hook, write=True))
    written = plan.add(Put(cells, Value("x"), Value(1)))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is broken
    assert raised.value.state.not_run == (written,)
    assert cells == {}


@pytest.mark.parametrize("hook", ["batch_key", "reads", "writes", "settle"])
def test_a_read_whose_question_fails_fails_alone(repo: Git, hook: str) -> None:
    # What it reads isn't known: it fails at once, keeping nothing after it from running
    # but what needs it.
    cells: dict[str, int] = {}
    plan = Plan(repo)
    broken = plan.add(Broken(hook))
    written = plan.add(Put(cells, Value("x"), Value(1)))
    needing = plan.add(Put(cells, Value("y"), broken))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is broken
    assert (raised.value.state.ran, raised.value.state.not_run) == ((written,), (needing,))
    assert cells == {"x": 2}


class SetTwice(Map[int]):
    """A Map whose group gives each member a result twice."""

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Any], plan: Plan) -> None:
        for node in nodes:
            plan.set_result(node, 1)
            plan.set_result(node, 2)


def test_only_a_running_node_without_an_outcome_is_given_one(repo: Git) -> None:
    plan, other = Plan(repo), Plan(repo)
    node = plan.add(Map(int, Value("1")))
    waiting = plan.add(Map(int, Value("2")))
    with pytest.raises(PlanError, match="isn't running"):
        plan.set_result(waiting, 2)  # not running: no run yet
    plan.execute()

    with pytest.raises(PlanError, match="isn't running"):
        other.fail(node, ValueError())  # another plan's
    with pytest.raises(PlanError, match="isn't running"):
        plan.fail(node, ValueError())  # done, and not running
    with pytest.raises(PlanError, match="isn't running"):
        plan.copy_outcome(node, waiting)
    # A plan takes one run, so the node that answers twice gets a plan of its own.
    twice_over = Plan(repo)
    twice = twice_over.add(SetTwice(int, Value("3")))
    with pytest.raises(ExecutionException) as raised:
        twice_over.execute()

    assert node.get() == 1
    assert raised.value.node is twice
    assert isinstance(raised.value.__cause__, PlanError)
    assert "outcome already" in str(raised.value.__cause__)


class GivesNothing(Map[int]):
    """A Map whose group gives its members nothing."""

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Any], plan: Plan) -> None:
        pass


def test_a_node_its_group_gave_nothing_fails(repo: Git) -> None:
    plan = Plan(repo)
    node = plan.add(GivesNothing(int))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is node
    assert "given no result" in str(raised.value.__cause__)


@pytest.mark.filterwarnings("error::git_client.plan.PlanCostWarning")
def test_an_interrupted_groups_nodes_have_no_known_outcome(repo: Git) -> None:
    cells: dict[str, int] = {}
    plan = Plan(repo)
    written = plan.add(Put(cells, Value("x"), Value(1)))
    interrupted = plan.add(Interrupting())
    later = plan.add(Put(cells, Value("y"), Value(1)))

    with pytest.raises(KeyboardInterrupt):
        plan.execute()

    state = plan.state()
    assert (state.ran, state.interrupted, state.not_run) == ((written,), (interrupted,), (later,))
    assert state.irreversible == (interrupted,)  # what it did is unknown: it may have
    # The plan's one run is spent, so what it left is the caller's to act on from `state`.
    with pytest.raises(PlanError, match="has run"):
        plan.execute()


class Commuting(Take):
    """A Take whose operation may run a hook, but that commutes with others of its class,
    whatever their hooks do."""

    runs_hooks = True
    commute_class = "commuting"

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return (Cell(f"written by {self.name}"),)


@pytest.mark.parametrize("safe_hooks", [True, False])
def test_a_node_that_runs_hooks_is_a_barrier_unless_hooks_are_safe(
    repo: Git, safe_hooks: bool
) -> None:
    cells: dict[str, int] = {}
    events: list[str] = []

    class Hooked(Put):
        runs_hooks = True

        @override
        @classmethod
        def execute_group(cls, nodes: Sequence[Any], plan: Plan) -> None:
            events.append("hooked")
            super().execute_group(nodes, plan)

    class Read(Take):
        @override
        @classmethod
        def execute_group(cls, nodes: Sequence[Any], plan: Plan) -> None:
            events.append("read")
            super().execute_group(nodes, plan)

    plan = Plan(repo, safe_hooks=safe_hooks)
    plan.add(Hooked(cells, Value("h"), Value(1)))  # its hook may touch anything, unless safe
    plan.add(Read(cells, "y"))  # declares nothing it writes

    plan.execute()

    assert events == (["read", "hooked"] if safe_hooks else ["hooked", "read"])


@pytest.mark.parametrize("safe_hooks", [True, False])
def test_nodes_of_a_commute_class_batch_whatever_the_hooks(repo: Git, safe_hooks: bool) -> None:
    cells: dict[str, int] = {}
    groups: list[int] = []

    class Counted(Commuting):
        @override
        @classmethod
        def execute_group(cls, nodes: Sequence[Any], plan: Plan) -> None:
            groups.append(len(nodes))
            super().execute_group(nodes, plan)

    plan = Plan(repo, safe_hooks=safe_hooks)
    for name in "abc":
        plan.add(Counted(cells, name))

    plan.execute()

    assert groups == [3]


@pytest.mark.parametrize("hook", ["batch_key", "reads", "writes"])
def test_a_write_whose_question_fails_lets_the_writes_before_it_run(repo: Git, hook: str) -> None:
    # In program order the write and the read run before the broken node: so they do here,
    # though the read would otherwise run first, and the write wait for a later round.
    cells: dict[str, int] = {}
    plan = Plan(repo)
    written = plan.add(Put(cells, Value("x"), Value(1)))
    read = plan.add(Take(cells, "y"))
    broken = plan.add(Broken(hook, write=True))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is broken
    assert (raised.value.state.ran, raised.value.state.not_run) == ((written, read), ())
    assert cells == {"x": 2}


@pytest.mark.parametrize("optimize", [True, False])
@pytest.mark.parametrize("hook", ["batch_key", "reads", "writes", "settle"])
def test_a_write_whose_question_fails_waits_for_every_node_before_it(
    repo: Git, hook: str, optimize: bool
) -> None:
    # The read waits for the first write: in program order it runs, as do both writes,
    # before the broken node fails, though it's asked (or settles) before anything runs.
    cells: dict[str, int] = {}
    plan = Plan(repo, optimize=optimize)
    written = plan.add(Put(cells, Value("x"), Value(1)))
    other = plan.add(Put(cells, Value("y"), Value(1)))
    read = plan.add(Take(cells, "x"))
    broken = plan.add(Broken(hook, write=True))
    later = plan.add(Put(cells, Value("z"), Value(1)))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is broken
    state = raised.value.state
    assert (state.ran, list(state.failed), state.not_run) == (
        (written, other, read),
        [broken],
        (later,),
    )
    assert (read.get(), cells) == (2, {"x": 2, "y": 2})


class SettlesEmpty(Map[int]):
    """A Map whose settle says it settled, giving no outcome."""

    @override
    def settle(self, plan: Plan, before: Sequence[Node[object]]) -> bool:
        return True


def test_a_node_settled_without_an_outcome_fails(repo: Git) -> None:
    plan = Plan(repo)
    node = plan.add(SettlesEmpty(int))
    later = plan.add(Map(str, Value(1)))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is node
    assert "settled without an outcome" in str(raised.value.__cause__)
    # A PlanError, its class's bug, halts the plan, though the node is a read.
    assert raised.value.state.not_run == (later,)


class FailsFirstThenRaises(Map[int]):
    """A Map whose group fails its first member with a ValueError, then raises."""

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return "one group"

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Any], plan: Plan) -> None:
        plan.fail(nodes[0], ValueError())
        raise ZeroDivisionError


def test_a_group_that_raises_keeps_the_errors_it_gave(repo: Git) -> None:
    plan = Plan(repo)
    first = plan.add(FailsFirstThenRaises(int))
    second = plan.add(FailsFirstThenRaises(int))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.group == (first, second)
    failed = raised.value.state.failed
    assert (type(failed[first]), type(failed[second])) == (ValueError, ZeroDivisionError)


class SettlesQuietly(Map[int]):
    """A Map whose settle gives it 7, but says it didn't."""

    @override
    def settle(self, plan: Plan, before: Sequence[Node[object]]) -> bool:
        plan.set_result(self, 7)
        return False


def test_a_node_settle_gave_an_outcome_is_settled_whatever_it_says(repo: Git) -> None:
    ran: list[int] = []

    def record(value: int) -> int:
        ran.append(value)
        return value

    plan = Plan(repo)
    node = plan.add(SettlesQuietly(record, Value(1)))

    plan.execute()

    assert (node.get(), ran) == (7, [])


@pytest.mark.parametrize("hook", ["batch_key", "reads", "writes"])
def test_asking_what_a_node_accesses_fails_nothing(repo: Git, hook: str) -> None:
    plan = Plan(repo)
    broken = plan.add(Broken(hook))
    plan.add(Map(str, Value(1)))
    state = plan.state()

    assert plan.access(broken) is None  # unknown: it conflicts with everything
    assert (broken.error, plan.state()) == (None, state)
    with pytest.raises(ExecutionException) as raised:
        plan.execute()  # it fails as the plan reaches it
    assert raised.value.node is broken


class InterruptedSettling(Map[int]):
    """A Map whose settle is interrupted (Ctrl-C, or SIGTERM made SystemExit) the first time."""

    def __init__(self, interrupt: type[BaseException]) -> None:
        super().__init__(int)
        self.interrupt: type[BaseException] | None = interrupt

    @override
    def settle(self, plan: Plan, before: Sequence[Node[object]]) -> bool:
        if self.interrupt is not None:
            interrupt, self.interrupt = self.interrupt, None
            raise interrupt
        return False


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
def test_a_node_interrupted_as_it_settles_is_interrupted(
    repo: Git, interrupt: type[BaseException]
) -> None:
    plan = Plan(repo)
    first = plan.add(Map(int))
    settling = plan.add(InterruptedSettling(interrupt))

    with pytest.raises(interrupt):
        plan.execute()

    state = plan.state()
    # It settles in the first round, before the Map before it runs.
    assert (state.ran, state.interrupted, state.not_run) == ((), (settling,), (first,))
    with pytest.raises(PlanError, match="has run"):
        plan.execute()  # the plan's one run is spent, interrupt or no


class Bug(BaseException):
    """Not an interrupt: a bug's, which no node's failure catches."""


class RaisesBug(Map[int]):
    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Any], plan: Plan) -> None:
        raise Bug


def test_a_bug_as_a_group_runs_isnt_an_interrupt(repo: Git) -> None:
    plan = Plan(repo)
    node = plan.add(RaisesBug(int))

    with pytest.raises(Bug):
        plan.execute()

    state = plan.state()
    assert (state.interrupted, state.not_run) == ((), (node,))


class Hint(Take):
    """A read of a cell made only to find something out: the plan's own (not reported)."""

    reported = False


class HintedPut(Put):
    """A Put with a Hint, its probe, which it doesn't wait for."""

    def __init__(self, cells: dict[str, int], name: str, hint: Hint) -> None:
        super().__init__(cells, Value(name), Value(0))
        self.hint = hint

    @override
    def probes(self) -> Iterable[Node[object]]:
        return (self.hint,)


def test_a_probe_runs_before_its_node_which_doesnt_wait_for_it(repo: Git) -> None:
    cells: dict[str, int] = {}
    hint = Hint(cells, "x")
    put = HintedPut(cells, "y", hint)
    plan = Plan(repo)
    plan.add(put)
    later = plan.add(Take(cells, "z"))

    # Placed before the node, after its inputs; but the node is asked, and judged, at once:
    # the read after it hoists in the first round, with the probe.
    assert plan.order()[-3:] == [hint, put, later]
    rounds: list[list[Node[object]]] = []
    run = Plan._run  # pyright: ignore[reportPrivateUsage]

    def noting(self: Plan, scheduled: Any) -> None:
        rounds.append([node for run in scheduled.runs for node in run.group])
        run(self, scheduled)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Plan, "_run", noting)
        plan.execute()

    assert rounds == [[hint, later], [put]]
    assert put not in plan.state().not_run and hint not in plan.state().ran
    # What a probe of an earlier run tells is a Retry's body plan's question now (ran_before):
    # a caller's plan takes one run, so it has no earlier one.
    assert not plan.ran_before(hint)


# Plan and what a caller catches or reads of it: git_client's too, as the same objects.
GIT_CLIENT_PLAN_NAMES = (
    "ConflictingPushes",
    "CostReport",
    "ErrorBoundary",
    "ExecutionException",
    "NotExecuted",
    "OperationStopped",
    "Plan",
    "PlanError",
    "PlanState",
)


def test_the_plans_public_names_are_its_and_git_clients() -> None:
    for name in git_client.plan.__all__:
        assert hasattr(git_client.plan, name), name
    for name in GIT_CLIENT_PLAN_NAMES:
        assert name in git_client.plan.__all__
        assert name in git_client.__all__
        assert getattr(git_client, name) is getattr(git_client.plan, name)
    missing = "Missing"  # a name, as type checkers refuse it written as an attribute
    with pytest.raises(AttributeError, match=missing):
        getattr(git_client, missing)


def test_git_clients_names_list_the_plans_and_star_imports_them() -> None:
    assert set(GIT_CLIENT_PLAN_NAMES) <= set(dir(git_client))
    assert "rev_parse" in dir(git_client)
    names: dict[str, object] = {}
    exec("from git_client import *", names)  # noqa: S102 (what a star import gives)
    assert names["Plan"] is git_client.plan.Plan
    assert set(git_client.__all__) <= names.keys()


def test_importing_git_client_leaves_the_plan_till_it_is_used() -> None:
    # A process of its own: this one has imported the plan already.
    script = (
        "import sys, git_client\n"
        "assert 'git_client.plan' not in sys.modules\n"
        "git_client.Plan\n"
        "assert 'git_client.plan' in sys.modules\n"
    )
    subprocess.run([sys.executable, "-c", script], check=True)


class Doubled(Node[int]):
    """Twice its input's value, reading cell "d" whatever the input is: its questions read
    no input (asked_after)."""

    def __init__(self, source: Node[int]) -> None:
        self.source = source

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.source,)

    @override
    def asked_after(self) -> Iterable[Node[object]]:
        return ()

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return (Cell("d"),)

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Any], plan: Plan) -> None:
        for node in nodes:
            plan.set_result(node, node.source.get() * 2)


def test_a_node_whose_questions_dont_read_its_inputs_keeps_nothing_after_it_waiting(
    repo: Git,
) -> None:
    cells = {"a": 1, "b": 2}
    plan = Plan(repo)
    doubled = plan.add(Doubled(Take(cells, "a")))
    after = plan.add(Take(cells, "b"))

    plan.execute()

    assert (doubled.get(), after.get()) == (2, 2)
    # Both Takes in one group: the one after Doubled didn't wait for Doubled's input.
    assert str(plan).splitlines()[1:4] == ["  Batch: git", "    Take: ok", "    Take: ok"]


def test_handled_failure_preserves_error_and_runs_independent_work(repo: Git) -> None:
    cells: dict[str, int] = {}
    seen: list[Exception] = []
    plan = Plan(repo)
    failed = plan.add(FailingWrite())
    blocked = plan.add(Put(cells, Value("blocked"), Value(1), after=[failed]))
    later = plan.add(Put(cells, Value("later"), Value(2)))

    def ignore(error: Exception) -> bool:
        seen.append(error)
        return True

    assert failed.on_failure(ignore) is failed
    plan.execute()
    assert seen == [failed.error]
    assert plan.state().handled == {failed: failed.error}
    assert plan.state().not_run == (blocked,)
    assert later.get() == 3


def test_error_boundary_contains_failure_and_runs_the_next_outer_node(repo: Git) -> None:
    cells: dict[str, int] = {}
    plan = Plan(repo)
    first = Put(cells, Value("first"), Value(1))
    failed = FailingWrite()
    skipped = Put(cells, Value("skipped"), Value(1), after=[failed])
    seen: list[ExecutionException] = []

    def on_failure(error: Exception) -> None:
        assert isinstance(error, ExecutionException)
        assert "outside" not in cells
        seen.append(error)

    boundary = ErrorBoundary([first, failed, skipped])
    assert boundary.on_failure(on_failure) is boundary
    plan.add(boundary)
    plan.add(Put(cells, Value("outside"), Value(1)))

    assert "Error boundary" in str(plan)
    plan.execute(dry_run=True)
    assert not cells
    assert not seen
    plan.execute()

    assert [error.node for error in seen] == [failed]
    assert list(cells) == ["first", "outside"]
    state = boundary.get()
    assert state.ran == (first,)
    assert set(state.failed) == {failed}
    assert state.not_run == (skipped,)
    assert "contained failure" in str(plan)


def test_error_boundary_runs_its_whole_body_on_success(repo: Git) -> None:
    cells: dict[str, int] = {}
    plan = Plan(repo)
    first = Put(cells, Value("first"), Value(1))
    last = Put(cells, Value("last"), Value(2))
    boundary = plan.add(ErrorBoundary([first, last]))
    plan.execute()
    assert boundary.get().ran == (first, last)
    assert not boundary.get().failed
    assert list(cells) == ["first", "last"]


def test_failure_callback_declines_the_error(repo: Git) -> None:
    plan = Plan(repo)
    failed = plan.add(FailingWrite())
    failed.on_failure(lambda _error: False)
    with pytest.raises(ExecutionException) as raised:
        plan.execute()
    assert raised.value.node is failed
    assert not raised.value.state.handled


def test_outer_switch_runs_after_a_contained_failure(repo: Git) -> None:
    plan = Plan(repo)
    skipped = Switch(create="inside")
    boundary = plan.add(ErrorBoundary([Switch(create="temporary"), FailingWrite(), skipped]))
    plan.add(Switch("main"))

    plan.execute(dry_run=True)
    assert head_branch(repo) == "refs/heads/main"
    plan.execute()

    assert skipped in boundary.get().not_run
    assert head_branch(repo) == "refs/heads/main"


def test_boundary_callback_failure_is_reported_once(repo: Git) -> None:
    seen: list[Exception] = []
    callback_error = ValueError("callback failed")

    def notify(error: Exception) -> None:
        seen.append(error)
        raise callback_error

    plan = Plan(repo)
    boundary = plan.add(ErrorBoundary([FailingWrite()]).on_failure(notify))
    with pytest.raises(ExecutionException) as raised:
        plan.execute()
    assert raised.value.node is boundary
    assert len(seen) == 1
    assert isinstance(boundary.error, ExceptionGroup)
    group = cast(ExceptionGroup[Exception], boundary.error)
    assert group.exceptions == (seen[0], callback_error)


@pytest.mark.parametrize("nested", [False, True])
def test_boundaries_reject_a_shared_body_node(repo: Git, nested: bool) -> None:
    cells: dict[str, int] = {}
    shared = Put(cells, Value("shared"), Value(1))
    first, second = ErrorBoundary([shared]), ErrorBoundary([shared])
    plan = Plan(repo)
    plan.add(first)
    plan.add(ErrorBoundary([second]) if nested else second)

    with pytest.raises(PlanError, match="exclusive"):
        plan.execute()
    assert not cells


def test_nested_boundary_rejects_a_grandparent_body_entry(repo: Git) -> None:
    cells: dict[str, int] = {}
    plan = Plan(repo)
    saved = plan.add(Put(cells, Value("saved"), Value(1)))
    plan.add(ErrorBoundary([ErrorBoundary([saved])]))

    with pytest.raises(PlanError, match="exclusive"):
        plan.execute()
    assert not cells


def test_nested_boundary_can_read_a_completed_grandparent_input(repo: Git) -> None:
    cells: dict[str, int] = {}
    plan = Plan(repo)
    saved = plan.add(Put(cells, Value("saved"), Value(1)))
    use_saved = Put(cells, Value("used"), saved)
    plan.add(ErrorBoundary([ErrorBoundary([use_saved])]))

    plan.execute()

    assert cells == {"saved": 2, "used": 3}


@pytest.mark.parametrize("optimize", [True, False])
def test_boundary_optimizes_only_within_its_body(
    repo: Git, monkeypatch: pytest.MonkeyPatch, optimize: bool
) -> None:
    cells: dict[str, int] = {}
    batches: list[tuple[list[Take], bool]] = []
    take = Take.execute_group

    def record(nodes: Sequence[Take], plan: Plan) -> None:
        batches.append((list(nodes), "written" in cells))
        take(nodes, plan)

    monkeypatch.setattr(Take, "execute_group", staticmethod(record))
    plan = Plan(repo, optimize=optimize)
    before = plan.add(Take(cells, "before"))
    first = Take(cells, "first")
    write = Put(cells, Value("written"), Value(1))
    second = Take(cells, "second")
    plan.add(ErrorBoundary([first, write, second]))
    after = plan.add(Take(cells, "after"))

    plan.execute()

    inside = [([first, second], False)] if optimize else [([first], False), ([second], True)]
    assert batches == [([before], False), *inside, ([after], True)]


def test_with_git_batches_only_identical_clients(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    alternate = Git(repo.directory)
    another = Git(repo.directory)
    cells: dict[str, int] = {}
    batches: list[tuple[Git, list[Take]]] = []
    original = Take.execute_group

    def record(nodes: Sequence[Take], plan: Plan) -> None:
        batches.append((plan.git, list(nodes)))
        original(nodes, plan)

    monkeypatch.setattr(Take, "execute_group", staticmethod(record))
    plan = Plan(repo)
    first, second, third = (Take(cells, name) for name in ("first", "second", "third"))
    plan.add(WithGit(alternate, [first]))
    plan.add(WithGit(alternate, [second]))
    plan.add(WithGit(another, [third]))

    plan.execute()

    assert batches == [(alternate, [first, second]), (another, [third])]


def test_with_git_preserves_ownership_of_outer_inputs_and_map_descendants(repo: Git) -> None:
    alternate = Git(repo.directory, config={"example.scope": "alternate"})
    plan = Plan(repo)
    outer = plan.add(ConfigValue("example.scope"))

    def expand(value: str | None) -> ConfigValue:
        assert value is None
        return ConfigValue("example.scope")

    nested = Map(expand, outer)
    plan.add(WithGit(alternate, [nested]))

    plan.execute()

    assert nested.get() == "alternate"


def test_with_git_orders_shared_ref_updates_and_reads_each_worktree_head(
    repo: Git, tmp_path: Path
) -> None:
    linked_path = tmp_path / "linked"
    worktree_add(repo, linked_path, detach=True, commit=Head())
    linked = Git(linked_path)
    original = RevParse(Head())
    new = commit(repo, "advance main", allow_empty=True, quiet=True)

    plan = Plan(repo)
    plan.add(UpdateRef(RefUpdate("refs/heads/shared", new)))
    shared = RevParse("refs/heads/shared")
    plan.add(WithGit(linked, [shared, original]))
    current = plan.add(RevParse(Head()))

    plan.execute()

    assert shared.get() == current.get() == new
    assert original.get() != new


def test_with_git_keeps_same_client_resource_conflicts(repo: Git) -> None:
    client = Git(repo.directory)
    cells: dict[str, int] = {}
    before = Take(cells, "shared")
    write = Put(cells, Value("shared"), Value(1))
    after = Take(cells, "shared")
    plan = Plan(repo)
    plan.add(WithGit(client, [before]))
    plan.add(WithGit(client, [write]))
    plan.add(WithGit(client, [after]))

    plan.execute()

    assert (before.get(), after.get()) == (0, 2)


def test_with_git_inside_a_scoped_error_boundary(repo: Git) -> None:
    outer = Git(repo.directory, config={"example.scope": "outer"})
    inner = Git(repo.directory, config={"example.scope": "inner"})
    first = ConfigValue("example.scope")
    second = ConfigValue("example.scope")
    boundary = ErrorBoundary([first, WithGit(inner, [second])])
    plan = Plan(repo)
    plan.add(WithGit(outer, [boundary]))

    plan.execute()

    assert (first.get(), second.get()) == ("outer", "inner")


def test_with_git_registration_rejects_conflicting_clients_without_adding_nodes(repo: Git) -> None:
    alternate = Git(repo.directory)
    plan = Plan(repo)
    existing = plan.add(ConfigValue("example.existing"))
    extra = ConfigValue("example.extra")

    with pytest.raises(PlanError, match="more than one Git client"):
        plan.add(WithGit(alternate, [extra, existing]))

    assert plan.ops == (existing,)


def test_equal_nodes_a_caller_made_separately_are_one_read(
    repo: Git, git_calls: list[GitCall]
) -> None:
    """A caller needn't share a node object to be answered once (see Node.batch_key): what
    git-stack's Evidence kept a registry of shared nodes for."""
    plan = Plan(Git(repo.directory, backend=Backend.GIT))
    nodes = [ConfigList() for _ in range(3)]
    for node in nodes:
        plan.add(node)

    plan.execute()

    assert [call[0] for call in git_calls] == ["config"]  # one read, not three
    assert nodes[0].get() == nodes[1].get() == nodes[2].get()


def test_equal_reads_with_a_write_between_them_stay_apart(repo: Git) -> None:
    """Grouping needs no rule for this: a group never spans a round, and _round admits a node
    only if it conflicts with no earlier node left to run."""
    was = rev(repo, "HEAD")
    commit(repo, "second", allow_empty=True, quiet=True)
    now = rev(repo, "HEAD")
    _update_ref(repo, [RefUpdate("refs/heads/topic", was)])
    plan = Plan(Git(repo.directory, backend=Backend.GIT))
    before, moved, after = (
        RevParse("topic"),
        UpdateRef(RefUpdate("refs/heads/topic", now)),
        RevParse("topic"),
    )
    for node in (before, moved, after):
        plan.add(node)

    plan.execute()

    assert (before.get(), after.get()) == (was, now)


def test_a_field_that_wont_hash_leaves_a_node_grouping_with_nothing(repo: Git) -> None:
    """fields_key falls back to id(node), so a node it can't account for keeps one git of its
    own, as every node did before the fields were its key."""
    plan = Plan(Git(repo.directory, backend=Backend.GIT))
    refs = {"refs/heads/main": rev(repo, "HEAD")}  # a dict: unhashable
    first, second = RefTransaction(dict(refs)), RefTransaction(dict(refs))

    assert first.batch_key(plan) != second.batch_key(plan)


def test_two_equal_writes_keep_one_git_each(repo: Git) -> None:
    """Effect overrides the fields key, so two writes are two writes. Not every Effect: six
    (BranchDelete, Fetch, Push, UpdateRef, VerifyRefs, WriteConfig) key themselves, where
    git's batch form does the work of several (`branch -d` with many names, a push's updates
    merged per remote), which is what lets two equal ones share a git deliberately."""
    plan = Plan(Git(repo.directory, backend=Backend.GIT))
    first, second = Commit("same message"), Commit("same message")

    assert first.batch_key(plan) != second.batch_key(plan)


def test_two_equal_maps_compute_separately(repo: Git) -> None:
    """A Map may add nodes, which grouping would add once: left alone deliberately."""
    plan = Plan(Git(repo.directory, backend=Backend.GIT))
    fn = len
    first, second = Map(fn, Value("x")), Map(fn, Value("x"))

    assert first.batch_key(plan) != second.batch_key(plan)


def test_a_node_another_plan_answered_is_refused(repo: Git) -> None:
    """Only fresh nodes: a plan resumes its own, taking what they answered for the state of
    the repository, so a node another plan answered would be a barrier it never asks again
    (see Plan.execute and ran_before), silently giving the other plan's answer."""
    answered = ConfigValue("example.name")
    first = Plan(repo)
    first.add(answered)
    first.execute()
    second = Plan(repo)

    with pytest.raises(PlanError, match="belongs to another plan"):
        second.add(answered)

    assert second.ops == ()


def test_a_node_another_plan_failed_is_refused(repo: Git) -> None:
    """A failure is an outcome too: such a node used to be run a second time by a plan that
    knew nothing of the first, which git-stack met."""
    failed = Broken("settle")
    first = Plan(repo)
    first.add(failed)
    with pytest.raises(ExecutionException):
        first.execute()
    second = Plan(repo)

    with pytest.raises(PlanError, match="belongs to another plan"):
        second.add(failed)


def test_a_node_in_two_plans_is_refused_before_either_has_run(repo: Git) -> None:
    """A node is claimed as it enters a plan, not when an outcome of another's is found on
    it, so the node given to two plans is refused while it still has no outcome at all: by
    the time one of them had run it, the other would be holding its answer."""
    fresh = ConfigValue("example.name")
    first = Plan(repo)
    first.add(fresh)
    second = Plan(repo)

    with pytest.raises(PlanError, match="belongs to another plan"):
        second.add(fresh)

    first.execute()  # the plan that claimed it still has it

    assert fresh.get() is None


def test_a_node_another_plan_answered_is_refused_as_an_input(repo: Git) -> None:
    """A node's inputs enter the plan with it, though they're never added, so claiming is
    recursive and the refusal still comes where the caller wrote it."""
    answered = ConfigValue("example.name")
    first = Plan(repo)
    first.add(answered)
    first.execute()
    second = Plan(repo)

    with pytest.raises(PlanError, match="belongs to another plan"):
        second.add(Map(str, answered))

    assert second.ops == ()


def test_a_node_another_plan_answered_is_refused_when_a_map_adds_it(repo: Git) -> None:
    """Nor need it be there when the run starts: a Map adds nodes as it runs (see expand),
    which the plan claims as it places them."""
    answered = ConfigValue("example.name")
    first = Plan(repo)
    first.add(answered)
    first.execute()

    def add(_number: int) -> Node[str | None]:
        return answered

    second = Plan(repo)
    second.add(Map(add, Value(0)))

    with pytest.raises(ExecutionException) as raised:
        second.execute()

    assert isinstance(raised.value.__cause__, PlanError)
    assert "belongs to another plan" in str(raised.value.__cause__)


def test_a_node_given_another_plans_node_to_wait_for_is_refused_as_the_run_starts(
    repo: Git,
) -> None:
    """An Effect's `after` is a list a caller may add to once the node is in the plan, so
    what `add` claimed isn't all the run will have: the run claims the order again."""
    answered = ConfigValue("example.name")
    first = Plan(repo)
    first.add(answered)
    first.execute()

    second = Plan(repo)
    waiting = second.add(Barrier())
    waiting.after.append(answered)

    with pytest.raises(PlanError, match="belongs to another plan"):
        second.execute()


def test_a_node_another_plan_answered_is_refused_in_an_error_boundarys_body(repo: Git) -> None:
    """A boundary's body never joins the order around it, so nothing reads it there, but it
    enters the plan with the boundary (see _reached): the refusal comes before the plan runs,
    not when the boundary's turn comes with the writes before it already made."""
    answered = ConfigValue("example.name")
    first = Plan(repo)
    first.add(answered)
    first.execute()
    second = Plan(repo)

    with pytest.raises(PlanError, match="belongs to another plan"):
        second.add(ErrorBoundary([answered]))

    assert second.ops == ()


def test_whose_a_node_is_doesnt_change_its_group(repo: Git) -> None:
    """Whose a node is, is state like its outcome, not one of its arguments
    (_NOT_AN_ARGUMENT), so claiming it leaves its batch key alone. Every node `add` reached
    holds the same plan, so the mixed state takes the one entry `add` doesn't see: a node
    reached only by `node.after.append(...)`, unclaimed until the run claims the order. Were
    `_plan` an argument, `str(plan)` would key that one apart from its siblings and predict a
    split the run, which claims first, doesn't make."""
    claimed, fresh = ConfigList(), ConfigList()  # a class whose key is the default
    plan = Plan(repo)
    plan.add(claimed)

    assert claimed.batch_key(plan) == fresh.batch_key(plan)


def test_an_error_boundary_says_its_body_is_enclosed(repo: Git) -> None:
    """The claim's walk asks each node what it holds (Node.enclosed) rather than knowing one
    class from another, so a class keeping nodes outside its inputs, added nodes and probes
    says so there: a boundary's body, a scoped part of it unwrapped to its nodes."""
    first, second = ConfigValue("example.a"), ConfigValue("example.b")
    boundary = ErrorBoundary([first, WithGit(repo, [second])])

    assert list(boundary.enclosed()) == [first, second]
    assert list(Barrier().enclosed()) == []  # none by default


def test_sequence_refusing_a_node_leaves_the_plan_it_belongs_to_alone(repo: Git) -> None:
    """`sequence` adds each node to the next one's `after`, which is the node's own: were it
    to order a node another plan holds, that plan would be left reading this plan's node, and
    would refuse its own nodes from then on."""
    theirs, mine = Barrier(), Barrier()
    first = Plan(repo)
    first.add(theirs)
    second = Plan(repo)

    with pytest.raises(PlanError, match="belongs to another plan"):
        second.sequence(mine, theirs)

    first.execute()  # still runnable: nothing of the second plan's reached it

    assert theirs.after == []


@pytest.mark.parametrize("last_round", [False, True])
@pytest.mark.parametrize("adds", [True, False])
def test_a_map_that_orders_a_sibling_after_another_plans_node_is_refused(
    repo: Git, adds: bool, last_round: bool
) -> None:
    """The last way in: a node a Map neither returns nor reads, reaching the plan because the
    Map put one of the plan's nodes after it. Each round claims what joined the order as it
    ran, so it's refused whether or not the Map adds a node. A Map that adds is caught by
    `_grow`'s claim either way; `adds=False, last_round=True` is the case that needs the
    round's claim to come after the round rather than before the next one."""
    answered = ConfigValue("example.name")
    first = Plan(repo)
    first.add(answered)
    first.execute()

    waiting = Barrier()

    def order_it(_number: int) -> Node[int] | int:
        waiting.after.append(answered)  # not what it adds, nor what it reads
        return Value(1) if adds else 1

    second = Plan(repo)
    # The Map runs in the last round where `waiting` goes first, so the claim is made at the
    # end of a round rather than the start of the next, which there isn't one of.
    if last_round:
        second.add(waiting)
    second.add(Map(order_it, Value(0)))
    if not last_round:
        second.add(waiting)

    with pytest.raises(PlanError, match="belongs to another plan") as raised:
        second.execute()

    # Not an ExecutionException: no node failed, the run stopped where it met the node.
    assert not isinstance(raised.value, ExecutionException)
    assert waiting.done is last_round  # it ran first there, so only its ordering was late


def test_a_value_carries_an_answer_between_plans(repo: Git) -> None:
    """A Value is done from the start and runs in no plan: how a caller passes one plan's
    answer to the next."""

    def double(number: int) -> int:
        return number * 2

    shared = Value(2)

    for _ in range(2):
        plan = Plan(repo)
        doubled = plan.add(Map(double, shared))
        plan.execute()

        assert doubled.get() == 4


def test_retry_runs_a_failed_node_again_on_an_error_the_caller_named(repo: Git) -> None:
    """The body runs again where every failure is an error `on` names. It resumes, so only
    what failed runs again: `counted` ran in the first attempt and doesn't run twice."""
    runs: list[int] = []

    def count(number: int) -> int:
        runs.append(number)
        return number

    failing = Broken("settle", once=True)  # fails the first time it's asked, then settles
    counted = Map(count, Value(1))
    plan = Plan(repo)
    retry = plan.add(Retry([counted, failing], on=ZeroDivisionError))

    plan.execute()

    assert runs == [1]  # not [1, 1]: a node that succeeded isn't run again
    assert failing.get() == 0
    assert retry.get().failed == {}


def test_retry_leaves_an_error_the_caller_didnt_name(repo: Git) -> None:
    """No retries by default: `on` is required, and an error outside it fails as it would
    with no Retry at all, the body's failure reported on the Retry node."""
    failing = Broken("settle", once=True)
    plan = Plan(repo)
    retry = plan.add(Retry([failing], on=ValueError))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is retry
    assert isinstance(failing.error, ZeroDivisionError)  # asked once, left failed


class FailsTwoWays(Map[int]):
    """One group that fails its first member with a ValueError and the rest, by raising, with
    a ZeroDivisionError: two failures of different types from one round, which a body that
    fails fast can't otherwise produce to order, since with one group at a time the first
    failure halts the round before the next starts (a group already running in a thread does
    finish, so two can fail there, but not deterministically)."""

    def __init__(self, runs: list[int]) -> None:
        super().__init__(int)
        self.runs = runs

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return "two ways"

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Any], plan: Plan) -> None:
        nodes[0].runs.append(1)
        plan.fail(nodes[0], ValueError())
        raise ZeroDivisionError


@pytest.mark.parametrize("names_both", [False, True])
def test_retry_asks_that_every_failure_be_named_not_just_one(repo: Git, names_both: bool) -> None:
    """Every failure must be an error `on` names, not just one of them: a plan resumes all of
    what it hasn't done rather than a chosen failure, so retrying on a partial match would run
    the unnamed failure's node again with the rest."""
    runs: list[int] = []
    on = (ValueError, ZeroDivisionError) if names_both else ValueError
    plan = Plan(repo)
    plan.add(Retry([FailsTwoWays(runs), FailsTwoWays(runs)], on=on, attempts=2))

    with pytest.raises(ExecutionException):
        plan.execute()

    assert len(runs) == (2 if names_both else 1)


def test_retry_gives_up_after_its_attempts(repo: Git) -> None:
    """`attempts` is the runs in all, so the body is asked that many times and no more."""
    failing = Broken("settle")  # fails every time
    plan = Plan(repo)
    plan.add(Retry([failing], on=ZeroDivisionError, attempts=3))

    with pytest.raises(ExecutionException):
        plan.execute()

    assert failing.asks == 3


def test_retry_raises_where_an_error_boundary_contains(repo: Git) -> None:
    """Retry runs the body again; containing a failure is ErrorBoundary's, so a caller that
    wants both says so, and the two compose."""
    plan = Plan(repo)
    boundary = plan.add(ErrorBoundary([Retry([Broken("settle")], on=ValueError)]))
    after = plan.add(Barrier())

    plan.execute()

    assert boundary.get().failed  # contained, so the plan went on
    assert after.done


def test_retry_doesnt_run_a_plan_error_again(repo: Git) -> None:
    """A PlanError is the caller's plan being wrong, not a failure a run might answer
    differently: running the body again can't fix it, so Retry doesn't, whatever `on` says.
    Counted, since an ExecutionException is itself a PlanError: what it raises says nothing
    about how many times it ran."""
    asked: list[int] = []

    def misuse() -> int:
        asked.append(1)
        raise PlanError("misused")

    plan = Plan(repo)
    plan.add(Retry([Map(misuse)], on=Exception, attempts=3))

    with pytest.raises(PlanError):
        plan.execute()

    assert asked == [1]  # asked once, not three times


@pytest.mark.parametrize("nested", [False, True])
def test_a_retry_and_a_boundary_reject_a_shared_body_node(repo: Git, nested: bool) -> None:
    """A body must be its own node's alone, Retry's as much as a boundary's: else running it
    again would run a node the plan around it holds too."""
    cells: dict[str, int] = {}
    shared = Put(cells, Value("shared"), Value(1))
    retry = Retry([shared], on=ValueError)
    plan = Plan(repo)
    plan.add(ErrorBoundary([shared]))
    plan.add(ErrorBoundary([retry]) if nested else retry)

    with pytest.raises(PlanError, match="exclusive"):
        plan.execute()
    assert not cells


def test_retry_describes_its_body_and_errors(repo: Git) -> None:
    plan = Plan(repo)
    plan.add(Retry([Barrier()], on=(ValueError, ZeroDivisionError)))

    assert "Retry [Barrier] on ValueError/ZeroDivisionError" in str(plan)


def test_retry_refuses_nothing_to_retry_on(repo: Git) -> None:
    """Errors to retry are required, by `on` or by a policy: there's no sound default, since
    retrying nothing makes the node pointless and retrying everything would run a write again
    that may have landed."""
    with pytest.raises(ValueError, match=r"`on`, or a `policy`$"):
        Retry([Barrier()])
    with pytest.raises(ValueError, match="attempts"):
        Retry([Barrier()], on=ValueError, attempts=0)
    with pytest.raises(ValueError, match="name an error"):
        Retry([Barrier()], on=())  # as pointless as no attempts, and as quiet


def test_a_dry_run_doesnt_run_a_retrys_body(repo: Git) -> None:
    """Retry is an Effect with no dry run of its own, as ErrorBoundary is, so a dry run skips
    it and says it would run, leaving its body untouched."""
    cells: dict[str, int] = {}
    plan = Plan(repo)
    retry = plan.add(Retry([Put(cells, Value("x"), Value(1))], on=ValueError))

    plan.execute(dry_run=True)

    assert cells == {}
    assert retry in plan.state().would_run


def test_backoff_policies_give_the_seconds_they_say() -> None:
    """Linear adds its seconds each time, exponential multiplies, and both stop at a maximum
    given one. The argument is the attempts made so far, so the first wait is attempt 1."""
    linear = linear_backoff(0.5)
    doubling = exponential_backoff(0.5)
    capped = exponential_backoff(0.5, maximum=1.5)

    assert [linear(n) for n in (1, 2, 3)] == [0.5, 1.0, 1.5]
    assert [doubling(n) for n in (1, 2, 3)] == [0.5, 1.0, 2.0]
    assert [capped(n) for n in (1, 2, 3)] == [0.5, 1.0, 1.5]
    with pytest.raises(ValueError, match="seconds"):
        linear_backoff(-1)
    with pytest.raises(ValueError, match="maximum"):
        exponential_backoff(2.0, maximum=1.0)
    with pytest.raises(ValueError, match="factor"):
        exponential_backoff(1.0, factor=0.5)


def test_a_retry_waits_between_attempts(repo: Git, monkeypatch: pytest.MonkeyPatch) -> None:
    """The plan sleeps what the policy asks, in the thread running the retry, and only
    between attempts: never after the last one, which it isn't going to follow."""
    slept: list[float] = []
    monkeypatch.setattr(git_client.plan.running.time, "sleep", slept.append)
    plan = Plan(repo)
    plan.add(Retry([Broken("settle")], on=ZeroDivisionError, attempts=3, wait=linear_backoff(2)))

    with pytest.raises(ExecutionException):
        plan.execute()

    assert slept == [2, 4]  # two waits for three attempts


def test_a_retry_without_a_wait_doesnt_sleep(repo: Git, monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(git_client.plan.running.time, "sleep", slept.append)
    plan = Plan(repo)
    plan.add(Retry([Broken("settle")], on=ZeroDivisionError, attempts=2))

    with pytest.raises(ExecutionException):
        plan.execute()

    assert slept == []


def test_a_policy_carries_the_three_and_is_shared(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One RetryPolicy settles the errors, the attempts and the wait, and two Retrys share it:
    what `on=` builds for a one-off, named and reused."""
    slept: list[float] = []
    monkeypatch.setattr(git_client.plan.running.time, "sleep", slept.append)
    policy = RetryPolicy(on=(ZeroDivisionError,), attempts=2, wait=linear_backoff(1))
    plan = Plan(repo)
    first, second = Broken("settle", once=True), Broken("settle", once=True)
    retries = [plan.add(Retry([node], policy=policy)) for node in (first, second)]

    plan.execute()

    assert [retry.get().failed for retry in retries] == [{}, {}]
    assert slept == [1, 1]  # each retried once
    assert (first.asks, second.asks) == (2, 2)


_PLANTED = RetryPolicy(on=ValueError)
"""A policy for the guard below to find, so that what it looks for is known to be findable."""


def _shipped_policies(found: object) -> list[str]:
    """What of `found` would be a retry policy the library ships: the object itself, a class
    of them, what a factory gives back, or one standing as a node's default — as a class
    attribute, an `__init__` default, or a dataclass field's, since each is a way to write it.

    It reads defaults and annotations without evaluating any, since the library imports many
    of the names its annotations use only under TYPE_CHECKING, which makes
    `inspect.signature` raise NameError (see docs/issues.md)."""
    if isinstance(found, RetryPolicy):
        return ["a policy"]
    if isinstance(found, type):
        if issubclass(found, RetryPolicy) and found is not RetryPolicy:
            return ["a policy class"]
        standing: list[object] = []
        annotated: list[str] = []
        # Cast only to give the checker a type for a class it knows nothing else about.
        of = cast("type[object]", found)
        for cls in cast("tuple[type[object], ...]", of.__mro__):
            standing += vars(cls).values()  # a class attribute
            start_up = vars(cls).get("__init__")
            standing += getattr(start_up, "__defaults__", None) or ()
            standing += (getattr(start_up, "__kwdefaults__", None) or {}).values()
        if dataclasses.is_dataclass(of):
            for field_ in dataclasses.fields(of):
                standing.append(field_.default)
                # A field built by a factory is read as what its annotation says, not by
                # calling the factory: running a library node's factory is no business of
                # this test's. The annotation is the class, a ForwardRef or a string, each of
                # which says the name. It is the only signal for such a field — a dataclass
                # deletes the class attribute and leaves its own sentinel as the default — so
                # an alias for the name (`Policy = RetryPolicy`) would hide one, which is the
                # price of not calling it.
                if field_.default_factory is not dataclasses.MISSING:
                    annotated.append(str(field_.type))
        if any(isinstance(default, RetryPolicy) for default in standing) or any(
            "RetryPolicy" in annotation for annotation in annotated
        ):
            return ["a node's default"]
        return []
    if callable(found):
        written = annotationlib.get_annotations(found, format=annotationlib.Format.STRING)
        return ["a factory"] if "RetryPolicy" in str(written.get("return", "")) else []
    return []


def test_the_library_ships_no_retry_policy_of_its_own() -> None:
    """Which errors are worth retrying is the caller's. The one case that would justify a
    library policy, lock contention, is answered below a plan: `Git.write_configs` retries a
    locked config write itself with its own backoff, and git waits `core.configLockTimeout`
    before that, so a plan retrying such a write would re-run a command that already retried.
    This fails if a policy is shipped, however it's spelled, without that reasoning changing."""

    def factory() -> RetryPolicy:
        return _PLANTED

    class Keyword(Barrier):
        def __init__(self, *, policy: RetryPolicy = _PLANTED) -> None:
            super().__init__()
            self.policy = policy

    class Attribute(Barrier):
        policy = _PLANTED

    @dataclasses.dataclass
    class Built:
        policy: RetryPolicy = dataclasses.field(default_factory=lambda: _PLANTED)

    class Narrower(RetryPolicy):
        pass

    # Each way of shipping one is found, so what the scan below reports is worth reporting.
    planted = [factory, Keyword, Attribute, Built, Narrower, _PLANTED]
    assert [_shipped_policies(found) for found in planted] == [
        ["a factory"],
        ["a node's default"],
        ["a node's default"],
        ["a node's default"],
        ["a policy class"],
        ["a policy"],
    ]

    shipped = {
        name: found
        for name in git_client.plan.__all__
        if (found := _shipped_policies(getattr(git_client.plan, name)))
    }

    assert shipped == {}


def test_a_retry_takes_the_errors_or_a_policy_but_not_both(repo: Git) -> None:
    policy = RetryPolicy(on=(ValueError,))
    with pytest.raises(ValueError, match="not both"):
        Retry([Barrier()], on=ValueError, policy=policy)
    with pytest.raises(ValueError, match=r"`on`, or a `policy`$"):
        Retry([Barrier()])
    with pytest.raises(ValueError, match="its own attempts"):
        Retry([Barrier()], policy=policy, attempts=3)
    with pytest.raises(ValueError, match="its own attempts"):
        Retry([Barrier()], policy=policy, wait=linear_backoff(1))
    with pytest.raises(ValueError, match="name an error"):
        RetryPolicy(on=())
    with pytest.raises(ValueError, match="attempts"):
        RetryPolicy(on=(ValueError,), attempts=0)
    # A bare class, the natural mistake beside `Retry(on=ValueError)`, is taken and kept as a
    # tuple: else `describe` would join a class and raise where the plan is printed.
    assert RetryPolicy(on=ValueError).errors == (ValueError,)
    with pytest.raises(TypeError, match="callable"):
        RetryPolicy(on=ValueError, wait=0.5)  # pyright: ignore[reportArgumentType]

    def always(seconds: float) -> Wait:
        return lambda _attempt: seconds

    for refused in (math.inf, math.nan):
        with pytest.raises(ValueError, match="no time to wait"):
            RetryPolicy(on=ValueError, wait=always(refused)).seconds_before(1)
    # The ceiling itself, so that changing it can't go unnoticed.
    assert RetryPolicy(on=ValueError, wait=always(LONGEST_WAIT)).seconds_before(1) == LONGEST_WAIT
    with pytest.raises(ValueError, match="longer than LONGEST_WAIT"):
        beyond = always(math.nextafter(LONGEST_WAIT, math.inf))
        RetryPolicy(on=ValueError, wait=beyond).seconds_before(1)
    with pytest.raises(TypeError, match="exception classes"):
        RetryPolicy(on=["ConfigLockedError"])  # pyright: ignore[reportArgumentType]
    # A plan reports Exceptions, so a policy naming anything else could never match.
    with pytest.raises(TypeError, match="takes Exceptions"):
        RetryPolicy(on=KeyboardInterrupt)  # pyright: ignore[reportArgumentType]
    assert RetryPolicy(on=ExceptionGroup).errors == (ExceptionGroup,)  # an Exception, so taken


def test_a_plan_runs_for_real_once(repo: Git) -> None:
    """A plan isn't a thing to run twice: it can't see what anyone else wrote between the two,
    and running it again would skip what the first run did as if nothing had changed since.
    A caller that wants a failure run again says so with a `Retry`, or builds a fresh plan."""
    plan = Plan(repo)
    plan.add(ConfigValue("example.name"))
    plan.execute()

    with pytest.raises(PlanError, match="has run"):
        plan.execute()


def test_a_dry_run_doesnt_use_up_the_real_one(repo: Git) -> None:
    """Dry runs don't count: a caller may dry-run a plan as often as it likes, add nodes
    between, and then run it for real once (see Plan.execute)."""
    cells: dict[str, int] = {}
    plan = Plan(repo)
    first = plan.add(Put(cells, Value("x"), Value(1)))

    plan.execute(dry_run=True)
    plan.add(Put(cells, Value("y"), Value(1)))
    plan.execute(dry_run=True)

    assert cells == {}
    assert plan.state().would_run == (first, plan.ops[1])

    plan.execute()

    assert list(cells) == ["x", "y"]


def test_a_run_that_failed_isnt_resumed(repo: Git) -> None:
    """The run that failed was the plan's one run: resuming it is what assumed nobody else had
    written the repository meanwhile, so the state it left is for the caller to act on."""
    plan = Plan(repo)
    plan.add(FailingWrite())
    left = plan.add(Barrier())

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.state.not_run == (left,)
    with pytest.raises(PlanError, match="has run"):
        plan.execute()
    assert not left.done  # still not run: nothing picked it up


def test_a_dry_run_after_a_real_one_is_refused_too(repo: Git) -> None:
    """One rule, not two: once a plan has run, it's done with, whatever kind of run follows."""
    plan = Plan(repo)
    plan.add(ConfigValue("example.name"))
    plan.execute()

    with pytest.raises(PlanError, match="has run"):
        plan.execute(dry_run=True)


def test_a_node_hung_under_a_claimed_one_is_refused_as_the_run_starts(repo: Git) -> None:
    """`add` stops its claim where the plan holds a node already (what was under it was
    claimed with it), which is what keeps building a plan linear. So a node hung under a
    claimed one afterwards isn't refused there: the run's own claim, which walks the whole
    order, is what catches it."""
    answered = ConfigValue("example.name")
    first = Plan(repo)
    first.add(answered)
    first.execute()

    second = Plan(repo)
    mine = second.add(Barrier())
    mine.after.append(answered)  # hung under a node the plan holds already
    taking = second.add(Barrier(after=[mine]))  # whose add stops at `mine`

    assert taking in second.ops  # the add went through: the walk stopped at `mine`
    with pytest.raises(PlanError, match="belongs to another plan"):
        second.execute()


def test_a_retried_boundary_runs_its_body_again(repo: Git) -> None:
    """A boundary's body plan is made afresh for each of the boundary's runs, so the body's
    nodes stay the enclosing plan's (`_body_plan`'s `_owner`): else the second run would
    refuse its own body as another plan's. A Retry around a boundary whose handler raises is
    what reaches that now, a caller's plan having only one run."""
    raising = [ZeroDivisionError]

    def notify(_error: Exception) -> None:
        if raising:
            raise raising.pop()

    body = Broken("settle", once=True)
    plan = Plan(repo)
    retried = plan.add(
        Retry([ErrorBoundary([body]).on_failure(notify)], on=ExceptionGroup, attempts=2)
    )

    plan.execute()

    assert body.asks == 2  # the body ran again, in a body plan made afresh
    assert isinstance(retried.get(), PlanState)
