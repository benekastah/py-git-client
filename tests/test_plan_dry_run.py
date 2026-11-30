"""A plan's dry run: its reads run, its writes don't, and what it prints."""

from pathlib import Path

import pytest
from conftest import rev

from git_client import (
    Ancestor,
    Backend,
    ConfigSet,
    CreateBranch,
    Git,
    RefUpdate,
    config_list,
    for_each_ref,
    ls_remote,
    status,
)
from git_client.plan import (
    BranchCreate,
    BranchDelete,
    Commit,
    ConfigValue,
    ExecutionException,
    Fetch,
    Map,
    Plan,
    Push,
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
        "  Map shout(<RevParse a>): not run, needs RevParse a"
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
        "  Map shout(<ConfigValue core.bare>): not run, needs ConfigValue core.bare"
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


def test_a_failed_read_halts_a_dry_run(repo: Git) -> None:
    repo.write_configs(ConfigSet("example.flag", "maybe"))
    plan = Plan(repo)
    flag = plan.add(ConfigValue("example.flag").as_bool())
    plan.add(WriteConfig(ConfigSet("example.other", "x")))

    with pytest.raises(ExecutionException) as raised:
        plan.execute(dry_run=True)

    assert raised.value.node is flag
    assert str(plan) == (
        "Plan (dry run)\n"
        "  TypedConfig example.flag --type=bool: failed: GitError\n"
        "  WriteConfig example.other=x: not run"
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
    remotes: Git, git_calls: list[GitCall], backend: Backend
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
    plan.add(WriteConfig(ConfigSet("example.key", "value")))
    plan.add(ConfigValue("example.key"))
    plan.add(UpdateRef(Map(copy_to, head)))
    plan.add(BranchCreate(CreateBranch("made", "main")))
    plan.add(BranchDelete("b", force=True))
    plan.add(VerifyRefs({"refs/heads/a": None}))
    plan.add(Push("origin", "a", force=True))
    plan.add(Fetch("mirror"))
    plan.add(Commit("planned", allow_empty=True))
    plan.add(Switch(create=CreateBranch("other", "main")))
    git_calls.clear()

    plan.execute(dry_run=True)

    assert head.done
    assert [call for call in git_calls if command(call)[0] in WRITES] == []
    assert state == (
        for_each_ref(git),
        config_list(git),
        [ls_remote(git, remote).refs for remote in ("origin", "mirror")],
        status(git, untracked="all").entries,
        objects(git),
    )
    assert not (Path(git.directory) / ".git" / "hooks.log").exists()
