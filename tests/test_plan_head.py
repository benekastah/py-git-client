"""CurrentBranch() and Head() in a plan: each a read of HEAD where it's given (plan.head's
ReadHead), ordered after the writes of HEAD before it and before those after it."""

import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import rev
from oracle import git_result

from git_client import (
    Backend,
    ConfigSet,
    CreateBranch,
    CurrentBranch,
    DetachedHeadError,
    Git,
    Head,
    Reflog,
    Revisions,
    UnknownRevisionError,
    Upstream,
    branch,
    clone,
    commit,
    config_get,
    ls_remote,
    remote_add,
    rev_list,
    rev_parse,
    switch,
)
from git_client.plan import (
    BranchCreate,
    BranchDelete,
    Commit,
    ExecutionException,
    ForkPoint,
    MergeBases,
    Plan,
    PlanError,
    Push,
    Rebase,
    Reset,
    RevParse,
    Switch,
    WithGit,
    WorktreeAdd,
)
from git_client.plan.head import ReadHead
from git_client.plan.nodes import Node
from git_client.plan.resources import LocalRef
from git_client.testing import GitCall


def _branched(git: Git) -> None:
    """main, and feat one commit on from it, its upstream main; on main."""
    switch(git, create=CreateBranch("feat", CurrentBranch(), track=True), quiet=True)
    commit(git, "on feat", allow_empty=True, quiet=True)
    switch(git, "main", quiet=True)


@pytest.fixture
def branched(repo_from: Callable[[str, Callable[[Git], None]], Git]) -> Git:
    return repo_from("plan-head", _branched)


@pytest.mark.parametrize("optimize", [True, False])
def test_a_switch_before_is_seen_and_one_after_isnt(branched: Git, optimize: bool) -> None:
    plan = Plan(branched, optimize=optimize)
    plan.add(Switch("feat"))
    branch = plan.add(RevParse(CurrentBranch(), symbolic_full_name=True))
    head = plan.add(RevParse(Head()))
    upstream = plan.add(RevParse(Upstream(CurrentBranch())))
    plan.add(Switch("main"))
    after = plan.add(RevParse(CurrentBranch(), symbolic_full_name=True))

    plan.execute()

    # As running them line by line gives them: each read where it's given.
    assert branch.get() == "refs/heads/feat"
    assert head.get() == rev(branched, "feat")
    assert upstream.get() == rev(branched, "main")
    assert after.get() == "refs/heads/main"


def test_each_is_resolved_as_git_reads_it(branched: Git) -> None:
    switch(branched, "feat", quiet=True)
    plan = Plan(branched)
    nodes = [
        plan.add(ReadHead(given))
        for given in (
            CurrentBranch(),
            Head(),
            Upstream(CurrentBranch()),
            Reflog(CurrentBranch(), 1),
            CreateBranch("x", Head()),
        )
    ]
    short = plan.add(ReadHead(CurrentBranch(), short_branch=True))

    plan.execute()

    feat = rev(branched, "feat")
    assert [node.get() for node in nodes] == [
        "refs/heads/feat",  # a full ref, which no tag of that name can shadow
        feat,
        Upstream("feat"),
        Reflog("refs/heads/feat", 1),
        CreateBranch("x", Head()),  # as git reads "HEAD" there (see plan.head)
    ]
    assert short.get() == "feat"


