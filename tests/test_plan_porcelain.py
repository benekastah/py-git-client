import contextlib
import random
import shutil
from collections.abc import Callable
from datetime import UTC, datetime
from inspect import signature
from pathlib import Path

import pytest
from conftest import git_version_of_tests, rev

from git_client import (
    Backend,
    ConflictError,
    CreateBranch,
    CurrentBranch,
    DiffPatch,
    Git,
    GitError,
    Head,
    Parent,
    Revisions,
    Signature,
    StoppedCherryPick,
    StoppedMerge,
    StoppedRebase,
    StoppedRevert,
    UnknownRevisionError,
    add,
    cherry_pick,
    commit,
    for_each_ref,
    in_progress,
    merge,
    rebase,
    reset,
    rev_list,
    revert,
    status,
    switch,
    tag,
    worktree_list,
)
from git_client import (
    RepositoryState as State,
)
from git_client.plan import (
    CherryPick,
    CherryPickInProgress,
    Commit,
    ConfigValue,
    DiffTree,
    ExecutionException,
    InProgress,
    IsAncestor,
    Merge,
    MergeInProgress,
    MergeTree,
    Node,
    OperationStopped,
    PatchId,
    Plan,
    Rebase,
    RebaseInProgress,
    RepositoryPath,
    RepositoryState,
    Reset,
    Revert,
    RevertInProgress,
    RevList,
    RevParse,
    Sequence,
    Status,
    Switch,
    WithGit,
    WorktreeAdd,
    WorktreeList,
    WorktreeRemove,
)
from git_client.plan.resources import (
    CONFIG,
    OBJECTS,
    WORKTREE,
    WORKTREES,
    LocalRef,
    Resource,
    overlap,
)
from git_client.testing import GitCall
from tests.plan_helpers import MoveRef, outcome

RepoFrom = Callable[[str, Callable[[Git], None]], Git]

# Who makes the plans' commits, at a fixed date, so that two runs make the same ids.
WHO = Signature("Plan Tester", "plan@example.com", datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC))


def branches(git: Git) -> None:
    """From main (a: "a"): b changes a to "b", c adds c, ahead (on main) adds e; then main
    changes a to "m". So b conflicts with main, c doesn't, and ahead is main's fast-forward."""
    root = Path(git.directory)
    for name, path, text in (("b", "a", "b\n"), ("c", "c", "c\n")):
        switch(git, create=CreateBranch(name, "main"), quiet=True)
        (root / path).write_bytes(text.encode())
        add(git, [path])
        commit(git, name, quiet=True)
    switch(git, "main", quiet=True)
    (root / "a").write_bytes(b"m\n")
    commit(git, "m", quiet=True, all=True)
    switch(git, create=CreateBranch("ahead", Head()), quiet=True)
    (root / "e").write_bytes(b"e\n")
    add(git, ["e"])
    commit(git, "e", quiet=True)
    switch(git, "main", quiet=True)


@pytest.fixture
def repo(repo_from: RepoFrom) -> Git:
    return repo_from("porcelain", branches)


@pytest.mark.parametrize("preserve", [True, False])
def test_rebase_plan_can_choose_to_preserve_merges(repo: Git, preserve: bool) -> None:
    base = rev(repo, "c^")
    switch(repo, create=CreateBranch("new-base", base))
    (Path(repo.directory) / "new").write_text("new base\n", encoding="utf-8")
    add(repo, ["new"])
    commit(repo, "new base")
    switch(repo, "c")
    merge(repo, "ahead", ff="no", message="merged")

    plan = Plan(repo)
    result = plan.add(Rebase(base, "c", onto="new-base", update_refs=False, rebase_merges=preserve))
    plan.execute()

    assert result.get().head == rev(repo, "c")
    [tip] = rev_list(repo, Revisions("c", no_walk=True))
    assert len(tip.parents) == (2 if preserve else 1)
    assert any(item.id == rev(repo, "new-base") for item in rev_list(repo, Revisions("c")))


def test_rebase_plan_refuses_to_recreate_merges_with_the_apply_backend_when_built() -> None:
    with pytest.raises(ValueError, match="merge backend"):
        Rebase("main", "c", apply=True, rebase_merges=True)


