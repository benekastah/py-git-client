"""A round's independent groups in threads: when they overlap, and what an interrupt or a
failure among them leaves. Each test's outcome is decided by events, never by sleeps; a wait's
timeout only keeps a broken plan from hanging the suite."""

import sys
import threading
from collections.abc import Callable, Hashable, Iterable, Sequence
from typing import Any, ClassVar, override

import pytest

import git_client.plan.cost
import git_client.plan.running
from git_client import Git
from git_client.plan import ExecutionException, Node, Plan, Value
from git_client.plan.nodes import Effect
from git_client.plan.resources import BranchConfig, Resource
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
    assert one.thread == threading.get_ident() != two.thread  # the first in the caller's


def test_the_calling_thread_takes_one_process_and_those_that_start_none(repo: Git) -> None:
    started = threading.Event()

    def in_process() -> str:
        return waits_for(started)()

    plan = Plan(repo)
    first = plan.add(Step("a"))
    process = plan.add(Step("b", lambda: str(started.set())))
    local = plan.add(InProcessStep("c", in_process))

    plan.execute()

    assert first.thread == local.thread == threading.get_ident() != process.thread


def test_one_group_that_starts_a_process_stays_in_the_calling_thread(repo: Git) -> None:
    plan = Plan(repo)
    steps = [plan.add(Step("a")), plan.add(InProcessStep("b"))]

    plan.execute()

    assert {step.thread for step in steps} == {threading.get_ident()}


def test_a_round_that_starts_no_process_stays_in_the_calling_thread(repo: Git) -> None:
    plan = Plan(repo)
    steps = [plan.add(InProcessStep(name)) for name in "abc"]

    plan.execute()

    assert {step.thread for step in steps} == {threading.get_ident()}


class ConfigStep(Step):
    """A Step that writes a branch's section of the config (as `git branch` does)."""

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return (BranchConfig(self.name),)


class CellWrite(Step):
    """A Step that writes its own cell."""

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return (Cell(self.name),)


def overlapping(plan: Plan, steps: list[Step]) -> dict[str, set[str]]:
    """Add the steps to the plan and run it: of each, by name, the others running as it
    started. Each waits a little for the next (the first, for the last) to start, so taking
    turns, the first waits in vain, and the next finds it started."""
    names = [step.name for step in steps]
    started = {name: threading.Event() for name in names}
    lock = threading.Lock()
    running: set[str] = set()
    found: dict[str, set[str]] = {}

    def action(name: str, other: str) -> Callable[[], str]:
        def run() -> str:
            with lock:
                found[name] = set(running)
                running.add(name)
            started[name].set()
            started[other].wait(0.5)
            with lock:
                running.remove(name)
            return name

        return run

    for step, other in zip(steps, names[1:] + names[:1], strict=True):
        step.action = action(step.name, other)
        plan.add(step)
    plan.execute()
    return found


