"""Writes that go through an index: the working tree as a tree (`snapshot_tree`, in a
temporary index); `add`, `mv`, `update_index` and `apply`, which change one; `read_tree` and
`write_tree`, between an index and a tree; and `TemporaryIndex`, an index other than the
repository's for them."""

import contextlib
import os
import re
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Self

from git_client.batch import rev_parse
from git_client.client import (
    CLIENT_TIMEOUT,
    Arg,
    EnvValue,
    Git,
    ReadOnlyGit,
    Timeout,
    check_sequence,
    decode,
    encode,
    error_from,
    git_process,
    read_output,
    stdout_of,
)
from git_client.current import check_on_branch
from git_client.errors import PatchFailedError
from git_client.revisions import Rev, revision_arg

if TYPE_CHECKING:
    from tempfile import TemporaryDirectory


class TemporaryIndex:
    """An index other than the repository's, for `read_tree`, `update_index`, `add`, `apply`
    and `write_tree` (their `index`), whose methods of those names call them with `git`. At
    `path`, from the client's directory if relative, which is kept; or, given None, in a
    temporary directory that a `with` block makes, and removes as it ends:

        with TemporaryIndex(git) as index:
            index.read_tree("HEAD")
            index.update_index([IndexEntry("100644", blob, "tool.py")])
            tree = index.write_tree()

    It starts empty, as no file is, for git, until git writes it. Given a path, it's used
    with or without a block, and in any number of them; without, its `path` outside its block
    raises ValueError, and so does a second block.

    An index is its client's: given to another client's function (`read_tree(other, tree,
    index=index)`), that client's repository reads and writes it, mixing the two
    repositories' objects and paths in one index."""

    def __init__(self, git: Git, path: str | os.PathLike[str] | None = None) -> None:
        self.git = git
        self._path = None if path is None else Path(os.path.abspath(Path(git.directory, path)))
        self._temporary = path is None
        self._scratch: TemporaryDirectory[str] | None = None
        self._entered = False

    @property
    def path(self) -> Path:
        """Where the index is, absolute."""
        if self._path is None:
            raise ValueError("a temporary index is only in its with block")
        return self._path

    def __enter__(self) -> Self:
        if self._temporary:
            if self._entered:
                raise ValueError("a temporary index's with block runs once")
            self._entered = True
            import tempfile  # here: importing it costs milliseconds every tool would pay at start

            self._scratch = tempfile.TemporaryDirectory()
            self._path = Path(self._scratch.name) / "index"
        return self

    def __exit__(
        self,
        type: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._scratch is not None:
            self._path = None
            self._scratch.cleanup()

    def read_tree(self, tree: Rev | None, *, timeout: Timeout = CLIENT_TIMEOUT) -> None:
        """`read_tree(git, tree, index=self)`."""
        read_tree(self.git, tree, index=self, timeout=timeout)

    def update_index(
        self, entries: Sequence[IndexEntry], *, timeout: Timeout = CLIENT_TIMEOUT
    ) -> None:
        """`update_index(git, entries, index=self)`."""
        update_index(self.git, entries, index=self, timeout=timeout)

    def add(
        self,
        paths: Sequence[str] = (),
        *,
        update: bool = False,
        all: bool = False,
        intent_to_add: bool = False,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> None:
        """`add(git, paths, ..., index=self)`."""
        add(self.git, paths, update=update, all=all, intent_to_add=intent_to_add, index=self,
            timeout=timeout)  # fmt: skip

    def apply(
        self, patch: bytes, *, three_way: bool = False, timeout: Timeout = CLIENT_TIMEOUT
    ) -> None:
        """`apply(git, patch, cached=True, three_way=..., index=self)`."""
        apply(self.git, patch, cached=True, three_way=three_way, index=self, timeout=timeout)

    def write_tree(self, *, timeout: Timeout = CLIENT_TIMEOUT) -> str:
        """`write_tree(git, index=self)`."""
        return write_tree(self.git, index=self, timeout=timeout)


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
    worktree and `git write-tree`: a `git rev-parse --git-path` and two more git processes,
    each with `timeout`. A path that's unmerged in the index takes the working tree's file,
    as `git add` does: a tool that wants none checks first (see `status`). No hook runs.
    Raises GitError if git fails, e.g. NotARepositoryError, or a plain GitError in a bare
    repository, which has no worktree. A FakeGit test responds to `["rev-parse",
    "--path-format=absolute", "--git-path", "index"]` with a path, `["add"]` and
    `["write-tree"]` with an id."""
    [real] = rev_parse(git, git_path=["index"], timeout=timeout)
    with TemporaryIndex(git) as index:
        with contextlib.suppress(FileNotFoundError):  # No index is an empty one, as git reads it.
            # copy2, which keeps the index's mtime: git trusts an entry's stat data only where
            # the file's mtime is older than the index's, so a newer copy would have it take a
            # file changed in the index's last tick (same size, same mtime) as unchanged.
            shutil.copy2(real, index.path)
        index.add(update=not include_untracked, all=include_untracked, timeout=timeout)
        return index.write_tree(timeout=timeout)


def add(
    git: Git,
    paths: Sequence[str] = (),
    *,
    update: bool = False,
    all: bool = False,
    intent_to_add: bool = False,
    index: TemporaryIndex | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None:
    """Stage `paths` in the index (the repository's, or `index`), as `git add` does: each from
    the top of the worktree, exactly, not as a pattern (`a[1].txt` doesn't match `a1.txt`); a
    directory's files too. One `git add` for them all, with their names on stdin (so no
    number of them is too long for a command line).

    At most one of: `update` stages only what changed in tracked files, a deleted one's
    removal too, and no new file (`--update`); `all` stages new files as well, but not ignored
    ones (`--all`); and `intent_to_add` stages no content, but gives each untracked file an
    empty entry (`--intent-to-add`), so it shows as a new file in `git diff` and `git status`
    and not as untracked. With `update` or `all` and no paths, the whole worktree; with
    neither, no paths start no process. Runs no hook. Raises ValueError for more than one of
    them, and for an empty path or one with a NUL; GitError for what git refuses (e.g. a path
    that matches no file)."""
    if update + all + intent_to_add > 1:
        raise ValueError("add takes one of update, all and intent_to_add")
    switch: list[str] = []
    if update:
        switch = ["--update"]
    elif all:
        switch = ["--all"]
    elif intent_to_add:
        switch = ["--intent-to-add"]
    env = _index_env(index)
    if not paths:
        if update or all:
            args = ("add", *switch)
            stdout_of(args, git_process(git, *args, capture_output=True, env=env, timeout=timeout))
        return
    specs: list[bytes] = []
    for path in paths:
        if not path or "\0" in path:
            raise ValueError(f"path {path!r} is empty or holds a NUL")
        specs.append(b":(top,literal)" + encode(path) + b"\0")
    args = ("add", *switch, "--pathspec-from-file=-", "--pathspec-file-nul")
    result = git_process(
        git, *args, capture_output=True, input=b"".join(specs), env=env, timeout=timeout
    )
    stdout_of(args, result)


def _checked_path(path: str) -> bytes:
    """`path` as git takes it, or ValueError for one that it can't."""
    if not path or "\0" in path:
        raise ValueError(f"path {path!r} is empty or holds a NUL")
    return encode(path)


def mv(
    git: Git, sources: Sequence[str], destination: str, *, timeout: Timeout = CLIENT_TIMEOUT
) -> None:
    """Move tracked files, in the worktree and the index, with one `git mv`: one source to
    `destination`, its new path, or many into `destination`, a directory that exists. Paths
    are from the client's directory. None starts no process. Raises ValueError for an empty
    path or one with a NUL, and GitError for what git refuses (e.g. an untracked or missing
    source, or a destination that exists)."""
    check_sequence(sources, "mv's sources")
    if not sources:
        return
    for path in (*sources, destination):
        _checked_path(path)
    args = ("mv", "--", *sources, destination)
    stdout_of(args, git_process(git, *args, capture_output=True, timeout=timeout))


@dataclass(frozen=True)
class IndexEntry:
    """An entry for `update_index`: the file at `path` (from the top of the worktree), with
    `mode` (e.g. "100644", "100755", "120000" for a symlink, "160000" for a submodule's
    commit) and object `id`; or mode "0" to remove the path's entry."""

    mode: str
    id: str
    path: str


# What `git update-index --index-info` says of a path it refuses in an index (its verify_path:
# e.g. one under .git, or on Windows one with a newline), which it skips, setting the rest, and
# still exits 0.
_IGNORED_PATH = re.compile(r"^Ignoring path ", re.MULTILINE)


def update_index(
    git: Git,
    entries: Sequence[IndexEntry],
    *,
    index: TemporaryIndex | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None:
    """Set each entry in the index (adding the path if it isn't there) or remove it, in order,
    with one `git update-index -z --index-info` for them all; none starts no process. git takes
    the ids as they are: a blob's needn't exist yet, nor a submodule's commit. `index` is the
    index to change in place of the repository's. Raises ValueError for an empty path or one
    with a NUL, or a mode or id with a space, tab or NUL; GitError for what git refuses,
    including a path it can't have in an index (e.g. one under .git, or on Windows one with a
    newline), which git skips, though it sets the other entries."""
    if not entries:
        return
    lines: list[bytes] = []
    for entry in entries:
        for field in (entry.mode, entry.id):
            if not field or any(c in field for c in " \t\0"):
                raise ValueError(f"index entry {entry.path!r}: {field!r} isn't one")
        lines.append(f"{entry.mode} {entry.id}\t".encode() + _checked_path(entry.path) + b"\0")
    args = ("update-index", "-z", "--index-info")
    result = git_process(
        git,
        *args,
        capture_output=True,
        input=b"".join(lines),
        env=_index_env(index),
        timeout=timeout,
    )
    stdout_of(args, result)
    if _IGNORED_PATH.search(decode(result.stderr)):
        raise error_from(args, result)


# What git apply says of each file's part it can't apply: its lines aren't there; the file it
# changes isn't there, or the file it adds is (in the index, then in the worktree); or, for
# --3way in the worktree, the file isn't as the index has it. Matched here, not in errors.py,
# as other commands say "No such file or directory" of other things.
_PATCH_FAILED = re.compile(
    r"^error: .*: (?:patch does not apply|does not exist in index|already exists in index"
    r"|No such file or directory|already exists in working directory|does not match index)$",
    re.MULTILINE,
)


def apply(
    git: Git,
    patch: bytes,
    *,
    cached: bool = False,
    three_way: bool = False,
    index: TemporaryIndex | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None:
    """Apply `patch`, a diff as git prints one (of one file or many, e.g. the `patch` of each
    of a commit's `FilePatch`es from `diff_tree`, joined), with one `git apply`: to the files
    of the worktree, or with `cached`, to the index alone, the worktree left as it is
    (`--cached`). `index` is the index to change in place of the repository's, with `cached`
    only (ValueError otherwise). Every path is from the top of the worktree, wherever the
    client is (git leaves out the paths outside a subdirectory it's run in), which costs a
    `git rev-parse` (see `cdup()`) unless the client's cache knows it.

    A binary file's part applies only as `diff_tree`'s `Patch(binary=True)` gives it (git's
    `--binary`), not "Binary files ... differ".

    All or nothing: if any file's part doesn't apply (its lines, or the file it changes,
    aren't there, or the file it adds is; with `three_way` and not `cached`, a file isn't as
    the index has it), nothing changes, and it raises PatchFailedError. With `three_way`
    (`--3way`), a file's part that doesn't apply as it is is merged into the file from the
    blob the patch says it changes, which the repository must have (a patch with full ids, as
    `diff_tree`'s `Patch` gives, names it); without `cached`, it changes the index too, as git
    does. A conflict raises ConflictError, with
    the merge written: the conflicted paths' stages (1, 2 and 3) in the index, which
    `write_tree` then refuses, and without `cached`, conflict markers in the files.

    Whitespace is taken as it is, whatever `apply.whitespace` and `apply.ignoreWhitespace`
    say (`--whitespace=nowarn --no-ignore-whitespace`). An empty patch changes nothing and
    starts no git. No hook runs. Raises GitError for a patch git can't read."""
    if index is not None and not cached:
        raise ValueError("apply takes an index only with cached")
    if not patch:
        return
    apply_from_top(
        git,
        git.cdup(timeout=timeout),
        patch,
        cached=cached,
        three_way=three_way,
        index=index,
        timeout=timeout,
    )


def apply_from_top(
    git: Git,
    cdup: str,
    patch: bytes,
    *,
    cached: bool,
    three_way: bool,
    index: TemporaryIndex | None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None:
    """`apply`'s git for a patch that isn't empty, given `cdup`, the client's `cdup()`: for
    the library's own callers that apply many patches with one client, which ask it once
    (the plan's ApplyPatches). Not exported."""
    args: list[Arg] = [
        # From the top: a second -C is from the first, the client's directory.
        *(["-C", cdup] if cdup else []),
        *("apply", "--whitespace=nowarn", "--no-ignore-whitespace"),
        *(["--cached"] if cached else []),
        *(["--3way"] if three_way else []),
    ]
    result = git_process(
        git, *args, capture_output=True, input=patch, env=_index_env(index), timeout=timeout
    )
    # Before stdout_of's ConflictError: where a file's part fails, git changes nothing, even
    # a file it could merge with a conflict.
    if result.returncode and _PATCH_FAILED.search(said := decode(result.stderr)):
        raise PatchFailedError(args, result.returncode, said, decode(result.stdout))
    stdout_of(args, result)


def read_tree(
    git: Git,
    tree: Rev | None,
    *,
    index: TemporaryIndex | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None:
    """Make the index `tree`'s (a `Rev` naming a tree or a commit), or empty, given None,
    with one `git read-tree` (`--empty`); the worktree is left as it is. `index` is the index
    to fill in place of the repository's. Raises GitError if git fails (e.g.
    UnknownRevisionError)."""
    check_on_branch(git, tree, timeout=timeout)
    args = (
        "read-tree",
        *(["--empty"] if tree is None else ["--end-of-options", revision_arg(tree)]),
    )
    env = _index_env(index)
    stdout_of(args, git_process(git, *args, capture_output=True, env=env, timeout=timeout))


def write_tree(
    git: Git,
    *,
    index: TemporaryIndex | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> str:
    """Write the index's tree (and the trees in it) to the object database, and return its id,
    with one `git write-tree`. `index` is the index to write in place of the repository's.
    Raises GitError if git refuses: e.g. an index with a conflict."""
    args = ("write-tree",)
    env = _index_env(index)
    written = stdout_of(
        args, git_process(git, *args, capture_output=True, env=env, timeout=timeout)
    )
    return decode(written).strip()


def ls_files(
    git: ReadOnlyGit, paths: Sequence[str] = (), *, timeout: Timeout = CLIENT_TIMEOUT
) -> list[str]:
    """The paths the index holds (from the top of the worktree, in git's order, an unmerged
    one once), or of those under `paths` (each from the top, exactly, not a pattern), from one
    `git ls-files -z`. A file added with intent_to_add is one. Raises ValueError for an empty
    path or one with a NUL; GitError if git fails."""
    specs = [":(top,literal)" + decode(_checked_path(path)) for path in paths]
    args = ("ls-files", "-z", "--deduplicate", "--full-name", "--", *(specs or [":/"]))
    output = decode(read_output(git, *args, timeout=timeout))
    return output.split("\0")[:-1] if output else []


def _index_env(index: TemporaryIndex | None) -> dict[str, EnvValue] | None:
    """GIT_INDEX_FILE for `index`, or None for the repository's."""
    return None if index is None else {"GIT_INDEX_FILE": os.fspath(index.path)}
