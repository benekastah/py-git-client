"""The stash: `stash_push`, `stash_pop` and `stash_create`, a `git stash` subcommand each."""

from git_client.client import (
    CLIENT_TIMEOUT,
    Git,
    Timeout,
    decode,
    error_from,
    git_process,
    stdout_of,
)


def stash_push(
    git: Git,
    *,
    include_untracked: bool = False,
    message: str | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None:
    """Stash the worktree's changes and what's staged, and put the worktree and index back to
    HEAD's, with one `git stash push --quiet`; nothing to stash does nothing. With
    `include_untracked`, untracked files too, but for ignored ones (`--include-untracked`);
    `message` labels it (`--message`). Raises GitError if git fails (e.g. unmerged paths)."""
    args = ["stash", "push", "--quiet"]
    if include_untracked:
        args.append("--include-untracked")
    if message is not None:
        args += ["--message", message]
    stdout_of(args, git_process(git, *args, capture_output=True, timeout=timeout))


def stash_pop(git: Git, *, index: bool = False, timeout: Timeout = CLIENT_TIMEOUT) -> None:
    """Apply the latest stash to the worktree and drop it, with one `git stash pop --quiet`;
    with `index`, put back what was staged as staged (`--index`). Raises GitError if git
    fails: e.g. no stash, or changes in the way; on a conflict git keeps the stash."""
    args = ["stash", "pop", "--quiet", *(["--index"] if index else [])]
    stdout_of(args, git_process(git, *args, capture_output=True, timeout=timeout))


def stash_create(
    git: Git, message: str | None = None, *, timeout: Timeout = CLIENT_TIMEOUT
) -> str | None:
    """Commit the worktree's changes and what's staged as a stash would, without changing the
    worktree, the index or refs/stash, and return the commit's id (its first parent is HEAD),
    or None if there's nothing to stash; one `git stash create`. Untracked files are left
    out. Raises GitError if git fails."""
    args = ["stash", "create", *([message] if message is not None else [])]
    result = git_process(git, *args, capture_output=True, timeout=timeout)
    # Nothing to stash: git prints nothing, and exits 0, or 1 where the index's stat
    # information was stale (a file touched, or a repository copied), which it refreshes.
    if result.returncode == 1 and not result.stdout and not result.stderr:
        return None
    if result.returncode:
        raise error_from(args, result)
    return decode(result.stdout).strip() or None
