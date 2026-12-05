"""A bisect: `bisect_start`, which gives a `Bisect`, and `bisect_good`, `bisect_bad`,
`bisect_skip` and `bisect_reset`, a `git bisect` subcommand each, which its methods call."""

import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Generic, TypeVar

from git_client.client import (
    CLIENT_TIMEOUT,
    Git,
    ReadOnlyGit,
    Timeout,
    check_spread,
    decode,
    error_from,
    git_process,
    stdout_of,
    writer,
)
from git_client.current import check_on_branch
from git_client.revisions import Head, Rev, revision_arg

# What git prints on stdout, in English (see git_process) and with the default terms (good
# and bad: a bisect started with others raises GitError where these don't match), for each step (2.36 to 2.56; from
# 2.55 with "bad" in quotes): the commit it checked out to test next ("[<id>] subject",
# after "Bisecting: ..."), the first bad commit, or the candidates when only skipped commits
# are left, after which it exits with status 2.
_NEXT = re.compile(r"^\[([0-9a-f]{40,64})\] ", re.MULTILINE)
_FIRST_BAD = re.compile(r"^([0-9a-f]{40,64}) is the first '?bad'? commit$", re.MULTILINE)
_CANDIDATES = re.compile(
    r"^The first '?bad'? commit could be any of:\n((?:[0-9a-f]{40,64}\n)+)We cannot bisect more!$",
    re.MULTILINE,
)
_ONLY_SKIPPED = 2
# What git says on stderr, exiting with status 3, when a merge base of the bad and good
# commits, which it had checked out to test, is marked bad.
_BAD_MERGE_BASE = re.compile(r"^The merge base ([0-9a-f]{40,64}) is '?bad'?\.$", re.MULTILINE)
_MERGE_BASE_BAD = 3


@dataclass(frozen=True)
class BisectStep:
    """What git said after a step of a bisect: `next`, the commit it checked out for the
    caller to test; `first_bad`, the first bad commit, once it's found; `candidates`, the
    commits the first bad one could be, when only skipped ones are left to test; or
    `bad_merge_base`, a merge base of the bad and good commits, just marked bad: the bug was
    fixed, not introduced, between it and the good commits, so there's no first bad commit to
    find (the bisect stays in progress, for `bisect_reset`). None of them while git waits to
    be told a good or a bad commit."""

    next: str | None = None
    first_bad: str | None = None
    candidates: tuple[str, ...] = ()
    bad_merge_base: str | None = None


# The client a Bisect holds: covariant, as stopped.py's is (see there).
C_co = TypeVar("C_co", bound=ReadOnlyGit, covariant=True)


@dataclass(frozen=True)
class Bisect(Generic[C_co]):  # noqa: UP046 (see C_co)
    """A bisect in `git`'s worktree, whose methods each call the function of their name
    (`good` calls `bisect_good`, ...). `first_step` is what git said as `bisect_start` started
    it: the commit to test, or the first bad commit if what it was told already says; it
    stays as it was, and each method returns its own step. Making one reads nothing, so
    `Bisect(git)` is the bisect in progress, its `first_step` empty, as `bisect_in_progress`
    gives it where there is one. Generic over the client it holds, as the `Stopped*` objects
    are: the methods write, so they take a `self` holding a `Git`, and raise TypeError for a
    `ReadOnlyGit`'s."""

    git: C_co
    first_step: BisectStep = BisectStep()

    def good(self: Bisect[Git], *commits: Rev, timeout: Timeout = CLIENT_TIMEOUT) -> BisectStep:
        """`bisect_good(git, *commits)`: these commits (e.g. `Head()`) don't have the bug."""
        return bisect_good(writer(self.git), *commits, timeout=timeout)

    def bad(
        self: Bisect[Git], commit: Rev = Head(), *, timeout: Timeout = CLIENT_TIMEOUT
    ) -> BisectStep:
        """`bisect_bad(git, commit)`: this commit (by default `Head()`) has the bug."""
        return bisect_bad(writer(self.git), commit, timeout=timeout)

    def skip(self: Bisect[Git], *commits: Rev, timeout: Timeout = CLIENT_TIMEOUT) -> BisectStep:
        """`bisect_skip(git, *commits)`: these commits (e.g. `Head()`) can't be tested."""
        return bisect_skip(writer(self.git), *commits, timeout=timeout)

    def reset(
        self: Bisect[Git], commit: Rev | None = None, *, timeout: Timeout = CLIENT_TIMEOUT
    ) -> None:
        """`bisect_reset(git, commit)`: end the bisect (if there is one), checking out where
        it started (None) or `commit`."""
        bisect_reset(writer(self.git), commit, timeout=timeout)