def copy_of(git: Git, to: Path, backend: Backend = Backend.SMART) -> Git:
    shutil.copytree(git.directory, to)
    return Git(to, backend=backend)


def hook(git: Git, name: str) -> None:
    """Install a hook that logs its name and HEAD's commit, in git's sh on every system."""
    path = Path(git.directory) / ".git" / "hooks" / name
    script = f'echo "{name} $(git rev-parse HEAD)" >> "$(git rev-parse --git-dir)/hooks.log"'
    path.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    path.chmod(0o755)


def hook_log(git: Git) -> list[str]:
    path = Path(git.directory) / ".git" / "hooks.log"
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def commands(calls: list[GitCall]) -> list[str]:
    """The git command each call ran (its first argument after any `-c`s and options)."""
    found: list[str] = []
    for call in calls:
        args = list(call)
        while args[0] == "-c" or args[0].startswith("--"):
            args = args[2:] if args[0] == "-c" else args[1:]
        found.append(args[0])
    return found


def run_writes(git: Git, typed: bool) -> list[object]:
    """Switch, commit, cherry-pick, revert, reset, merge, rebase and switch back: through a
    plan, or the typed functions; what each gave."""
    update_refs = git_version_of_tests() >= (2, 38)  # --update-refs: older git refuses it
    if typed:
        return [
            switch(git, create=CreateBranch("topic", Head())),
            commit(git, "one", allow_empty=True, author=WHO, committer=WHO),
            cherry_pick(git, "c", committer=WHO),
            revert(git, "HEAD", author=WHO, committer=WHO),
            reset(git, Parent("HEAD"), mode="hard"),
            merge(git, "ahead", ff="no", message="merged", author=WHO, committer=WHO),
            rebase(git, "c", CurrentBranch(), update_refs=update_refs, committer=WHO),
            switch(git, "main"),
        ]
    plan = Plan(git)
    nodes: list[Node[object]] = [
        Switch(create=CreateBranch("topic", Head())),
        Commit("one", allow_empty=True, author=WHO, committer=WHO),
        CherryPick("c", committer=WHO),
        Revert("HEAD", author=WHO, committer=WHO),
        Reset(Parent("HEAD"), mode="hard"),
        Merge("ahead", ff="no", message="merged", author=WHO, committer=WHO),
        Rebase("c", CurrentBranch(), update_refs=update_refs, committer=WHO),
        Switch("main"),
    ]
    for node in nodes:
        plan.add(node)
    plan.execute()
    return [node.get() for node in nodes]


@pytest.mark.parametrize("warn", [True, False])
def test_a_switch_takes_switchs_warn_ambiguous_refs(
    repo: Git, git_calls: list[GitCall], warn: bool
) -> None:
    # Its output is captured, so what's seen is that it gives git the typed function's setting
    # (test_switch_warns_of_a_tag_with_the_branchs_name_unless_told_not_to shows git's warning).
    tag(repo, "b", "main")
    git_calls.clear()
    plan = Plan(repo)
    switched = plan.add(Switch("b", warn_ambiguous_refs=warn))

    plan.execute()

    assert switched.get() == rev(repo, "refs/heads/b")
    [call] = [call for call in git_calls if "switch" in call]
    assert (list(call[:2]) == ["-c", "core.warnAmbiguousRefs=false"]) is not warn


@pytest.mark.parametrize("backend", [Backend.SMART, Backend.GIT])
def test_writes_give_what_their_typed_functions_do(
    repo: Git, tmp_path: Path, backend: Backend, git_calls: list[GitCall]
) -> None:
    expected = run_writes(copy_of(repo, tmp_path / "typed", backend), typed=True)
    git = copy_of(repo, tmp_path / "planned", backend)
    git_calls.clear()

    found = run_writes(git, typed=False)

    assert found == expected
    assert [type(r) for r in found[5:7]] == [type(expected[5]), type(expected[6])]
    # And under Backend.GIT, rebase's read of HEAD's branch (CurrentBranch()), the plan's as
    # its ReadHead, the typed function's before git rebases.
    reads = ("cat-file", "for-each-ref", "rev-parse", "symbolic-ref")
    ran = [c for c in commands(git_calls) if c not in reads]
    # One git each, and the reads of what each did, in-process under Backend.SMART.
    writes = ["switch", "commit", "cherry-pick", "revert", "reset", "merge", "rebase", "switch"]
    assert ran == writes
    if backend is Backend.SMART:
        assert commands(git_calls) == writes


