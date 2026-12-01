"""A plan's nodes whose git takes the tool's terminal (`inherit_output`): each a group of its
own, run in the calling thread with nothing beside it, giving what its typed function gives."""

import itertools
import os
import select
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Hashable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, override

import pytest

import git_client.client
import git_client.plan.running
from git_client import (
    ConfigSet,
    CreateBranch,
    CurrentBranch,
    Git,
    Head,
    Parent,
    PushStatus,
    RefUpdate,
    Rev,
    Signature,
    add,
    branch,
    commit,
    rebase,
    reset,
    rev_parse,
    switch,
    symbolic_ref,
    tag,
    update_ref,
)
from git_client.plan import (
    CherryPick,
    Commit,
    ExecutionException,
    Fetch,
    Plan,
    Push,
    Rebase,
    Reset,
    Switch,
    WriteConfig,
)
from git_client.plan.nodes import Effect
from git_client.plan.resources import BranchConfig, Resource
from tests.plan_helpers import Cell

WHO = Signature("Plan Tester", "plan@example.com", datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC))


@dataclass(frozen=True)
class Started:
    """A git process: its arguments, the thread that ran it, and when it ran."""

    args: list[str]
    thread: int
    start: float
    end: float


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[Started]:
    """Each git process a client starts during the test, with its thread and interval."""
    found: list[Started] = []
    start_process = git_client.client.start_process

    def recording(git: Any, args: Sequence[Any], *rest: Any, **kwargs: Any) -> Any:
        start = time.monotonic()
        try:
            return start_process(git, args, *rest, **kwargs)
        finally:
            names = [os.fsdecode(arg) for arg in args]
            found.append(Started(names, threading.get_ident(), start, time.monotonic()))

    monkeypatch.setattr(git_client.client, "start_process", recording)
    return found


def command(args: list[str]) -> str:
    """The git command of a process's arguments (after any `-c`s and options)."""
    while args[0] == "-c" or args[0].startswith("--"):
        args = args[2:] if args[0] == "-c" else args[1:]
    return args[0]


def overlap(intervals: Iterable[tuple[float, float]]) -> bool:
    ordered = sorted(intervals)
    return any(later[0] < earlier[1] for earlier, later in itertools.pairwise(ordered))


class Step(Effect[str]):
    """A write of its own cell that starts a process (as far as the plan knows), recording
    its thread and when it ran; `batch_key` None, so steps share a group where they may."""

    def __init__(
        self, name: str, *, inherit_output: bool = False, action: Callable[[], str] = str
    ) -> None:
        super().__init__()
        self.name, self.action = name, action
        self.inherit_output = inherit_output
        self.thread = self.group = 0
        self.interval = (0.0, 0.0)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return None

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return (Cell(self.name),)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Any], plan: Plan) -> None:
        for node in nodes:
            start = time.monotonic()
            node.thread = threading.get_ident()
            result = node.action()
            time.sleep(0.01)  # long enough that threads would overlap
            node.interval = (start, time.monotonic())
            node.group = len(nodes)
            plan.set_result(node, result)

    @override
    def describe(self) -> str:
        return f"Step {self.name}"

    @override
    def __repr__(self) -> str:
        return f"Step({self.name!r})"


class ConfigStep(Step):
    """A Step that writes a branch's section of the config."""

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return (BranchConfig(self.name),)


def test_a_round_with_a_node_that_shows_output_runs_in_the_calling_thread_alone(
    repo: Git,
) -> None:
    plan = Plan(repo)
    steps = [
        plan.add(Step("a")),
        plan.add(Step("b", inherit_output=True)),
        plan.add(Step("c")),
        plan.add(Step("d")),
    ]
    assert "Parallel" not in str(plan)
    assert "  Step b (output shown)" in str(plan).splitlines()

    plan.execute()

    assert {step.thread for step in steps} == {threading.get_ident()}
    assert not overlap(step.interval for step in steps)
    # Never batched: the others share their group, the one that shows output is its own.
    assert [step.group for step in steps] == [3, 1, 3, 3]
    assert "  Step b (output shown): ok" in str(plan).splitlines()


def test_two_nodes_that_show_output_are_two_groups(repo: Git) -> None:
    plan = Plan(repo)
    steps = [plan.add(Step(name, inherit_output=True)) for name in "ab"]

    plan.execute()

    assert [step.group for step in steps] == [1, 1]
    assert {step.thread for step in steps} == {threading.get_ident()}