def bisect_start(
    git: Git,
    bad: Rev | None = None,
    good: Sequence[Rev] = (),
    *,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> Bisect[Git]:
    """Start a bisect, with one `git bisect start`, and return it: given `bad` (a commit with
    the bug) and any `good` ones (without), git checks out the commit halfway, its
    `first_step`'s `next` (or gives the first bad commit, if they're adjacent); given no good
    commit, it waits to be told. Raises ValueError for good commits without a bad one, and for
    a str that isn't only a name (see `Rev`), e.g. one starting with `-`; GitError if git
    fails (e.g. a bisect already in progress, or a revision that names nothing)."""
    good = list(good)  # read once, here: checked, then given to git
    if good and bad is None:
        raise ValueError("bisect_start takes good commits only after a bad one")
    check_on_branch(git, bad, good, timeout=timeout)
    # revision_arg refuses a str starting with "-": `git bisect` takes no `--end-of-options`.
    args = ("bisect", "start", *map(revision_arg, [] if bad is None else [bad, *good]))
    return Bisect(git, _step(args, git_process(git, *args, capture_output=True, timeout=timeout)))


def bisect_good(git: Git, *commits: Rev, timeout: Timeout = CLIENT_TIMEOUT) -> BisectStep:
    """Mark `commits` (at least one: `Head()` for the one checked out) good, with one `git
    bisect good` for them all, and return what git said: the next commit to test, which it
    checked out, or the first bad commit (see `BisectStep`). Raises ValueError for no commit,
    and for a str that isn't only a name (see `Rev`); GitError if git fails (e.g. no bisect in
    progress, or a commit already marked bad)."""
    check_spread(commits, "bisect_good's commits")
    return _mark(git, "good", commits, timeout)


def bisect_bad(git: Git, commit: Rev = Head(), *, timeout: Timeout = CLIENT_TIMEOUT) -> BisectStep:
    """Mark `commit` (by default `Head()`, the one checked out) bad, with one `git bisect bad`,
    and return what git said, as `bisect_good` does; or, for a merge base git checked out to
    test, that the bug was fixed after it (`bad_merge_base`)."""
    return _mark(git, "bad", (commit,), timeout)


def bisect_skip(git: Git, *commits: Rev, timeout: Timeout = CLIENT_TIMEOUT) -> BisectStep:
    """Mark `commits` (at least one: `Head()` for the one checked out) as ones that can't be
    tested, with one `git bisect skip` for them all, and return what git said, as
    `bisect_good` does: with only skipped commits left, the candidates for the first bad
    one."""
    check_spread(commits, "bisect_skip's commits")
    return _mark(git, "skip", commits, timeout)


def bisect_reset(git: Git, commit: Rev | None = None, *, timeout: Timeout = CLIENT_TIMEOUT) -> None:
    """End the bisect, with one `git bisect reset`, checking out where it started (`commit`
    None: the branch or commit checked out as it started, not HEAD), or `commit`. Without a
    bisect in progress, it does nothing (git says so and exits with status 0). Raises
    ValueError for a str that isn't only a name (see `Rev`); GitError if git fails."""
    check_on_branch(git, commit, timeout=timeout)
    args = ("bisect", "reset", *([] if commit is None else [revision_arg(commit)]))
    stdout_of(args, git_process(git, *args, capture_output=True, timeout=timeout))


def _mark(git: Git, term: str, commits: Sequence[Rev], timeout: Timeout) -> BisectStep:
    if not commits:
        # git would mark HEAD's: say so, with Head().
        raise ValueError(f"bisect_{term} takes at least one commit: Head() for HEAD's")
    check_on_branch(git, commits, timeout=timeout)
    args = ("bisect", term, *map(revision_arg, commits))
    return _step(args, git_process(git, *args, capture_output=True, timeout=timeout))


def _step(args: tuple[str, ...], result: subprocess.CompletedProcess[bytes]) -> BisectStep:
    """What git said of the step it took, or GitError if it failed."""
    stdout = decode(result.stdout)
    if result.returncode == _ONLY_SKIPPED and (candidates := _CANDIDATES.search(stdout)):
        return BisectStep(candidates=tuple(candidates[1].split()))
    if result.returncode == _MERGE_BASE_BAD and (
        merge_base := _BAD_MERGE_BASE.search(decode(result.stderr))
    ):
        return BisectStep(bad_merge_base=merge_base[1])
    if result.returncode:
        raise error_from(args, result)
    if first_bad := _FIRST_BAD.search(stdout):
        return BisectStep(first_bad=first_bad[1])
    if found := _NEXT.search(stdout):
        return BisectStep(next=found[1])
    return BisectStep()