@pytest.mark.parametrize(
    ("node", "kind"),
    [
        (lambda: CherryPick("b", committer=WHO), StoppedCherryPick),
        (lambda: Revert("b", author=WHO, committer=WHO), StoppedRevert),
        (lambda: Merge("b", author=WHO, committer=WHO), StoppedMerge),
        (lambda: Rebase("main", "b", committer=WHO), StoppedRebase),
    ],
    ids=["cherry-pick", "revert", "merge", "rebase"],
)
def test_a_conflict_fails_its_node_with_the_stopped_operation_and_halts_the_plan(
    repo: Git, node: Callable[[], Node[object]], kind: type
) -> None:
    plan = Plan(repo)
    first = plan.add(Commit("first", allow_empty=True, author=WHO, committer=WHO))
    stopping = plan.add(node())
    never = plan.add(Commit("never", allow_empty=True))
    where = plan.add(RepositoryPath("git_dir"))  # reads nothing: it runs before the writes
    head = plan.add(RevParse("HEAD"))  # it doesn't

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is stopping
    stopped = raised.value.__cause__
    assert isinstance(stopped, OperationStopped)
    assert isinstance(stopped.stopped, kind)
    assert stopped.stopped.git is repo
    assert isinstance(stopped.error, ConflictError)
    assert stopped.__cause__ is stopped.error
    state = raised.value.state
    assert where.get() == Path(repo.directory) / ".git"
    assert set(state.ran) == {first, where}
    assert set(state.not_run) == {never, head}
    assert in_progress(repo)  # left to the caller, who aborts it
    stopped.stopped.abort()
    assert not in_progress(repo)
    assert rev(repo, "main") == first.get()