@pytest.mark.parametrize("optimize", [True, False])
def test_a_detached_head_fails_the_current_branchs_read_alone(repo: Git, optimize: bool) -> None:
    plan = Plan(repo, optimize=optimize)
    plan.add(Switch("main", detach=True))
    branch = plan.add(RevParse(CurrentBranch()))
    head = plan.add(RevParse(Head()))
    main = plan.add(RevParse("main"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    [read] = branch.inputs()
    assert raised.value.node is read
    assert isinstance(read.error, DetachedHeadError)
    assert not branch.done
    assert head.get() == main.get() == rev(repo, "main")


def test_head_on_a_branch_with_no_commits_fails_its_read(repo: Git) -> None:
    plan = Plan(repo)
    plan.add(Switch(orphan="unborn"))
    head = plan.add(RevParse(Head()))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert isinstance(raised.value.__cause__, UnknownRevisionError)
    assert not head.done


def test_a_rounds_reads_of_head_are_one_read(branched: Git, git_calls: list[GitCall]) -> None:
    switch(branched, "feat", quiet=True)
    git = Git(branched.directory, backend=Backend.GIT)
    plan = Plan(git)
    based = plan.add(MergeBases(CurrentBranch(), Upstream(CurrentBranch()), Head()))
    git_calls.clear()

    plan.execute()

    # No write of HEAD between them: they read what each would alone, so HEAD once, as git
    # reads it: its branch (symbolic-ref), and its commit (rev-parse's cat-file).
    assert [call[0] for call in git_calls].count("symbolic-ref") == 1
    assert str(plan).splitlines()[1:5] == [
        "  Batch: git",
        "    ReadHead CurrentBranch(): ok",
        "    ReadHead @{upstream}: ok",
        "    ReadHead Head(): ok",
    ]
    assert based.get() == [rev(branched, "feat")]  # as git: feat, and main with feat merged


def test_the_plan_shows_each_read(branched: Git) -> None:
    plan = Plan(branched)
    plan.add(Switch("feat"))
    plan.add(RevParse(Upstream(CurrentBranch())))

    assert str(plan) == (
        "Plan (predicted)\n"
        "  Switch feat\n"
        "  ReadHead @{upstream}\n"
        "  RevParse <ReadHead @{upstream}>  (alone: its inputs haven't run)"
    )


def test_a_dry_run_reads_head_as_a_switch_before_it_would_leave_it(branched: Git) -> None:
    plan = Plan(branched)
    before = plan.add(RevParse(CurrentBranch(), symbolic_full_name=True))
    plan.add(Switch("feat"))
    after = plan.add(RevParse(CurrentBranch(), symbolic_full_name=True))

    plan.execute(dry_run=True)

    assert before.get() == "refs/heads/main"
    assert after.get() == "refs/heads/feat"
    assert str(plan).splitlines()[-2:] == [
        "  ReadHead CurrentBranch(): ok (as after Switch feat)",
        "  RevParse refs/heads/feat --symbolic-full-name: ok (as after Switch feat)",
    ]
    assert rev_parse(branched, "HEAD", symbolic_full_name=True) == ["refs/heads/main"]


def test_a_push_of_the_current_branch_pushes_the_one_switched_to(
    branched: Git, tmp_path: Path
) -> None:
    clone(branched, branched.directory, tmp_path / "remote.git", bare=True)
    remote_add(branched, "mirror", str(tmp_path / "remote.git"))
    plan = Plan(branched)
    plan.add(Switch("feat"))
    plan.add(Push("mirror", CurrentBranch()))
    plan.add(Switch("main"))

    plan.execute()

    assert ls_remote(branched, "mirror", ["refs/heads/feat"]).refs == {
        "refs/heads/feat": rev(branched, "feat")
    }


def test_a_reset_and_a_branch_at_head_take_heads_commit_where_given(branched: Git) -> None:
    plan = Plan(branched)
    plan.add(Switch("feat"))
    plan.add(BranchCreate(CreateBranch("here", Head())))
    plan.add(Reset("main", mode="hard"))
    plan.add(BranchCreate(CreateBranch("there", Head())))
    plan.add(Reset(Head()))

    plan.execute()

    assert rev(branched, "here") == rev(branched, "feat@{1}")
    assert rev(branched, "there") == rev(branched, "main") == rev(branched, "HEAD")


def _subjects(git: Git) -> list[str]:
    return [found.subject for found in rev_list(git, Revisions("HEAD"))]


def test_a_rebase_of_the_current_branch_onto_its_upstream_is_git_rebase_alone(
    branched: Git, tmp_path: Path, git_calls: list[GitCall]
) -> None:
    commit(branched, "on main", allow_empty=True, quiet=True)
    switch(branched, "feat", quiet=True)
    gits = shutil.copytree(branched.directory, tmp_path / "gits")
    assert git_result(gits, "rebase", "--keep-empty").returncode == 0
    git_calls.clear()

    plan = Plan(branched)
    plan.add(Rebase(Upstream(CurrentBranch()), CurrentBranch()))
    plan.execute()

    [rebased] = [call for call in git_calls if "rebase" in call]
    assert rebased[rebased.index("rebase") :] == ["rebase", "--end-of-options"]
    assert _subjects(branched)[:2] == ["on feat", "on main"]
    assert _subjects(Git(gits))[:2] == ["on feat", "on main"]


def test_defaults_of_head_are_reads_of_head(branched: Git) -> None:
    # A default of Head() is in what's made, so it's read where given, as one passed is.
    plan = Plan(branched)
    plan.add(Switch("feat"))
    created = plan.add(BranchCreate("here"))
    switched = plan.add(Switch(create="there"))
    reset = plan.add(Reset())

    assert any(isinstance(read, ReadHead) for read in reset.inputs())
    # A branch's start point at Head() goes to git as "HEAD", which git reads symbolically
    # (see test_a_branch_at_head_tracks_as_git_does): the node reads HEAD itself.
    for node in (created, switched):
        assert not any(isinstance(read, ReadHead) for read in node.inputs())
        assert LocalRef("HEAD") in set(node.reads(plan) or ())
    plan.execute()

    assert rev(branched, "here") == rev(branched, "there") == rev(branched, "feat")
    assert reset.get() == rev(branched, "feat")


def test_a_switch_to_the_current_branch_is_refused_as_its_made() -> None:
    with pytest.raises(ValueError, match=r"switch to CurrentBranch\(\)"):
        Switch(CurrentBranch())


def _branch_creating(name: str, where: Path) -> Node[object]:
    return BranchCreate(name)


def _switch_creating(name: str, where: Path) -> Node[object]:
    return Switch(create=name)


def _worktree_creating(name: str, where: Path) -> Node[object]:
    return WorktreeAdd(where / "added", create=name)


@pytest.mark.parametrize("make", [_branch_creating, _switch_creating, _worktree_creating])
def test_a_branch_at_head_tracks_as_git_does(
    branched: Git, tmp_path: Path, make: Callable[[str, Path], Node[object]]
) -> None:
    # git takes HEAD's branch to track for "HEAD", not for its commit's id.
    branched.write_configs(ConfigSet("branch.autoSetupMerge", "always"))
    typed = Git(shutil.copytree(branched.directory, tmp_path / "typed"))
    branch(typed, create="x")
    plan = Plan(branched)
    plan.add(make("x", tmp_path))
    plan.execute()

    keys = ("branch.x.remote", "branch.x.merge")
    assert (
        config_get(branched, *keys)
        == config_get(typed, *keys)
        == {
            "branch.x.remote": ".",
            "branch.x.merge": "refs/heads/main",
        }
    )


def test_none_for_head_is_refused_as_its_made() -> None:
    with pytest.raises(TypeError, match=r"Head\(\)"):
        Reset(None)  # pyright: ignore[reportArgumentType]
    with pytest.raises(TypeError, match=r"Head\(\)"):
        ForkPoint("main", None)  # pyright: ignore[reportArgumentType]


def test_a_read_of_another_worktrees_head_weighs_by_its_backend(branched: Git) -> None:
    scoped = Plan(branched)
    by_git = Git(branched.directory, backend=Backend.GIT)
    scoped.add(WithGit(by_git, [ReadHead(CurrentBranch())]))

    smart = Plan(branched)
    smart.add(ReadHead(CurrentBranch()))
    assert scoped.initial_cost > smart.initial_cost


@pytest.mark.parametrize("optimize", [True, False])
def test_each_branch_at_head_starts_where_head_is_then(branched: Git, optimize: bool) -> None:
    plan = Plan(branched, optimize=optimize)
    plan.add(BranchCreate("a"))
    plan.add(Switch("feat"))
    plan.add(BranchCreate("b"))
    plan.add(Switch("main", detach=True))
    plan.add(BranchCreate("c"))

    plan.execute()

    assert [rev(branched, name) for name in ("a", "b", "c")] == [
        rev(branched, "main"),
        rev(branched, "feat"),
        rev(branched, "main"),
    ]


@pytest.mark.parametrize("detached", [False, True])
def test_plan_restores_the_starting_checkout(branched: Git, detached: bool) -> None:
    original = rev(branched, "HEAD")
    if detached:
        switch(branched, original, detach=True, quiet=True)
    plan = Plan(branched, restore_checkout=True)
    plan.add(Switch("feat"))
    head = plan.add(RevParse(Head()))

    plan.execute(dry_run=True)
    assert rev(branched, "HEAD") == original
    plan.execute()

    assert head.get() == rev(branched, "feat")
    assert rev(branched, "HEAD") == original
    result = git_result(branched.directory, "symbolic-ref", "--quiet", "HEAD")
    assert result.returncode == int(detached)
    if not detached:
        assert result.stdout.strip() == b"refs/heads/main"


def test_restoration_uses_the_starting_branchs_new_tip(branched: Git) -> None:
    plan = Plan(branched, restore_checkout=True)
    advanced = plan.add(Commit("advance main", allow_empty=True))
    plan.add(Switch("feat"))

    plan.execute()

    assert rev(branched, "HEAD") == advanced.get()
    assert rev(branched, "main") == advanced.get()


@pytest.mark.parametrize("delete_original", [False, True])
def test_plan_restores_checkout_after_failure(branched: Git, delete_original: bool) -> None:
    plan = Plan(branched, restore_checkout=True, optimize=False)
    plan.add(Switch("feat"))
    if delete_original:
        plan.add(BranchDelete("main", force=True))
    failed = plan.add(Switch("does-not-exist"))

    if delete_original:
        with pytest.raises(ExceptionGroup) as caught:
            plan.execute()
        failure, restoration = caught.value.exceptions
        assert isinstance(failure, ExecutionException)
        assert isinstance(restoration, PlanError)
        assert "refs/heads/main" in str(restoration)
        assert rev(branched, "HEAD") == rev(branched, "feat")
    else:
        with pytest.raises(ExecutionException):
            plan.execute()
        assert rev(branched, "HEAD") == rev(branched, "main")
    assert failed.error is not None


def test_checkout_restoration_runs_a_switch_node(
    branched: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    switches: list[Switch] = []
    original = Switch.execute_group

    def record(nodes: list[Switch], plan: Plan) -> None:
        switches.extend(nodes)
        original(nodes, plan)

    monkeypatch.setattr(Switch, "execute_group", staticmethod(record))
    plan = Plan(branched, restore_checkout=True)
    away = plan.add(Switch("feat"))
    failed = plan.add(Switch("does-not-exist"))
    with pytest.raises(ExecutionException):
        plan.execute()

    assert switches[:2] == [away, failed]
    assert len(switches) == 3
    assert switches[2].target.get() == "main"


def test_restore_checkout_keeps_independent_work_after_a_read_failure(branched: Git) -> None:
    original = rev(branched, "HEAD")
    switch(branched, original, detach=True, quiet=True)
    plan = Plan(branched, restore_checkout=True)
    read = plan.add(ReadHead(CurrentBranch()))
    independent = plan.add(Switch(create="made-on-detached-head"))

    with pytest.raises(ExecutionException) as caught:
        plan.execute()
    assert caught.value.node is read
    assert independent.done
    assert rev(branched, "HEAD") == original
    assert git_result(branched.directory, "symbolic-ref", "--quiet", "HEAD").returncode == 1


def test_a_second_run_of_a_restoring_plan_is_refused_before_it_reads_the_checkout(
    branched: Git, git_calls: list[GitCall]
) -> None:
    """A plan runs for real once (see Plan.execute), and a restoring one is refused in
    `execute` rather than in the driver it hands the run to: else it would read the checkout
    to save it, and switch back to it, for a run it was never going to make."""
    plan = Plan(branched, restore_checkout=True)
    plan.add(Switch("feat"))

    plan.execute()
    git_calls.clear()

    with pytest.raises(PlanError, match="has run"):
        plan.execute()

    assert git_calls == []
