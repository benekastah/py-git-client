"""How commits are related, as `git merge-base` answers in its modes: their merge bases,
whether one is an ancestor of another, which of many no other reaches, and where a branch
forked from a ref."""

import re
from dataclasses import dataclass
from typing import Literal, overload

from git_client import native
from git_client.client import (
    CLIENT_TIMEOUT,
    GIT_NEEDED,
    EnvValue,
    ReadOnlyGit,
    Timeout,
    added_environment,
    check_spread,
    decode,
    error_from,
    libgit2_read,
    read_process,
)
from git_client.current import check_on_branch
from git_client.errors import GitError
from git_client.performance import record_read
from git_client.revisions import Head, Rev, refuse_none_for_head, revision_arg

# merge-base's exit status for a no: not an ancestor, or no merge base or fork point found.
_NO = 1
# What git says as it fails, which --fork-point does with exit 1 too (e.g. of a tree): then it's
# no answer.
_ERROR = re.compile(r"^error: ", re.MULTILINE)


# The command merge_base runs, for NotStartedError where libgit2 answers.
_ARGS = ("merge-base",)


def _merge_base(
    git: ReadOnlyGit, *options: str, revisions: tuple[str, ...], timeout: Timeout
) -> tuple[tuple[str, ...], list[str] | None]:
    """git's arguments for `git merge-base <options> <revisions>`, and the lines it printed, or
    None for its no (exit 1, with no error said)."""
    args = ("merge-base", *options, "--end-of-options", *revisions)
    result = read_process(git, *args, capture_output=True, timeout=timeout)
    if result.returncode == _NO and not _ERROR.search(decode(result.stderr)):
        return args, None
    if result.returncode != 0:
        raise error_from(args, result)
    return args, decode(result.stdout).splitlines()


def _one(args: tuple[str, ...], lines: list[str] | None) -> str | None:
    """The one commit merge-base found, or None if it found none."""
    if lines is not None and len(lines) != 1:
        raise GitError(args, 0, f"merge-base printed {len(lines)} commits, not one: {lines!r}")
    return None if lines is None else lines[0]


@dataclass(frozen=True)
class IsAncestor:
    """`merge_base(is_ancestor=...)`: whether the commit `ancestor` names is in the history of
    the one `descendant` names (`--is-ancestor`)."""

    ancestor: Rev
    descendant: Rev


@dataclass(frozen=True)
class ForkPoint:
    """`merge_base(fork_point=...)`: where the history of `commit` (by default `Head()`,
    HEAD's, as git takes it given none) forked from the ref `upstream` (`--fork-point`)."""

    upstream: Rev
    commit: Rev = Head()

    def __post_init__(self) -> None:
        refuse_none_for_head(self.commit, self)


