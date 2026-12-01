"""bisect_start, bisect_good, bisect_bad, bisect_skip and bisect_reset, and the Bisect they
make, against real git: what each step reports, through to the first bad commit."""

import re
from collections.abc import Callable

import pytest
from conftest import rev

from git_client import (
    Ancestor,
    Bisect,
    BisectStep,
    CreateBranch,
    Git,
    GitError,
    Head,
    bisect_bad,
    bisect_good,
    bisect_reset,
    bisect_skip,
    bisect_start,
    commit,
    in_progress,
    switch,
)
from git_client.testing import FakeGit, GitCall

RepoFrom = Callable[[str, Callable[[Git], None]], Git]


def _line(git: Git) -> None:
    """Seven more commits on main, "c2" to "c8", after "first"."""
    for number in range(2, 9):
        commit(git, f"c{number}", allow_empty=True, quiet=True)


@pytest.fixture
def repo(repo_from: RepoFrom) -> Git:
    return repo_from("bisect", _line)


def _ids(git: Git) -> list[str]:
    """main's commits, oldest first: "first", then c2 to c8."""
    return [rev(git, f"main~{back}") for back in range(7, -1, -1)]


def test_bisect_start_with_nothing_known_waits(repo: Git) -> None:
    started = bisect_start(repo)

    assert started == Bisect(repo, BisectStep())
    assert in_progress(repo) == {"bisect"}


def test_bisect_start_with_bad_and_good_checks_out_a_commit_between(repo: Git) -> None:
    ids = _ids(repo)

    started = bisect_start(repo, "main", [Ancestor("main", 7)])

    assert started.first_step == BisectStep(next=rev(repo, "HEAD"))
    assert started.first_step.next in ids[1:-1]


def test_bisecting_through_to_the_first_bad_commit(repo: Git) -> None:
    ids = _ids(repo)
    first_bad = ids[5]  # c6: the bug's commit
    bisect = bisect_start(repo, "main", [ids[0]])
    step = bisect.first_step
    tested: list[str] = []

    while step.next is not None:
        tested.append(step.next)
        step = bisect.bad() if ids.index(step.next) >= 5 else bisect.good(Head())

    assert step == BisectStep(first_bad=first_bad)
    assert len(tested) <= 3  # halving 6 candidates
    assert in_progress(repo) == {"bisect"}


def test_adjacent_bad_and_good_give_the_first_bad_commit_at_once(repo: Git) -> None:
    started = bisect_start(repo, "main", [Ancestor("main", 1)])

    assert started.first_step == BisectStep(first_bad=rev(repo, "main"))


def test_bad_then_good_each_report(repo: Git) -> None:
    bisect = bisect_start(repo)

    assert bisect.bad("main") == BisectStep()  # still waiting, for a good commit
    step = bisect.good(Ancestor("main", 2))

    assert step == BisectStep(next=rev(repo, "main~1"))
    assert rev(repo, "HEAD") == step.next


def test_good_and_skip_take_many_commits_in_one_process(
    repo: Git, git_calls: list[GitCall]
) -> None:
    bisect = bisect_start(repo, "main")
    git_calls.clear()

    bisect.good(Ancestor("main", 7), Ancestor("main", 6))
    bisect.skip(Ancestor("main", 3), Ancestor("main", 4))

    assert [call[:2] for call in git_calls] == [["bisect", "good"], ["bisect", "skip"]]


def test_with_only_skipped_commits_left_it_gives_the_candidates(repo: Git) -> None:
    bisect = bisect_start(repo, "main", [Ancestor("main", 2)])

    step = bisect.skip(Ancestor("main", 1))

    assert step == BisectStep(candidates=(rev(repo, "main~1"), rev(repo, "main")))


def test_good_with_only_skipped_commits_left_gives_the_candidates(repo: Git) -> None:
    bisect = bisect_start(repo, "main")
    bisect.skip(Ancestor("main", 1))

    step = bisect.good(Ancestor("main", 2))

    assert step == BisectStep(candidates=(rev(repo, "main~1"), rev(repo, "main")))


def test_bad_with_only_skipped_commits_left_gives_the_candidates(repo: Git) -> None:
    bisect = bisect_start(repo)
    bisect.skip(Ancestor("main", 1))
    bisect.good(Ancestor("main", 2))

    step = bisect.bad("main")

    assert step == BisectStep(candidates=(rev(repo, "main~1"), rev(repo, "main")))


def _fork(git: Git) -> None:
    """A branch, "side", off main's current head with a commit "s1", and main one on, "c2"."""
    switch(git, create=CreateBranch("side", Head()), quiet=True)
    commit(git, "s1", allow_empty=True, quiet=True)
    switch(git, "main", quiet=True)
    commit(git, "c2", allow_empty=True, quiet=True)


