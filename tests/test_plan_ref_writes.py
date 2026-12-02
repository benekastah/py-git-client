import contextlib
import random
import shutil
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from conftest import git_version_of_tests, rev

import git_client
import git_client.plan
import git_client.plan.running
from git_client import (
    Backend,
    ConfigSet,
    CreateBranch,
    Git,
    GitError,
    Head,
    MoveBranch,
    RefUpdate,
    SetUpstream,
    Upstream,
    config_list,
    for_each_ref,
    reflog,
    rev_parse,
    status,
    symbolic_ref,
)
from git_client.plan import (
    BranchCreate,
    BranchDelete,
    BranchMove,
    BranchSetUpstream,
    ConfigValue,
    ExecutionException,
    ForEachRef,
    IsAncestor,
    Node,
    Plan,
    Reflog,
    RefTransaction,
    RevParse,
    SymbolicRef,
    SymbolicRefWrite,
    UpdateRef,
    VerifyRefs,
    WorktreeAdd,
)
from git_client.plan.resources import (
    CONFIG,
    CONFIG_BESIDES_BRANCHES,
    WORKTREES,
    BranchConfig,
    LocalRef,
    RefPattern,
    overlap,
)
from git_client.testing import GitCall
from tests.plan_helpers import git_branch, outcome

ABSENT = "0" * 40


@pytest.fixture(params=[Backend.SMART, Backend.GIT])
def client(request: pytest.FixtureRequest, remotes: Git) -> Git:
    """`remotes`' client under each backend: libgit2's reads in-process, or git's."""
    backend: Backend = request.param
    return Git(remotes.directory, backend=backend)


def counted(calls: list[GitCall], command: str) -> int:
    """How many of git_calls' run `command`."""
    return sum(1 for call in calls if command in call)


def log_transactions(git: Git) -> Path:
    """Install a reference-transaction hook (run in git's sh on every system) that logs each
    update it's given, a line each, after the state, to the returned file, and refuses, as
    prepared, any transaction that touches refs/heads/forbidden.

    Groups in threads may run the hook at once, so each run appends under a lock (mkdir is
    atomic on every system). Each run also leaves a file of its own in transactions.runs,
    beside the log: its state and lines, then "done" if it got to the end, so a failure can
    show which runs started and finished (see run_hooked)."""
    log = Path(git.directory) / "transactions.log"
    lock = Path(git.directory) / "transactions.lock"
    runs = Path(git.directory) / "transactions.runs"
    runs.mkdir()
    hook = Path(git.directory) / ".git" / "hooks" / "reference-transaction"
    hook.write_text(
        "#!/bin/sh\nlines=$(cat)\n"
        f"run='{runs.as_posix()}'/\"$1.$$\"\n"
        'echo "$1 $lines" > "$run"\n'
        f"until mkdir '{lock.as_posix()}' 2>/dev/null; do :; done\n"
        f'echo "$lines" | while read -r line; do echo "$1 $line"; done >> \'{log.as_posix()}\'\n'
        f"rmdir '{lock.as_posix()}'\n"
        'echo done >> "$run"\n'
        'if [ "$1" = prepared ]; then\n'
        '  case "$lines" in *refs/heads/forbidden*) exit 1;; esac\nfi\n',
        encoding="utf-8",
    )
    hook.chmod(0o755)
    return log


def committed(log: Path) -> list[str]:
    """The updates a log_transactions log says were committed, sorted."""
    lines = log.read_text(encoding="utf-8").splitlines()
    return sorted(line for line in lines if line.startswith("committed "))


def test_a_rounds_ref_updates_are_one_update_ref(client: Git, git_calls: list[GitCall]) -> None:
    first, second = rev(client, "HEAD~1"), rev(client, "HEAD")
    plan = Plan(client)
    before = plan.add(RevParse("a"))
    plan.add(UpdateRef(RefUpdate("refs/heads/a", first)))
    plan.add(
        UpdateRef(
            RefUpdate("refs/heads/b", first, old=second), RefUpdate("refs/heads/c", second, ABSENT)
        )
    )
    after = plan.add(RevParse("a"))
    git_calls.clear()

    plan.execute()

    assert counted(git_calls, "update-ref") == 1
    assert (before.get(), after.get()) == (second, first)
    assert rev_parse(client, "refs/heads/a", "refs/heads/b", "refs/heads/c") == [
        first,
        first,
        second,
    ]