@pytest.mark.parametrize("config_stops_reads", [True, False])
def test_config_writers_beside_a_node_that_shows_output_run_in_the_calling_thread(
    repo: Git, monkeypatch: pytest.MonkeyPatch, config_stops_reads: bool
) -> None:
    # The groups that write the config take turns, by a lock (every group of the round on
    # Windows): all in the calling thread, that lock never waits.
    monkeypatch.setattr(git_client.plan.running, "_WRITING_CONFIG_STOPS_READS", config_stops_reads)
    plan = Plan(repo)
    steps = [
        plan.add(ConfigStep("a")),
        plan.add(Step("b", inherit_output=True)),
        plan.add(ConfigStep("c")),
        plan.add(Step("d")),
    ]

    plan.execute()

    assert all(step.done for step in steps)
    assert {step.thread for step in steps} == {threading.get_ident()}


def test_ctrl_c_as_it_shows_output_interrupts_it_and_stops_nothing_else(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ctrl-C reached its git from the terminal, and the calling thread, where its typed
    # function stops it: the plan has no thread's git to stop, and signals none.
    stops: list[None] = []
    monkeypatch.setattr(repo, "stop_running", lambda: stops.append(None))

    def ctrl_c() -> str:
        raise KeyboardInterrupt

    plan = Plan(repo)
    shown = plan.add(Step("a", inherit_output=True, action=ctrl_c))
    later = plan.add(Step("b"))

    with pytest.raises(KeyboardInterrupt):
        plan.execute()

    state = plan.state()
    assert (state.interrupted, state.not_run, stops) == ((shown,), (later,), [])


# Real git


def tip(git: Git, name: Rev) -> str:
    [found] = rev_parse(git, name)
    assert found is not None
    return found


def test_fetches_that_show_output_run_alone_and_show_gits(
    remotes: Git, started: list[Started], capfd: pytest.CaptureFixture[str]
) -> None:
    root = Path(remotes.directory).parent
    for remote in ("origin", "mirror"):
        branch(Git(root / f"{remote}.git"), create=CreateBranch("new", "a"))
    capfd.readouterr()
    plan = Plan(remotes)
    fetches = [plan.add(Fetch(remote, inherit_output=True)) for remote in ("origin", "mirror")]
    assert "Batch" not in str(plan)

    plan.execute()

    assert [fetch.get() for fetch in fetches] == [None, None]
    assert tip(remotes, "origin/new") == tip(remotes, "mirror/new") == tip(remotes, "main")
    fetched = [each for each in started if command(each.args) == "fetch"]
    assert [each.args[-1] for each in fetched] == ["origin", "mirror"]  # no --multiple
    assert {each.thread for each in fetched} == {threading.get_ident()}
    err = capfd.readouterr().err  # git's summary, for the user
    assert "origin/new" in err
    assert "mirror/new" in err


def pre_push_hook(git: Git) -> None:
    """A pre-push hook that prints, to its stderr, each ref line git gives it on stdin."""
    path = Path(git.directory) / ".git" / "hooks" / "pre-push"
    script = 'while read local sha remote rsha; do echo "pre-push $remote" >&2; done\n'
    path.write_text(f"#!/bin/sh\n{script}echo pre-push done >&2\n", encoding="utf-8")
    path.chmod(0o755)


def test_pushes_that_show_output_are_a_push_each_whose_hook_sees_its_ref_alone(
    remotes: Git, started: list[Started], capfd: pytest.CaptureFixture[str]
) -> None:
    commit(remotes, "third", allow_empty=True)
    update_ref(remotes, [RefUpdate(f"refs/heads/{name}", "main") for name in "ab"])
    pre_push_hook(remotes)
    capfd.readouterr()
    plan = Plan(remotes)
    shown = [plan.add(Push("origin", name, inherit_output=True)) for name in ("a", "b")]
    captured = plan.add(Push("mirror", "a"))
    plan.add(Push("mirror", "b", inherit_output=True))

    plan.execute()

    statuses = [[r.status for d in p.get().destinations for r in d.refs] for p in shown]
    assert statuses == [[PushStatus.FAST_FORWARD], [PushStatus.FAST_FORWARD]]
    assert [r.status for d in captured.get().destinations for r in d.refs] == [
        PushStatus.FAST_FORWARD
    ]
    pushed = [each for each in started if command(each.args) == "push"]
    assert len(pushed) == 4
    assert {each.thread for each in pushed} == {threading.get_ident()}
    assert not overlap((each.start, each.end) for each in started)
    err = capfd.readouterr().err  # the hooks the shown pushes ran, each with its own ref
    # The shown pushes' hooks, each with its own ref; the captured push's isn't shown.
    hooks = [f"pre-push refs/heads/{name}\npre-push done\n" for name in ("a", "b", "b")]
    assert err == "".join(hooks)


def run_writes(git: Git, *, planned: bool) -> list[object]:
    """Switch, commit, reset, rebase and switch back, each showing git's output: through a
    plan, or the typed functions; what each gave."""
    if not planned:
        return [
            switch(git, create=CreateBranch("topic", Head()), inherit_output=True),
            commit(git, "one", allow_empty=True, author=WHO, committer=WHO, inherit_output=True),
            reset(git, "HEAD", mode="hard", inherit_output=True),
            rebase(git, "a", CurrentBranch(), committer=WHO, inherit_output=True),
            switch(git, "main", inherit_output=True),
        ]
    plan = Plan(git)
    nodes = [
        plan.add(Switch(create=CreateBranch("topic", Head()), inherit_output=True)),
        plan.add(Commit("one", allow_empty=True, author=WHO, committer=WHO, inherit_output=True)),
        plan.add(Reset("HEAD", mode="hard", inherit_output=True)),
        plan.add(Rebase("a", CurrentBranch(), committer=WHO, inherit_output=True)),
        plan.add(Switch("main", inherit_output=True)),
    ]
    plan.execute()
    return [node.get() for node in nodes]


@pytest.mark.parametrize("warn", [True, False])
def test_a_switch_that_shows_output_shows_the_ambiguity_warning_only_if_asked(
    repo: Git, capfd: pytest.CaptureFixture[str], warn: bool
) -> None:
    # Both of Switch's options at once: its output reaches the terminal, and git's warning of a
    # tag with the branch's name is in it only where warn_ambiguous_refs doesn't turn it off.
    branch(repo, create=CreateBranch("b", Head()))
    tag(repo, "b", "main")
    capfd.readouterr()
    plan = Plan(repo)
    switched = plan.add(Switch("b", warn_ambiguous_refs=warn, inherit_output=True))

    plan.execute()

    assert switched.get() == rev_parse(repo, "refs/heads/b")[0]
    shown = capfd.readouterr().err
    assert "Switched to branch 'b'" in shown
    assert ("warning: refname 'b' is ambiguous." in shown) is warn


def test_porcelain_writes_that_show_output_give_what_their_typed_functions_do(
    remotes: Git, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    typed, planned = (Git(tmp_path / name) for name in ("typed", "planned"))
    for git in (typed, planned):
        shutil.copytree(remotes.directory, git.directory)
    expected = run_writes(typed, planned=False)
    shown = capfd.readouterr()

    assert run_writes(planned, planned=True) == expected
    assert capfd.readouterr() == shown  # what git showed: the same
    assert "Switched to a new branch 'topic'" in shown.err
    assert "one" in shown.out  # commit's summary, on stdout


@pytest.mark.parametrize("operation", ["cherry-pick", "rebase"])
def test_replay_can_redirect_inherited_stdout(
    repo: Git, tmp_path: Path, capfd: pytest.CaptureFixture[str], operation: str
) -> None:
    switch(repo, create=CreateBranch("topic", Head()), quiet=True)
    (Path(repo.directory) / "topic.txt").write_text("topic change\n", encoding="utf-8")
    add(repo, ["topic.txt"])
    commit(repo, "topic change", quiet=True)
    switch(repo, "main", quiet=True)
    base = commit(repo, "main advances", allow_empty=True, quiet=True)
    capfd.readouterr()
    plan = Plan(repo)
    output = tmp_path / "replay-output"
    with output.open("wb") as destination:
        if operation == "rebase":
            replay = plan.add(
                Rebase("main", "topic", apply=True, inherit_output=True, stdout=destination)
            )
        else:
            replay = plan.add(CherryPick("topic", inherit_output=True, stdout=destination))
        plan.execute()

    assert "topic change" in output.read_text(encoding="utf-8")
    assert capfd.readouterr().out == ""
    assert tip(repo, Parent(Head())) == base
    if isinstance(replay, Rebase):
        assert replay.get().head == tip(repo, "HEAD")
    else:
        assert replay.get() == [tip(repo, "HEAD")]


def test_replay_stdout_needs_inherited_output() -> None:
    with pytest.raises(ValueError, match="inherit_output"):
        CherryPick("topic", stdout=subprocess.DEVNULL)
    with pytest.raises(ValueError, match="inherit_output"):
        Rebase("main", "topic", stdout=subprocess.DEVNULL)


@pytest.mark.needs_git(2, 41, reason="a dry run's fetch reports what it would do from 2.41")
def test_a_dry_run_captures_its_fetches_output(
    remotes: Git, started: list[Started], capfd: pytest.CaptureFixture[str]
) -> None:
    branch(Git(Path(remotes.directory).parent / "origin.git"), create=CreateBranch("new", "a"))
    capfd.readouterr()
    plan = Plan(remotes)
    fetch = plan.add(Fetch("origin", inherit_output=True, stdout=subprocess.DEVNULL))
    push = plan.add(Push("mirror", "main", inherit_output=True))

    plan.execute(dry_run=True)

    assert fetch.get()  # the report of its captured output
    assert "--porcelain" in next(e.args for e in started if command(e.args) == "fetch")
    assert "origin/new" not in capfd.readouterr().err
    lines = str(plan).splitlines()
    assert "  Fetch origin: would create refs/remotes/origin/new " in "\n".join(lines)
    assert f"  {push.describe()} (output shown): would run" in lines


@pytest.mark.needs_git(2, 48, reason="for followRemoteHEAD")
def test_fetch_can_redirect_inherited_stdout(
    remotes: Git, capfd: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    origin = Git(Path(remotes.directory).parent / "origin.git")
    symbolic_ref(origin, "HEAD", "refs/heads/a")
    branch(origin, create=CreateBranch("new", "a"))
    symbolic_ref(remotes, "refs/remotes/origin/HEAD", "refs/remotes/origin/b")
    remotes.write_configs(ConfigSet("remote.origin.followRemoteHEAD", "warn"))
    capfd.readouterr()
    plan = Plan(remotes)
    output = tmp_path / "fetch-output"
    with output.open("wb") as destination:
        plan.add(Fetch("origin", inherit_output=True, stdout=destination))
        plan.execute()

    redirected = output.read_text(encoding="utf-8")
    assert "'HEAD' at 'origin' is 'a', but we have 'b' locally." in redirected
    shown = capfd.readouterr()
    assert shown.out == ""
    assert "origin/new" in shown.err


def test_fetch_stdout_needs_inherited_output() -> None:
    with pytest.raises(ValueError, match="inherit_output"):
        Fetch("origin", stdout=subprocess.DEVNULL)


def test_a_failure_as_it_shows_output_is_gits(remotes: Git) -> None:
    plan = Plan(remotes)
    fetch = plan.add(Fetch("no-such-remote", inherit_output=True))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is fetch
    assert type(fetch.error).__name__ == "GitError"  # its message went to the terminal


def test_write_config_beside_a_push_that_shows_output(
    remotes: Git, monkeypatch: pytest.MonkeyPatch, started: list[Started]
) -> None:
    # On Windows (as here), a round's groups take turns with a config write's.
    monkeypatch.setattr(git_client.plan.running, "_WRITING_CONFIG_STOPS_READS", True)
    plan = Plan(remotes)
    written = plan.add(WriteConfig(ConfigSet("branch.a.description", "described")))
    pushed = plan.add(Push("origin", "a", inherit_output=True))
    assert "Parallel" not in str(plan)

    plan.execute()

    assert written.done and pushed.done
    assert {each.thread for each in started} == {threading.get_ident()}


@pytest.mark.skipif(sys.platform == "win32", reason="a pseudo-terminal is POSIX's")
def test_an_interactive_pre_push_hook_reads_the_terminal(remotes: Git, tmp_path: Path) -> None:
    # The tool runs in a terminal of its own; the hook asks its question there, as a hook
    # that prompts does (git gives a pre-push hook the refs on its stdin).
    import pty

    hooks = Path(remotes.directory) / ".git" / "hooks"
    answer = tmp_path / "answer"
    (hooks / "pre-push").write_text(
        f'#!/bin/sh\nread said < /dev/tty\necho "$said" > "{answer.as_posix()}"\n',
        encoding="utf-8",
    )
    (hooks / "pre-push").chmod(0o755)
    script = (
        "import fcntl, sys, termios\n"
        "fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
        "from git_client import Git\n"
        "from git_client.plan import Plan, Push\n"
        "plan = Plan(Git(sys.argv[1]))\n"
        "push = plan.add(Push('origin', 'a', inherit_output=True))\n"
        "plan.execute()\n"
        "print('pushed', push.done)\n"
    )
    leader, follower = pty.openpty()
    child = subprocess.Popen(
        [sys.executable, "-c", script, remotes.directory],
        stdin=follower,
        stdout=follower,
        stderr=follower,
        start_new_session=True,
    )
    os.close(follower)
    os.write(leader, b"yes\n")
    output = b""
    # Until the child (and git) close the terminal: EOF, or EIO on Linux. A child that hangs
    # fails the test after 30 seconds rather than hanging the suite.
    while select.select([leader], [], [], 30)[0]:
        try:
            read = os.read(leader, 1024)
        except OSError:
            break
        if not read:
            break
        output += read
    os.close(leader)
    assert child.wait(30) == 0, output
    assert b"pushed True" in output
    assert answer.read_text(encoding="utf-8") == "yes\n"