def test_a_bad_merge_base_says_the_bug_was_fixed_after_it(repo_from: RepoFrom) -> None:
    fork = repo_from("bisect-fork", _fork)
    bisect = bisect_start(fork, "main", ["side"])
    merge_base = rev(fork, "main~1")
    assert bisect.first_step == BisectStep(next=merge_base)  # git tests the merge base first

    step = bisect.bad(Head())

    assert step == BisectStep(bad_merge_base=merge_base)
    assert in_progress(fork) == {"bisect"}


def test_reset_ends_the_bisect_back_where_it_started(repo: Git) -> None:
    bisect = bisect_start(repo, "main", [Ancestor("main", 7)])

    bisect.reset()

    assert in_progress(repo) == frozenset()
    assert rev(repo, "HEAD") == rev(repo, "main")


def test_reset_without_a_bisect_does_nothing(repo: Git) -> None:
    head = rev(repo, "HEAD")

    bisect_reset(repo)

    assert rev(repo, "HEAD") == head


def test_reset_to_a_commit(repo: Git) -> None:
    bisect_start(repo, "main", [Ancestor("main", 7)])

    bisect_reset(repo, Ancestor("main", 3))

    assert in_progress(repo) == frozenset()
    assert rev(repo, "HEAD") == rev(repo, "main~3")


def test_a_bisect_made_for_one_in_progress_goes_on(repo: Git) -> None:
    bisect_start(repo, "main")

    step = Bisect(repo).good(Ancestor("main", 2))

    assert step == BisectStep(next=rev(repo, "main~1"))


def test_a_step_without_a_bisect_raises(repo: Git) -> None:
    with pytest.raises(GitError, match="git bisect start"):
        bisect_good(repo, Head())


@pytest.mark.parametrize("function", [bisect_good, bisect_skip])
def test_good_and_skip_take_a_commit_at_least(
    repo: Git, git_calls: list[GitCall], function: Callable[..., BisectStep]
) -> None:
    # git would mark HEAD's: given as Head().
    bisect_start(repo, "main")
    git_calls.clear()
    with pytest.raises(ValueError, match=r"at least one commit: Head\(\)"):
        function(repo)
    assert git_calls == []


def test_a_commit_both_good_and_bad_raises(repo: Git) -> None:
    bisect_start(repo, "main", [Ancestor("main", 1)])

    with pytest.raises(GitError) as raised:
        bisect_good(repo, "main")
    assert re.search(r"was both '?good'? and '?bad'?", raised.value.stdout)


@pytest.mark.parametrize(
    ("function", "args"),
    [
        (bisect_good, ("-x",)),
        (bisect_bad, ("-x",)),
        (bisect_skip, ("-x",)),
        (bisect_reset, ("-x",)),
        (bisect_start, ("-x",)),
        (bisect_start, ("main", ["-x"])),
    ],
)
def test_a_commit_like_an_option_raises(
    repo: Git, function: Callable[..., object], args: tuple[object, ...]
) -> None:
    with pytest.raises(ValueError, match="isn't a name"):
        function(repo, *args)


def test_bisect_start_refuses_good_commits_without_a_bad_one(repo: Git) -> None:
    with pytest.raises(ValueError, match="only after a bad one"):
        bisect_start(repo, None, ["main"])


# What git 2.36 says, which tests on the newest git can't make it say: the first bad commit
# and the candidates without quotes round "bad" (as before 2.55).
ID = "1" * 40
OTHER = "2" * 40


@pytest.mark.parametrize(
    ("stdout", "returncode", "step"),
    [
        (f"{ID} is the first bad commit\ncommit {ID}\n", 0, BisectStep(first_bad=ID)),
        (
            (
                "There are only 'skip'ped commits left to test.\n"
                f"The first bad commit could be any of:\n{ID}\n{OTHER}\nWe cannot bisect more!\n"
            ),
            2,
            BisectStep(candidates=(ID, OTHER)),
        ),
        (
            (
                "Bisecting: 1 revision left to test after this (roughly 1 step)\n"
                f"[{ID}] [{OTHER}] a subject\n"
            ),
            0,
            BisectStep(next=ID),
        ),
    ],
)
def test_each_way_git_reports_a_step(stdout: str, returncode: int, step: BisectStep) -> None:
    git = FakeGit()
    git.respond(["bisect", "bad"], stdout=stdout, returncode=returncode)

    assert bisect_bad(git) == step  # Head(), by default
    assert git.commands == [["bisect", "bad", "HEAD"]]


def test_another_failure_with_exit_status_2_raises() -> None:
    git = FakeGit()
    git.respond(["bisect", "skip"], stderr="fatal: something else\n", returncode=2)

    with pytest.raises(GitError, match="something else"):
        bisect_skip(git, Head())
