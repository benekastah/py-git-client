"""Submodules: `submodule_add`, one `git submodule add`."""

import os

from git_client.client import CLIENT_TIMEOUT, Git, Timeout, git_process, stdout_of


def submodule_add(
    git: Git, url: str, path: str | os.PathLike[str], *, timeout: Timeout = CLIENT_TIMEOUT
) -> None:
    """Add the repository at `url` (a URL, or a path relative to the superproject's remote,
    e.g. "./", or an absolute one) as a submodule at `path`, cloning it there and staging it
    and `.gitmodules`, with one `git submodule add --quiet`. A local (file://) URL needs
    protocol.file.allow, which git doesn't allow submodules by default: give it in the
    client's `config` (`{"protocol.file.allow": "always"}`). Raises GitError if git fails."""
    args = ("submodule", "add", "--quiet", "--", url, os.fspath(path))
    stdout_of(args, git_process(git, *args, capture_output=True, timeout=timeout))