@overload
def merge_base(
    git: ReadOnlyGit, *, is_ancestor: IsAncestor, timeout: Timeout = CLIENT_TIMEOUT
) -> bool: ...
@overload
def merge_base(
    git: ReadOnlyGit, *commits: Rev, independent: Literal[True], timeout: Timeout = CLIENT_TIMEOUT
) -> list[str]: ...
@overload
def merge_base(
    git: ReadOnlyGit, *, fork_point: ForkPoint, timeout: Timeout = CLIENT_TIMEOUT
) -> str | None: ...
@overload
def merge_base(
    git: ReadOnlyGit,
    *commits: Rev,
    all: bool = False,
    octopus: bool = False,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> list[str]: ...
@record_read("git")
def merge_base(
    git: ReadOnlyGit,
    *commits: Rev,
    all: bool = False,
    octopus: bool = False,
    is_ancestor: IsAncestor | None = None,
    independent: bool = False,
    fork_point: ForkPoint | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> list[str] | bool | str | None:
    """One `git merge-base`, in the mode it's given, if any (ValueError for more than one, or
    for arguments the mode doesn't take):

    - With none: a list of the best common ancestors' ids of the `commits`, always a list: of
      one, as git picks it where there are several (after criss-cross merges), or with `all`,
      of every one (`--all`); [] if they have no history in common. With more than two, it's
      one answer, not one per pair: as git takes them, the best common ancestors of the first
      and a merge of all the others (made up, not made), or with `octopus` (`--octopus`), those
      all of them have in common, as for a merge of them all. It takes two commits or more (one
      or more with `octopus`).
    - `is_ancestor` (an `IsAncestor`, and no `commits`): whether its `ancestor` is in the
      history of its `descendant` (or is it), as git sees that history (with its replace
      refs, grafts and shallow boundary). One process per pair, as git has no form for many
      pairs (for many refs against one commit, `for_each_ref(merged=...)` asks it once).
    - `independent`: the ids of the `commits` that none of the others can reach
      (`--independent`), each once, in the order git gives them; [] for none (and no
      process). One process for all of them.
    - `fork_point` (a `ForkPoint`, and no `commits`): where the history of its `commit`
      forked from the ref `upstream`, or None if git finds no such point: not only their
      merge base, as git looks in upstream's reflog too, for a commit upstream once pointed
      at, before it was rewritten, that the history of `commit` was built on. `upstream` is a
      ref ("refs/heads/main", a name git expands to one, or `Upstream(CurrentBranch())`):
      one that names no ref (an object id too) raises UnknownRevisionError, and one that names
      no commit (an annotated tag with no reflog) GitError. For a full id the repository lacks
      as `commit`, git says nothing, as when it finds no fork point: None. An error git reports
      as it reads upstream's reflog (e.g. an entry whose commit is missing, or is a tree)
      raises when git finds no fork point, as git then says it failed, though not when it finds
      one, as git then answers.

    In-process (see the client's `backend`), for names in the syntax `rev_parse` answers
    in-process: `is_ancestor`, `independent`, and with no mode, of two commits, where one is
    the other's ancestor or they have no history in common; else one process (with
    Backend.LIBGIT2, NeedsGitError instead), as where the repository has replace refs or a
    name names nothing or no commit (git says which), and where two commits' merge base is
    neither (libgit2 can't tell whether there are several, of which git picks one).
    `fork_point`, `octopus` and more than two commits have no libgit2 path: one process,
    whatever the backend.

    Each commit is a `Rev`. Raises UnknownRevisionError for one that names nothing,
    WrongTypeError for one that names no commit (e.g. a tree), and ValueError, starting no
    git, for a str that isn't only a name."""
    check_spread(commits, "merge_base's commits")
    # Each as git's syntax, which raises for a str that isn't a name, before any git starts.
    names = tuple(revision_arg(commit) for commit in commits)
    pair = () if is_ancestor is None else (is_ancestor.ancestor, is_ancestor.descendant)
    pair = tuple(revision_arg(rev) for rev in pair)
    fork = () if fork_point is None else (fork_point.upstream, fork_point.commit)
    fork = tuple(revision_arg(rev) for rev in fork)
    check_on_branch(git, commits, is_ancestor, fork_point, timeout=timeout)

    def where() -> tuple[str, dict[str, EnvValue]]:
        return git.directory, added_environment(git)

    modes = [is_ancestor is not None, independent, fork_point is not None]
    if sum(modes) > 1 or (any(modes) and (all or octopus)):
        raise ValueError("merge_base takes one mode, and all and octopus only with none")
    if is_ancestor is not None or fork_point is not None:
        if commits:
            raise ValueError("merge_base takes no commits with is_ancestor or fork_point")
        if is_ancestor is not None:
            found = libgit2_read(git, _ARGS, lambda: native.is_ancestor(*where(), *pair))
            if found is not GIT_NEEDED:
                return found
            _, lines = _merge_base(git, "--is-ancestor", revisions=pair, timeout=timeout)
            return lines is not None
        return _one(*_merge_base(git, "--fork-point", revisions=fork, timeout=timeout))
    if independent:
        if not names:
            return []
        ids = libgit2_read(git, _ARGS, lambda: native.independent(*where(), names))
        if ids is not GIT_NEEDED:
            return ids
        args, lines = _merge_base(git, "--independent", revisions=names, timeout=timeout)
        if not lines:  # nor exit 1, git's no, which it has none of for --independent
            status = _NO if lines is None else 0
            raise GitError(args, status, "merge-base printed no commit, of some")
        return lines
    if len(names) < (1 if octopus else 2):
        raise ValueError("merge_base takes two commits or more (one or more with octopus)")
    if len(names) == 2 and not octopus:
        bases = libgit2_read(git, _ARGS, lambda: native.merge_base(*where(), *names))
        if bases is not GIT_NEEDED:
            return bases
    options = [option for option, on in (("--all", all), ("--octopus", octopus)) if on]
    args, lines = _merge_base(git, *options, revisions=names, timeout=timeout)
    if lines is None:
        return []
    if not lines or (not all and len(lines) != 1):
        raise GitError(args, 0, f"merge-base printed {len(lines)} commits, not one: {lines!r}")
    return lines