def test_ref_updates_of_other_messages_are_other_transactions(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    first = rev(remotes, "HEAD~1")
    plan = Plan(remotes)
    plan.add(UpdateRef(RefUpdate("refs/heads/a", first), message="one"))
    plan.add(UpdateRef(RefUpdate("refs/heads/b", first), message="two"))
    plan.add(UpdateRef(RefUpdate("refs/heads/main", first), message="one"))
    git_calls.clear()

    plan.execute()

    assert counted(git_calls, "update-ref") == 2
    logs = reflog(remotes, "refs/heads/a", "refs/heads/b", "refs/heads/main")
    assert [entries[0].message for entries in logs.values()] == ["one", "two", "one"]


def test_an_update_git_refuses_fails_alone_and_halts_its_group_there(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    first, second = rev(remotes, "HEAD~1"), rev(remotes, "HEAD")
    plan = Plan(remotes)
    moved = plan.add(UpdateRef(RefUpdate("refs/heads/a", first)))
    # b is at second: its old value isn't met, so neither of the node's updates is made.
    refused = plan.add(
        UpdateRef(RefUpdate("refs/heads/c", second), RefUpdate("refs/heads/b", first, old=first))
    )
    made = plan.add(UpdateRef(RefUpdate("refs/heads/d", second, ABSENT)))
    git_calls.clear()

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is refused
    assert isinstance(refused.error, GitError)
    assert moved.done
    # As a halt would: the members after the culprit, in program order, don't run.
    assert not made.done and made.error is None
    assert made in raised.value.state.not_run
    # One transaction for all three, then each alone, up to the culprit.
    assert counted(git_calls, "update-ref") == 3
    assert rev_parse(remotes, "refs/heads/a", "refs/heads/b", "refs/heads/c", "refs/heads/d") == [
        first,
        second,
        None,
        None,
    ]

    git_calls.clear()
    with pytest.raises(ExecutionException):
        plan.execute()  # the culprit fails again, and halts again

    assert not made.done
    assert counted(git_calls, "update-ref") == 2  # the two together, then the culprit


def test_a_write_after_one_that_fails_its_check_stays_left_whatever_fails_before(
    remotes: Git,
) -> None:
    first = rev(remotes, "HEAD~1")
    plan = Plan(remotes)
    refused = plan.add(UpdateRef(RefUpdate("refs/heads/a", first, old=first)))  # a isn't there
    bad = plan.add(UpdateRef(RefUpdate("refs/heads/b", "a~1")))
    later = plan.add(UpdateRef(RefUpdate("refs/heads/c", first)))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert isinstance(refused.error, GitError)
    assert isinstance(bad.error, ValueError)
    assert later.error is None and later in raised.value.state.not_run


def test_an_update_git_wouldnt_read_fails_alone_before_git_runs(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    first = rev(remotes, "HEAD~1")
    plan = Plan(remotes)
    plan.add(UpdateRef(RefUpdate("refs/heads/a", first)))
    bad = plan.add(UpdateRef(RefUpdate("refs/heads/b", "a~1")))
    later = plan.add(UpdateRef(RefUpdate("refs/heads/c", first)))
    git_calls.clear()

    with pytest.raises(ExecutionException):
        plan.execute()

    assert isinstance(bad.error, ValueError)
    assert not later.done and later.error is None  # after the culprit: as a halt leaves it
    assert counted(git_calls, "update-ref") == 1
    assert rev(remotes, "a") == first
    assert rev_parse(remotes, "refs/heads/c") == [None]


@pytest.mark.parametrize("optimize", [True, False])
def test_a_ref_write_waits_for_a_write_of_a_ref_its_name_is_under(
    remotes: Git, optimize: bool
) -> None:
    # git can't make refs/heads/a/b while refs/heads/a exists: so the delete of a after it
    # mustn't run first, nor in its transaction.
    second = rev(remotes, "HEAD")
    plan = Plan(remotes, optimize=optimize)
    create = plan.add(UpdateRef(RefUpdate("refs/heads/a/b", second)))
    delete = plan.add(UpdateRef(RefUpdate("refs/heads/a", None)))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is create
    assert not delete.done and delete.error is None
    assert rev_parse(remotes, "refs/heads/a", "refs/heads/a/b") == [second, None]


@pytest.mark.parametrize("leased", [True, False])
def test_dry_update_ref_predicts_tip_without_updating_the_ref(remotes: Git, leased: bool) -> None:
    ref = "refs/heads/main"
    before = rev(remotes, ref)
    worktree = status(remotes).entries
    target = rev(remotes, "HEAD~1")
    plan = Plan(remotes)
    write = plan.add(UpdateRef(RefUpdate(ref, target, before if leased else None)))
    tip = plan.add(RevParse(ref))
    head = plan.add(RevParse(Head()))
    log = plan.add(Reflog(ref))

    plan.execute(dry_run=True)

    assert write in plan.state().would_run
    assert (tip.get(), head.get()) == (target, target)
    assert not log.done
    assert rev(remotes, ref) == before
    assert status(remotes).entries == worktree


def test_dry_update_ref_resolves_leases_against_prior_updates(remotes: Git) -> None:
    new_ref, old_ref = "refs/heads/dry", "refs/heads/a"
    before = rev(remotes, old_ref)
    target = rev(remotes, "HEAD~1")
    plan = Plan(remotes)
    plan.add(UpdateRef(RefUpdate(new_ref, before, ABSENT)))
    plan.add(UpdateRef(RefUpdate(old_ref, target, new_ref)))
    tip = plan.add(RevParse(old_ref))

    plan.execute(dry_run=True)

    assert tip.get() == target
    assert rev_parse(remotes, new_ref, old_ref) == [None, before]


def test_dry_update_ref_with_a_stale_lease_leaves_the_whole_transaction_unknown(
    remotes: Git,
) -> None:
    a, b = "refs/heads/a", "refs/heads/b"
    before = rev(remotes, a)
    target = rev(remotes, "HEAD~1")
    assert target != before
    plan = Plan(remotes)
    plan.add(UpdateRef(RefUpdate(a, target, target), RefUpdate(b, target)))
    read_a, read_b = plan.add(RevParse(a)), plan.add(RevParse(b))

    plan.execute(dry_run=True)

    assert not read_a.done and not read_b.done
    assert rev(remotes, a) == before


def test_dry_update_ref_leaves_a_symbolic_destination_unknown(remotes: Git) -> None:
    alias, target = "refs/heads/alias", "refs/heads/main"
    symbolic_ref(remotes, alias, target)
    before = rev(remotes, target)
    plan = Plan(remotes)
    plan.add(UpdateRef(RefUpdate(alias, rev(remotes, "HEAD~1"))))
    tip = plan.add(RevParse(alias))

    plan.execute(dry_run=True)

    assert not tip.done
    assert rev(remotes, target) == before


def test_a_write_of_head_writes_its_branch(remotes: Git) -> None:
    first, second = rev(remotes, "HEAD~1"), rev(remotes, "HEAD")
    plan = Plan(remotes)
    before = plan.add(RevParse("main"))
    plan.add(UpdateRef(RefUpdate("HEAD", first)))
    after = plan.add(RevParse("main"))

    plan.execute()

    assert (before.get(), after.get()) == (second, first)
    assert symbolic_ref(remotes, "HEAD") == "refs/heads/main"


@pytest.mark.parametrize("optimize", [True, False])
def test_a_reflog_read_sees_the_updates_before_it(remotes: Git, optimize: bool) -> None:
    first = rev(remotes, "HEAD~1")
    plan = Plan(remotes, optimize=optimize)
    before = plan.add(Reflog("refs/heads/a"))
    plan.add(UpdateRef(RefUpdate("refs/heads/a", first), message="moved"))
    after = plan.add(Reflog("refs/heads/a"))
    head = plan.add(Reflog("HEAD"))
    plan.add(UpdateRef(RefUpdate("HEAD", first), message="head moved"))
    head_after = plan.add(Reflog("HEAD"))

    plan.execute()

    assert len(after.get()) == len(before.get()) + 1
    assert after.get()[0].message == "moved"
    assert head_after.get()[0].message == "head moved"
    assert len(head_after.get()) == len(head.get()) + 1


def test_a_rounds_forced_branch_deletes_are_one_git(client: Git, git_calls: list[GitCall]) -> None:
    for name in "cde":
        git_branch(client, name, "HEAD~1")
    first = rev(client, "HEAD~1")
    plan = Plan(client)
    deletes = [plan.add(BranchDelete(name, force=True)) for name in "cde"]
    git_calls.clear()

    plan.execute()

    # One git, and nothing else: no read of the branches, whatever the backend.
    assert git_calls == [["-c", "core.abbrev=no", "branch", "-D", "--end-of-options", *"cde"]]
    assert [node.get() for node in deletes] == [first] * 3
    assert rev_parse(client, "refs/heads/c") == [None]


def test_a_branch_git_doesnt_delete_fails_alone(remotes: Git, git_calls: list[GitCall]) -> None:
    for name in "cd":
        git_branch(remotes, name)
    plan = Plan(remotes)
    deleted = plan.add(BranchDelete("c", force=True))
    missing = plan.add(BranchDelete("missing", force=True))
    also = plan.add(BranchDelete("d", force=True))
    git_calls.clear()

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is missing
    assert deleted.done and also.done
    assert isinstance(missing.error, GitError)
    assert "'missing' not found" in missing.error.stderr
    assert "'c'" not in missing.error.stderr  # its own error, from a git of its own
    assert counted(git_calls, "branch") == 2
    assert rev_parse(remotes, "refs/heads/c", "refs/heads/d") == [None, None]


def test_a_lock_on_one_branch_fails_only_its_delete(
    remotes: Git, git_calls: list[GitCall], git_version: tuple[int, int, int]
) -> None:
    for name in "cd":
        git_branch(remotes, name)
    lock = Path(remotes.directory) / ".git" / "refs" / "heads" / "c.lock"
    lock.write_bytes(b"")
    plan = Plan(remotes)
    deleted = plan.add(BranchDelete("d", force=True))
    locked = plan.add(BranchDelete("c", force=True))
    after = plan.add(BranchDelete("e", force=True))  # never made: but left, not failed
    git_calls.clear()

    with pytest.raises(ExecutionException):
        plan.execute()
    lock.unlink()

    # git deletes none of a group it can't lock all of (from 2.44: before, it deletes one at
    # a time, d before it fails at c): each it didn't delete runs again alone, in program
    # order, up to the first that fails.
    assert counted(git_calls, "branch") == (3 if git_version >= (2, 44) else 2)
    assert isinstance(locked.error, GitError)
    assert deleted.done
    assert not after.done and after.error is None
    assert rev_parse(remotes, "refs/heads/c", "refs/heads/d") == [rev(remotes, "HEAD"), None]


def test_a_delete_the_hook_refuses_fails_alone_and_halts_its_group_there(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    for name in ("d", "forbidden", "e"):
        git_branch(remotes, name)
    log_transactions(remotes)  # refuses any transaction of refs/heads/forbidden: git fails
    plan = Plan(remotes)
    deleted = plan.add(BranchDelete("d", force=True))
    refused = plan.add(BranchDelete("forbidden", force=True))
    left = plan.add(BranchDelete("e", force=True))
    git_calls.clear()

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is refused
    assert deleted.get() == rev(remotes, "main")
    assert isinstance(refused.error, GitError)
    assert left in raised.value.state.not_run
    # The three, then each alone up to the refused one.
    assert counted(git_calls, "branch") == 3
    assert rev_parse(remotes, "refs/heads/d", "refs/heads/e") == [None, rev(remotes, "main")]


def test_deletes_without_force_each_wait_for_the_one_before(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    for name in "cd":
        git_branch(remotes, name, "HEAD~1")
    plan = Plan(remotes)
    deletes = [plan.add(BranchDelete(name)) for name in "cd"]
    git_calls.clear()

    plan.execute()

    # Each reads every ref (its upstream may be any), which the other writes.
    assert counted(git_calls, "branch") == 2
    assert [node.get() for node in deletes] == [rev(remotes, "HEAD~1")] * 2


@pytest.mark.parametrize("optimize", [True, False])
def test_a_branch_delete_removes_its_config_after_the_reads_before_it(
    remotes: Git, optimize: bool
) -> None:
    remotes.write_configs(ConfigSet("branch.a.remote", "origin"))
    plan = Plan(remotes, optimize=optimize)
    before = plan.add(ConfigValue("branch.a.remote"))
    plan.add(BranchDelete("a", force=True))
    after = plan.add(ConfigValue("branch.a.remote"))

    plan.execute()

    assert (before.get(), after.get()) == ("origin", None)


@pytest.mark.parametrize("optimize", [True, False])
def test_branch_creates_moves_and_upstreams_are_read_after_them(
    client: Git, optimize: bool
) -> None:
    plan = Plan(client, optimize=optimize)
    plan.add(BranchCreate(CreateBranch("c", "a", track=False)))
    no_upstream = plan.add(RevParse(Upstream("c"), symbolic_full_name=True))
    plan.add(BranchSetUpstream(SetUpstream("c", "origin/a")))
    upstream = plan.add(RevParse(Upstream("c"), symbolic_full_name=True))
    plan.add(BranchMove(MoveBranch("c", "d")))
    moved = plan.add(RevParse(Upstream("d"), symbolic_full_name=True))
    gone = plan.add(RevParse("refs/heads/c"))
    plan.add(BranchMove(MoveBranch("main", "trunk")))
    head = plan.add(RevParse("HEAD", symbolic_full_name=True))
    plan.add(BranchCreate(CreateBranch("e", Head())))
    created = plan.add(RevParse("e"))

    plan.execute()

    assert no_upstream.get() is None
    assert upstream.get() == moved.get() == "refs/remotes/origin/a"
    assert gone.get() is None
    assert head.get() == "refs/heads/trunk"
    assert created.get() == rev(client, "trunk")


@pytest.mark.parametrize("optimize", [True, False])
def test_a_move_of_heads_branch_orders_the_config_reads_that_depend_on_it(
    client: Git, optimize: bool
) -> None:
    (Path(client.directory) / ".git" / "trunk.inc").write_text("[x]\n\ty = on trunk\n")
    client.write_configs(ConfigSet("includeIf.onbranch:trunk.path", "trunk.inc"))
    plan = Plan(client, optimize=optimize)
    before = plan.add(ConfigValue("x.y"))
    plan.add(BranchMove(MoveBranch("main", "trunk")))
    after = plan.add(ConfigValue("x.y"))

    plan.execute()

    assert (before.get(), after.get()) == (None, "on trunk")


@pytest.mark.parametrize("optimize", [True, False])
def test_a_symbolic_ref_write_orders_the_reads_through_it(remotes: Git, optimize: bool) -> None:
    symbolic_ref(remotes, "refs/remotes/origin/HEAD", "refs/remotes/origin/a")
    plan = Plan(remotes, optimize=optimize)
    before = plan.add(RevParse("origin", symbolic_full_name=True))
    plan.add(SymbolicRefWrite("refs/remotes/origin/HEAD", "refs/remotes/origin/b"))
    after = plan.add(RevParse("origin", symbolic_full_name=True))
    target = plan.add(SymbolicRef("refs/remotes/origin/HEAD"))
    plan.add(SymbolicRefWrite("HEAD", "refs/heads/a", message="to a"))
    head = plan.add(RevParse("HEAD", symbolic_full_name=True))
    logged = plan.add(Reflog("HEAD"))

    plan.execute()

    assert before.get() == "refs/remotes/origin/a"
    assert after.get() == target.get() == "refs/remotes/origin/b"
    assert head.get() == "refs/heads/a"
    assert logged.get()[0].message == "to a"


@pytest.mark.parametrize(
    "node",
    [
        # A plan takes only refs named HEAD to be symbolic, and a remote's under its refs.
        SymbolicRefWrite("refs/heads/sym", "refs/heads/a"),
        SymbolicRefWrite("refs/remotes/origin/HEAD", "refs/remotes/mirror/a"),
        # git would expand the name to the branch checked out before.
        BranchDelete("@{-1}", force=True),
        BranchCreate(CreateBranch("@{-1}", "main")),
        BranchMove(MoveBranch("a", "@{-1}")),
        BranchSetUpstream(SetUpstream("a", "@{-1}")),
    ],
    ids=repr,
)
def test_a_write_the_plan_cant_declare_fails_before_git_runs(
    remotes: Git, git_calls: list[GitCall], node: Node[object]
) -> None:
    plan = Plan(remotes)
    plan.add(node)
    git_calls.clear()

    with pytest.raises(ExecutionException):
        plan.execute()

    assert isinstance(node.error, ValueError)
    assert git_calls == []


def test_a_rounds_ref_checks_are_one_transaction_changing_nothing(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    second = rev(remotes, "HEAD")
    refs = for_each_ref(remotes)
    plan = Plan(remotes)
    plan.add(VerifyRefs({"refs/heads/a": second}))
    plan.add(VerifyRefs({"refs/heads/b": second, "refs/heads/none": None}))
    plan.add(VerifyRefs({"refs/heads/a": second}))  # verified once
    git_calls.clear()

    plan.execute()

    assert counted(git_calls, "update-ref") == 1
    assert for_each_ref(remotes) == refs


def test_a_ref_check_that_fails_fails_alone_and_holds_back_what_waits_for_it(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    first, second = rev(remotes, "HEAD~1"), rev(remotes, "HEAD")
    lock = Path(remotes.directory) / ".git" / "refs" / "heads" / "main.lock"
    lock.write_bytes(b"")
    plan = Plan(remotes)
    passed = plan.add(VerifyRefs({"refs/heads/a": second}))
    moved = plan.add(VerifyRefs({"refs/heads/b": first}))
    locked = plan.add(VerifyRefs({"refs/heads/main": second}))
    held = plan.add(UpdateRef(RefUpdate("refs/heads/c", second), after=[moved]))
    git_calls.clear()

    with pytest.raises(ExecutionException) as raised:
        plan.execute()
    lock.unlink()

    assert raised.value.node is moved
    assert passed.done
    assert isinstance(moved.error, GitError) and isinstance(locked.error, GitError)
    assert not held.done and held.error is None
    assert counted(git_calls, "update-ref") == 4  # all three, then each alone
    assert rev_parse(remotes, "refs/heads/c") == [None]


@pytest.mark.parametrize("optimize", [True, False])
def test_a_ref_check_sees_the_writes_before_it(remotes: Git, optimize: bool) -> None:
    first = rev(remotes, "HEAD~1")
    plan = Plan(remotes, optimize=optimize)
    plan.add(UpdateRef(RefUpdate("refs/heads/a", first)))
    plan.add(BranchDelete("b", force=True))
    plan.add(VerifyRefs({"refs/heads/a": first, "refs/heads/b": None}))

    plan.execute()


@pytest.mark.parametrize(
    ("stale", "delete"),
    [
        (None, False),
        (None, True),
        ("refs/heads/a", False),
        ("refs/heads/main", False),
        ("refs/heads/b", False),
    ],
    ids=["update", "delete", "stale-input", "unexpected-input", "stale-target"],
)
def test_a_ref_transaction_checks_every_lease_before_updating(
    remotes: Git, git_calls: list[GitCall], stale: str | None, delete: bool
) -> None:
    first, second = rev(remotes, "HEAD~1"), rev(remotes, "HEAD")
    refs: dict[str, str | None] = {
        "refs/heads/a": first if stale == "refs/heads/a" else second,
        "refs/heads/absent": None,
    }
    if stale == "refs/heads/main":
        refs[stale] = None
    new = None if delete else first
    update = RefUpdate("refs/heads/b", new, first if stale == "refs/heads/b" else second)
    plan = Plan(remotes)
    publish = plan.add(RefTransaction(refs, update=update))
    git_calls.clear()

    if stale is None:
        plan.execute()
        assert publish.done
    else:
        with pytest.raises(ExecutionException) as failed:
            plan.execute()
        assert failed.value.node is publish
        assert isinstance(publish.error, GitError)
        assert stale in publish.error.stderr

    assert counted(git_calls, "update-ref") == 1
    assert rev_parse(remotes, "refs/heads/b") == [new if stale is None else second]


def test_a_ref_transaction_can_publish_to_an_absent_ref(remotes: Git) -> None:
    second = rev(remotes, "HEAD")
    plan = Plan(remotes)
    plan.add(
        RefTransaction({"refs/heads/a": second}, update=RefUpdate("refs/heads/new", second, ABSENT))
    )

    plan.execute()

    assert rev(remotes, "refs/heads/new") == second


def test_a_verify_only_ref_transaction_aborts_and_runs_alone(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    second = rev(remotes, "HEAD")
    before = reflog(remotes, "refs/heads/a")
    log = log_transactions(remotes)
    refs = {"refs/heads/a": second, "refs/heads/absent": None}
    plan = Plan(remotes)
    for _ in range(2):
        plan.add(RefTransaction(refs))
    git_calls.clear()

    plan.execute()

    assert counted(git_calls, "update-ref") == 2
    states = {line.split()[0] for line in log.read_text(encoding="utf-8").splitlines()}
    # Git 2.54 and newer also run the hook as "preparing", before taking the locks.
    assert states - {"preparing"} == {"prepared", "aborted"}
    assert reflog(remotes, "refs/heads/a") == before


def test_a_ref_transaction_updates_the_named_symbolic_ref(remotes: Git) -> None:
    first, second = rev(remotes, "HEAD~1"), rev(remotes, "HEAD")
    alias = "refs/remotes/origin/HEAD"
    target = "refs/remotes/origin/a"
    # Unlike a dereferencing update, a no-deref update replaces the symbolic ref.
    symbolic_ref(remotes, alias, target)
    plan = Plan(remotes)
    plan.add(RefTransaction({}, update=RefUpdate(alias, first, second)))

    plan.execute()

    assert rev_parse(remotes, alias, target) == [first, second]


def test_a_ref_transaction_takes_a_dangling_symref_as_git_does(remotes: Git) -> None:
    second = rev(remotes, "HEAD")
    alias = "refs/remotes/origin/HEAD"
    target = "refs/remotes/origin/missing"
    symbolic_ref(remotes, alias, target)
    verify, update = Plan(remotes), Plan(remotes)
    verified = verify.add(RefTransaction({alias: None}))
    updated = update.add(RefTransaction({}, update=RefUpdate(alias, second, ABSENT)))

    if git_version_of_tests() >= (2, 52):
        # Git 2.52 refuses a zero lease on a dangling symbolic ref that isn't dereferenced:
        # the symbolic ref itself exists, and an update would clobber it (git's 450fc2bace).
        for plan, node in ((verify, verified), (update, updated)):
            with pytest.raises(ExecutionException) as raised:
                plan.execute()
            error = raised.value.state.failed[node]
            assert isinstance(error, GitError)
            assert "dangling symref already exists" in str(error)
        assert symbolic_ref(remotes, alias) == target
    else:
        # Older git resolves it to no object ID, which the zero lease expects.
        verify.execute()
        assert symbolic_ref(remotes, alias) == target
        update.execute()
        assert rev_parse(remotes, alias, target) == [second, None]


@pytest.mark.parametrize("also_verified", [True, False], ids=["duplicate", "unleased"])
def test_a_ref_transaction_requires_one_lease_for_its_update(
    remotes: Git, git_calls: list[GitCall], also_verified: bool
) -> None:
    ref = "refs/heads/a"
    first, second = rev(remotes, "HEAD~1"), rev(remotes, "HEAD")
    refs = {ref: second} if also_verified else {}
    plan = Plan(remotes)
    lease = second if also_verified else None
    update = plan.add(RefTransaction(refs, update=RefUpdate(ref, first, lease)))
    git_calls.clear()

    with pytest.raises(ExecutionException):
        plan.execute()

    assert isinstance(update.error, ValueError)
    assert counted(git_calls, "update-ref") == 0
    assert rev(remotes, "a") == second


def hooked_plan(git: Git, **options: bool) -> tuple[Plan, list[Node[object]]]:
    """A plan of ref writes, a read among them, the last refused by log_transactions' hook."""
    first = rev(git, "HEAD~1")
    git_branch(git, "x")
    plan = Plan(git, **options)
    nodes: list[Node[object]] = [
        plan.add(UpdateRef(RefUpdate("refs/heads/a", first))),
        plan.add(RevParse("b")),
        plan.add(UpdateRef(RefUpdate("refs/heads/b", first))),
        plan.add(BranchDelete("x", force=True)),
        plan.add(VerifyRefs({"refs/heads/main": rev(git, "HEAD")})),
        plan.add(UpdateRef(RefUpdate("refs/heads/forbidden", first))),
    ]
    return plan, nodes


def run_hooked(
    remotes: Git, tmp_path: Path, name: str, **options: bool
) -> tuple[Path, list[str], str]:
    """hooked_plan's run in a copy of `remotes`: the hook's log, each node's outcome, and a
    diagnosis to show if the test fails: what the plan ran, each node's error, the branches
    left, and each of the hook's runs (see log_transactions)."""
    copy = tmp_path / name
    shutil.copytree(remotes.directory, copy)
    git = Git(copy)
    log = log_transactions(git)
    plan, nodes = hooked_plan(git, **options)
    with pytest.raises(ExecutionException):
        plan.execute()
    errors = [f"  {node.describe()}: {node.error!s}" for node in nodes if node.error is not None]
    branches = sorted(ref for ref in for_each_ref(git) if ref.startswith("refs/heads/"))
    runs = sorted((copy / "transactions.runs").iterdir(), key=lambda run: run.stat().st_mtime_ns)
    unfinished = [
        run.name for run in runs if not run.read_text(encoding="utf-8").endswith("done\n")
    ]
    diagnosis = "\n".join(
        [
            f"--- {name} ---",
            str(plan),
            "Errors:",
            *errors,
            f"Branches after: {branches}",
            f"Lock left: {(copy / 'transactions.lock').exists()}",
            f"Hook runs: {len(runs)}, unfinished: {unfinished}",
            "Log:",
            log.read_text(encoding="utf-8"),
        ]
    )
    return log, [outcome(node) for node in nodes], diagnosis


@pytest.mark.parametrize(
    "taking_turns",
    sorted({git_client.plan.running._WRITING_CONFIG_STOPS_READS, True}),  # pyright: ignore[reportPrivateUsage]
    ids=lambda taking_turns: "every-group-in-turn" if taking_turns else "own",
)
def test_the_reference_transaction_hook_runs_as_program_order_runs_it(
    remotes: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, taking_turns: bool
) -> None:
    # As on Windows too, where the round's groups take turns beside the branch delete's
    # config write, in the calling thread: the update-ref batch, failing at its last node,
    # still leaves the delete before it in program order to run.
    monkeypatch.setattr(git_client.plan.running, "_WRITING_CONFIG_STOPS_READS", taking_turns)
    in_order, in_order_outcomes, in_order_why = run_hooked(
        remotes, tmp_path, "in-order", optimize=False
    )
    hooked, hooked_outcomes, hooked_why = run_hooked(remotes, tmp_path, "hooked", safe_hooks=False)
    batched, batched_outcomes, batched_why = run_hooked(remotes, tmp_path, "batched")
    # Shown on a failure: what each run did.
    why = f"{in_order_why}\n{hooked_why}\n{batched_why}"

    # Without safe hooks, every hook-running node is a barrier: the hook runs exactly so.
    assert hooked.read_text(encoding="utf-8") == in_order.read_text(encoding="utf-8"), why
    # Batched, it sees fewer transactions, but the same updates committed, and its refusal
    # fails the same node.
    assert committed(batched) == committed(in_order), why
    assert committed(in_order), why  # it ran
    assert batched_outcomes == hooked_outcomes == in_order_outcomes, why
    assert in_order_outcomes[-1] == "failed: GitError", why


def test_a_ref_overlaps_the_refs_its_name_is_under_or_over() -> None:
    assert overlap([LocalRef("refs/heads/a")], [LocalRef("refs/heads/a/b")])
    assert overlap([LocalRef("refs/heads/a/b/c")], [LocalRef("refs/heads/a")])
    assert not overlap([LocalRef("refs/heads/a")], [LocalRef("refs/heads/ab")])
    assert not overlap([LocalRef("refs/heads/a")], [LocalRef("refs/heads/b")])


def test_what_a_branchs_config_overlaps() -> None:
    assert overlap([BranchConfig("a")], [CONFIG])
    assert overlap([CONFIG], [BranchConfig("a")])
    assert overlap([CONFIG_BESIDES_BRANCHES], [CONFIG])
    assert not overlap([BranchConfig("a")], [BranchConfig("b")])
    assert not overlap([BranchConfig("a")], [CONFIG_BESIDES_BRANCHES])


def test_branch_writes_git_refuses_for_another_worktree_read_the_worktrees(remotes: Git) -> None:
    plan = Plan(remotes)
    reads_worktrees = [
        BranchDelete("a", force=True),
        BranchDelete("a"),
        BranchCreate(CreateBranch("a", "main", force=True)),
        BranchMove(MoveBranch("a", "c")),
    ]

    for node in reads_worktrees:
        assert WORKTREES in set(node.reads(plan) or ()), node
    # git points every worktree's HEAD that was on the old name at the new one.
    assert WORKTREES in set(BranchMove(MoveBranch("a", "c")).writes(plan))
    assert WORKTREES not in set(BranchCreate(CreateBranch("a", "main")).reads(plan) or ())


@pytest.mark.parametrize("optimize", [True, False])
def test_a_branch_checked_out_in_another_worktree_isnt_deleted(
    remotes: Git, tmp_path: Path, optimize: bool
) -> None:
    git_branch(remotes, "c")
    plan = Plan(remotes, optimize=optimize)
    plan.add(WorktreeAdd(tmp_path / "other", "c"))
    refused = plan.add(BranchDelete("c", force=True))

    with pytest.raises(ExecutionException):
        plan.execute()

    assert isinstance(refused.error, GitError)
    assert rev_parse(remotes, "refs/heads/c") == [rev(remotes, "HEAD")]


def test_what_ref_writes_declare(remotes: Git) -> None:
    plan = Plan(remotes)
    head = UpdateRef(RefUpdate("HEAD", "a"))
    transaction = RefTransaction(
        {"refs/remotes/origin/HEAD": "b"},
        update=RefUpdate("refs/heads/c", "a", ABSENT),
    )
    remote_head = SymbolicRefWrite("refs/remotes/origin/HEAD", "refs/remotes/origin/a")
    delete = BranchDelete("a", force=True)
    no_track = BranchCreate(CreateBranch("c", "main", track=False))

    # A write through HEAD writes any ref; its new value reads what names it.
    assert set(head.writes(plan)) == {LocalRef("HEAD"), RefPattern("refs/")}
    assert LocalRef("refs/heads/a") in set(head.reads(plan) or ())
    assert set(transaction.writes(plan)) == {
        LocalRef("refs/remotes/origin/HEAD"),
        LocalRef("refs/heads/c"),
    }
    assert RefPattern("refs/remotes/origin/") in set(transaction.reads(plan) or ())
    assert set(remote_head.writes(plan)) == {LocalRef("refs/remotes/origin/HEAD")}
    assert set(delete.writes(plan)) == {LocalRef("refs/heads/a"), BranchConfig("a")}
    assert CONFIG not in set(delete.reads(plan))
    assert set(no_track.writes(plan)) == {LocalRef("refs/heads/c")}
    # A rename moves HEAD where it was on the old name.
    assert LocalRef("HEAD") in set(BranchMove(MoveBranch("a", "c")).writes(plan))
    assert CONFIG in set(
        BranchCreate(CreateBranch("c", "main")).reads(plan) or ()
    )  # branch.autoSetupMerge=inherit
    # Every one reads core.hooksPath, and HEAD, which config depends on (includeIf).
    writers: list[Node[object]] = [
        head,
        remote_head,
        delete,
        no_track,
        BranchMove(MoveBranch("a", "c")),
        BranchSetUpstream(SetUpstream("a", None)),
        VerifyRefs({"refs/heads/a": None}),
        transaction,
    ]
    for node in writers:
        assert {CONFIG_BESIDES_BRANCHES, LocalRef("HEAD")} <= set(node.reads(plan) or ()), node


@dataclass
class Model:
    """What a random plan's program order has made of the repository so far, so that each
    node it adds succeeds: each branch's commit, HEAD's branch."""

    branches: dict[str, str]
    head: str = "main"
    remote_heads: list[str] = field(default_factory=lambda: ["a", "b"])


NAMES = ["a", "b", "c", "d", "main"]


def random_write_node(rng: random.Random, model: Model, commits: list[str]) -> Node[object]:
    """A random ref write that succeeds, given the model (which it updates), or a read."""
    kind = rng.random()
    others = [name for name in model.branches if name != model.head]
    missing = [name for name in NAMES if name not in model.branches]
    if kind < 0.15:
        name = rng.choice([*model.branches, *missing, "HEAD"])
        branch = model.head if name == "HEAD" else name
        ref = "HEAD" if name == "HEAD" else f"refs/heads/{name}"
        new = rng.choice(commits)
        old = model.branches.get(branch, ABSENT) if rng.random() < 0.5 else None
        model.branches[branch] = new
        return UpdateRef(RefUpdate(ref, new, old), message=rng.choice([None, "m"]))
    if kind < 0.2:
        return UpdateRef(RefUpdate("refs/remotes/origin/HEAD", rng.choice(commits)))
    if kind < 0.27 and (others or missing):
        name = rng.choice(others + missing)
        start = rng.choice([*commits, *model.branches])
        track = rng.choice([False, None])
        model.branches[name] = model.branches.get(start, start)
        return BranchCreate(CreateBranch(name, start, force=True, track=track))
    if kind < 0.37 and others:
        name = rng.choice(others)
        del model.branches[name]
        return BranchDelete(name, force=True)
    if kind < 0.42 and missing:
        old = rng.choice(list(model.branches))
        new = rng.choice(missing)
        model.branches[new] = model.branches.pop(old)
        if model.head == old:
            model.head = new
        return BranchMove(MoveBranch(old, new))
    if kind < 0.47:
        return BranchSetUpstream(
            SetUpstream(rng.choice(list(model.branches)), rng.choice(["origin/a", "origin/b"]))
        )
    if kind < 0.5:
        model.head = rng.choice(list(model.branches))
        return SymbolicRefWrite("HEAD", f"refs/heads/{model.head}")
    if kind < 0.53:
        target = rng.choice(model.remote_heads)
        return SymbolicRefWrite("refs/remotes/origin/HEAD", f"refs/remotes/origin/{target}")
    if kind < 0.58:
        refs = {f"refs/heads/{name}": model.branches.get(name) for name in rng.sample(NAMES, 2)}
        return VerifyRefs(refs)
    return random_read(rng, model, commits)


def random_read(rng: random.Random, model: Model, commits: list[str]) -> Node[object]:
    """A random read of refs, a reflog, a branch's config, or ancestry."""
    kind = rng.random()
    if kind < 0.35:
        name = rng.choice([*NAMES, "HEAD", "origin", Upstream(rng.choice(NAMES))])
        return RevParse(name, symbolic_full_name=rng.random() < 0.3)
    if kind < 0.55:
        return ForEachRef(rng.choice(["refs/heads/", "refs/remotes/"]), track=rng.random() < 0.5)
    if kind < 0.7:
        return Reflog(rng.choice(["HEAD", *(f"refs/heads/{name}" for name in model.branches)]))
    if kind < 0.85:
        return ConfigValue(f"branch.{rng.choice(NAMES)}.remote")
    if kind < 0.93:
        return IsAncestor(rng.choice(commits), rng.choice([*model.branches, "HEAD"]))
    return SymbolicRef("HEAD")


def repository_state(git: Git) -> tuple[object, ...]:
    """Every ref, where HEAD and origin's HEAD point, and the branches' config."""
    refs = [(ref.name, ref.object) for ref in for_each_ref(git).values()]
    config = sorted(
        (key, value) for key, value in config_list(git).items() if key.startswith("branch.")
    )
    heads = (symbolic_ref(git, "HEAD"), symbolic_ref(git, "refs/remotes/origin/HEAD"))
    return refs, config, heads


# Seeds in parts, which the test runners share out: each a few seconds where processes are slow.
@pytest.mark.parametrize("seeds", [range(10), range(10, 20)], ids=str)
@pytest.mark.parametrize("backend", [Backend.SMART, Backend.GIT])
def test_reordering_ref_writes_gives_what_program_order_gives(
    remotes: Git, tmp_path: Path, backend: Backend, seeds: range
) -> None:
    symbolic_ref(remotes, "refs/remotes/origin/HEAD", "refs/remotes/origin/a")
    remotes.write_configs(ConfigSet("branch.a.remote", "origin"))
    # The same in every copy: asked once.
    commits = [rev(remotes, "HEAD~1"), rev(remotes, "HEAD")]
    branches = {name: rev(remotes, name) for name in ("a", "b", "main")}
    merged = 0
    for seed in seeds:
        results: list[tuple[list[str], tuple[object, ...]]] = []
        for optimize in (False, True):
            copy = tmp_path / f"{seed}-{optimize}"
            shutil.copytree(remotes.directory, copy)
            git = Git(copy, backend=backend)
            model = Model(dict(branches))
            rng = random.Random(seed)
            plan = Plan(git, optimize=optimize)
            nodes = [plan.add(random_write_node(rng, model, commits)) for _ in range(16)]
            with contextlib.suppress(ExecutionException):
                plan.execute()
            results.append(([outcome(node) for node in nodes], repository_state(git)))
            errors = [str(node.error) for node in nodes if node.error is not None]
        assert results[0] == results[1], (seed, errors)  # the reordered run's errors
        assert not any(o.startswith(("failed", "not run")) for o in results[0][0]), seed
        assert plan.optimized_cost <= plan.initial_cost, seed
        merged += plan.optimized_cost < plan.initial_cost
    assert merged  # reordering merged groups in some


def test_the_plans_ref_write_nodes_dont_shadow_git_clients_names() -> None:
    names = ("UpdateRef", "BranchCreate", "BranchDelete", "BranchMove", "BranchSetUpstream")
    for name in (*names, "SymbolicRefWrite", "VerifyRefs"):
        assert name in git_client.plan.__all__
        assert not hasattr(git_client, name)
