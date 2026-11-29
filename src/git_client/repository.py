"""Writes that make a repository: `init`, and `clone` of another; one git each, as git has no
form that makes many."""

import os
from typing import Literal

from git_client.client import CLIENT_TIMEOUT, Git, Timeout, git_process, stdout_of


def init(
    git: Git,
    path: str | os.PathLike[str],
    *,
    bare: bool = False,
    initial_branch: str | None = None,
    object_format: Literal["sha1", "sha256"] | None = None,
    ref_format: Literal["files", "reftable"] | None = None,
    separate_git_dir: str | os.PathLike[str] | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None:
    """Make a repository at `path` (from the client's directory, which needn't be in one), or
    re-initialize the one there, with one `git init --quiet`. `bare` makes one with no worktree
    (`--bare`); `initial_branch` names its unborn branch (`--initial-branch`, else as
    init.defaultBranch says); `object_format` its ids (`--object-format`: "sha256"; else as
    init.defaultObjectFormat says); `ref_format` how it stores refs (`--ref-format`, git 2.45:
    "reftable"); `separate_git_dir` puts its git directory there, and a
    `.git` file at `path` naming it (`--separate-git-dir`). Raises GitError if git fails."""
    args: list[str] = ["init", "--quiet"]
    if bare:
        args.append("--bare")
    if initial_branch is not None:
        args.append(f"--initial-branch={initial_branch}")
    if object_format is not None:
        args.append(f"--object-format={object_format}")
    if ref_format is not None:
        args.append(f"--ref-format={ref_format}")
    if separate_git_dir is not None:
        args.append(f"--separate-git-dir={os.fspath(separate_git_dir)}")
    args += ["--end-of-options", os.fspath(path)]
    stdout_of(args, git_process(git, *args, capture_output=True, timeout=timeout))


def clone(
    git: Git,
    source: str,
    path: str | os.PathLike[str],
    *,
    bare: bool = False,
    no_checkout: bool = False,
    filter: str | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None:
    """Clone the repository `source` names (a path, from the client's directory, or a URL) into
    `path`, with one `git clone --quiet`. `bare` makes a bare clone (`--bare`); `no_checkout`
    checks nothing out (`--no-checkout`); `filter` makes a partial clone that fetches only what
    it allows (`--filter`, e.g. "blob:none"), from a source whose uploadpack.allowFilter is set.
    The post-checkout hook runs, as `git clone` runs it. Raises GitError if git fails (e.g.
    a source that isn't a repository: a RemoteError)."""
    args: list[str] = ["clone", "--quiet"]
    if bare:
        args.append("--bare")
    if no_checkout:
        args.append("--no-checkout")
    if filter is not None:
        args.append(f"--filter={filter}")
    args += ["--end-of-options", source, os.fspath(path)]
    stdout_of(args, git_process(git, *args, capture_output=True, timeout=timeout))