def test_a_write_git_refuses_fails_with_its_error(repo: Git) -> None:
    plan = Plan(repo)
    plan.add(CherryPick("nothing"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert isinstance(raised.value.__cause__, UnknownRevisionError)


@pytest.mark.parametrize(
    ("inherit_output", "quiet", "expected_quiet"),
    [(False, None, True), (True, None, False), (False, False, False), (True, True, True)],
)
def test_merge_quiet_can_override_the_output_mode(
    repo: Git,
    git_calls: list[GitCall],
    capfd: pytest.CaptureFixture[str],
    inherit_output: bool,
    quiet: bool | None,
    expected_quiet: bool,
) -> None:
    plan = Plan(repo)
    merged = plan.add(
        Merge("ahead", ff="only", inherit_output=inherit_output)
        if quiet is None
        else Merge("ahead", ff="only", inherit_output=inherit_output, quiet=quiet)
    )

    plan.execute()

    [call] = [call for call in git_calls if call[0] == "merge"]
    assert ("--quiet" in call) is expected_quiet
    assert bool(capfd.readouterr().out) is (inherit_output and not expected_quiet)
    assert merged.get().head == rev(repo, "ahead")


def test_reads_of_a_worktree_give_what_their_typed_functions_do(
    repo: Git, tmp_path: Path, git_calls: list[GitCall]
) -> None:
    (Path(repo.directory) / "new").write_bytes(b"new\n")
    (Path(repo.directory) / "a").write_bytes(b"changed\n")
    plan = Plan(repo)
    statuses = [plan.add(Status()) for _ in range(2)]
    branch = plan.add(Status(branch=True, untracked="no"))
    operations = plan.add(InProgress())
    rebasing = plan.add(RebaseInProgress())
    merging = plan.add(MergeInProgress())
    state = plan.add(RepositoryState())
    added = plan.add(WorktreeAdd(tmp_path / "build", "c"))
    worktrees = plan.add(WorktreeList())
    git_calls.clear()

    plan.execute()
    ran = commands(git_calls)

    assert [s.get() for s in statuses] == [status(repo)] * 2
    assert [e.path for e in statuses[0].get().entries] == ["a", "new"]
    assert branch.get() == status(repo, branch=True, untracked="no")
    assert operations.get() == frozenset()
    assert (rebasing.get(), merging.get(), state.get()) == (None, None, State.NONE)
    assert added.get() is None
    assert worktrees.get() == worktree_list(repo)
    assert [w.branch for w in worktrees.get()] == ["refs/heads/main", "refs/heads/c"]
    # The reads, the alike statuses as one git; libgit2's in-process; then the write, and
    # the list of worktrees it changed.
    assert sorted(ran[:3]) == ["status", "status", "status"]
    assert ran[3:] == ["worktree", "worktree"]


def test_the_stopped_operation_reads_give_it_holding_the_plans_client(repo: Git) -> None:
    with pytest.raises(ConflictError):
        revert(repo, "b", author=WHO, committer=WHO)
    plan = Plan(repo)
    reverting = plan.add(RevertInProgress())
    picking = plan.add(CherryPickInProgress())
    operations = plan.add(InProgress())

    plan.execute()

    found = reverting.get()
    assert isinstance(found, StoppedRevert) and found.git is repo
    assert picking.get() is None
    assert operations.get() == {"revert"}


def test_a_read_of_what_a_write_changes_waits_for_it_and_others_run_before(
    repo: Git, git_calls: list[GitCall]
) -> None:
    git = Git(repo.directory, backend=Backend.GIT)  # each read a git, to see the order
    b = rev(git, "b")
    plan = Plan(git)
    plan.add(Switch("c", detach=True))
    other = plan.add(RevParse(b))  # by id: the objects alone
    where = plan.add(Status(branch=True))  # HEAD, which the switch moves
    git_calls.clear()

    plan.execute()

    assert commands(git_calls) == ["cat-file", "switch", "cat-file", "status"]
    assert other.get() == b
    branch = where.get().branch
    assert branch is not None and (branch.head, branch.commit) == (None, rev(git, "c"))


def test_diffs_patch_ids_and_merges_read_the_worktrees_attributes() -> None:
    commit_id = "1" * 40
    nodes: list[Node[object]] = [
        DiffTree((commit_id, commit_id)),
        PatchId(DiffPatch(commit_id)),
        MergeTree((commit_id, commit_id)),
        RevList(Revisions(commit_id)),
    ]
    plan = Plan(Git("."))
    found = [plan.access(node) for node in nodes]

    assert [a is not None and overlap(a.reads, [WORKTREE]) for a in found] == [
        True,
        True,
        True,
        False,
    ]


def test_what_the_writes_declare(repo: Git) -> None:
    plan = Plan(repo)

    def declared(node: Node[object]) -> tuple[list[bool], list[bool]]:
        access = plan.access(node)
        assert access is not None
        return (
            [overlap(access.reads, [r]) for r in RESOURCES],
            [overlap(access.writes, [r]) for r in RESOURCES],
        )

    yes, no = True, False
    # A write that moves HEAD's branch writes every ref, the objects and the worktree; a
    # rebase reads the other worktrees too.
    moves = [yes, no, yes, yes, yes, yes, no]
    assert declared(Commit("x")) == ([*[yes] * 6, no], moves)
    assert declared(Rebase("main", "b")) == ([yes] * 7, moves)
    # A switch: HEAD and the worktree, and a branch it may make (and its upstream).
    reads_head = [yes, yes, no, yes, yes, yes, yes]
    assert declared(Switch("c", detach=True)) == (reads_head, [yes, no, no, no, no, yes, no])
    assert declared(Switch("main")) == (reads_head, [yes, yes, no, yes, no, yes, no])
    assert declared(Switch(create=CreateBranch("new", "main")))[1] == [
        yes,
        yes,
        no,
        no,
        no,
        yes,
        no,
    ]
    # Worktrees: the record of them, and the branches they have checked out.
    # Going on with a stopped operation, as the operation itself.
    assert declared(Sequence("rebase", "continue")) == ([yes] * 7, moves)
    # Worktrees: the record of them, the branches they have checked out, and the plan's
    # worktree, which a new one's path may be under.
    assert declared(WorktreeAdd("p", "c", detach=True))[1] == [no] * 5 + [yes, yes]
    assert declared(WorktreeAdd("p", "main"))[1] == [no, yes, no, yes, no, yes, yes]
    assert declared(WorktreeRemove("p")) == ([no] * 6 + [yes], [no, no, no, yes, no, yes, yes])
    # The reads of a worktree read it (status, HEAD too), or the worktrees.
    assert declared(Status()) == ([yes, yes, no, yes, yes, yes, no], [no] * 7)
    assert declared(InProgress()) == ([no, yes, no, no, no, yes, no], [no] * 7)
    assert declared(RebaseInProgress()) == ([no] * 5 + [yes, no], [no] * 7)
    assert declared(WorktreeList()) == ([yes, no, no, yes, yes, no, yes], [no] * 7)


# What test_what_the_writes_declare asks of each node, in order: HEAD, the config, the
# objects, main, a remote-tracking ref, the worktree, and the worktrees.
RESOURCES: list[Resource] = [
    LocalRef("HEAD"),
    CONFIG,
    OBJECTS,
    LocalRef("refs/heads/main"),
    LocalRef("refs/remotes/origin/main"),
    WORKTREE,
    WORKTREES,
]


def test_with_git_runs_worktree_nodes_in_program_order(repo: Git, tmp_path: Path) -> None:
    build = Git(tmp_path / "build")
    plan = Plan(repo)
    plan.add(WorktreeAdd(tmp_path / "build", create=CreateBranch("build", "c")))
    made = Commit("in build", allow_empty=True)
    there = Status(branch=True)
    plan.add(WithGit(build, [made, there]))
    tip = plan.add(RevParse("build"))
    here = plan.add(Status(branch=True))
    plan.add(WorktreeRemove(tmp_path / "build"))
    listed = plan.add(WorktreeList())

    plan.execute()

    assert tip.get() == made.get()
    there_branch, here_branch = there.get().branch, here.get().branch
    assert there_branch is not None and there_branch.head == "build"
    assert here_branch is not None and here_branch.head == "main"
    assert [w.path for w in listed.get()] == [Path(repo.directory)]


def test_hooks_run_in_program_order_among_reads(repo: Git, tmp_path: Path) -> None:
    logs: list[list[str]] = []
    results: list[list[str]] = []
    for optimize in (False, True):
        git = copy_of(repo, tmp_path / str(optimize))
        for name in ("post-checkout", "post-commit", "post-merge", "post-rewrite"):
            hook(git, name)
        plan = Plan(git, optimize=optimize)
        nodes: list[Node[object]] = [
            RevParse("c"),
            Switch(create=CreateBranch("topic", Head())),
            Status(),
            Commit("one", allow_empty=True, author=WHO, committer=WHO),
            RevParse("main"),
            Merge("ahead", ff="no", message="m", author=WHO, committer=WHO),
            Status(),
            Rebase("c", CurrentBranch(), committer=WHO),
            RevParse("HEAD"),
            Switch("main"),
            IsAncestor("topic", "main"),
        ]
        for node in nodes:
            plan.add(node)
        plan.execute()
        logs.append(hook_log(git))
        results.append([outcome(node) for node in nodes])

    assert logs[0] == logs[1]
    # Each write's, as program order runs them: the reads between them change nothing.
    assert [line.split()[0] for line in logs[1]] == [
        "post-checkout",  # the switch
        "post-commit",  # the commit
        "post-merge",  # the merge
        "post-checkout",  # the rebase: its checkout of c, its 3 commits, and their rewrite
        *["post-commit"] * 3,
        "post-rewrite",
        "post-checkout",  # the switch back
    ]
    assert results[0] == results[1]


def random_porcelain_node(rng: random.Random, ids: dict[str, str]) -> Node[object]:
    """A random porcelain write (switch, commit, reset, cherry-pick, merge, rebase) or read
    (of HEAD, a branch, an id, the status, a stopped rebase, config, a diff, ancestry, the
    worktrees), or a ref's move."""
    branch = rng.choice(["main", "c", "topic"])
    kind = rng.random()
    if kind < 0.08:
        return Switch(branch)
    if kind < 0.13:
        return Switch(create=CreateBranch("topic", rng.choice(["main", "c"]), force=True))
    if kind < 0.17:
        return Switch(rng.choice(["c", "ahead"]), detach=True)
    if kind < 0.27:
        return Commit("x", allow_empty=True, author=WHO, committer=WHO)
    if kind < 0.32:
        return Reset(rng.choice(["main", "c", Parent("HEAD")]), mode=rng.choice(["hard", "keep"]))
    if kind < 0.37:
        return CherryPick(rng.choice(["c", "ahead"]), committer=WHO)
    if kind < 0.42:
        return Merge(rng.choice(["c", "ahead"]), author=WHO, committer=WHO)
    if kind < 0.46:
        return Rebase(rng.choice(["main", "c"]), CurrentBranch(), committer=WHO)
    if kind < 0.51:
        return MoveRef("refs/heads/topic", rng.choice(["main", "c"]))
    if kind < 0.6:
        return RevParse(rng.choice(["HEAD", branch]))
    if kind < 0.66:
        return RevParse(ids[rng.choice(["b", "c"])])
    if kind < 0.74:
        return Status(branch=True)
    if kind < 0.78:
        return RebaseInProgress()
    if kind < 0.84:
        return ConfigValue("user.name")
    if kind < 0.9:
        return DiffTree((ids["main"], "HEAD"))
    if kind < 0.96:
        return IsAncestor("c", "HEAD")
    return WorktreeList()


def porcelain_outcome(node: Node[object]) -> str:
    """outcome(), but a stopped rebase's object by its type (it holds a client)."""
    if isinstance(node, RebaseInProgress) and node.done:
        return repr(node.get() is not None)
    if isinstance(node, WorktreeList) and node.done:
        return repr([(w.head, w.branch) for w in node.get()])
    return outcome(node)


# Seeds in parts, which the test runners share out: each a few seconds where processes are slow.
@pytest.mark.parametrize("seeds", [range(15), range(15, 30)], ids=str)
def test_reordering_porcelain_among_reads_gives_what_program_order_gives(
    repo: Git, tmp_path: Path, seeds: range
) -> None:
    merged = halted = 0
    for seed in seeds:
        results: list[tuple[list[str], list[str], dict[str, str]]] = []
        reads: list[bool] = []  # whether each node declared no writes
        for optimize in (False, True):
            git = copy_of(repo, tmp_path / f"{seed}-{optimize}")
            for name in ("post-checkout", "post-commit", "post-merge", "post-rewrite"):
                hook(git, name)
            ids = {name: rev(git, name) for name in ("main", "b", "c")}
            rng = random.Random(seed)
            plan = Plan(git, optimize=optimize)
            nodes = [plan.add(random_porcelain_node(rng, ids)) for _ in range(12)]
            with contextlib.suppress(ExecutionException):
                plan.execute()
            refs = {name: ref.object for name, ref in for_each_ref(git).items()}
            results.append(([porcelain_outcome(n) for n in nodes], hook_log(git), refs))
            reads = [(a := plan.access(n)) is not None and not a.writes for n in nodes]
            assert plan.optimized_cost <= plan.initial_cost, seed
            merged += optimize and plan.optimized_cost < plan.initial_cost
        (in_order, in_order_hooks, in_order_refs), (reordered, hooks, refs) = results
        assert (hooks, refs) == (in_order_hooks, in_order_refs), seed
        # Each node gives what it gave in program order; but after a failure, which halts the
        # plan, a read program order didn't reach may have run before the failing write.
        for node, (was, now, read) in enumerate(zip(in_order, reordered, reads, strict=True)):
            assert now == was or (was == "not run" and read), (seed, node)
        halted += any(o.startswith("failed") for o in in_order)
    assert merged  # reordering merged groups in some
    assert halted  # and a failure halted some


@pytest.mark.parametrize("revert_it", [False, True], ids=["cherry-pick", "revert"])
def test_a_write_refused_beside_an_earlier_stop_fails_with_gits_error(
    repo: Git, revert_it: bool
) -> None:
    with pytest.raises(ConflictError):
        if revert_it:
            revert(repo, "b", author=WHO, committer=WHO)
        else:
            cherry_pick(repo, "b", committer=WHO)
    (Path(repo.directory) / "a").write_bytes(b"resolved\n")
    add(repo, ["a"])  # resolved and staged, not committed: the earlier operation's, still
    plan = Plan(repo)
    later = Revert("c", author=WHO, committer=WHO) if revert_it else CherryPick("c", committer=WHO)
    refused = plan.add(later)

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    # git's own error, not the earlier operation's stop, which isn't this node's to go on with.
    error = raised.value.failures[refused]
    assert isinstance(error, GitError)
    assert "local changes would be overwritten" in error.stderr
    assert in_progress(repo)


def test_going_on_with_a_stopped_operation_can_stop_again(repo: Git) -> None:
    # x, on b, changes a again: picked after b, it conflicts with b's pick as resolved.
    switch(repo, create=CreateBranch("x", "b"), quiet=True)
    (Path(repo.directory) / "a").write_bytes(b"x\n")
    commit(repo, "x", all=True, quiet=True)
    switch(repo, "main", quiet=True)

    def resolve_and_go_on(plan: Plan, resolved: bytes) -> Node[object]:
        (Path(repo.directory) / "a").write_bytes(resolved)
        add(repo, ["a"])
        return plan.add(Sequence("cherry-pick", "continue", committer=WHO))

    first = Plan(repo)
    first.add(CherryPick("b", "x", committer=WHO))
    with pytest.raises(ExecutionException):
        first.execute()
    again = Plan(repo)
    resolve_and_go_on(again, b"b resolved\n")
    with pytest.raises(ExecutionException) as raised:
        again.execute()
    last = Plan(repo)
    went_on = resolve_and_go_on(last, b"x resolved\n")
    last.execute()

    stopped = raised.value.__cause__
    assert isinstance(stopped, OperationStopped)  # at x, the next commit
    assert isinstance(stopped.stopped, StoppedCherryPick)
    assert went_on.get() == [rev(repo, "HEAD")]  # x's pick, as continue_ gives it
    assert not in_progress(repo)


def test_aborting_a_stopped_operation_cant_be_undone(repo: Git) -> None:
    before = rev(repo, "HEAD")
    with pytest.raises(ConflictError):
        rebase(repo, "b", CurrentBranch(), committer=WHO)
    plan = Plan(repo)
    aborted = plan.add(Sequence("rebase", "abort"))
    nothing = plan.add(Sequence("rebase", "abort"))  # nothing left to abort: git's error

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert aborted.get() is None
    assert rev(repo, "HEAD") == before
    assert raised.value.state.irreversible == (aborted,)  # what was resolved is gone
    error = raised.value.failures[nothing]
    assert isinstance(error, GitError) and not isinstance(error, OperationStopped)


def test_a_reset_hard_and_a_forced_switch_cant_be_undone(repo: Git) -> None:
    plan = Plan(repo)
    nodes = [
        plan.add(Reset(Head(), mode="keep")),
        plan.add(Reset(Head(), mode="hard")),
        plan.add(Switch("c")),
        plan.add(Switch("main", force=True)),
    ]

    plan.execute()

    assert plan.state().irreversible == (nodes[1], nodes[3])


def test_a_stop_that_cant_be_read_fails_with_gits_error(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreadable(self: CherryPick, git: Git) -> None:
        raise ZeroDivisionError

    monkeypatch.setattr(CherryPick, "_stopped", unreadable)
    plan = Plan(repo)
    pick = plan.add(CherryPick("b", committer=WHO))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    error = raised.value.failures[pick]
    assert isinstance(error, ConflictError)
    assert isinstance(error.__cause__, ZeroDivisionError)


def test_plan_worktree_nodes_use_scopes_to_select_their_client() -> None:
    assert "git" not in signature(Commit).parameters
    assert "git" not in signature(Status).parameters
