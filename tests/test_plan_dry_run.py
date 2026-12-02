"""A plan's dry run: its reads run, its writes don't, and what it prints."""

from pathlib import Path

import pytest
from conftest import rev

from git_client import (
    Ancestor,
    Backend,
    ConfigSet,
    CreateBranch,
    FetchRef,
    FetchStatus,
    Git,
    Head,
    RefUpdate,
    commit_tree,
    config_list,
    for_each_ref,
    ls_remote,
    status,
    update_ref,
)
from git_client.plan import (
    BranchCreate,
    BranchDelete,
    Commit,
    ConfigValue,
    ExecutionException,
    Fetch,
    Map,
    Merge,
    Plan,
    Push,
    RefTransaction,
    RevParse,
    Switch,
    UpdateRef,
    VerifyRefs,
    WriteConfig,
)
from git_client.testing import GitCall
from tests.plan_helpers import interleaved_pushes

# The commands that change something: none runs in a dry run.
WRITES = {
    "branch",
    "checkout",
    "commit",
    "commit-tree",
    "fetch",
    "merge",
    "push",
    "rebase",
    "reset",
    "switch",
    "symbolic-ref",
    "update-ref",
    "worktree",
}


def command(call: GitCall) -> list[str]:
    """The call's arguments after any `-c`s."""
    args = list(call)
    while args and args[0] == "-c":
        args = args[2:]
    return args


def shout(value: str | None) -> str:
    return str(value).upper()


@pytest.mark.parametrize("case", ["advance", "already_merged", "diverged", "missing"])
@pytest.mark.parametrize("detached", [False, True])
def test_fast_forward_merge_predicts_head(
    repo: Git, case: str, detached: bool, git_calls: list[GitCall]
) -> None:
    start = rev(repo, "HEAD")
    tree = rev(repo, "HEAD^{tree}")
    other = commit_tree(repo, tree, [start], "other")
    main = commit_tree(repo, tree, [start], "main") if case == "diverged" else start
    target = {"advance": other, "already_merged": start, "diverged": other, "missing": "missing"}[
        case
    ]
    if case == "already_merged":
        main = other

    update_ref(repo, [RefUpdate("refs/heads/main", main)])
    before = for_each_ref(repo)
    plan = Plan(repo)
    if detached:
        plan.add(Switch(main, detach=True))
    node = plan.add(Merge(target, ff="only"))
    head = plan.add(RevParse(Head()))
    branch = plan.add(RevParse("refs/heads/main"))
    git_calls.clear()

    plan.execute(dry_run=True)

    assert node in plan.state().would_run
    if case in {"advance", "already_merged"}:
        assert head.get() == other
        assert branch.get() == (main if detached else other)
    else:
        assert not head.done
    assert all(command(call)[0] != "merge" for call in git_calls)
    assert rev(repo, "HEAD") == main
    assert for_each_ref(repo) == before


