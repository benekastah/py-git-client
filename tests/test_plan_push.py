import contextlib
import os
import threading
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast, override

import pytest
from conftest import make_repo, rev, with_remotes

import git_client.plan.cost
import git_client.plan.pushing
import git_client.revisions
from git_client import (
    Ancestor,
    ArgumentListTooLongError,
    Backend,
    ConfigAdd,
    ConfigSet,
    Git,
    GitError,
    PushDestination,
    PushRef,
    PushRejectedError,
    PushResult,
    PushStatus,
    PushUpdate,
    RemoteError,
    Rev,
    commit,
)
from git_client.plan import (
    ConfigValue,
    ConflictingPushes,
    ExecutionException,
    Map,
    Node,
    NotExecuted,
    Plan,
    Push,
    Retry,
    TypedConfig,
    Value,
    WriteConfig,
)
from git_client.plan.pushing import RemoteRefspecs, pushed, tracking_prefixes, upstream_writes
from git_client.plan.resources import (
    CONFIG,
    Access,
    BranchConfig,
    LocalRef,
    RemoteRef,
    Resource,
    TrackingRef,
)
from git_client.testing import GitCall, RepoTemplates
from tests.plan_helpers import (
    COST_PROFILES,
    PUSH,
    Broken,
    MoveRef,
    ReadRef,
    Undeclared,
    assert_cost_reduced,
    git_branch,
    interleaved_pushes,
    interleaved_pushes_nodes,
    kind_of,
    never_checks,
    never_settles,
    outcome,
    pushes,
    refusing_branch_d,
    remote_refs,
    remote_tip,
    run_random_git_plan,
    use_profile,
)

CONFIG_LIST = ["config", "--list", "-z"]


def statuses(*nodes: Push) -> list[PushStatus]:
    """What git reported of each node's update, at each destination."""
    return [ref.status for node in nodes for d in node.get().destinations for ref in d.refs]


