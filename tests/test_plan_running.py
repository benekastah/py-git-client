import contextlib
import subprocess
import time
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

import git_client.client
import git_client.plan.running
from git_client import (
    ConfigSet,
    Git,
    GitTimeoutError,
    PerformanceRecorder,
    PushStatus,
)
from git_client.client import stop_together
from git_client.plan import (
    ConfigValue,
    ExecutionException,
    Map,
    Node,
    Plan,
    Push,
    TypedConfig,
    Value,
    WriteConfig,
)
from git_client.plan.config import TrackingRefs
from git_client.testing import GitCall, RepoTemplates
from tests.conftest import remotes_template
from tests.plan_helpers import (
    COST_PROFILES,
    ReadRef,
    SetConfig,
    StartingGit,
    asked_nothing,
    assert_cost_reduced,
    collecting,
    interleaved_pushes,
    interleaved_pushes_nodes,
    interrupted_plan,
    outcome,
    pushes,
    slow_pushes,
    use_profile,
)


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
    grace = 0.5
    monkeypatch.setattr(git_client.client, "_GRACE", grace)
    monkeypatch.setattr(git_client.client, "_ask_to_stop", asked_nothing)
    plan, git = interrupted_plan(remotes, monkeypatch)
    took: list[float] = []

    def timed(processes: Sequence[tuple[subprocess.Popen[bytes], bool]]) -> None:
        start = time.monotonic()
        try:
            stop_together(processes)
        finally:
            took.append(time.monotonic() - start)

    monkeypatch.setattr(git_client.plan.running, "stop_together", timed)

    with pytest.raises(KeyboardInterrupt):
        plan.execute()

    # Both pushes in one grace, and the kills: one at a time would take two.
    assert took[0] < 1.6 * grace
    assert all(process.poll() is not None for process in git.started)


def test_an_interrupted_rounds_nodes_have_no_known_outcome(
    remotes: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, _ = interrupted_plan(remotes, monkeypatch)

    with pytest.raises(KeyboardInterrupt):
        plan.execute()

    state = plan.state()
    pushed = tuple(node for node in plan.ops if isinstance(node, Push))
    assert (state.interrupted, state.not_run, state.irreversible) == (pushed, (), pushed)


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


def test_a_performance_recorder_sees_each_plan_process_start_and_end(remotes: Git) -> None:
    recorder = PerformanceRecorder()
    plan = Plan(Git(remotes.directory, performance=recorder))
    plan.add(Push("origin", "a"))
    plan.add(Push("mirror", "b"))

    plan.execute()

    processes = [event for event in recorder.events if "push" in event.args]
    assert len(processes) == 2
    assert all(event.end is not None and not event.persistent for event in processes)


def test_a_plan_process_collected_after_a_slower_one_ends_when_it_exits(remotes: Git) -> None:
    # The quick push to mirror is collected after the slow one to origin, but its exit is
    # recorded when it exits.
    hook = Path(remotes.directory) / ".git" / "hooks" / "pre-push"
    hook.write_text('#!/bin/sh\ncase "$1" in origin) sleep 0.5;; esac\n', encoding="utf-8")
    hook.chmod(0o755)
    recorder = PerformanceRecorder()
    plan = Plan(Git(remotes.directory, performance=recorder))
    plan.add(ConfigValue("x.y"))  # its read tells the plan the pushes may run together
    plan.add(Push("origin", "a"))
    plan.add(Push("mirror", "b"))

    plan.execute()

    ends = {
        remote: event.end
        for event in recorder.events
        for remote in ("origin", "mirror")
        if remote in event.args and event.end is not None
    }
    assert ends["mirror"] < ends["origin"] - 0.25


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


def a_read_of_a_tracking_ref_after_a_push(git: Git, reorder: bool, setup: str) -> list[str]:
    """What each node of a plan that pushes, then reads a remote-tracking ref, became."""
    for branch in "cdexyz":
        git.run("branch", "-f", branch, "HEAD")
    plan = Plan(git, reorder=reorder)
    nodes: list[Node[object]] = []
    if setup == "a config write forgets":
        nodes += interleaved_pushes_nodes()  # reads the refspecs, when reordering
        nodes.append(
            WriteConfig(ConfigSet("remote.mirror.fetch", "+refs/heads/*:refs/remotes/origin/*"))
        )
        nodes.append(Push("mirror", "z"))
        nodes.append(ReadRef("refs/remotes/origin/z"))
    elif setup == "a push by URL":  # a push by the remote's URL updates its tracking refs
        nodes.append(ConfigValue("x.y"))  # tells the plan the remotes' refspecs
        nodes.append(Push("../origin.git", "c"))
        nodes.append(ReadRef("refs/remotes/origin/c"))
    else:  # as does one by a URL that url.<base>.insteadOf rewrites to it
        parent = Path(git.directory).parent.as_posix()
        git.run("config", "remote.origin.url", "x:origin.git")
        git.run("config", f"url.{parent}/.insteadOf", "x:")
        nodes.append(ConfigValue("x.y"))
        nodes.append(Push(f"{parent}/origin.git", "c"))
        nodes.append(ReadRef("refs/remotes/origin/c"))
    for node in nodes:
        plan.add(node)
    with contextlib.suppress(ExecutionException):
        plan.execute()
    return [outcome(node, nodes) for node in nodes]


@pytest.mark.parametrize(
    "setup", ["a config write forgets", "a push by URL", "a push by a rewritten URL"]
)
def test_a_read_of_a_tracking_ref_isnt_hoisted_past_a_push_that_may_write_it(
    repo_templates: RepoTemplates, tmp_path: Path, setup: str
) -> None:
    def copy(name: str) -> Git:
        return Git(repo_templates.copy("plan-remotes", tmp_path / name) / "repo")

    repo_templates.build("plan-remotes", remotes_template)
    reordered = a_read_of_a_tracking_ref_after_a_push(copy("reordered"), True, setup)
    in_order = a_read_of_a_tracking_ref_after_a_push(copy("in-order"), False, setup)

    assert reordered == in_order


def test_a_failed_read_of_the_remotes_refspecs_leaves_the_pushes_in_turn(
    remotes: Git, git_calls: list[GitCall], monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(cls: type[TrackingRefs], nodes: Sequence[TrackingRefs], plan: Plan) -> None:
        raise OSError("no config")

    monkeypatch.setattr(TrackingRefs, "execute_group", classmethod(failing))
    git_calls.clear()

    interleaved_pushes(remotes).execute()  # an optional read: its failure only costs order

    assert len(pushes(git_calls)) == 5