def test_reads_decide_what_a_plan_writes_and_a_dry_run_prints_it(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    remotes.write_configs(
        ConfigSet("branch.a.remote", "origin"), ConfigSet("branch.b.remote", "mirror")
    )
    before = {name: rev(remotes, f"refs/heads/{name}") for name in "ab"}
    plan = Plan(remotes)
    remote_of = {
        name: plan.add(ConfigValue(f"branch.{name}.remote")) for name in ("a", "b", "main")
    }

    plan.execute(dry_run=True)
    pushes = [
        plan.add(Push(remote, name)) for name, node in remote_of.items() if (remote := node.get())
    ]
    git_calls.clear()
    plan.execute(dry_run=True)

    assert str(plan) == (
        "Plan (dry run)\n"
        "  Batch: in-process\n"
        "    ConfigValue branch.a.remote: ok\n"
        "    ConfigValue branch.b.remote: ok\n"
        "    ConfigValue branch.main.remote: ok\n"
        "  Push a to origin: would run\n"
        "  Push b to mirror: would run"
    )
    assert plan.state().would_run == tuple(pushes)
    assert plan.state().not_run == ()
    assert [call for call in git_calls if command(call)[0] in WRITES] == []
    assert not any(push.done for push in pushes)
    assert {name: rev(remotes, f"refs/heads/{name}") for name in "ab"} == before
    # Then for real: the reads aren't made again, the pushes run.
    git_calls.clear()
    plan.execute()
    assert [command(call)[0] for call in git_calls] == ["push", "push"]
    assert all(push.done for push in pushes)


def test_a_read_after_a_write_it_may_read_stays_unknown(remotes: Git) -> None:
    plan = Plan(remotes)
    first = plan.add(RevParse("a"))
    update = plan.add(UpdateRef(RefUpdate("refs/heads/a", Ancestor("main", 1))))
    after = plan.add(RevParse("a"))
    other = plan.add(RevParse("b"))
    shouted = plan.add(Map(shout, after))

    plan.execute(dry_run=True)

    # The read of b, after no write of b, runs with the first read of a, as a real run would
    # run it; the second read of a would answer from before the update, so it doesn't run,
    # nor does what reads it.
    assert str(plan) == (
        "Plan (dry run)\n"
        "  Batch: in-process\n"
        "    RevParse a: ok\n"
        "    RevParse b: ok\n"
        "  UpdateRef refs/heads/a main~1: would run\n"
        "  RevParse a: not run, after UpdateRef refs/heads/a main~1\n"
        "  Map shout(<RevParse a>): not run, needs RevParse a  (it may add reads)"
    )
    state = plan.state()
    assert (state.ran, state.would_run, state.not_run) == (
        (first, other),
        (update,),
        (after, shouted),
    )
    assert first.get() == rev(remotes, "main")
    assert rev(remotes, "refs/heads/a") == rev(remotes, "main")


@pytest.mark.parametrize("dry_first", [False, True])
def test_a_real_run_after_a_dry_run_gives_what_a_plain_one_does(
    remotes: Git, git_calls: list[GitCall], dry_first: bool
) -> None:
    main = rev(remotes, "main")
    plan = Plan(remotes)
    first = plan.add(RevParse("a"))
    plan.add(UpdateRef(RefUpdate("refs/heads/a", Ancestor("main", 1))))
    after = plan.add(RevParse("a"))
    other = plan.add(RevParse("b"))
    name = plan.add(ConfigValue("user.name"))
    shouted = plan.add(Map(shout, after))
    plan.add(WriteConfig(ConfigSet("user.name", "Changed")))
    changed = plan.add(ConfigValue("user.name"))
    if dry_first:
        plan.execute(dry_run=True)
        ran = {first, other, name}
        assert {node for node in plan.order() if node.done and node in plan.ops} == ran
    git_calls.clear()

    plan.execute()

    assert first.get() == main
    assert after.get() == rev(remotes, "main~1")
    assert other.get() == main
    assert name.get() != "Changed"
    assert shouted.get() == rev(remotes, "main~1").upper()
    assert changed.get() == "Changed"
    assert rev(remotes, "refs/heads/a") == rev(remotes, "main~1")


def test_a_read_that_must_run_doesnt_in_a_dry_run(repo: Git) -> None:
    plan = Plan(repo)
    name = plan.add(ConfigValue("user.name"))
    bare = plan.add(ConfigValue("core.bare", pure=False))
    shouted = plan.add(Map(shout, bare))
    named = plan.add(Map(shout, name))

    plan.execute(dry_run=True)

    assert str(plan) == (
        "Plan (dry run)\n"
        "  ConfigValue user.name: ok\n"
        "  ConfigValue core.bare: would run\n"
        f"  Map shout({name.get()}): ok\n"
        "  Map shout(<ConfigValue core.bare>): not run, needs ConfigValue core.bare  (it may add reads)"
    )
    assert plan.state().would_run == (bare,)
    assert named.get() == str(name.get()).upper()
    assert not shouted.done


def test_a_dry_run_runs_the_pushes_probes(remotes: Git) -> None:
    plan = interleaved_pushes(remotes)

    plan.execute(dry_run=True)

    pushes = [node for node in plan.ops if isinstance(node, Push)]
    assert all(push.refspecs.done for push in pushes)
    assert plan.state().would_run == tuple(pushes)


def test_a_failed_read_fails_alone_in_a_dry_run(repo: Git) -> None:
    # As in a run: the write that needs none of it would run; what needs it is left.
    repo.write_configs(ConfigSet("example.flag", "maybe"))
    plan = Plan(repo)
    flag = plan.add(ConfigValue("example.flag").as_bool())
    plan.add(WriteConfig(ConfigSet("example.other", "x")))
    plan.add(Map(shout, Map(str, flag)))
    plan.add(WriteConfig(ConfigSet("example.copy", "y"), after=[flag]))

    with pytest.raises(ExecutionException) as raised:
        plan.execute(dry_run=True)

    assert raised.value.node is flag
    assert str(plan) == (
        "Plan (dry run)\n"
        "  TypedConfig example.flag --type=bool: failed: GitError\n"
        "  WriteConfig example.other=x: would run\n"
        "  Map str(<TypedConfig example.flag --type=bool>): not run, needs TypedConfig"
        " example.flag --type=bool\n"
        "  Map shout(<Map str(<TypedConfig example.flag --type=bool>)>): not run, needs Map"
        " str(<TypedConfig example.flag --type=bool>)\n"
        "  WriteConfig example.copy=y: not run, needs TypedConfig example.flag --type=bool"
    )


def test_a_second_dry_run_doesnt_read_again(repo: Git, git_calls: list[GitCall]) -> None:
    git = Git(repo.directory, backend=Backend.GIT)
    plan = Plan(git)
    plan.add(ConfigValue("user.name"))
    plan.execute(dry_run=True)
    plan.add(RevParse("main"))
    git_calls.clear()

    plan.execute(dry_run=True)

    assert [command(call)[0] for call in git_calls] == ["cat-file"]  # the RevParse alone


def copy_to(head: str) -> RefUpdate:
    return RefUpdate("refs/heads/copy", head)


def hook(git: Git, name: str) -> None:
    """Install a hook that logs its name, in git's sh on every system."""
    path = Path(git.directory) / ".git" / "hooks" / name
    script = f'echo "{name}" >> "$(git rev-parse --git-dir)/hooks.log"'
    path.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    path.chmod(0o755)


def objects(git: Git) -> list[Path]:
    """The files of the repository's object store."""
    store = Path(git.directory) / ".git" / "objects"
    return sorted(path for path in store.rglob("*") if path.is_file())


@pytest.mark.parametrize("backend", [Backend.GIT, Backend.SMART])
def test_a_dry_run_changes_nothing_and_runs_no_hook(
    remotes: Git,
    git_calls: list[GitCall],
    backend: Backend,
    git_version: tuple[int, int, int],
) -> None:
    git = Git(remotes.directory, backend=backend)
    for name in ("reference-transaction", "pre-push", "pre-commit", "post-checkout"):
        hook(git, name)
    (Path(git.directory) / "new").write_bytes(b"new\n")
    state = (
        for_each_ref(git),
        config_list(git),
        [ls_remote(git, remote).refs for remote in ("origin", "mirror")],
        status(git, untracked="all").entries,
        objects(git),
    )
    plan = Plan(git)
    head = plan.add(RevParse("HEAD"))
    fetched = plan.add(Fetch("mirror"))  # its own dry run: early, as it reads what all write
    plan.add(WriteConfig(ConfigSet("example.key", "value")))
    plan.add(ConfigValue("example.key"))
    plan.add(UpdateRef(Map(copy_to, head)))
    plan.add(BranchCreate(CreateBranch("made", "main")))
    plan.add(BranchDelete("b", force=True))
    plan.add(VerifyRefs({"refs/heads/a": None}))
    plan.add(RefTransaction({"refs/heads/a": None}))
    plan.add(Push("origin", "a", force=True))
    plan.add(Commit("planned", allow_empty=True))
    plan.add(Switch(create=CreateBranch("other", "main")))
    git_calls.clear()

    plan.execute(dry_run=True)

    assert head.done
    if git_version >= (2, 41):
        assert fetched.get() == ()
    else:  # git can't report what it would fetch, so it would run, as a write does
        assert fetched in plan.state().would_run
    fetches = [call for call in git_calls if "fetch" in call]
    assert all("--dry-run" in call for call in fetches)
    assert [call for call in git_calls if command(call)[0] in WRITES] == []
    assert state == (
        for_each_ref(git),
        config_list(git),
        [ls_remote(git, remote).refs for remote in ("origin", "mirror")],
        status(git, untracked="all").entries,
        objects(git),
    )
    assert not (Path(git.directory) / ".git" / "hooks.log").exists()


def updated(report: tuple[FetchRef, ...] | None) -> list[str]:
    return [] if report is None else [ref.ref for ref in report]


def remote_only_commit(git: Git) -> str:
    """A commit only mirror has, on its branch a."""
    mirror = Git(Path(git.directory).parent / "mirror.git")
    made = commit_tree(mirror, rev(mirror, "refs/heads/a^{tree}"), [rev(mirror, "a")], "new\n")
    update_ref(mirror, [RefUpdate("refs/heads/a", made)])
    return made


@pytest.mark.needs_git(2, 41, reason="for fetch --porcelain")
def test_a_fetch_runs_its_own_dry_run(remotes: Git, git_calls: list[GitCall]) -> None:
    made = remote_only_commit(remotes)
    old = rev(remotes, "refs/remotes/mirror/a")
    plan = Plan(remotes)
    fetched = plan.add(Fetch("mirror"))
    tracked = plan.add(RevParse("refs/remotes/mirror/a"))
    refs = plan.add(Map(updated, fetched))
    git_calls.clear()

    plan.execute(dry_run=True)

    lines = str(plan).splitlines()
    assert lines[:2] == [
        "Plan (dry run)",
        f"  Fetch mirror: would update refs/remotes/mirror/a {old[:7]} -> {made[:7]}",
    ]
    # The fetch would move what the read reads: it reads it as the fetch would leave it.
    assert lines[-2] == "  RevParse refs/remotes/mirror/a: ok (as after Fetch mirror)"
    assert tracked.get() == made
    assert refs.get() == ["refs/remotes/mirror/a"]
    assert fetched.get() == (
        FetchRef("refs/remotes/mirror/a", FetchStatus.FAST_FORWARD, old, made),
    )
    assert rev(remotes, "refs/remotes/mirror/a") == old
    # Its `git remote`, its fetch, and a `git remote` for the remotes' HEADs it may set.
    fetch = command(git_calls[1])[0]
    assert [command(call)[0] for call in git_calls] == ["remote", fetch, "remote"]
    # A real run fetches, and runs again what read the dry run's report.
    git_calls.clear()
    plan.execute()
    assert fetched.get() is None
    assert refs.get() == []
    assert tracked.get() == made
    assert [call for call in git_calls if "--dry-run" in call] == []


@pytest.mark.needs_git(2, 41, reason="for fetch --porcelain")
def test_a_map_left_by_a_failed_read_keeps_no_fetch_from_its_dry_run(remotes: Git) -> None:
    # A Map whose input failed is left in a real run too, adding nothing: a fetch after it
    # runs as it would without it, so its dry run does too.
    remotes.write_configs(ConfigSet("example.flag", "maybe"))
    plan = Plan(remotes)
    flag = plan.add(ConfigValue("example.flag").as_bool())
    left = plan.add(Map(str, flag))
    fetched = plan.add(Fetch("mirror"))

    with pytest.raises(ExecutionException):
        plan.execute(dry_run=True)

    assert plan.state().not_run == (left,)
    assert fetched.done


@pytest.mark.needs_git(2, 41, reason="for fetch --porcelain")
def test_a_read_added_after_a_dry_run_fetch_reads_as_after_it_in_the_next(
    remotes: Git,
) -> None:
    # The fetch is done, as its own dry run: the next dry run still hasn't fetched, so it
    # answers as after the fetch too, not with the ref as it is.
    made = remote_only_commit(remotes)
    plan = Plan(remotes)
    plan.add(Fetch("mirror"))
    plan.execute(dry_run=True)
    tip = plan.add(RevParse("refs/remotes/mirror/a"))

    plan.execute(dry_run=True)

    assert tip.get() == made
    assert str(plan).splitlines()[-1] == (
        "  RevParse refs/remotes/mirror/a: ok (as after Fetch mirror)"
    )


def test_a_fetch_git_cant_report_would_run(
    remotes: Git, monkeypatch: pytest.MonkeyPatch, git_version: tuple[int, int, int]
) -> None:
    if git_version >= (2, 41):
        monkeypatch.setattr("git_client.remotes._PORCELAIN", "--no-such-option")
    old = rev(remotes, "refs/remotes/mirror/a")
    remote_only_commit(remotes)
    plan = Plan(remotes)
    fetched = plan.add(Fetch("mirror"))
    plan.add(RevParse("refs/remotes/mirror/a"))
    plan.add(Map(updated, fetched))

    plan.execute(dry_run=True)

    assert str(plan) == (
        "Plan (dry run)\n"
        "  Fetch mirror: would run\n"
        "  RevParse refs/remotes/mirror/a: not run, after Fetch mirror\n"
        "  Map updated(<Fetch mirror>): not run, needs Fetch mirror  (it may add reads)"
    )
    assert plan.state().would_run == (fetched,)
    assert rev(remotes, "refs/remotes/mirror/a") == old