def test_pushes_to_a_remote_are_one_push_each_branch_alone_and_forced_as_asked(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    git_branch(remotes, "a", "HEAD~1")
    git_branch(remotes, "b", "HEAD~1")
    git_branch(remotes, "c")
    git_calls.clear()
    plan = Plan(remotes)
    forced, rejected, created = (
        plan.add(Push("origin", branch, force=branch == "a")) for branch in "abc"
    )
    dependent = plan.add(Push("origin", "c", after=[rejected]))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    (push,) = pushes(git_calls)
    assert push[:6] == [*PUSH, "--", "origin"]
    assert sorted(push[6:]) == [
        "+refs/heads/a:refs/heads/a",
        "refs/heads/b:refs/heads/b",
        "refs/heads/c:refs/heads/c",
    ]
    assert raised.value.node is rejected
    assert set(raised.value.group) == {forced, rejected, created}
    assert isinstance(raised.value.__cause__, PushRejectedError)
    assert statuses(forced, created) == [PushStatus.FORCED, PushStatus.CREATED]
    # The nodes whose refs git made answer with them, though the push as a whole failed.
    assert [forced.get().pushed, created.get().pushed] == ["refs/heads/a", "refs/heads/c"]
    with pytest.raises(NotExecuted, match="hasn't run"):
        dependent.get()
    assert remote_tip(remotes, "origin", "a") == rev(remotes, "HEAD~1")
    assert remote_tip(remotes, "origin", "b") == rev(remotes, "HEAD")


def test_a_push_waits_for_another_to_the_same_remote_past_reads(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    remotes.write_configs(ConfigSet("example.push-with-force", "on"))
    git_branch(remotes, "a", "HEAD~1")
    git_calls.clear()
    plan = Plan(remotes)
    # b is ready at once; a once its config is read, which no push conflicts with.
    forced = plan.add(Push("origin", "a", force=ConfigValue("example.push-with-force").as_bool()))
    plain = plan.add(Push("origin", "b", force=False))

    plan.execute()

    (push,) = pushes(git_calls)
    assert push[4:6] == ["--", "origin"]
    assert sorted(push[6:]) == ["+refs/heads/a:refs/heads/a", "refs/heads/b:refs/heads/b"]
    assert statuses(forced, plain) == [PushStatus.FORCED, PushStatus.UP_TO_DATE]
    assert remote_tip(remotes, "origin", "a") == rev(remotes, "HEAD~1")


def test_a_push_waits_for_a_node_that_writes_what_it_reads(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    git_branch(remotes, "c")
    git_branch(remotes, "d")
    plan = Plan(remotes)
    early = plan.add(Push("origin", "c"))
    # Changes where origin pushes to, so c must push before it, as the graph has it.
    moving = WriteConfig(
        ConfigSet("remote.origin.pushurl", "../mirror.git"), after=[ConfigValue("x.y")]
    )
    late = plan.add(Push("origin", "d", force=ConfigValue("x.z").as_bool(), after=[moving]))
    git_calls.clear()

    plan.execute()

    assert [call[-1] for call in pushes(git_calls)] == [
        "refs/heads/c:refs/heads/c",
        "refs/heads/d:refs/heads/d",
    ]
    assert statuses(early, late) == [PushStatus.CREATED] * 2
    assert remote_tip(remotes, "origin", "c") == remote_tip(remotes, "mirror", "d")
    with pytest.raises(AssertionError):
        remote_tip(remotes, "origin", "d")


def test_an_atomic_push_is_all_or_nothing(remotes: Git, git_calls: list[GitCall]) -> None:
    git_branch(remotes, "a", "HEAD~1")
    git_branch(remotes, "b", "HEAD~1")
    git_calls.clear()
    plan = Plan(remotes)
    # First: a round's groups both start (in two threads), and both run whole.
    alone = plan.add(Push("origin", "main"))
    forced = plan.add(Push("origin", "a", force=True, atomic=True))
    rejected = plan.add(Push("origin", "b", atomic=True))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    atomic, alone_push = sorted(pushes(git_calls), key=lambda call: "--atomic" not in call)
    assert atomic[:7] == [*PUSH, "--atomic", "--", "origin"]
    assert sorted(atomic[7:]) == ["+refs/heads/a:refs/heads/a", "refs/heads/b:refs/heads/b"]
    assert alone_push == [*PUSH, "--", "origin", "refs/heads/main:refs/heads/main"]
    assert set(raised.value.failures) == {forced, rejected}
    assert all(isinstance(e, PushRejectedError) for e in raised.value.failures.values())
    assert remote_tip(remotes, "origin", "a") == rev(remotes, "HEAD")
    assert statuses(alone) == [PushStatus.CREATED]


def test_a_push_with_a_lease_fails_if_the_remote_moved(remotes: Git) -> None:
    git_branch(remotes, "a", "HEAD~1")
    plan = Plan(remotes)
    stale = plan.add(Push("origin", "a", lease=rev(remotes, "HEAD~1")))
    leased = plan.add(Push("origin", "b", lease=rev(remotes, "HEAD")))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is stale
    assert isinstance(raised.value.__cause__, PushRejectedError)
    assert statuses(leased) == [PushStatus.UP_TO_DATE]


@pytest.mark.parametrize("optimize", [True, False])
def test_identical_pushes_are_one(remotes: Git, git_calls: list[GitCall], optimize: bool) -> None:
    # The second reports the first's report (it created the branch), in program order too.
    git_branch(remotes, "c")
    git_calls.clear()
    plan = Plan(remotes, optimize=optimize)
    first, again = plan.add(Push("origin", "c")), plan.add(Push("origin", "c"))

    plan.execute()

    assert len(pushes(git_calls)) == 1
    assert first.get() == again.get()
    assert statuses(again) == [PushStatus.CREATED]
    # Both answer with the state the plan reached, which is the same for either: a second
    # push run on its own would have said UP_TO_DATE, an artifact of the push it repeats.
    assert first.get().pushed == again.get().pushed == "refs/heads/c"


def test_a_ref_pushed_twice_otherwise_is_a_plan_error(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    git_calls.clear()
    plan = Plan(remotes)
    before = plan.add(Push("mirror", "b"))
    first, forced = plan.add(Push("origin", "a")), plan.add(Push("origin", "a", force=True))

    with pytest.raises(ConflictingPushes) as raised:
        plan.execute()

    assert (raised.value.first, raised.value.second) == (first, forced)
    assert git_calls == []  # before anything runs: not even the push before them
    assert plan.state().not_run == (before, first, forced)


def test_a_ref_moved_between_two_pushes_is_pushed_twice(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    git_branch(remotes, "c", "HEAD~1")
    git_calls.clear()
    plan = Plan(remotes)
    first = plan.add(Push("origin", "c"))
    plan.add(MoveRef("refs/heads/c", "HEAD"))
    again = plan.add(Push("origin", "c"))

    plan.execute()

    assert len(pushes(git_calls)) == 2
    assert statuses(first, again) == [PushStatus.CREATED, PushStatus.FAST_FORWARD]


def test_sequence_pushes_one_after_another(remotes: Git, git_calls: list[GitCall]) -> None:
    git_calls.clear()
    plan = Plan(remotes)
    first, second = plan.sequence(Push("origin", "a"), Push("origin", "b"))

    plan.execute()

    assert pushes(git_calls) == [
        [*PUSH, "--", "origin", f"refs/heads/{branch}:refs/heads/{branch}"] for branch in "ab"
    ]
    assert second.after == [first]


def test_a_push_to_a_remote_that_doesnt_exist_fails_every_branch(remotes: Git) -> None:
    plan = Plan(remotes)
    first, second = plan.add(Push("nowhere", "a")), plan.add(Push("nowhere", "b"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert set(raised.value.failures) == {first, second}
    assert all(isinstance(error, RemoteError) for error in raised.value.failures.values())


def test_a_push_that_failed_with_nothing_rejected_fails_its_branch(remotes: Git) -> None:
    # Git stops at the push URL it can't reach, having pushed to the first: every ref it
    # reported is accepted, yet the push failed.
    remotes.write_configs(
        ConfigAdd("remote.origin.pushurl", "../origin.git"),
        ConfigAdd("remote.origin.pushurl", "../missing.git"),
    )
    git_branch(remotes, "c")
    plan = Plan(remotes)
    branch = plan.add(Push("origin", "c"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is branch
    assert isinstance(raised.value.__cause__, RemoteError)
    assert remote_tip(remotes, "origin", "c") == rev(remotes, "c")


def test_a_destination_that_failed_outright_fails_its_branches(
    remotes: Git, tmp_path: Path
) -> None:
    # The second push URL's unpacker refuses the pack: git ends its report early, every ref
    # rejected, and goes on. The first took c.
    small = tmp_path / "small.git"
    git_client.clone(remotes, "../origin.git", str(small), bare=True)
    Git(small).write_configs(ConfigSet("receive.maxInputSize", "1"))
    remotes.write_configs(
        ConfigAdd("remote.origin.pushurl", "../origin.git"),
        ConfigAdd("remote.origin.pushurl", small.as_posix()),
    )
    commit(remotes, "more", allow_empty=True, quiet=True)
    git_branch(remotes, "c")
    plan = Plan(remotes)
    branch = plan.add(Push("origin", "c"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is branch
    assert isinstance(raised.value.__cause__, PushRejectedError)
    assert remote_tip(remotes, "origin", "c") == rev(remotes, "c")


@pytest.mark.parametrize("atomic", [False, True])
def test_a_push_reports_its_ref_at_each_url_and_the_whole_push(remotes: Git, atomic: bool) -> None:
    # origin pushes to both bare remotes, and mirror has d ahead of ours: d is rejected there
    # alone, or with c too where atomic, and origin takes both either way.
    git_branch(remotes, "d")
    git_client.push(remotes, "mirror", [PushUpdate("refs/heads/d", "d")])
    git_branch(remotes, "d", "HEAD~1")
    git_branch(remotes, "c")
    remotes.write_configs(
        ConfigAdd("remote.origin.pushurl", "../origin.git"),
        ConfigAdd("remote.origin.pushurl", "../mirror.git"),
    )
    plan = Plan(remotes)
    c, d = (plan.add(Push("origin", branch, atomic=atomic)) for branch in "cd")

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    rejected = raised.value.failures[d]
    assert isinstance(rejected, PushRejectedError)
    assert rejected.result is not None
    reported = [
        (place.url, {ref.target: ref.status for ref in place.refs})
        for place in rejected.result.destinations
    ]
    mirror = PushStatus.REJECTED if atomic else PushStatus.CREATED
    assert reported == [
        ("../origin.git", {"refs/heads/c": PushStatus.CREATED, "refs/heads/d": PushStatus.CREATED}),
        ("../mirror.git", {"refs/heads/c": mirror, "refs/heads/d": PushStatus.REJECTED}),
    ]
    assert remote_tip(remotes, "origin", "d") == rev(remotes, "d")
    if atomic:
        assert set(raised.value.failures) == {c, d}
        return
    assert set(raised.value.failures) == {d}
    assert c.get().result is rejected.result  # the whole push's report
    assert [(place.url, place.refs, place.done) for place in c.get().destinations] == [
        (place.url, tuple(ref for ref in place.refs if ref.target == "refs/heads/c"), True)
        for place in rejected.result.destinations
    ]


def test_a_push_that_succeeded_reports_the_whole_push(remotes: Git) -> None:
    git_branch(remotes, "c")
    plan = Plan(remotes)
    c, a = plan.add(Push("origin", "c")), plan.add(Push("origin", "a"))

    plan.execute()

    assert c.get().result is a.get().result
    assert c.get().result.returncode == 0
    ((url, (ref,)),) = [(place.url, place.refs) for place in c.get().destinations]
    assert (url, ref.target, ref.status) == ("../origin.git", "refs/heads/c", PushStatus.CREATED)
    assert sorted(ref.target for place in c.get().result.destinations for ref in place.refs) == [
        "refs/heads/a",
        "refs/heads/c",
    ]


@pytest.mark.parametrize("optimize", [True, False])
def test_a_push_takes_any_revision_to_any_ref(
    remotes: Git, git_calls: list[GitCall], optimize: bool
) -> None:
    # As push's PushUpdate: an id forced onto a, and c to a new ref t, read before c moves;
    # a's tracking ref read after its push. Pushes of ids and full ref names share a git (a
    # short name may be a remote-tracking ref, which another push may write).
    git_branch(remotes, "c")
    behind = rev(remotes, "HEAD~1")
    git_calls.clear()
    plan = Plan(remotes, optimize=optimize)
    forced = plan.add(Push("origin", PushUpdate("refs/heads/a", behind, force=True)))
    created = plan.add(Push("origin", PushUpdate("refs/heads/t", "refs/heads/c")))
    plan.add(MoveRef("refs/heads/c", behind))
    tracking = plan.add(ReadRef("refs/remotes/origin/a"))

    plan.execute()

    assert statuses(forced, created) == [PushStatus.FORCED, PushStatus.CREATED]
    assert len(pushes(git_calls)) == (1 if optimize else 2)
    assert remote_tip(remotes, "origin", "a") == behind == tracking.get()
    assert remote_tip(remotes, "origin", "t") == rev(remotes, "HEAD")


@pytest.mark.parametrize("optimize", [True, False])
def test_a_push_deletes_a_remote_ref_and_its_tracking_ref(remotes: Git, optimize: bool) -> None:
    plan = Plan(remotes, optimize=optimize)
    before = plan.add(ReadRef("refs/remotes/origin/a"))
    deleted = plan.add(Push("origin", PushUpdate("refs/heads/a", None)))
    after = plan.add(ReadRef("refs/remotes/origin/a"))

    plan.execute()

    assert statuses(deleted) == [PushStatus.DELETED]
    assert (before.get(), after.get()) == (rev(remotes, "a"), None)
    assert [name for name, _ in remote_refs(remotes)[0]] == ["refs/heads/b"]


def test_a_push_of_a_branch_is_its_update_in_full(remotes: Git, git_calls: list[GitCall]) -> None:
    git_calls.clear()
    plan = Plan(remotes)
    first = plan.add(Push("origin", "a", force=True))
    again = plan.add(Push("origin", PushUpdate("refs/heads/a", "refs/heads/a", force=True)))

    plan.execute()

    assert len(pushes(git_calls)) == 1
    assert again.get() == first.get()


@pytest.mark.parametrize(
    "update",
    [PushUpdate("refs/heads/a", None), PushUpdate("refs/heads/a", "b"), "a"],
    ids=["delete", "another source", "unforced"],
)
def test_pushes_of_one_ref_that_differ_in_their_update_conflict(
    remotes: Git, update: str | PushUpdate
) -> None:
    plan = Plan(remotes)
    first = plan.add(Push("origin", PushUpdate("refs/heads/a", "refs/heads/a", force=True)))
    second = plan.add(Push("origin", update))

    with pytest.raises(ConflictingPushes) as raised:
        plan.execute()

    assert (raised.value.first, raised.value.second) == (first, second)


def test_a_push_update_carries_its_own_force_and_lease(remotes: Git) -> None:
    update = PushUpdate("refs/heads/a", "a")
    with pytest.raises(ValueError, match="PushUpdate"):
        Push("origin", update, force=True)
    with pytest.raises(ValueError, match="PushUpdate"):
        Push("origin", update, lease="")
    plan = Plan(remotes)
    given = plan.add(Push("origin", Value(update), force=Value(True)))  # known as it runs
    plan.add(Push("mirror", update, force=ConfigValue("x.unset").as_bool(default=False)))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is given
    assert isinstance(raised.value.__cause__, ValueError)


def test_only_pushes_whose_options_agree_share_a_git(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    # set_upstream and no_verify are the process's, as atomic is: a group of each.
    for branch in "cdefg":
        git_branch(remotes, branch)
    git_calls.clear()
    plan = Plan(remotes)
    plan.add(Push("origin", "c"))
    plan.add(Push("origin", "d", no_verify=True))
    plan.add(Push("origin", "e", set_upstream=True))
    plan.add(Push("origin", "f", no_verify=True))
    plan.add(Push("origin", "g", set_upstream=True))
    schedule = str(plan)

    plan.execute()

    found = {
        tuple(call[4 : call.index("--")]): sorted(call[call.index("--") + 2 :])
        for call in pushes(git_calls)
    }
    assert found == {
        (): ["refs/heads/c:refs/heads/c"],
        ("--no-verify",): ["refs/heads/d:refs/heads/d", "refs/heads/f:refs/heads/f"],
        ("--set-upstream",): ["refs/heads/e:refs/heads/e", "refs/heads/g:refs/heads/g"],
    }
    assert len(pushes(git_calls)) == 3
    assert "git push origin --set-upstream" in schedule
    assert "git push origin --no-verify" in schedule


@pytest.mark.parametrize("optimize", [True, False])
def test_a_push_sets_the_upstream_of_each_branch_it_pushes(remotes: Git, optimize: bool) -> None:
    git_branch(remotes, "c")
    plan = Plan(remotes, optimize=optimize)
    before = plan.add(ConfigValue("branch.c.merge"))
    plan.add(Push("origin", "c", set_upstream=True))
    plan.add(Push("mirror", PushUpdate("refs/heads/t", "refs/heads/a"), set_upstream=True))
    read = [
        plan.add(ConfigValue(f"branch.{branch}.{key}"))
        for branch in "ca"
        for key in ("remote", "merge")
    ]

    plan.execute()

    assert before.get() is None
    assert [node.get() for node in read] == ["origin", "refs/heads/c", "mirror", "refs/heads/t"]


def test_set_upstream_writes_the_config_of_the_branch_a_source_may_be() -> None:
    def writes(source: Rev | None, target: str = "refs/heads/t") -> frozenset[Resource]:
        return upstream_writes(PushUpdate(target, source))

    assert writes("refs/heads/c") == writes("c") == {BranchConfig("c")}
    assert writes("heads/c") == {BranchConfig("heads/c"), BranchConfig("c")}
    # HEAD's branch, any; and a revision git doesn't take for a branch, as a bound.
    assert writes("HEAD") == writes("origin/HEAD") == writes(Ancestor("c", 1)) == {CONFIG}
    assert writes("0" * 40) == writes("refs/tags/v1") == writes(None) == frozenset()
    assert writes("c", "refs/tags/t") == frozenset()  # not pushed to a branch


def test_the_pre_push_hook_runs_once_a_git_push_unless_no_verify(remotes: Git) -> None:
    refusing_branch_d(remotes)  # which no_verify pushes all the same
    hook = Path(remotes.directory) / ".git" / "hooks" / "pre-push"
    refusing = hook.read_text(encoding="utf-8")
    hook.write_text(refusing.replace("\n", '\necho ran >> "$0.runs"\n', 1), encoding="utf-8")
    for branch in "cde":
        git_branch(remotes, branch)
    plan = Plan(remotes)
    pushed_ = [plan.add(Push("origin", branch)) for branch in "ce"]
    skipped = plan.add(Push("origin", "d", no_verify=True))

    plan.execute()

    assert statuses(*pushed_, skipped) == [PushStatus.CREATED] * 3
    assert (hook.parent / "pre-push.runs").read_text(encoding="utf-8") == "ran\n"


@pytest.mark.parametrize("no_verify", [False, True])
def test_pushes_of_one_ref_that_differ_in_their_options_conflict(
    remotes: Git, no_verify: bool
) -> None:
    plan = Plan(remotes)
    first = plan.add(Push("origin", "a"))
    second = plan.add(Push("origin", "a", no_verify=no_verify, set_upstream=not no_verify))

    with pytest.raises(ConflictingPushes) as raised:
        plan.execute()

    assert (raised.value.first, raised.value.second) == (first, second)


def test_a_push_update_names_its_target_in_full(remotes: Git) -> None:
    # git would guess the target's full name from the source's, which the plan can't declare.
    with pytest.raises(ValueError, match="refs/"):
        Push("origin", PushUpdate("x", "refs/heads/a"))
    plan = Plan(remotes)
    given = plan.add(Push("origin", Value(PushUpdate("x", "refs/heads/a"))))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is given
    assert isinstance(raised.value.__cause__, ValueError)


@pytest.mark.parametrize("optimize", [True, False])
def test_a_push_to_this_repository_writes_its_ref(remotes: Git, optimize: bool) -> None:
    behind = rev(remotes, "HEAD~1")
    plan = Plan(remotes, optimize=optimize)
    plan.add(Push(".", PushUpdate("refs/heads/x", behind)))
    plan.add(Push(".", PushUpdate("refs/heads/y", "refs/heads/a"), set_upstream=True))
    read = plan.add(ReadRef("refs/heads/x"))
    upstream = [plan.add(ConfigValue(f"branch.a.{key}")) for key in ("remote", "merge")]

    plan.execute()

    assert read.get() == behind
    assert [node.get() for node in upstream] == [".", "refs/heads/y"]


def test_a_push_update_is_described_as_its_refspec() -> None:
    lease = PushUpdate("refs/heads/t", Ancestor("c", 1), lease="")
    assert [
        str(Push("origin", PushUpdate("refs/heads/t", "refs/heads/c", force=True))),
        str(Push("origin", PushUpdate("refs/heads/c", None))),
        str(Push("mirror", lease, atomic=True, set_upstream=True, no_verify=True)),
    ] == [
        "Push refs/heads/c:refs/heads/t to origin --force",
        "Push :refs/heads/c to origin",
        "Push c~1:refs/heads/t to mirror --force-with-lease= --atomic --set-upstream --no-verify",
    ]


def report(*destinations: PushDestination) -> PushResult:
    return PushResult(1, "", "", destinations)


def destination(*refs: tuple[str, PushStatus], done: bool = True) -> PushDestination:
    return PushDestination(
        "url", tuple(PushRef(t, t, status, "", None, None) for t, status in refs), done
    )


def test_a_branch_is_pushed_where_every_destination_finished_and_pushed_it() -> None:
    a, b = "refs/heads/a", "refs/heads/b"
    pushed_a = destination((a, PushStatus.CREATED), (b, PushStatus.REJECTED))

    assert pushed(report(pushed_a, destination((a, PushStatus.UP_TO_DATE))), a)
    assert not pushed(report(pushed_a), b)
    # Made by hand, as real git rejects every ref of a destination that failed outright, and
    # reports every ref it was given, or fails.
    assert not pushed(report(pushed_a, destination((a, PushStatus.CREATED), done=False)), a)
    assert not pushed(report(), a)
    assert not pushed(report(destination((b, PushStatus.CREATED))), a)


def test_what_a_push_writes_conflicts_with() -> None:
    tracking = TrackingRef("origin", "refs/heads/a")
    pushing = Access(frozenset(), frozenset({RemoteRef("origin", "refs/heads/a"), tracking}))

    # Pushes don't conflict, but for one ref, of whichever remote: two may be one repository.
    assert not pushing.conflicts(
        Access(frozenset(), frozenset({RemoteRef("origin", "refs/heads/b"), tracking}))
    )
    assert pushing.conflicts(Access(frozenset(), frozenset({RemoteRef("mirror", "refs/heads/a")})))
    assert pushing.conflicts(Access(frozenset(), frozenset({RemoteRef("origin", "refs/heads/a")})))
    # Unknown, a remote-tracking ref may be any local ref but a branch or tag.
    assert pushing.conflicts(Access(frozenset({LocalRef("refs/remotes/origin/a")}), frozenset()))
    assert not pushing.conflicts(
        Access(frozenset({LocalRef("refs/heads/a"), LocalRef("refs/tags/a"), CONFIG}), frozenset())
    )
    assert TrackingRef("mirror", "refs/heads/b").overlaps(tracking)


def always(cls: type[RemoteRefspecs], plan: Plan) -> bool:
    return True


def test_a_tracking_ref_is_known_once_its_probe_read_the_refspecs(repo: Git) -> None:
    probe = RemoteRefspecs()
    origin = TrackingRef("origin", "refs/heads/a", probe)
    mirror = TrackingRef("mirror", "refs/heads/b", probe)
    url = TrackingRef("../origin.git", "refs/heads/a", probe)
    assert origin.unknown and origin.overlaps(mirror)

    plan = Plan(repo)
    plan.add(probe)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(RemoteRefspecs, "_pays", classmethod(always))
        repo.write_configs(
            ConfigSet("remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*"),
            ConfigSet("remote.mirror.fetch", "+refs/heads/*:refs/remotes/mirror/*"),
        )
        plan.execute()

    assert origin.prefixes == frozenset({"refs/remotes/origin/"})
    assert not origin.overlaps(mirror)
    assert origin.overlaps(LocalRef("refs/remotes/origin/x"))
    assert not origin.overlaps(LocalRef("refs/remotes/other/x"))
    assert url.unknown  # a URL's, whatever the remotes': git rewrites it (insteadOf)


def test_tracking_prefixes_are_the_fetch_refspecs_destinations_starts() -> None:
    entries: dict[str, list[str | None]] = {
        "remote.origin.url": ["x"],
        "remote.origin.fetch": ["+refs/heads/*:refs/remotes/origin/*", "^refs/heads/no"],
        "remote.a.b.fetch": ["refs/tags/v1:refs/x/v1", "refs/heads/only"],
        "remote.bare.url": ["y"],
        "branch.main.remote": ["origin"],
    }

    assert tracking_prefixes(entries) == {
        "origin": frozenset({"refs/remotes/origin/"}),
        "a.b": frozenset({"refs/x/v1"}),
        "bare": frozenset(),
    }


@pytest.mark.parametrize("optimize", [True, False])
def test_a_push_after_its_remote_changes_is_pushed_again(remotes: Git, optimize: bool) -> None:
    git_branch(remotes, "c")
    plan = Plan(remotes, optimize=optimize)
    first = plan.add(Push("origin", "c"))
    plan.add(WriteConfig(ConfigSet("remote.origin.url", "../mirror.git")))
    again = plan.add(Push("origin", "c", force=True))  # no ConflictingPushes: elsewhere

    plan.execute()

    assert statuses(first, again) == [PushStatus.CREATED] * 2
    assert remote_tip(remotes, "mirror", "c") == rev(remotes, "c")


def test_a_ref_pushed_by_a_remotes_name_and_by_its_url_is_pushed_in_turn(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    url = (Path(remotes.directory).parent / "origin.git").as_posix()
    git_calls.clear()
    plan = Plan(remotes)
    by_name = plan.add(Push("origin", "a"))
    by_url = plan.add(Push(url, "a", lease=rev(remotes, "a")))

    plan.execute()

    assert [call[call.index("--") + 1] for call in pushes(git_calls)] == ["origin", url]
    assert statuses(by_name, by_url) == [PushStatus.UP_TO_DATE] * 2


@pytest.mark.parametrize("bad", ["missing", "refused"])
def test_a_branch_that_fails_a_push_whole_fails_its_group(remotes: Git, bad: str) -> None:
    # By design: the batched push fails as a whole, where a push each (optimize=False)
    # would push c and fail the bad branch alone.
    git_branch(remotes, "c")
    git_branch(remotes, "d")
    if bad == "refused":
        refusing_branch_d(remotes)
    plan = Plan(remotes)
    good = plan.add(Push("origin", "c"))
    failing = plan.add(Push("origin", "nope" if bad == "missing" else "d"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert set(raised.value.failures) == {good, failing}
    assert isinstance(raised.value.__cause__, GitError)
    assert not isinstance(raised.value.__cause__, PushRejectedError)


def test_a_node_that_declares_nothing_between_two_pushes_makes_them_two(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    git_branch(remotes, "c")
    git_calls.clear()
    plan = Plan(remotes)
    plan.add(Push("origin", "c"))
    plan.add(Undeclared(Value(None)))  # it may have changed the remote's URL, say
    plan.add(Push("origin", "c"))

    plan.execute()

    assert len(pushes(git_calls)) == 2


def test_a_ref_pushed_twice_otherwise_as_config_says_fails_the_second(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    git_calls.clear()
    plan = Plan(remotes)
    first = plan.add(Push("origin", "a"))
    forced = plan.add(Push("origin", "a", force=ConfigValue("x.y").as_bool(default=True)))
    later = plan.add(Push("mirror", "b"))  # after the failure: never runs

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is forced
    assert isinstance(raised.value.__cause__, ConflictingPushes)
    assert raised.value.__cause__.first is first
    assert statuses(first) == [PushStatus.UP_TO_DATE]
    assert raised.value.state.not_run == (later,)
    assert len(pushes(git_calls)) == 1


@pytest.mark.parametrize("optimize", [True, False])
def test_whether_a_push_repeats_doesnt_depend_on_what_the_plan_read(
    remotes: Git, optimize: bool
) -> None:
    # Pushes to mirror between two pushes of c: their remote-tracking refs don't change
    # what c's push pushes, whether the plan read them (reordering, which reads the remotes'
    # refspecs here) or not.
    for branch in "cdxyb":
        git_branch(remotes, branch)
    plan = Plan(remotes, optimize=optimize)
    first = plan.add(Push("origin", "c"))
    for remote, branch in zip("mom", "xdy", strict=True):
        plan.add(Push("origin" if remote == "o" else "mirror", branch))
    plan.add(Push("origin", "b"))
    again = plan.add(Push("origin", "c"))

    plan.execute()

    assert again.get() == first.get()  # a repeat in both modes


@pytest.mark.parametrize("optimize", [True, False])
def test_a_push_after_its_tracking_ref_moved_sets_it_again(remotes: Git, optimize: bool) -> None:
    # git updates a push's remote-tracking ref even when the remote is up to date: so the
    # second push isn't a repeat of the first, once its tracking ref has moved between them.
    plan = Plan(remotes, optimize=optimize)
    plan.add(Push("origin", "a"))
    plan.add(MoveRef("refs/remotes/origin/a", "HEAD~1"))
    plan.add(Push("origin", "a"))
    read = plan.add(ReadRef("refs/remotes/origin/a"))

    plan.execute()

    assert read.get() == rev(remotes, "a")


@pytest.mark.parametrize("safe_hooks", [True, False])
def test_a_push_is_a_barrier_unless_hooks_are_safe(
    remotes: Git, git_calls: list[GitCall], safe_hooks: bool
) -> None:
    client = Git(remotes.directory, backend=Backend.GIT)  # so the config read is a process
    git_calls.clear()
    plan = Plan(client, safe_hooks=safe_hooks)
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
    for branch in "cdx":
        git_branch(remotes, branch)
    git_calls.clear()
    plan = Plan(remotes, safe_hooks=safe_hooks)
    plan.add(Push("origin", "c"))
    plan.add(Push("mirror", "x"))  # between them, another push: they commute
    plan.add(Push("origin", "d"))

    plan.execute()

    to_origin = [call for call in pushes(git_calls) if call[5] == "origin"]
    assert [sorted(call[6:]) for call in to_origin] == [
        ["refs/heads/c:refs/heads/c", "refs/heads/d:refs/heads/d"]
    ]


def test_which_nodes_run_hooks() -> None:
    assert Push.runs_hooks
    assert not (WriteConfig.runs_hooks or ConfigValue.runs_hooks or TypedConfig.runs_hooks)
    assert not (Map.runs_hooks or Value.runs_hooks or RemoteRefspecs.runs_hooks)


@pytest.fixture(params=[Backend.SMART, Backend.GIT])
def client(request: pytest.FixtureRequest, remotes: Git) -> Git:
    """`remotes`' client under each backend: config read in-process, or by git."""
    backend: Backend = request.param
    return Git(remotes.directory, backend=backend)


def test_no_tracking_refs_are_read_where_no_push_could_move(
    client: Git, git_calls: list[GitCall], monkeypatch: pytest.MonkeyPatch
) -> None:
    read: list[Git] = []

    def reading(git: Git) -> dict[str, list[str | None]]:
        read.append(git)
        return {}

    monkeypatch.setattr(git_client.plan.pushing, "config_list", reading)
    git_branch(client, "c")
    git_calls.clear()
    plan = Plan(client)
    to_origin = plan.add(Push("origin", "c"))
    plan.add(Push("origin", "a"))  # one remote: no question
    plan.add(Push("mirror", "c", after=[to_origin]))  # in turn anyway: no question

    plan.execute()

    assert read == []
    assert len(pushes(git_calls)) == 2
    assert plan.report().probes == 3 * git_client.plan.cost.node_base_cost


@pytest.mark.parametrize("profile", COST_PROFILES)
def test_the_remotes_tracking_refs_are_read_where_that_saves_processes(
    client: Git, git_calls: list[GitCall], monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    # Known apart, the pushes are 2 (origin's 3 in one, mirror's 2 in one), against 5 in
    # turn: the read pays for itself, on every profile's weights, whatever the backend.
    use_profile(monkeypatch, profile)
    plan = interleaved_pushes(client)
    git_calls.clear()

    plan.execute()

    assert len([call for call in git_calls if call == CONFIG_LIST]) == (
        client.backend is Backend.GIT
    )
    assert len(pushes(git_calls)) == 2
    assert plan.report().probes > 5 * git_client.plan.cost.node_base_cost  # it read


def test_the_remotes_tracking_refs_are_read_where_that_saves_more_than_it_weighs(
    client: Git, git_calls: list[GitCall]
) -> None:
    # Known apart, 2 pushes against 3 in turn: a process saved, which a process to read
    # them doesn't pay for (Backend.GIT), and a read in-process does (Backend.SMART).
    for branch in "cdx":
        git_branch(client, branch)
    git_calls.clear()
    plan = Plan(client)
    plan.add(Push("origin", "c"))
    plan.add(Push("mirror", "x"))
    plan.add(Push("origin", "d"))

    plan.execute()

    assert CONFIG_LIST not in git_calls
    assert len(pushes(git_calls)) == (3 if client.backend is Backend.GIT else 2)


def test_pushes_to_remotes_that_share_tracking_refs_stay_in_turn(
    client: Git, git_calls: list[GitCall]
) -> None:
    client.write_configs(ConfigSet("remote.mirror.fetch", "+refs/heads/*:refs/remotes/origin/*"))
    plan = interleaved_pushes(client)
    git_calls.clear()

    plan.execute()

    assert len(pushes(git_calls)) == 5
    assert plan.report().probes > 5 * git_client.plan.cost.node_base_cost  # it read, in vain
    assert_cost_reduced(plan, 0)


def a_read_of_a_tracking_ref_after_a_push(git: Git, optimize: bool, setup: str) -> list[str]:
    """What each node of a plan that pushes, then reads a remote-tracking ref, became."""
    for branch in "cdexyz":
        git_branch(git, branch)
    plan = Plan(git, optimize=optimize)
    nodes: list[Node[object]] = []
    if setup == "a config write forgets":
        nodes += interleaved_pushes_nodes()  # reads the refspecs, when reordering
        nodes.append(
            WriteConfig(ConfigSet("remote.mirror.fetch", "+refs/heads/*:refs/remotes/origin/*"))
        )
        nodes.append(Push("mirror", "z"))
        nodes.append(ReadRef("refs/remotes/origin/z"))
    elif setup == "a push by URL":  # a push by the remote's URL updates its tracking refs
        nodes += interleaved_pushes_nodes()  # reads the refspecs, when reordering
        nodes.append(Push("../origin.git", "c", force=True))
        nodes.append(ReadRef("refs/remotes/origin/c"))
    else:  # as does one by a URL that url.<base>.insteadOf rewrites to it
        parent = Path(git.directory).parent.as_posix()
        git.write_configs(
            ConfigSet("remote.origin.url", "x:origin.git"),
            ConfigSet(f"url.{parent}/.insteadOf", "x:"),
        )
        nodes += interleaved_pushes_nodes()
        nodes.append(Push(f"{parent}/origin.git", "c", force=True))
        nodes.append(ReadRef("refs/remotes/origin/c"))
    for node in nodes:
        plan.add(node)
    with contextlib.suppress(ExecutionException):
        plan.execute()
    return [outcome(node) for node in nodes]


@pytest.mark.parametrize(
    "setup", ["a config write forgets", "a push by URL", "a push by a rewritten URL"]
)
def test_a_read_of_a_tracking_ref_isnt_hoisted_past_a_push_that_may_write_it(
    repo_templates: RepoTemplates, tmp_path: Path, setup: str
) -> None:
    def make(directory: Path) -> None:
        make_repo(directory)
        with_remotes(Git(directory / "repo"))

    def copy(name: str) -> Git:
        return Git(repo_templates.copy("plan-push-remotes", tmp_path / name) / "repo")

    repo_templates.build("plan-push-remotes", make)
    reordered = a_read_of_a_tracking_ref_after_a_push(copy("reordered"), True, setup)
    in_order = a_read_of_a_tracking_ref_after_a_push(copy("in-order"), False, setup)

    assert reordered == in_order
    assert "None" not in reordered[-1]


def test_a_failed_read_of_the_remotes_refspecs_leaves_the_pushes_in_turn(
    remotes: Git, git_calls: list[GitCall], monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(git: Git) -> dict[str, list[str | None]]:
        raise OSError("no config")

    monkeypatch.setattr(git_client.plan.pushing, "config_list", failing)
    plan = interleaved_pushes(remotes)
    git_calls.clear()

    plan.execute()  # an optional read: its failure only costs order

    assert len(pushes(git_calls)) == 5


def test_pushes_to_two_remotes_known_apart_run_in_one_round_in_two_threads(
    remotes: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The groups of a round overlap: each a typed push that waits for its git, in threads.
    threads: dict[str, int] = {}
    real = git_client.plan.pushing.push

    def recording(git: Git, remote: str, *args: Any, **kwargs: Any) -> Any:
        threads[remote] = threading.get_ident()
        return real(git, remote, *args, **kwargs)

    monkeypatch.setattr(git_client.plan.pushing, "push", recording)
    plan = Plan(remotes)
    for node in interleaved_pushes_nodes():
        plan.add(node)
    for branch in "cdexy":
        git_branch(remotes, branch)

    plan.execute()

    assert len(set(threads.values())) == 2
    assert threading.get_ident() in threads.values()  # one in the calling thread


def test_an_interrupted_push_may_have_pushed(remotes: Git, monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupted(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(git_client.plan.pushing, "push", interrupted)
    plan = Plan(remotes)
    first, second = plan.add(Push("origin", "a")), plan.add(Push("origin", "b"))

    with pytest.raises(KeyboardInterrupt):
        plan.execute()

    state = plan.state()
    assert state.interrupted == (first, second)
    assert state.irreversible == (first, second)


# Seeds in parts, which the test runners share out: each a few seconds where processes are slow.
@pytest.mark.parametrize("seeds", [range(10), range(10, 20)], ids=str)
def test_reordering_gives_what_program_order_gives_with_git(
    repo_templates: RepoTemplates, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seeds: range
) -> None:
    def make(directory: Path) -> None:
        make_repo(directory)
        with_remotes(Git(directory / "repo"))
        git_branch(Git(directory / "repo"), "c", "HEAD~1")

    def copy(name: str) -> Git:
        return Git(repo_templates.copy("plan-remotes-c", tmp_path / name) / "repo")

    repo_templates.build("plan-remotes-c", make)
    untouched = remote_refs(copy("untouched"))
    compared = 0
    for seed in seeds:
        reordered = run_random_git_plan(seed, copy(f"{seed}-reordered"), optimize=True)
        with monkeypatch.context() as unsettled:  # program order, as git answers each push
            unsettled.setattr(Push, "settle", never_settles)
            unsettled.setattr(Push, "check", never_checks)
            raw = run_random_git_plan(seed, copy(f"{seed}-raw"), optimize=False)

        if reordered[0][0] == "ConflictingPushes":  # raised before anything ran
            assert reordered[2] == untouched, seed
        if any(reordered[0]) or any(raw[0]):
            continue  # a failure: a batched group fails whole, by design (see Plan)
        # A repeated push reports the first's report: but the remotes end as git leaves
        # them, and every other node's outcome is git's.
        assert reordered[2] == raw[2], seed
        for node, got, expected in zip(reordered[3], reordered[1], raw[1], strict=True):
            if isinstance(node, Push):
                assert kind_of(got) == kind_of(expected), seed
            else:
                assert got == expected, seed
        compared += 1
    assert compared >= len(seeds) * 2 // 5  # the plans that succeeded, in both modes


def two_copies(repo_templates: RepoTemplates, tmp_path: Path) -> tuple[Git, Git]:
    """Two copies of with_remotes' repository (and its remotes), with a branch c."""

    def make(directory: Path) -> None:
        make_repo(directory)
        with_remotes(Git(directory / "repo"))
        git_branch(Git(directory / "repo"), "c")

    repo_templates.build("plan-two-copies", make)
    return tuple(  # pyright: ignore[reportReturnType]
        Git(repo_templates.copy("plan-two-copies", tmp_path / name) / "repo")
        for name in ("reordered", "in-order")
    )


def test_a_repeated_push_is_the_first_where_program_order_pushes_again(
    repo_templates: RepoTemplates,
    tmp_path: Path,
    git_calls: list[GitCall],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def run(git: Git, optimize: bool) -> list[Push]:
        plan = Plan(git, optimize=optimize)
        first = plan.add(Push("origin", "c"))
        other = plan.add(Push("mirror", "x"))  # nothing between changes what c pushes
        plan.add(MoveRef("refs/heads/d", rev(git, "HEAD~1")))  # nor a move of another branch
        again = plan.add(Push("origin", "c"))
        plan.execute()
        return [first, other, again]

    reordered_git, in_order_git = two_copies(repo_templates, tmp_path)
    for git in (reordered_git, in_order_git):
        git_branch(git, "x")
    git_calls.clear()
    reordered = run(reordered_git, optimize=True)
    reordered_pushes = len(pushes(git_calls))
    git_calls.clear()
    with monkeypatch.context() as unsettled:  # program order, as git answers each push
        unsettled.setattr(Push, "settle", never_settles)
        unsettled.setattr(Push, "check", never_checks)
        in_order = run(in_order_git, optimize=False)

    assert remote_refs(reordered_git) == remote_refs(in_order_git)
    assert statuses(*reordered) == [PushStatus.CREATED] * 3  # the first's report
    assert statuses(*in_order) == [PushStatus.CREATED] * 2 + [PushStatus.UP_TO_DATE]
    assert (reordered_pushes, len(pushes(git_calls))) == (2, 3)


def test_two_remotes_tracking_refs_are_known_apart_once_read(remotes: Git) -> None:
    plan = interleaved_pushes(remotes)

    plan.execute()

    origin, mirror = plan.ops[:2]
    assert isinstance(origin, Push) and isinstance(mirror, Push)
    tracking = [
        next(r for r in access.writes if isinstance(r, TrackingRef))
        for access in (plan.access(origin), plan.access(mirror))
        if access is not None
    ]
    assert [ref.prefixes for ref in tracking] == [
        frozenset({"refs/remotes/origin/"}),
        frozenset({"refs/remotes/mirror/"}),
    ]
    assert not tracking[0].overlaps(tracking[1])


def test_the_plans_push_doesnt_shadow_git_clients() -> None:
    # git_client.Push is a revision (a branch's push destination), git_client.plan.Push a
    # node, git_client.plan's alone; its error is git_client's too.
    assert git_client.Push is git_client.revisions.Push
    assert git_client.plan.Push is not git_client.Push
    assert git_client.ConflictingPushes is git_client.plan.ConflictingPushes


@pytest.mark.parametrize("force_replacement", [False, True])
def test_a_handled_push_does_not_settle_a_replacement(
    remotes: Git, git_calls: list[GitCall], force_replacement: bool
) -> None:
    git_branch(remotes, "a", "HEAD~1")
    git_calls.clear()
    plan = Plan(remotes)
    first = plan.add(Push("origin", "a").on_failure(lambda _error: True))
    replacement = plan.add(Push("origin", "a", force=force_replacement))

    if force_replacement:
        plan.execute()
        assert replacement.done
    else:
        with pytest.raises(ExecutionException) as raised:
            plan.execute()
        assert raised.value.node is replacement
    assert len(pushes(git_calls)) == 2
    assert plan.state().handled == {first: first.error}


@pytest.mark.parametrize("atomic", [False, True])
def test_oversized_push_batches_preserve_atomic_groups(
    remotes: Git, monkeypatch: pytest.MonkeyPatch, git_calls: list[GitCall], atomic: bool
) -> None:
    branches = ("merge-size-a", "merge-size-b", "merge-size-c", "merge-size-d")
    for name in branches:
        git_branch(remotes, name)
    original = git_client.plan.pushing.push

    def bounded(git: Git, remote: str, updates: Iterable[PushUpdate], **options: Any) -> PushResult:
        updates = list(updates)
        if len(updates) > 2:
            raise ArgumentListTooLongError(("push",), None, "argument list too long")
        return original(git, remote, updates, **options)

    monkeypatch.setattr("git_client.plan.pushing.push", bounded)
    plan = Plan(remotes)
    nodes = [plan.add(Push("origin", name, atomic=atomic)) for name in branches]

    if atomic:
        with pytest.raises(ExecutionException) as caught:
            plan.execute()
        assert isinstance(caught.value.__cause__, ArgumentListTooLongError)
        assert not pushes(git_calls)
    else:
        plan.execute()
        assert [len(call[call.index("--") + 2 :]) for call in pushes(git_calls)] == [2, 2]
        assert statuses(*nodes) == [PushStatus.CREATED] * 4


@pytest.mark.parametrize("refused", [False, True])
def test_budgeted_push_chunks_run_their_own_hooks(
    remotes: Git, monkeypatch: pytest.MonkeyPatch, git_calls: list[GitCall], refused: bool
) -> None:
    refusing_branch_d(remotes)
    hook = Path(remotes.directory) / ".git" / "hooks" / "pre-push"
    refusing = hook.read_text(encoding="utf-8")
    hook.write_text(refusing.replace("\n", '\necho ran >> "$0.runs"\n', 1), encoding="utf-8")
    branches = ("c", "d" if refused else "e", "f", "g")
    for name in branches:
        git_branch(remotes, name)
    git_calls.clear()

    def fits(command: Sequence[str | bytes], _env: Mapping[str, str]) -> bool:
        args = tuple(map(os.fsdecode, command))
        return "push" not in args or len(args[args.index("--") + 2 :]) <= 2

    monkeypatch.setattr("git_client.client._command_fits", fits)
    plan = Plan(remotes)
    nodes = [plan.add(Push("origin", name)) for name in branches]
    if refused:
        with pytest.raises(ExecutionException) as caught:
            plan.execute()
        assert set(caught.value.failures) == set(nodes[:2])
        assert plan.state().not_run == tuple(nodes[2:])
    else:
        plan.execute()
        assert statuses(*nodes) == [PushStatus.CREATED] * 4

    # git_calls also records the four-ref attempt that failed preflight.
    assert [len(call[call.index("--") + 2 :]) for call in pushes(git_calls)] == (
        [4, 2] if refused else [4, 2, 2]
    )
    assert (hook.parent / "pre-push.runs").read_text(encoding="utf-8") == (
        "ran\n" if refused else "ran\nran\n"
    )


def test_a_retried_push_isnt_settled_from_an_earlier_attempts(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    """A push of an earlier attempt doesn't settle this one: what the caller did between
    attempts, the plan can't see, so the second runs git again, up to date if nothing moved
    (`Plan.ran_before` in pushing.Push._repeats). Settled from the first, it would report
    having created the branch a second time, with no git of its own."""
    git_branch(remotes, "c")  # origin hasn't it: the first push creates it
    git_calls.clear()
    plan = Plan(remotes)
    first = Push("origin", "c")
    stumbles = Broken("reads", once=True)  # fails this attempt, answers the next
    again = Push("origin", "c", after=[stumbles])
    plan.add(Retry([first, stumbles, again], on=ZeroDivisionError, attempts=2))

    plan.execute()

    assert stumbles.failed  # it took both attempts
    assert len(pushes(git_calls)) == 2  # the second attempt pushed c again
    assert statuses(first) == [PushStatus.CREATED]
    assert statuses(again) == [PushStatus.UP_TO_DATE]


class WatchedPush(Push):
    """A Push that keeps the remote-tracking refs it declared writing, in order, so a test
    can say what a retried attempt declares. Node classes are the library's own (see Node);
    this one only watches."""

    def __init__(self, *, declared: list[TrackingRef], **arguments: object) -> None:
        super().__init__(**cast("Any", arguments))
        self.declared = declared

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        found = tuple(super().writes(plan))
        self.declared += [r for r in found if isinstance(r, TrackingRef)]
        return found


def test_a_retried_push_takes_the_tracking_ref_it_writes_as_unknown(remotes: Git) -> None:
    """A push's probe of the remotes' refspecs says which remote-tracking ref git will
    update, which is a write of the push's. An attempt after the one that read them can't
    have that: the caller may have changed the refspecs since, so the retried push declares
    the tracking ref unknown rather than the probe's answer (`Plan.ran_before` in
    pushing.Push.writes, and TrackingRef.source)."""
    git_branch(remotes, "b", "HEAD~1")  # behind origin's: rejected, every attempt
    declared: list[TrackingRef] = []
    push = WatchedPush(declared=declared, remote="origin", update="b")
    plan = Plan(remotes)
    plan.add(Retry([push], on=PushRejectedError, attempts=2))

    with pytest.raises(ExecutionException):
        plan.execute()

    assert declared[0].source is push.refspecs  # the probe's, in the first attempt
    assert declared[-1].source is None  # unknown, in the retried one


def test_a_pushs_answer_is_the_ref_it_left_whatever_git_called_the_change(remotes: Git) -> None:
    """A Push answers with the ref now at the remote, not with git's account of the delta: a
    push that found the branch there says what one that created it says, and a deletion says
    the ref is gone (`PushReport.pushed`)."""
    git_branch(remotes, "c")
    plan = Plan(remotes)
    created = plan.add(Push("origin", "c"))
    already = plan.add(Push("origin", "b"))  # origin has b at this commit
    gone = plan.add(Push("origin", PushUpdate("refs/heads/a", None)))

    plan.execute()

    assert [created.get().pushed, already.get().pushed, gone.get().pushed] == [
        "refs/heads/c",
        "refs/heads/b",
        None,
    ]
    # git's words for the three differ, which is what the state doesn't depend on.
    assert statuses(created, already, gone) == [
        PushStatus.CREATED,
        PushStatus.UP_TO_DATE,
        PushStatus.DELETED,
    ]
    origin, _ = remote_refs(remotes)
    assert sorted(name for name, _ in origin) == ["refs/heads/b", "refs/heads/c"]
