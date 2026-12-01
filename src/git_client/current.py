"""What a `CurrentBranch()` needs before git runs: the branch HEAD points at, read in-process
where libgit2 reads it as git does, and `check_on_branch`, which refuses a detached HEAD."""

from git_client import native
from git_client.client import (
    CLIENT_TIMEOUT,
    GIT_NEEDED,
    ReadOnlyGit,
    Timeout,
    added_environment,
    decode,
    libgit2_read,
    read_process,
    stdout_of,
)
from git_client.errors import DetachedHeadError
from git_client.revisions import uses_current_branch

# What git runs to read where HEAD points, and DetachedHeadError's command, whoever read it.
_ARGS = ("symbolic-ref", "--quiet", "HEAD")
# git symbolic-ref's no: the ref isn't symbolic (a detached HEAD).
_NOT_SYMBOLIC = 1


def head_branch(git: ReadOnlyGit, timeout: Timeout = CLIENT_TIMEOUT) -> str | None:
    """The full name of the branch HEAD points at ("refs/heads/main"; an unborn one's too),
    or None where HEAD is detached, or points at a ref that's no branch (as git, which then
    has no current branch: `@{upstream}` says "HEAD does not point to a branch"). In-process
    (native.head_target, see the client's `backend`); else one `git symbolic-ref HEAD`."""
    target = libgit2_read(
        git, _ARGS, lambda: native.head_target(git.directory, added_environment(git))
    )
    if target is GIT_NEEDED:
        result = read_process(git, *_ARGS, capture_output=True, timeout=timeout)
        if result.returncode == _NOT_SYMBOLIC:
            return None
        target = decode(stdout_of(_ARGS, result)).removesuffix("\n")
    return target if target is not None and target.startswith("refs/heads/") else None


def check_on_branch(git: ReadOnlyGit, *given: object, timeout: Timeout = CLIENT_TIMEOUT) -> None:
    """Raise DetachedHeadError if any of `given` (a function's arguments: revisions, or what
    holds them, at any depth: see `uses_current_branch`) holds a `CurrentBranch()` and HEAD is
    on no branch, as `head_branch` reads it. Reads nothing where none holds one. Every typed
    function that takes a revision calls it before git runs, as git would read the current
    branch's forms (`@{n}`) of a detached HEAD otherwise, or fail in its own words."""
    if uses_current_branch(given) and head_branch(git, timeout) is None:
        raise detached()


def detached() -> DetachedHeadError:
    """The DetachedHeadError for a CurrentBranch() where HEAD is on no branch."""
    message = "HEAD is detached (or on no branch), so CurrentBranch() names no branch"
    return DetachedHeadError(_ARGS, None, "", message=message)
