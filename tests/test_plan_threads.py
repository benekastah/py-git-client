"""A round's independent groups in threads: when they overlap, and what an interrupt or a
failure among them leaves. Each test's outcome is decided by events, never by sleeps; a wait's
timeout only keeps a broken plan from hanging the suite."""

import threading
from collections.abc import Callable, Iterable, Sequence
from typing import Any, override

import pytest

import git_client.plan.cost
from git_client import Git
from git_client.plan import Effect, ExecutionException, Node, Plan, Resource, Value
from tests.plan_helpers import Cell, Put

WAIT = 30  # seconds: only a broken plan waits this long


class Step(Effect[str]):
    """A read of its own cell, each a group of its own that starts a process (as far as the
    plan knows), whose operation is `action`: its result, or what it raises."""

    irreversible = True

    def __init__(self, name: str, action: Callable[[], str] = lambda: "") -> None:
        super().__init__()
        self.name, self.action = name, action
        self.thread = 0

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return (Cell(self.name),)

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Any], plan: Plan) -> None:
        for node in nodes:
            node.thread = threading.get_ident()
            plan.set_result(node, node.action())

    @override
    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.name!r})"


class InProcessStep(Step):
    """A Step that starts no process: ten disk reads, worth more than a thread's start."""

    @override
    @classmethod
    def starts_process(cls, plan: Plan) -> bool:
        return False

    @override
    @classmethod
    def disk_reads(cls, nodes: Sequence[Node[object]], plan: Plan) -> int:
        return 10


def waits_for(event: threading.Event, then: Callable[[], str] = lambda: "") -> Callable[[], str]:
    def action() -> str:
        assert event.wait(WAIT), "never set: the groups didn't overlap"
        return then()

    return action


def test_groups_that_start_processes_overlap_in_threads(repo: Git) -> None:
    # Each waits for the other to start: run one after another, neither would finish.
    first_started, second_started = threading.Event(), threading.Event()

    def first() -> str:
        first_started.set()
        return waits_for(second_started, lambda: "first")()

    def second() -> str:
        second_started.set()
        return waits_for(first_started, lambda: "second")()

    plan = Plan(repo)
    one, two = plan.add(Step("a", first)), plan.add(Step("b", second))

    plan.execute()

    assert (one.get(), two.get()) == ("first", "second")
    assert threading.get_ident() not in (one.thread, two.thread)


def test_the_calling_thread_takes_the_groups_that_start_no_process(repo: Git) -> None:
    started = threading.Event()

    def in_process() -> str:
        return waits_for(started)()

    plan = Plan(repo)
    process = plan.add(Step("a", lambda: str(started.set())))
    local = plan.add(InProcessStep("b", in_process))

    plan.execute()

    assert local.thread == threading.get_ident() != process.thread


def test_a_round_that_starts_no_process_stays_in_the_calling_thread(repo: Git) -> None:
    plan = Plan(repo)
    steps = [plan.add(InProcessStep(name)) for name in "abc"]

    plan.execute()

    assert {step.thread for step in steps} == {threading.get_ident()}


def test_no_thread_where_it_would_cost_more_than_it_saves(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    system = git_client.plan.cost.system
    monkeypatch.setitem(git_client.plan.cost.thread_start_cost, system, 10**12)
    plan = Plan(repo)
    steps = [plan.add(Step(name)) for name in "ab"]

    plan.execute()

    assert {step.thread for step in steps} == {threading.get_ident()}


def test_costs_dont_depend_on_threads(repo: Git, monkeypatch: pytest.MonkeyPatch) -> None:
    def run() -> tuple[float, float]:
        plan = Plan(repo)
        for name in "abc":
            plan.add(Step(name))
            plan.add(InProcessStep(name.upper()))
        plan.execute()
        return plan.optimized_cost, plan.initial_cost

    threaded = run()
    system = git_client.plan.cost.system
    monkeypatch.setitem(git_client.plan.cost.thread_start_cost, system, 10**12)

    assert run() == threaded


def test_the_first_failure_is_the_earliest_in_program_order(repo: Git) -> None:
    # The later group fails first, the earlier one once it has.
    later_failed = threading.Event()

    def later_fails() -> str:
        later_failed.set()
        raise KeyError

    plan = Plan(repo)
    earlier = plan.add(Step("a", waits_for(later_failed, lambda: str(1 / 0))))
    later = plan.add(Step("b", later_fails))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is earlier
    assert isinstance(raised.value.__cause__, ZeroDivisionError)
    assert list(raised.value.state.failed) == [earlier, later]


class Stopped(Exception):
    """What a git the plan stopped raises (a GitError, in the library)."""


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
def test_an_interrupt_stops_the_rounds_threads_and_marks_them_interrupted(
    repo: Git, monkeypatch: pytest.MonkeyPatch, interrupt: type[BaseException]
) -> None:
    # Ctrl-C reaches the calling thread alone, as it runs its own group: the plan stops the
    # gits the other threads wait on, and their nodes are interrupted, not failed.
    started, stopped = threading.Event(), threading.Event()
    monkeypatch.setattr(repo, "stop_running", stopped.set)

    def stopped_git() -> str:
        started.set()
        assert stopped.wait(WAIT), "the plan never stopped the round's gits"
        raise Stopped

    def ctrl_c() -> str:
        assert started.wait(WAIT)
        raise interrupt

    cells: dict[str, int] = {}
    plan = Plan(repo)
    running = plan.add(Step("a", stopped_git))
    calling = plan.add(InProcessStep("b", ctrl_c))
    later = plan.add(Put(cells, Value("c"), Value(0), after=[running]))

    with pytest.raises(interrupt):
        plan.execute()

    state = plan.state()
    assert (state.ran, state.failed, state.not_run) == ((), {}, (later,))
    assert state.interrupted == (running, calling)
    assert state.irreversible == (running, calling)  # what its stopped git did is unknown
    running.action = calling.action = lambda: "again"
    plan.execute()  # a retry runs them again
    assert (running.get(), calling.get(), later.get()) == ("again", "again", 1)


def test_an_interrupt_in_a_thread_reaches_the_caller(repo: Git) -> None:
    def ctrl_c() -> str:
        raise KeyboardInterrupt

    plan = Plan(repo)
    interrupted = plan.add(Step("a", ctrl_c))
    fine = plan.add(Step("b", lambda: "b"))

    with pytest.raises(KeyboardInterrupt):
        plan.execute()

    state = plan.state()
    assert (state.ran, state.interrupted) == ((fine,), (interrupted,))
