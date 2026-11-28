"""Writes that go through an index: the working tree as a tree (`snapshot_tree`, in a
temporary index) and `add_intent_to_add` (in the real one)."""

import contextlib
import shutil
from collections.abc import Sequence
from pathlib import Path

from git_client.batch import git_paths
from git_client.client import CLIENT_TIMEOUT, Git, Timeout, decode, encode, git_process, stdout_of


def snapshot_tree(
    git: Git, *, include_untracked: bool = False, timeout: Timeout = CLIENT_TIMEOUT
) -> str:
    """The id of a tree (written to the object database) of the client's working tree: its
    tracked files as they are on disk, as `git stash` records them, with what's staged for a
    file that was deleted from the disk gone. With `include_untracked`, its untracked files
    too (`git stash -u`), but not ignored ones. HEAD's tree if nothing changed. Nothing is
    ever committed, and the real index and the working tree are left as they were.

    It's made in a temporary index that starts as a copy of the real one (a plain copy of one
    file, so `git add` keeps what it knows of the files, and reads only those that changed
    since the index was written), then `git add --update` (or `--all`) over the whole
    worktree and `git write-tree`: a `git rev-parse --git-path` and two more git processes.
    A path that's unmerged in the index takes the working tree's file, as `git add` does:
    a tool that wants none checks first (see `status`). No hook runs. Raises GitError if git
    fails, e.g. NotARepositoryError, or a plain GitError in a bare repository, which has no
    worktree. A FakeGit test responds to `["rev-parse", "--git-path", "index"]` with a path,
    `["add"]` and `["write-tree"]` with an id."""
    import tempfile  # here: importing it costs milliseconds every tool would pay at start

    [index] = git_paths(git, "index")
    with tempfile.TemporaryDirectory() as scratch:
        copy = Path(scratch) / "index"
        with contextlib.suppress(FileNotFoundError):  # No index is an empty one, as git reads it.
            shutil.copy2(index, copy)
        env = {"GIT_INDEX_FILE": str(copy)}
        add = ("add", "--all" if include_untracked else "--update")
        stdout_of(add, git_process(git, *add, capture_output=True, env=env, timeout=timeout))
        write = ("write-tree",)
        written = stdout_of(
            write, git_process(git, *write, capture_output=True, env=env, timeout=timeout)
        )
    return decode(written).strip()


def add_intent_to_add(git: Git, paths: Sequence[str], *, timeout: Timeout = CLIENT_TIMEOUT) -> None:
    """Tell git of each untracked file in `paths` (from the top of the worktree, each exactly,
    not as a pattern: `a[1].txt` doesn't match `a1.txt`), as `git add --intent-to-add` does:
    the real index gets an empty entry for it, so it shows as a new file in `git diff` and
    `git status` (` A`) and not as untracked, and nothing of its content is staged. One `git
    add` for them all, with their names on stdin (so no number of them is too long for a
    command line); none for no paths. Runs no hook. Raises ValueError for an empty path or
    one with a NUL, and GitError for what git refuses (e.g. a path that matches no file)."""
    if not paths:
        return
    specs: list[bytes] = []
    for path in paths:
        if not path or "\0" in path:
            raise ValueError(f"path {path!r} is empty or holds a NUL")
        specs.append(b":(top,literal)" + encode(path) + b"\0")
    args = ("add", "--intent-to-add", "--pathspec-from-file=-", "--pathspec-file-nul")
    stdout_of(
        args, git_process(git, *args, capture_output=True, input=b"".join(specs), timeout=timeout)
    )
