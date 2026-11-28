from pathlib import Path

import pytest

from git_client import (
    ConfigSet,
    Git,
    GitError,
    PushDestination,
    PushRef,
    PushRejectedError,
    PushResult,
    PushStatus,
    RemoteError,
)
from git_client.plan import (
    CONFIG,
    Access,
    ConfigValue,
    ExecutionException,
    LocalRef,
    NotExecuted,
    Plan,
    Push,
    RemoteRef,
    TrackingRef,
    Value,
    WriteConfig,
)
from git_client.plan.pushing import ConflictingPushes, push_failure
from git_client.testing import GitCall
from tests.plan_helpers import (
    PUSH,
    MoveRef,
    ReadRef,
    SetConfig,
    StartingGit,
    Undeclared,
    collecting,
    pushes,
    refusing_branch_d,
    remote_tip,
)


def test_pushes_to_a_remote_are_one_push_each_branch_alone_and_forced_as_asked(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    remotes.run("branch", "-f", "a", "HEAD~1")
    remotes.run("branch", "-f", "b", "HEAD~1")
    remotes.run("branch", "c")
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
    assert [ref.status for ref in forced.get()] == [PushStatus.FORCED]
    assert [ref.status for ref in created.get()] == [PushStatus.CREATED]
    with pytest.raises(NotExecuted, match="hasn't run"):
        dependent.get()
    assert remote_tip(remotes, "origin", "a") == remotes.run("rev-parse", "HEAD~1")
    assert remote_tip(remotes, "origin", "b") == remotes.run("rev-parse", "HEAD")


def test_a_push_waits_for_another_to_the_same_remote_past_reads(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    remotes.run("config", "example.push-with-force", "on")
    remotes.run("branch", "-f", "a", "HEAD~1")
    git_calls.clear()
    plan = Plan(remotes)
    # b is ready at once; a once its config is read, which no push conflicts with.
    forced = plan.add(Push("origin", "a", force=ConfigValue("example.push-with-force").as_bool()))
    plain = plan.add(Push("origin", "b", force=False))

    plan.execute()

    (push,) = pushes(git_calls)
    assert push[4:6] == ["--", "origin"]
    assert sorted(push[6:]) == ["+refs/heads/a:refs/heads/a", "refs/heads/b:refs/heads/b"]
    assert [ref.status for ref in forced.get() + plain.get()] == [
        PushStatus.FORCED,
        PushStatus.UP_TO_DATE,
    ]
    assert remote_tip(remotes, "origin", "a") == remotes.run("rev-parse", "HEAD~1")


def test_a_push_waits_for_no_node_that_writes_what_it_reads(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    remotes.run("branch", "c")
    remotes.run("branch", "d")
    git_calls.clear()
    plan = Plan(remotes)
    early = plan.add(Push("origin", "c"))
    # Changes where origin pushes to, so c must push before it, as the graph has it.
    moving = SetConfig("remote.origin.pushurl", "../mirror.git", after=[ConfigValue("x.y")])
    late = plan.add(Push("origin", "d", force=ConfigValue("x.z").as_bool(), after=[moving]))

    plan.execute()

    assert [call[-1] for call in git_calls if call[:4] == PUSH or call[0] == "config"][-3:] == [
        "refs/heads/c:refs/heads/c",
        "../mirror.git",
        "refs/heads/d:refs/heads/d",
    ]
    assert [ref.status for ref in early.get() + late.get()] == [PushStatus.CREATED] * 2
    assert remote_tip(remotes, "origin", "c") == remote_tip(remotes, "mirror", "d")


def test_an_atomic_push_is_all_or_nothing(remotes: Git, git_calls: list[GitCall]) -> None:
    remotes.run("branch", "-f", "a", "HEAD~1")
    remotes.run("branch", "-f", "b", "HEAD~1")
    git_calls.clear()
    plan = Plan(remotes, atomic_pushes=True)
    forced = plan.add(Push("origin", "a", force=True))
    rejected = plan.add(Push("origin", "b"))
    alone = plan.add(Push("origin", "main", atomic=False))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    atomic, alone_push = sorted(pushes(git_calls), key=lambda call: "--atomic" not in call)
    assert atomic[:7] == [*PUSH, "--atomic", "--", "origin"]
    assert sorted(atomic[7:]) == ["+refs/heads/a:refs/heads/a", "refs/heads/b:refs/heads/b"]
    assert alone_push == [*PUSH, "--", "origin", "refs/heads/main:refs/heads/main"]
    assert set(raised.value.failures) == {forced, rejected}
    assert remote_tip(remotes, "origin", "a") == remotes.run("rev-parse", "HEAD")
    assert [ref.status for ref in alone.get()] == [PushStatus.CREATED]


def test_a_push_with_a_lease_fails_if_the_remote_moved(remotes: Git) -> None:
    remotes.run("branch", "-f", "a", "HEAD~1")
    plan = Plan(remotes)
    stale = plan.add(Push("origin", "a", lease=remotes.run("rev-parse", "HEAD~1")))
    leased = plan.add(Push("origin", "b", lease=remotes.run("rev-parse", "HEAD")))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is stale
    assert isinstance(raised.value.__cause__, PushRejectedError)
    assert [ref.status for ref in leased.get()] == [PushStatus.UP_TO_DATE]


@pytest.mark.parametrize("reorder", [True, False])
def test_identical_pushes_are_one(remotes: Git, git_calls: list[GitCall], reorder: bool) -> None:
    # The second reports the first's report (it created the branch), in program order too.
    remotes.run("branch", "c")
    git_calls.clear()
    plan = Plan(remotes, reorder=reorder)
    first, again = plan.add(Push("origin", "c")), plan.add(Push("origin", "c"))

    plan.execute()

    assert len(pushes(git_calls)) == 1
    assert first.get() == again.get()
    assert [ref.status for ref in again.get()] == [PushStatus.CREATED]


def test_a_ref_pushed_twice_otherwise_is_a_plan_error(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    git_calls.clear()
    plan = Plan(remotes)
    first, forced = plan.add(Push("origin", "a")), plan.add(Push("origin", "a", force=True))

    with pytest.raises(ConflictingPushes) as raised:
        plan.execute()

    assert (raised.value.first, raised.value.second) == (first, forced)
    assert git_calls == []


def test_a_ref_moved_between_two_pushes_is_pushed_twice(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    remotes.run("branch", "c", "HEAD~1")
    git_calls.clear()
    plan = Plan(remotes)
    first = plan.add(Push("origin", "c"))
    plan.add(MoveRef("refs/heads/c", remotes.run("rev-parse", "HEAD")))
    again = plan.add(Push("origin", "c"))

    plan.execute()

    assert len(pushes(git_calls)) == 2
    assert [ref.status for ref in first.get() + again.get()] == [
        PushStatus.CREATED,
        PushStatus.FAST_FORWARD,
    ]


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
    remotes.run("config", "--add", "remote.origin.pushurl", "../origin.git")
    remotes.run("config", "--add", "remote.origin.pushurl", "../missing.git")
    remotes.run("branch", "c")
    plan = Plan(remotes)
    branch = plan.add(Push("origin", "c"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is branch
    assert isinstance(raised.value.__cause__, RemoteError)
    assert remote_tip(remotes, "origin", "c") == remotes.run("rev-parse", "c")


def test_a_branch_a_destination_didnt_finish_reporting_isnt_pushed() -> None:
    # Real git rejects every ref of a destination that failed outright (e.g. an unpacker
    # error), so this report is made by hand: one that ends early, with the branch accepted.
    accepted = PushRef("refs/heads/a", "refs/heads/a", PushStatus.CREATED, "[new]", None, None)
    rejected = PushRef("refs/heads/b", "refs/heads/b", PushStatus.REJECTED, "[x]", None, None)
    report = PushResult(1, "", "", (PushDestination("A", (accepted, rejected), done=False),))

    assert push_failure(report, "refs/heads/a", ["push"]) is GitError


@pytest.mark.parametrize(
    "destinations",
    [
        (),
        (
            PushDestination(
                "A", (PushRef("b", "refs/heads/b", PushStatus.CREATED, "", None, None),), done=True
            ),
        ),
    ],
    ids=["no destination", "another ref"],
)
def test_a_branch_git_didnt_report_isnt_pushed(destinations: tuple[PushDestination, ...]) -> None:
    # Made by hand: real git reports every ref it was given, or fails.
    report = PushResult(0, "", "", destinations)

    assert push_failure(report, "refs/heads/a", ["push"]) is GitError


def test_what_a_push_writes_conflicts_with() -> None:
    tracking = TrackingRef("origin", "refs/heads/a")
    pushing = Access(frozenset(), frozenset({RemoteRef("origin", "refs/heads/a"), tracking}))

    # Pushes don't conflict, but for one ref, of whichever remote: two may be one repository.
    assert not pushing.conflicts(
        Access(frozenset(), frozenset({RemoteRef("origin", "refs/heads/b"), tracking}))
    )
    assert pushing.conflicts(Access(frozenset(), frozenset({RemoteRef("mirror", "refs/heads/a")})))
    assert pushing.conflicts(Access(frozenset(), frozenset({RemoteRef("origin", "refs/heads/a")})))
    # A remote-tracking ref may be any local ref but a branch or tag.
    assert pushing.conflicts(Access(frozenset({LocalRef("refs/remotes/origin/a")}), frozenset()))
    assert not pushing.conflicts(
        Access(frozenset({LocalRef("refs/heads/a"), LocalRef("refs/tags/a"), CONFIG}), frozenset())
    )


@pytest.mark.parametrize("reorder", [True, False])
def test_a_push_after_its_remote_changes_is_pushed_again(remotes: Git, reorder: bool) -> None:
    remotes.run("branch", "c")
    plan = Plan(remotes, reorder=reorder)
    first = plan.add(Push("origin", "c"))
    plan.add(WriteConfig(ConfigSet("remote.origin.url", "../mirror.git")))
    again = plan.add(Push("origin", "c", force=True))  # no ConflictingPushes: elsewhere

    plan.execute()

    assert [ref.status for ref in first.get() + again.get()] == [PushStatus.CREATED] * 2
    assert remote_tip(remotes, "mirror", "c") == remotes.run("rev-parse", "c")


def test_a_ref_pushed_by_a_remotes_name_and_by_its_url_is_pushed_in_turn(
    remotes: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    collecting(events, monkeypatch)
    url = (Path(remotes.directory).parent / "origin.git").as_posix()
    plan = Plan(StartingGit(remotes.directory, events))
    by_name = plan.add(Push("origin", "a"))
    by_url = plan.add(Push(url, "a", lease=remotes.run("rev-parse", "a")))

    plan.execute()

    assert events == ["start origin", "collect", f"start {url}", "collect"]
    assert [ref.status for ref in by_name.get() + by_url.get()] == [PushStatus.UP_TO_DATE] * 2


@pytest.mark.parametrize("force", [False, True])
def test_a_push_added_after_a_run_that_moved_its_remote_is_pushed_there(
    remotes: Git, force: bool
) -> None:
    remotes.run("branch", "c")
    plan = Plan(remotes)
    plan.add(Push("origin", "c"))
    plan.add(WriteConfig(ConfigSet("remote.origin.url", "../mirror.git")))
    plan.execute()
    again = plan.add(Push("origin", "c", force=force))  # no ConflictingPushes: elsewhere

    plan.execute()

    assert [ref.status for ref in again.get()] == [PushStatus.CREATED]
    assert remote_tip(remotes, "mirror", "c") == remotes.run("rev-parse", "c")


@pytest.mark.parametrize("bad", ["missing", "refused"])
def test_a_branch_that_fails_a_push_whole_fails_its_group(remotes: Git, bad: str) -> None:
    # By design: the batched push fails as a whole, where a push each (reorder=False)
    # would push c and fail the bad branch alone.
    remotes.run("branch", "c")
    remotes.run("branch", "d")
    if bad == "refused":
        refusing_branch_d(remotes)
    plan = Plan(remotes)
    good = plan.add(Push("origin", "c"))
    failing = plan.add(Push("origin", "nope" if bad == "missing" else "d"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert set(raised.value.failures) == {good, failing}


def test_a_node_that_declares_nothing_between_two_pushes_makes_them_two(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    remotes.run("branch", "c")
    git_calls.clear()
    plan = Plan(remotes)
    plan.add(Push("origin", "c"))
    plan.add(Undeclared(Value(None)))  # it may have changed the remote's URL, say
    plan.add(Push("origin", "c"))

    plan.execute()

    assert len(pushes(git_calls)) == 2


def test_a_retry_pushes_only_the_branches_a_failed_push_didnt(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    remotes.run("branch", "c")
    remotes.run("branch", "-f", "b", "HEAD~1")  # behind origin's: rejected
    plan = Plan(remotes)
    created = plan.add(Push("origin", "c"))
    rejected = plan.add(Push("origin", "b"))
    with pytest.raises(ExecutionException):
        plan.execute()
    remotes.run("branch", "-f", "b", "HEAD")
    git_calls.clear()

    plan.execute()

    assert pushes(git_calls) == [[*PUSH, "--", "origin", "refs/heads/b:refs/heads/b"]]
    assert [ref.status for ref in created.get() + rejected.get()] == [
        PushStatus.CREATED,
        PushStatus.UP_TO_DATE,
    ]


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
    assert [ref.status for ref in first.get()] == [PushStatus.UP_TO_DATE]
    assert raised.value.state.not_run == (later,)
    assert len(pushes(git_calls)) == 1


@pytest.mark.parametrize("force", [False, True])
def test_a_push_added_after_a_run_pushes_what_the_branch_is_now(remotes: Git, force: bool) -> None:
    # Between two runs, the caller may change the branch: the plan can't see it, so it
    # takes nothing done before this run for a repeat (nor two pushes for conflicting).
    remotes.run("branch", "c")
    plan = Plan(remotes)
    plan.add(Push("origin", "c"))
    plan.execute()
    remotes.run("commit", "--allow-empty", "-qm", "more")
    remotes.run("branch", "-f", "c", "HEAD")
    again = plan.add(Push("origin", "c", force=force))

    plan.execute()

    assert [ref.status for ref in again.get()] == [PushStatus.FAST_FORWARD]
    assert remote_tip(remotes, "origin", "c") == remotes.run("rev-parse", "HEAD")


@pytest.mark.parametrize("reorder", [True, False])
def test_whether_a_push_repeats_doesnt_depend_on_what_the_plan_read(
    remotes: Git, reorder: bool
) -> None:
    # Pushes to mirror between two pushes of c: their remote-tracking refs don't change
    # what c's push pushes, whether the plan read them (reordering, which reads the remotes'
    # refspecs here) or not.
    for branch in "cdxyb":
        remotes.run("branch", "-f", branch, "HEAD")
    plan = Plan(remotes, reorder=reorder)
    first = plan.add(Push("origin", "c"))
    for remote, branch in zip("mom", "xdy", strict=True):
        plan.add(Push("origin" if remote == "o" else "mirror", branch))
    plan.add(Push("origin", "b"))
    again = plan.add(Push("origin", "c"))

    plan.execute()

    assert again.get() == first.get()  # a repeat in both modes


@pytest.mark.parametrize("reorder", [True, False])
def test_a_push_after_its_tracking_ref_moved_sets_it_again(remotes: Git, reorder: bool) -> None:
    # git updates a push's remote-tracking ref even when the remote is up to date: so the
    # second push isn't a repeat of the first, once its tracking ref has moved between them.
    plan = Plan(remotes, reorder=reorder)
    plan.add(Push("origin", "a"))
    plan.add(MoveRef("refs/remotes/origin/a", "HEAD~1"))
    plan.add(Push("origin", "a"))
    read = plan.add(ReadRef("refs/remotes/origin/a"))

    plan.execute()

    assert read.get() == remotes.run("rev-parse", "a")
