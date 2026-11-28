# So the checks fail if a type error a test expects (an ignore below) goes away:
# pyright: reportUnnecessaryTypeIgnoreComment=true
import graphlib
from collections.abc import Callable, Sequence
from typing import Any, assert_type, override

import pytest

from git_client import (
    ConfigSet,
    Git,
    PushStatus,
)
from git_client.plan import (
    ConfigValue,
    ExecutionException,
    Map,
    Node,
    NotExecuted,
    Plan,
    PlanError,
    Push,
    Value,
    WriteConfig,
    lift,
)
from git_client.testing import GitCall
from tests.plan_helpers import (
    PUSH,
    Broken,
    FailingWrite,
    SetConfig,
    Undeclared,
    fail,
    pushes,
    refusing_pushes,
    remote_tip,
)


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


def test_the_first_failure_halts_the_plan(remotes: Git, git_calls: list[GitCall]) -> None:
    # The failing Map and the read are in the first round: the Map fails as it starts, so
    # the read, after it, doesn't start, as in program order; nor does anything later.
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
    assert (state.ran, state.not_run) == ((), (read, pushed, later))
    assert dict(state.failed) == {failing: raised.value.__cause__}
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
    assert raised.value.state.not_run == (fine,)  # after it, so it halts first


@pytest.mark.parametrize("hook", ["batch_key", "reads", "writes"])
def test_asking_the_state_changes_nothing(repo: Git, hook: str) -> None:
    plan = Plan(repo)
    broken = plan.add(Broken(hook))
    plan.add(Map(str, Value(1)))

    first, second = plan.state(), plan.state()

    assert first == second
    assert broken in first.not_run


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


def test_a_group_failing_as_it_starts_starts_no_later_group_of_its_round(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    remotes.run("branch", "c")
    git_calls.clear()
    plan = Plan(remotes)
    failing = plan.add(FailingWrite())
    pushed = plan.add(Push("origin", "c"))  # same round: nothing between them

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is failing
    assert raised.value.state.not_run == (pushed,)
    assert pushes(git_calls) == []


@pytest.mark.parametrize("hook", ["batch_key", "reads", "writes"])
def test_a_node_whose_question_fails_runs_nothing_after_it(
    remotes: Git, git_calls: list[GitCall], hook: str
) -> None:
    remotes.run("branch", "c")
    git_calls.clear()
    plan = Plan(remotes)
    broken = plan.add(Broken(hook))
    pushed = plan.add(Push("mirror", "c"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is broken
    assert raised.value.state.not_run == (pushed,)
    assert pushes(git_calls) == []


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
    twice = plan.add(SetTwice(int, Value("3")))
    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert node.get() == 1
    assert raised.value.node is twice
    assert isinstance(raised.value.__cause__, PlanError)
    assert "outcome already" in str(raised.value.__cause__)