def test_groups_that_write_the_config_take_turns(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two branches' sections are one file, which git before 2.56 fails to write at once
    # while another git has it locked. Threads for them, beside a write of something else,
    # which only one of them overlaps (where a git can read the config while another
    # writes it).
    monkeypatch.setitem(git_client.plan.cost.thread_start_cost, git_client.plan.cost.system, 0)
    monkeypatch.setattr(git_client.plan.running, "_WRITING_CONFIG_STOPS_READS", False)
    writes = [ConfigStep("b"), ConfigStep("c")]

    found = overlapping(Plan(repo), [*writes, CellWrite("d")])

    assert "c" not in found["b"] and "b" not in found["c"]
    assert any(node.thread != threading.get_ident() for node in writes)  # threads still


def test_groups_that_all_write_the_config_start_no_threads(repo: Git) -> None:
    # Taking turns, they'd run one after another anyway: a thread would buy nothing.
    plan = Plan(repo)
    writes = [plan.add(ConfigStep(name)) for name in "abc"]

    plan.execute()

    assert {node.thread for node in writes} == {threading.get_ident()}


def test_where_a_git_cant_read_the_config_while_its_written_its_writers_run_alone(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As on Windows: every git reads the config as it starts, so every group of the round
    # takes turns with the writer, and a thread would buy nothing.
    monkeypatch.setitem(git_client.plan.cost.thread_start_cost, git_client.plan.cost.system, 0)
    monkeypatch.setattr(git_client.plan.running, "_WRITING_CONFIG_STOPS_READS", True)
    plan = Plan(repo)
    nodes = [plan.add(ConfigStep("b")), plan.add(CellWrite("d")), plan.add(Step("e"))]

    plan.execute()

    assert {node.thread for node in nodes} == {threading.get_ident()}


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="Windows' own: elsewhere a git reads the config while another replaces it",
)
def test_on_windows_a_config_writer_overlaps_no_other_git(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(git_client.plan.cost.thread_start_cost, git_client.plan.cost.system, 0)

    found = overlapping(Plan(repo), [ConfigStep("b"), CellWrite("d")])

    assert found == {"b": set(), "d": set()}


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


class BatchedWrite(CellWrite):
    """A CellWrite that runs in one group with the others of its class."""

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return "batched"


@pytest.mark.parametrize("why", ["config", "cost"])
def test_groups_that_take_turns_run_up_to_the_first_failure_in_program_order(
    repo: Git, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    # The round's groups run one after another in the calling thread: on Windows, beside a
    # config writer; anywhere, where threads would cost more than they save. The batch runs
    # first and fails at its later node: the group of a node before it still runs, as
    # program order runs it, and the group after it doesn't, as in threads or not.
    if why == "config":
        monkeypatch.setitem(git_client.plan.cost.thread_start_cost, git_client.plan.cost.system, 0)
        monkeypatch.setattr(git_client.plan.running, "_WRITING_CONFIG_STOPS_READS", True)
    else:
        system = git_client.plan.cost.system
        monkeypatch.setitem(git_client.plan.cost.thread_start_cost, system, 10**12)
        monkeypatch.setattr(git_client.plan.running, "_WRITING_CONFIG_STOPS_READS", False)
    plan = Plan(repo)
    first = plan.add(BatchedWrite("a", lambda: "a"))
    before = plan.add(ConfigStep("b", lambda: "b"))
    failing = plan.add(BatchedWrite("c", lambda: str(1 / 0)))
    after = plan.add(CellWrite("d", lambda: "d"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is failing
    state = plan.state()
    assert (state.ran, list(state.failed), state.not_run) == ((first, before), [failing], (after,))
    assert {node.thread for node in (first, before)} == {threading.get_ident()}


class ReadStep(Step):
    """A Step that's a read (`pure`): its failure fails it alone."""

    pure = True


@pytest.mark.parametrize("threads", [False, True])
def test_a_failed_read_keeps_no_later_group_of_its_round_from_running(
    repo: Git, monkeypatch: pytest.MonkeyPatch, threads: bool
) -> None:
    if not threads:
        system = git_client.plan.cost.system
        monkeypatch.setitem(git_client.plan.cost.thread_start_cost, system, 10**12)
    plan = Plan(repo)
    failing = plan.add(ReadStep("a", lambda: str(1 / 0)))
    later = plan.add(ReadStep("b", lambda: "b"))
    write = plan.add(CellWrite("c", lambda: "c"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is failing
    state = plan.state()
    assert (state.ran, list(state.failed), state.not_run) == ((later, write), [failing], ())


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
    calling = plan.add(Step("a", ctrl_c))
    running = plan.add(Step("b", stopped_git))
    later = plan.add(Put(cells, Value("c"), Value(0), after=[running]))

    with pytest.raises(interrupt):
        plan.execute()

    state = plan.state()
    assert (state.ran, state.failed, state.not_run) == ((), {}, (later,))
    assert state.interrupted == (calling, running)
    assert state.irreversible == (calling, running)  # what its stopped git did is unknown
    running.action = calling.action = lambda: "again"
    plan.execute()  # a retry runs them again
    assert (running.get(), calling.get(), later.get()) == ("again", "again", 1)


def test_an_interrupt_in_a_thread_reaches_the_caller(repo: Git) -> None:
    def ctrl_c() -> str:
        raise KeyboardInterrupt

    plan = Plan(repo)
    fine = plan.add(Step("a", lambda: "a"))  # in the calling thread
    interrupted = plan.add(Step("b", ctrl_c))

    with pytest.raises(KeyboardInterrupt):
        plan.execute()

    state = plan.state()
    assert (state.ran, state.interrupted) == ((fine,), (interrupted,))


class Bug(BaseException):
    """Not an interrupt: a bug's."""


def test_a_bug_in_a_thread_reaches_the_caller_and_interrupts_nothing(repo: Git) -> None:
    def bug() -> str:
        raise Bug

    plan = Plan(repo)
    fine = plan.add(Step("a", lambda: "a"))
    buggy = plan.add(Step("b", bug))

    with pytest.raises(Bug):
        plan.execute()

    state = plan.state()
    assert (state.ran, state.interrupted, state.not_run) == ((fine,), (), (buggy,))


class Batch(Step):
    """Steps that run as one group, which (as one git per node would) fails a node whose git
    raises Stopped and goes on with the next, unless the plan is aborting."""

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return "batch"

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Any], plan: Plan) -> None:
        for node in nodes:
            if plan.aborting:
                return
            try:
                plan.set_result(node, node.action())
            except Stopped as error:
                plan.fail(node, error)


def test_a_group_that_goes_on_after_a_stopped_git_starts_no_more_once_aborting(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, stopped = threading.Event(), threading.Event()
    monkeypatch.setattr(repo, "stop_running", stopped.set)
    gits: list[str] = []

    def git(name: str) -> Callable[[], str]:
        def run() -> str:
            gits.append(name)
            if name == "b":
                started.set()
                assert stopped.wait(WAIT)
                raise Stopped
            return name

        return run

    def ctrl_c() -> str:
        assert started.wait(WAIT)
        raise KeyboardInterrupt

    plan = Plan(repo)
    plan.add(Step("z", ctrl_c))
    done, stopped_node, never = (plan.add(Batch(name, git(name))) for name in "abc")

    with pytest.raises(KeyboardInterrupt):
        plan.execute()

    assert gits == ["a", "b"]
    state = plan.state()
    assert done in state.ran  # given its outcome before the interrupt: kept
    assert {stopped_node, never} <= set(state.interrupted)


def test_the_plan_stops_gits_until_its_threads_finish(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = threading.Event()
    stops = [threading.Event(), threading.Event()]
    calls: list[int] = []

    def stop_running() -> None:
        stops[min(len(calls), 1)].set()
        calls.append(1)

    monkeypatch.setattr(repo, "stop_running", stop_running)

    def two_gits() -> str:  # a second git, after the first is stopped
        started.set()
        for stop in stops:
            assert stop.wait(WAIT)
        raise Stopped

    def ctrl_c() -> str:
        assert started.wait(WAIT)
        raise KeyboardInterrupt

    plan = Plan(repo)
    plan.add(Step("a", ctrl_c))
    running = plan.add(Step("b", two_gits))

    with pytest.raises(KeyboardInterrupt):
        plan.execute()

    assert len(calls) >= 2
    assert running in plan.state().interrupted


def test_a_second_ctrl_c_abandons_the_threads_whose_late_results_are_dropped(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A group in pure Python can't be stopped: Ctrl-C again leaves it running, and what it
    # gives afterwards is dropped, its nodes left interrupted.
    started = [threading.Event(), threading.Event()]
    release = threading.Event()

    def second_ctrl_c() -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(repo, "stop_running", second_ctrl_c)

    def ctrl_c() -> str:
        assert all(event.wait(WAIT) for event in started)
        raise KeyboardInterrupt

    def pure_python(index: int, then: Callable[[], str]) -> Callable[[], str]:
        def run() -> str:
            started[index].set()
            assert release.wait(WAIT)
            return then()

        return run

    def stopped() -> str:
        raise Stopped

    plan = Plan(repo)
    plan.add(Step("a", ctrl_c))
    given = plan.add(Step("b", pure_python(0, lambda: "late")))  # a late result
    failed = plan.add(Batch("c", pure_python(1, stopped)))  # a late failure

    with pytest.raises(KeyboardInterrupt):
        plan.execute()
    release.set()
    for thread in threading.enumerate():
        if thread.name == "git_client.plan":
            thread.join(WAIT)

    state = plan.state()
    assert [(node.done, node.error) for node in (given, failed)] == [(False, None)] * 2
    assert {given, failed} <= set(state.interrupted)


class DeferredThread:
    """A thread that starts only when the test says so (`go`)."""

    made: ClassVar[list[DeferredThread]] = []

    def __init__(self, target: Callable[..., None], args: tuple[Any, ...], **_: object) -> None:
        self.target, self.args = target, args
        DeferredThread.made.append(self)

    def start(self) -> None:
        pass

    def is_alive(self) -> bool:
        return False

    def join(self, timeout: float | None = None) -> None:
        pass

    def go(self) -> None:
        self.target(*self.args)


def test_a_group_whose_thread_starts_after_the_interrupt_doesnt_run(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(DeferredThread, "made", [])
    monkeypatch.setattr(git_client.plan.running, "Thread", DeferredThread)

    def ctrl_c() -> str:
        raise KeyboardInterrupt

    plan = Plan(repo)
    interrupted = plan.add(Step("a", ctrl_c))
    late = plan.add(Step("b", lambda: "b"))

    with pytest.raises(KeyboardInterrupt):
        plan.execute()
    [thread] = DeferredThread.made
    thread.go()

    state = plan.state()
    assert (state.interrupted, state.not_run) == ((interrupted,), (late,))
    assert late.thread == 0  # it never ran


def test_an_abandoned_group_sees_aborting_after_the_plan_runs_again(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Its thread may go on to start a git: it must still be told to give up, though the
    # plan has moved on, and what it gives is dropped.
    started, release = threading.Event(), threading.Event()
    seen: list[bool] = []
    plan = Plan(repo)

    def second_ctrl_c() -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(repo, "stop_running", second_ctrl_c)

    def ctrl_c() -> str:
        assert started.wait(WAIT)
        raise KeyboardInterrupt

    def pure_python() -> str:
        if not started.is_set():  # its first run, abandoned; the retry's returns at once
            started.set()
            assert release.wait(WAIT)
            seen.append(plan.aborting)
            return "late"
        return "again"

    first = plan.add(Step("a", ctrl_c))
    abandoned = plan.add(Step("b", pure_python))
    with pytest.raises(KeyboardInterrupt):
        plan.execute()
    first.action = lambda: "a"
    monkeypatch.undo()

    plan.execute()  # runs both again, the abandoned thread still waiting
    release.set()
    for thread in threading.enumerate():
        if thread.name == "git_client.plan":
            thread.join(WAIT)

    assert seen == [True]
    assert (plan.aborting, abandoned.get()) == (False, "again")


class Priced(Step):
    """A Step whose group weighs `price`."""

    price: ClassVar[int] = 0

    @override
    @classmethod
    def group_cost(cls, nodes: Sequence[Node[object]], plan: Plan) -> float:
        return cls.price


class Cheap(Priced):
    price = 1_000


class Huge(Priced):
    price = 10**9


def test_no_thread_where_little_overlaps_the_calling_threads_work(repo: Git) -> None:
    # The worker's group weighs much, but overlaps only the calling thread's cheap one.
    plan = Plan(repo)
    steps = [plan.add(Cheap("a")), plan.add(Huge("b"))]

    plan.execute()

    assert {step.thread for step in steps} == {threading.get_ident()}


def test_no_thread_where_the_calling_threads_work_is_the_longest_part(repo: Git) -> None:
    # The threads' cheap groups would overlap the calling thread's huge one: but the round
    # takes as long as that, and they save less than starting them costs.
    plan = Plan(repo)
    steps = [plan.add(Huge("a")), plan.add(Cheap("b")), plan.add(Cheap("c"))]

    plan.execute()

    assert {step.thread for step in steps} == {threading.get_ident()}


def test_ctrl_c_again_before_the_plan_notes_the_running_groups(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The second Ctrl-C arrives as the plan lists the nodes the first left without an
    # outcome: the started groups' are interrupted all the same, and their thread abandoned.
    started, release = threading.Event(), threading.Event()
    armed: list[bool] = []
    real = git_client.plan.running._without_outcome  # pyright: ignore[reportPrivateUsage]

    def without_outcome(group: list[Node[object]]) -> list[Node[object]]:
        if armed and threading.current_thread() is threading.main_thread():
            armed.clear()
            raise KeyboardInterrupt
        return real(group)

    monkeypatch.setattr(git_client.plan.running, "_without_outcome", without_outcome)

    def ctrl_c() -> str:
        assert started.wait(WAIT)
        armed.append(True)
        raise KeyboardInterrupt

    def pure_python() -> str:
        started.set()
        assert release.wait(WAIT)
        return "late"

    plan = Plan(repo)
    plan.add(Step("a", ctrl_c))
    running = plan.add(Step("b", pure_python))

    with pytest.raises(KeyboardInterrupt):
        plan.execute()
    release.set()
    for thread in threading.enumerate():
        if thread.name == "git_client.plan":
            thread.join(WAIT)

    assert not armed  # the second Ctrl-C came where meant
    assert (running.done, running.error) == (False, None)
    assert running in plan.state().interrupted
