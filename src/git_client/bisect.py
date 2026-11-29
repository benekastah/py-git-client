"""A bisect: `bisect_start`, which gives a `Bisect`, and `bisect_good`, `bisect_bad`,
`bisect_skip` and `bisect_reset`, a `git bisect` subcommand each, which its methods call."""

import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass

from git_client.client import CLIENT_TIMEOUT, Git, Timeout, decode, error_from, stdout_of

# What git prints on stdout, in English (see Git.process) and with the default terms (good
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


@dataclass(frozen=True)
class Bisect:
    """A bisect in `git`'s worktree, whose methods each call the function of their name
    (`good` calls `bisect_good`, ...). `first_step` is what git said as `bisect_start` started
    it: the commit to test, or the first bad commit if what it was told already says; it
    stays as it was, and each method returns its own step. Making one reads nothing, so
    `Bisect(git)` is the bisect in progress (see `operations_in_progress`), its `first_step`
    empty."""

    git: Git
    first_step: BisectStep = BisectStep()

    def good(self, *commits: str, timeout: Timeout = CLIENT_TIMEOUT) -> BisectStep:
        """`bisect_good(git, *commits)`: these commits (HEAD if none) don't have the bug."""
        return bisect_good(self.git, *commits, timeout=timeout)

    def bad(self, commit: str | None = None, *, timeout: Timeout = CLIENT_TIMEOUT) -> BisectStep:
        """`bisect_bad(git, commit)`: this commit (HEAD if None) has the bug."""
        return bisect_bad(self.git, commit, timeout=timeout)

    def skip(self, *commits: str, timeout: Timeout = CLIENT_TIMEOUT) -> BisectStep:
        """`bisect_skip(git, *commits)`: these commits (HEAD if none) can't be tested."""
        return bisect_skip(self.git, *commits, timeout=timeout)

    def reset(self, commit: str | None = None, *, timeout: Timeout = CLIENT_TIMEOUT) -> None:
        """`bisect_reset(git, commit)`: end the bisect (if there is one)."""
        bisect_reset(self.git, commit, timeout=timeout)


def _refuse_options(commits: Sequence[str | None]) -> None:
    """Refuse a name git would read as an option: `git bisect` takes no `--end-of-options`."""
    for name in commits:
        if name is not None and name.startswith("-"):
            raise ValueError(f"commit {name!r} would be read as an option")


def bisect_start(
    git: Git,
    bad: str | None = None,
    good: Sequence[str] = (),
    *,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> Bisect:
    """Start a bisect, with one `git bisect start`, and return it: given `bad` (a commit with
    the bug) and any `good` ones (without), git checks out the commit halfway, its
    `first_step`'s `next` (or gives the first bad commit, if they're adjacent); given no good
    commit, it waits to be told. Raises ValueError for good commits without a bad one, and for
    a commit starting with `-`; GitError if git fails (e.g. a bisect already in progress, or a
    revision that names nothing)."""
    if good and bad is None:
        raise ValueError("bisect_start takes good commits only after a bad one")
    _refuse_options([bad, *good])
    args = ("bisect", "start", *([] if bad is None else [bad]), *good)
    return Bisect(git, _step(args, git.process(*args, capture_output=True, timeout=timeout)))


def bisect_good(git: Git, *commits: str, timeout: Timeout = CLIENT_TIMEOUT) -> BisectStep:
    """Mark `commits` (HEAD if none) good, with one `git bisect good` for them all, and return
    what git said: the next commit to test, which it checked out, or the first bad commit
    (see `BisectStep`). Raises ValueError for a commit starting with `-`; GitError if git fails
    (e.g. no bisect in progress, or a commit already marked bad)."""
    return _mark(git, "good", commits, timeout)


def bisect_bad(
    git: Git, commit: str | None = None, *, timeout: Timeout = CLIENT_TIMEOUT
) -> BisectStep:
    """Mark `commit` (HEAD if None) bad, with one `git bisect bad`, and return what git said,
    as `bisect_good` does; or, for a merge base git checked out to test, that the bug was
    fixed after it (`bad_merge_base`)."""
    return _mark(git, "bad", () if commit is None else (commit,), timeout)


def bisect_skip(git: Git, *commits: str, timeout: Timeout = CLIENT_TIMEOUT) -> BisectStep:
    """Mark `commits` (HEAD if none) as ones that can't be tested, with one `git bisect skip`
    for them all, and return what git said, as `bisect_good` does: with only skipped commits
    left, the candidates for the first bad one."""
    return _mark(git, "skip", commits, timeout)


def bisect_reset(git: Git, commit: str | None = None, *, timeout: Timeout = CLIENT_TIMEOUT) -> None:
    """End the bisect, with one `git bisect reset`, checking out where it started, or `commit`.
    Without a bisect in progress, it does nothing (git says so and exits with status 0).
    Raises ValueError for a commit starting with `-`; GitError if git fails."""
    _refuse_options([commit])
    args = ("bisect", "reset", *([] if commit is None else [commit]))
    stdout_of(args, git.process(*args, capture_output=True, timeout=timeout))


def _mark(git: Git, term: str, commits: Sequence[str], timeout: Timeout) -> BisectStep:
    _refuse_options(commits)
    args = ("bisect", term, *commits)
    return _step(args, git.process(*args, capture_output=True, timeout=timeout))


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
