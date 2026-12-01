"""What changed between trees, and their patches, with one `git diff-tree --stdin` for many
diffs, and what a tree holds."""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal, NoReturn, cast, overload

from git_client import native
from git_client.cat_file import CatFile
from git_client.client import (
    CLIENT_TIMEOUT,
    GIT_NEEDED,
    ReadOnlyGit,
    Timeout,
    added_environment,
    check_sequence,
    decode,
    encode,
    libgit2_read,
    read_output,
    read_process,
    stdout_of,
)
from git_client.current import check_on_branch
from git_client.errors import GitError, WrongTypeError
from git_client.history import Revisions, walk_arguments, walk_in_process, walk_order
from git_client.performance import record_read
from git_client.revisions import MergeBase, Peel, Rev, revision_arg

type ChangeStatus = Literal["A", "C", "D", "M", "R", "T", "U", "X"]

type Diff = Rev | tuple[Rev, Rev] | MergeBase
"""What to diff: a commit, against its parent (a root commit against the empty tree, a merge
not at all, as git diffs one by default); a pair, (old, new), each a commit or a tree; or a
`MergeBase(a, b)`, from the merge base of a and b to b (`git diff a...b`), a pair too. Each is
a revision (`Rev`) that names one (e.g. a ref, an object id, `Ancestor("main", 2)`,
`TreePath("main", "src")`)."""

# A raw entry's fields, before its path: ":<old mode> <new mode> <old id> <new id> <status>",
# the status a letter, and, for a rename or copy, its score.
_RAW = re.compile(rb":([0-7]+) ([0-7]+) ([0-9a-f]+) ([0-9a-f]+) ([ACDMRTUX])([0-9]*)")
# An ls-tree entry: "<mode> <type> <id>\t<path>".
_TREE_ENTRY = re.compile(rb"([0-7]+) (blob|tree|commit) ([0-9a-f]+)\t(.+)", re.DOTALL)
# What ls-tree says of a name of a blob.
_NOT_A_TREE = re.compile(r"^fatal: not a tree object$", re.MULTILINE)
# A numstat entry's counts, before its path ("-" for a binary file's).
_NUMSTAT = re.compile(rb"([0-9]+|-)\t([0-9]+|-)\t")
# Where a file's part of a patch starts: no other line of a patch starts so (each line of a
# file's content starts with " ", "+", "-" or "\\", as diff.suppressBlankEmpty is off, and a
# binary patch's hold no space).
_PATCH_PART = re.compile(rb"^diff --git ", re.MULTILINE)

PATCH_CONFIG = ("-c", "diff.suppressBlankEmpty=false", "-c", "core.quotePath=true")
"""What git gets before each command that prints patches (`diff-tree`, `log -p`), against the
config it reads that changes a patch, and so its id: a blank line of context printed as an
empty line, with no " " before it (which patch-id doesn't count as the hunk's, so it hashes the
next file's header in), and a path with a byte past ASCII unquoted."""

OWN_ATTRIBUTES_CONFIG = ("-c", "core.attributesFile=")
OWN_ATTRIBUTES_ENV = {"GIT_ATTR_NOSYSTEM": "1"}
"""What patch_id's git gets (config before the command, and in its environment), so that the
attributes that change a patch (e.g. `-diff`) are the repository's alone (its worktree's
`.gitattributes` and `info/attributes`, which git can't be told to skip): not the user's
(`core.attributesFile`, or else `~/.config/git/attributes`) or the system's."""


@dataclass(frozen=True)
class TreeChange:
    """A path a diff changes, as git's raw diff gives it: its status (git's `--diff-filter`
    letters: "A" added, "D" deleted, "M" modified, its mode or its content, "R" renamed, "T"
    a file that became a symlink or a submodule, or the reverse; a file that became a
    directory, or the reverse, is deleted and its new form added), its path (the new
    one, for a rename), its old and new mode ("100644", "100755", "120000" a symlink,
    "160000" a submodule; "000000" where it isn't there) and object id (all zeros where it
    isn't there), and, for a rename, the path it had and how alike the two are, in percent."""

    status: ChangeStatus
    path: str
    old_mode: str
    new_mode: str
    old_id: str
    new_id: str
    old_path: str | None = None
    similarity: int | None = None


@dataclass(frozen=True)
class LineChange:
    """How many lines a diff adds to a path and removes from it (its new path, for a rename),
    as git's numstat counts them; both None for a binary file, as git tells one. A path that
    is a file on one side and a directory on the other has an entry for each."""

    path: str
    added: int | None
    removed: int | None
    old_path: str | None = None


@dataclass(frozen=True)
class FilePatch:
    """A path a diff changes (as `diff_tree`'s raw output gives it), how many lines it adds
    and removes (as its numstat counts them), and its part of the diff's patch, as git prints
    it: from its `diff --git` line, each path quoted as git quotes one, with `a/` and `b/`
    before them, and full object ids. A type change (status "T") has two parts, the
    deletion, then the addition, as git prints it. A patch is bytes, as it holds a file's."""

    change: TreeChange
    added: int | None
    removed: int | None
    patch: bytes


@dataclass(frozen=True)
class Patch:
    """`diff_tree(output=...)`'s patch (`-p`): `context`, how many lines of context each hunk
    has (`-U<n>`, git's default 3); `binary`, a binary file's patch as `git apply` takes it
    (`--binary`), not "Binary files ... differ"."""

    context: int = 3
    binary: bool = False


@overload
def diff_tree(
    git: ReadOnlyGit,
    diffs: Sequence[Diff],
    *,
    output: Literal["raw"] = "raw",
    renames: bool = True,
    ignore_submodules: bool = False,
    paths: Sequence[str] = (),
    pathspecs: Sequence[str] = (),
    timeout: Timeout = CLIENT_TIMEOUT,
) -> list[list[TreeChange]]: ...
@overload
def diff_tree(
    git: ReadOnlyGit,
    diffs: Revisions,
    *,
    reverse: bool = False,
    topo_order: bool = False,
    output: Literal["raw"] = "raw",
    renames: bool = True,
    ignore_submodules: bool = False,
    paths: Sequence[str] = (),
    pathspecs: Sequence[str] = (),
    timeout: Timeout = CLIENT_TIMEOUT,
) -> dict[str, list[TreeChange]]: ...
@overload
def diff_tree(
    git: ReadOnlyGit,
    diffs: Sequence[Diff],
    *,
    output: Literal["numstat"],
    renames: bool = True,
    ignore_submodules: bool = False,
    paths: Sequence[str] = (),
    pathspecs: Sequence[str] = (),
    timeout: Timeout = CLIENT_TIMEOUT,
) -> list[list[LineChange]]: ...
@overload
def diff_tree(
    git: ReadOnlyGit,
    diffs: Revisions,
    *,
    reverse: bool = False,
    topo_order: bool = False,
    output: Literal["numstat"],
    renames: bool = True,
    ignore_submodules: bool = False,
    paths: Sequence[str] = (),
    pathspecs: Sequence[str] = (),
    timeout: Timeout = CLIENT_TIMEOUT,
) -> dict[str, list[LineChange]]: ...
@overload
def diff_tree(
    git: ReadOnlyGit,
    diffs: Sequence[Diff],
    *,
    output: Patch,
    renames: bool = True,
    ignore_submodules: bool = False,
    paths: Sequence[str] = (),
    pathspecs: Sequence[str] = (),
    timeout: Timeout = CLIENT_TIMEOUT,
) -> list[list[FilePatch]]: ...
@overload
def diff_tree(
    git: ReadOnlyGit,
    diffs: Revisions,
    *,
    reverse: bool = False,
    topo_order: bool = False,
    output: Patch,
    renames: bool = True,
    ignore_submodules: bool = False,
    paths: Sequence[str] = (),
    pathspecs: Sequence[str] = (),
    timeout: Timeout = CLIENT_TIMEOUT,
) -> dict[str, list[FilePatch]]: ...
@record_read("git")
def diff_tree(
    git: ReadOnlyGit,
    diffs: Sequence[Diff] | Revisions,
    *,
    reverse: bool = False,
    topo_order: bool = False,
    output: Literal["raw", "numstat"] | Patch = "raw",
    renames: bool = True,
    ignore_submodules: bool = False,
    paths: Sequence[str] = (),
    pathspecs: Sequence[str] = (),
    timeout: Timeout = CLIENT_TIMEOUT,
) -> (
    list[list[TreeChange]]
    | list[list[LineChange]]
    | list[list[FilePatch]]
    | dict[str, list[TreeChange]]
    | dict[str, list[LineChange]]
    | dict[str, list[FilePatch]]
):
    """What each of `diffs` changes, in order, each path in git's order, recursing into
    directories (`-r`): an empty list where nothing changed. See `Diff` for what each diff
    compares. A merge's changes against its first parent are the pair (first parent, merge).
    `diffs` can be a walk, `Revisions`, instead: each commit it lists, against its parent, as
    a commit in `diffs` is (a merge not diffed, its list empty), by its full id, in the order
    `rev_list` gives them (newest first, or as its `reverse` and `topo_order`, which only a
    walk takes: ValueError otherwise), as `git log --raw` does; the walk libgit2's, in-process,
    where it walks as git does (see `history.walk_in_process`), else one `git rev-list`
    (within `timeout`), then the `git diff-tree --stdin` below, given its ids, with no CatFile
    (none for a walk that lists no commit). Its `paths` limit the walk; diff_tree's `paths`
    and `pathspecs` limit the paths given of each commit.
    `output` is what's given of each path:

    - "raw" (`--raw`, git's default): a `TreeChange`, its status, modes and object ids.
    - "numstat" (`--numstat`): a `LineChange`, how many lines it adds and removes.
    - a `Patch` (`-p`): a `FilePatch`, the path's raw and numstat entries and its part of the
      patch, from the same `git diff-tree`, with `--full-index`. No diff config changes the
      patch but `diff.renameLimit`: diff-tree reads only that, `diff.suppressBlankEmpty` and
      `core.quotePath`, which the library overrides. The attributes git reads (the
      worktree's `.gitattributes`, `info/attributes` and `core.attributesFile`, not the
      diffed trees') apply, e.g. `binary` or `-diff`.

    Which paths, and how:

    - `renames`: find renames (`-M`, git's default threshold of 50% alike), as `git diff` and
      `git log` do by default (diff-tree, git's plumbing, doesn't), so a rename is one path,
      its new one, not a deletion and an addition. git's `diff.renameLimit` applies: past it,
      git finds only exact renames, saying so only on its stderr, which is dropped.
    - `ignore_submodules`: leave out changes to submodules' commits.
    - `paths`: only these paths, each from the top of the worktree, as git reports one,
      literally (`*` is a file named so), and the files in a directory of that name.
    - `pathspecs`: only what these pathspecs match, as git reads them on its command line
      (from the client's directory, with wildcards and magic): e.g. what a user typed.

    Both go on git's command line, which can hold no NUL: one with a NUL raises ValueError.

    diff-tree reads no diff config but `diff.renameLimit` (not `diff.renames`, an external
    diff, textconv or `diff.relative`); a submodule's `ignore` is overridden.

    Two processes for all of them: a CatFile (`git cat-file --batch-command`) to resolve the
    names and peel each to a commit (or, in a pair, a tree), within the client's timeout, then
    one `git diff-tree --stdin`, within `timeout`; none for no diffs; and before them, as
    diff-tree takes no `a...b`, each MergeBase's merge base (the one `git merge-base a b`
    picks, where there are several): libgit2's, in-process, where it answers as git does (see
    `native.merge_base`), and for the rest, one `git rev-parse a1...b1 a2...b2 ...` for all
    of them, within `timeout`. Raises ValueError, starting no git, for a str that isn't
    only a name (see `Rev`) or a path with a NUL; UnknownRevisionError for a name that names
    nothing,
    WrongTypeError for one that names what isn't a commit (or in a pair, a tree), and GitError
    for a MergeBase of commits with no history in common. Which is raised first: ValueError,
    for any diff; then, of the MergeBases, in order, the first libgit2 finds no merge base for
    (with Backend.LIBGIT2, NeedsGitError for the first it can't be sure of), before any git
    starts; then the rev-parse's error for those left to git: git's for the first bad name
    among them, or else GitError for the first with no merge base; then the CatFile's, for
    the first bad name of all the diffs', in order. As it uses a CatFile, a FakeGit can't
    answer it."""
    if isinstance(output, Patch):
        formats = ["--raw", "--numstat", "-p", "--full-index", f"-U{output.context}"]
        formats += ["--binary"] if output.binary else []
    elif output in ("raw", "numstat"):
        formats = [f"--{output}"]
    else:
        raise ValueError(f"diff_tree's output is raw, numstat or a Patch, not {output!r}")
    if not isinstance(diffs, Revisions):
        check_sequence(diffs, "diff_tree's diffs")
        if reverse or topo_order:
            raise ValueError("diff_tree takes reverse and topo_order only for a walk")
    check_sequence(paths, "diff_tree's paths")
    check_sequence(pathspecs, "diff_tree's pathspecs")
    for path in (*paths, *pathspecs):
        if "\0" in path:
            raise ValueError(f"a path can't hold a NUL: {path!r}")
    check_on_branch(git, diffs, timeout=timeout)
    if isinstance(diffs, Revisions):
        ids = walk_in_process(git, diffs, reverse=reverse, topo_order=topo_order)
        if ids is GIT_NEEDED:
            order = walk_order(reverse=reverse, topo_order=topo_order)
            walk, input, env = walk_arguments(diffs)
            args = ("rev-list", *order, *walk)
            lines = commits = read_output(git, *args, input=input, env=env, timeout=timeout).split()
        else:
            lines = commits = [encode(found) for found in ids]
    else:
        lines = commits = None
    found = _diff_tree(
        git, diffs, lines, formats, renames, ignore_submodules, paths, pathspecs, timeout
    )
    if isinstance(output, Patch):
        return _by_commit(commits, found.parts(found.patches))
    if output == "raw":
        return _by_commit(commits, found.entries(_raw_entry))
    return _by_commit(commits, found.entries(_numstat_entry))


def _by_commit[T](commits: list[bytes] | None, parts: list[T]) -> list[T] | dict[str, T]:
    """`parts` as they are, or for a walk, by the id of each of its `commits`."""
    if commits is None:
        return parts
    return {decode(commit): part for commit, part in zip(commits, parts, strict=True)}


@dataclass
class _Output:
    """What `git diff-tree --stdin` printed for the diffs, each starting with the header it
    prints for that diff, and the command, for errors."""

    output: bytes
    headers: list[bytes]
    args: tuple[str, ...]
    stderr: str

    def parts[T](self, read: Callable[[int, bytes | None], tuple[T, int]]) -> list[T]:
        """Each diff's part, read with `read`, given where it starts, after its header, and
        the next diff's header (None for the last), which gives what it read and where it
        ended. Raises GitError where a header isn't where it should be, or output is left
        over."""
        found: list[T] = []
        at = 0
        for index, header in enumerate(self.headers):
            if not self.output.startswith(header, at):
                self.fail(f"no header {header!r} at {self.output[at : at + 100]!r}")
            following = self.headers[index + 1] if index + 1 < len(self.headers) else None
            item, at = read(at + len(header), following)
            found.append(item)
        if at != len(self.output):
            self.fail(f"what it doesn't document: {self.output[at : at + 100]!r}")
        return found

    def entries[T](self, entry: Callable[[bytes, int], tuple[T, int] | None]) -> list[list[T]]:
        """Each diff's entries, read with `entry`, which gives the entry at a position and
        where the next starts, or None where none starts."""
        return self.parts(lambda at, _: self.read_entries(entry, at))

    def read_entries[T](
        self, entry: Callable[[bytes, int], tuple[T, int] | None], at: int
    ) -> tuple[list[T], int]:
        """The entries from `at`, read with `entry`, and where they end."""
        found: list[T] = []
        while (read := entry(self.output, at)) is not None:
            item, at = read
            found.append(item)
        return found, at

    def patches(self, at: int, following: bytes | None) -> tuple[list[FilePatch], int]:
        """A diff's patches, from its raw and numstat entries, then (if any) an empty field
        and its patch, which runs to the next diff's header, and where it ends."""
        changes, at = self.read_entries(_raw_entry, at)
        counts, at = self.read_entries(_numstat_entry, at)
        if not changes and not counts:
            return [], at
        if [(c.path, c.old_path) for c in changes] != [(c.path, c.old_path) for c in counts]:
            self.fail(f"other paths in its raw and numstat output at {at}")
        if self.output[at : at + 1] != b"\0":
            self.fail(f"no empty field before a patch at {at}")
        at += 1
        end = self.patch_end(at, following)
        patch = self.output[at:end]
        starts = [part.start() for part in _PATCH_PART.finditer(patch)]
        types = sum(change.status == "T" for change in changes)
        if starts[:1] != [0] or len(starts) != len(changes) + types:
            self.fail(f"a patch that doesn't match its {len(changes)} paths at {at}")
        found: list[FilePatch] = []
        bounds = iter([*starts[1:], len(patch)])
        start = 0
        for change, count in zip(changes, counts, strict=True):
            stop = next(bounds)
            if change.status == "T":
                stop = next(bounds)
            found.append(FilePatch(change, count.added, count.removed, patch[start:stop]))
            start = stop
        return found, end

    def patch_end(self, at: int, following: bytes | None) -> int:
        """Where the patch from `at` ends: at the next diff's header, `following` (None for
        the end of the output). A patch ends with a newline (git ends each line with one), so
        the next header starts a line, as no line of a patch starts so; it's looked for from
        `at - 1`, for an empty patch right after a header's newline. Raises GitError if it
        isn't there."""
        if following is None:
            return len(self.output)
        end = self.output.find(b"\n" + following, at - 1) + 1
        if end == 0:
            self.fail(f"no next header {following!r} after a patch at {at}")
        return end

    def texts(self, at: int, following: bytes | None) -> tuple[bytes, int]:
        """A diff's output as it is, from `at` to the next diff's header, and where it ends."""
        end = self.patch_end(at, following)
        return self.output[at:end], end

    def fail(self, what: str) -> NoReturn:
        raise GitError(self.args, 0, f"diff-tree printed {what}\n{self.stderr}".rstrip())


def _diff_tree(
    git: ReadOnlyGit,
    diffs: Sequence[Diff] | Revisions,
    lines: list[bytes] | None,
    formats: list[str],
    renames: bool,
    ignore_submodules: bool,
    paths: Sequence[str],
    pathspecs: Sequence[str],
    timeout: Timeout,
) -> _Output:
    """What `git diff-tree --stdin` printed for `diffs`, in `formats`, after resolving them;
    for a walk, `lines` are its commits' ids, which it prints."""
    if isinstance(diffs, str):  # a Sequence[str] too, but of one-letter names
        raise TypeError(f"diffs is a sequence of diffs, not one: [{diffs!r}]")
    if isinstance(diffs, Revisions):
        assert lines is not None
        # Each a commit's: see below.
        headers = [line + b"\0" for line in lines]
    else:
        lines = diff_tree_lines(git, diffs, timeout) if diffs else []
        # A commit's header is the commit, with --always even if it changes nothing, ended by
        # a NUL, as -z ends each field; two trees' header is their line, ended by a newline.
        headers = [
            line + (b"\0" if of_commit(diff) else b"\n")
            for diff, line in zip(diffs, lines, strict=True)
        ]
    if not lines:
        return _Output(b"", [], (), "")
    args = (
        *PATCH_CONFIG,
        "diff-tree",
        "--stdin",
        "-z",
        "-r",
        "--root",
        "--always",
        "--no-abbrev",
        *formats,
        "-M" if renames else "--no-renames",
        f"--ignore-submodules={'all' if ignore_submodules else 'none'}",
        "--",
        *(f":(top,literal){path}" for path in paths),
        *pathspecs,
    )
    # As Revisions' paths: the marks above taken as marks, whatever the environment says.
    env = {"GIT_LITERAL_PATHSPECS": "0", "GIT_ICASE_PATHSPECS": "0"}
    input = b"".join(line + b"\n" for line in lines)
    result = read_process(git, *args, capture_output=True, input=input, env=env, timeout=timeout)
    return _Output(stdout_of(args, result), headers, args, decode(result.stderr))


def diff_tree_texts(
    git: ReadOnlyGit, lines: Sequence[bytes], options: Sequence[str], timeout: Timeout
) -> list[bytes]:
    """What one `git diff-tree --stdin` with `options` (without -z) prints for each of `lines`
    (from diff_tree_lines), after the header it prints back, with PATCH_CONFIG and the
    repository's own attributes alone (see OWN_ATTRIBUTES_CONFIG): patch_id's. Raises GitError
    where a header isn't where it should be."""
    args = (
        *PATCH_CONFIG,
        *OWN_ATTRIBUTES_CONFIG,
        *("diff-tree", "--stdin", "--root", "--always", *options),
    )
    input = b"".join(line + b"\n" for line in lines)
    result = read_process(
        git, *args, capture_output=True, input=input, env=OWN_ATTRIBUTES_ENV, timeout=timeout
    )
    # Each header is the line given, ended by a newline.
    output = _Output(
        stdout_of(args, result), [line + b"\n" for line in lines], args, decode(result.stderr)
    )
    return output.parts(output.texts)


def of_commit(diff: Diff) -> bool:
    """Whether `diff` is a commit's, against its parent, rather than a pair's."""
    return not isinstance(diff, tuple | MergeBase)


def diff_tree_lines(git: ReadOnlyGit, diffs: Sequence[Diff], timeout: Timeout) -> list[bytes]:
    """The line `git diff-tree --stdin` reads for each of `diffs`, a commit's id or two
    trees', from one CatFile (see _resolve), which git prints back as the diff's header (a
    commit's, with `--always`, even if it changes nothing), after one `git rev-parse` for
    every MergeBase (see _merge_bases), within `timeout`. Raises as `diff_tree` says."""
    for diff in diffs:
        revs = (diff.a, diff.b) if isinstance(diff, MergeBase) else diff
        # Raises for a str that isn't a name, before any git starts.
        for rev in revs if isinstance(revs, tuple) else (revs,):
            revision_arg(rev)
    bases = iter(_merge_bases(git, [d for d in diffs if isinstance(d, MergeBase)], timeout))
    names: list[tuple[Rev, Literal["commit", "tree"]]] = []
    for diff in diffs:
        if isinstance(diff, MergeBase):
            names.extend([(next(bases), "tree"), (diff.b, "tree")])
        elif isinstance(diff, tuple):
            names.extend([(rev, "tree") for rev in diff])
        else:
            names.append((diff, "commit"))
    ids = iter(_resolve(git, names))
    return [next(ids) if of_commit(diff) else next(ids) + b" " + next(ids) for diff in diffs]


def _merge_bases(git: ReadOnlyGit, diffs: list[MergeBase], timeout: Timeout) -> list[str]:
    """The merge base of each of `diffs`, the one `git merge-base` picks: libgit2's where it
    answers as git does (see `native.merge_base`), and for the rest, one `git rev-parse
    a1...b1 a2...b2 ...` (none if libgit2 answers all): for each, git prints b's id, a's,
    then `^<base>` for each of their merge bases, the one merge-base picks first. Raises
    GitError for commits with no history in common."""
    names = [(revision_arg(diff.a), revision_arg(diff.b)) for diff in diffs]
    bases: list[str | None] = []
    for diff, (a, b) in zip(diffs, names, strict=True):
        found = libgit2_read(
            git,
            ("rev-parse",),
            lambda a=a, b=b: native.merge_base(git.directory, added_environment(git), a, b),
        )
        if found is not GIT_NEEDED and not found:
            raise GitError(("rev-parse", f"{a}...{b}"), 0, f"{diff!r}: no merge base")
        bases.append(None if found is GIT_NEEDED else found[0])
    asked = [i for i, base in enumerate(bases) if base is None]
    by_git = _merge_bases_by_git(git, [diffs[i] for i in asked], timeout)
    for i, base in zip(asked, by_git, strict=True):
        bases[i] = base
    return [base for base in bases if base is not None]


def _merge_bases_by_git(git: ReadOnlyGit, diffs: list[MergeBase], timeout: Timeout) -> list[str]:
    """The merge base of each of `diffs`, as `_merge_bases` says, from one `git rev-parse`."""
    if not diffs:
        return []
    ranges = [f"{revision_arg(diff.a)}...{revision_arg(diff.b)}" for diff in diffs]
    # --revs-only and "--": every argument a revision, never a path, and git prints only them.
    args = ("rev-parse", "--revs-only", *ranges, "--")
    lines = decode(read_output(git, *args, timeout=timeout)).splitlines()
    bases: list[str] = []
    at = 0
    for diff in diffs:
        if len(lines) < at + 2 or any(line.startswith("^") for line in lines[at : at + 2]):
            raise GitError(args, 0, f"rev-parse printed what it doesn't document: {lines!r}")
        at += 2
        found: list[str] = []
        while at < len(lines) and lines[at].startswith("^"):
            found.append(lines[at].removeprefix("^"))
            at += 1
        if not found:
            raise GitError(args, 0, f"{diff!r}: no merge base")
        bases.append(found[0])
    if at != len(lines):
        raise GitError(args, 0, f"rev-parse printed what it doesn't document: {lines!r}")
    return bases


def _resolve(git: ReadOnlyGit, names: list[tuple[Rev, Literal["commit", "tree"]]]) -> list[bytes]:
    """The id of the object of the kind given ("commit", "tree") each name names, from one
    CatFile. Each name is resolved as it is, then peeled by its id (`<id>^{tree}`), as git
    takes a name with a path (`TreePath`) to run to its end."""
    ids: list[bytes] = []
    with CatFile(git) as cat:
        for name, kind in names:
            found = cat.info(name)
            if found is not None and found.type == kind:
                ids.append(encode(found.id))
                continue
            # Raises UnknownRevisionError, with git's reason, if it names nothing.
            object_id = cat.verify(name) if found is None else found.id
            try:
                ids.append(encode(cat.verify(Peel(object_id, kind))))
            except WrongTypeError as error:
                error.add_note(f"{revision_arg(name)!r} names {object_id}, which isn't a {kind}")
                raise
    return ids


def _raw_entry(output: bytes, at: int) -> tuple[TreeChange, int] | None:
    """The raw entry at `at` and where the next starts, or None if none starts there."""
    if output[at : at + 1] != b":":
        return None
    fields = _RAW.fullmatch(output, at, max(output.find(b"\0", at), at))
    if fields is None:
        return None
    old_mode, new_mode, old_id, new_id, status, score = (decode(f) for f in fields.groups())
    paths: list[str] = []
    at = fields.end() + 1
    for _ in range(2 if status in "RC" else 1):
        end = output.find(b"\0", at)
        if end <= at:  # no path, or an empty one
            return None
        paths.append(decode(output[at:end]))
        at = end + 1
    if (status in "RC") != bool(score):
        return None
    renamed = len(paths) == 2
    change = TreeChange(
        cast(ChangeStatus, status),
        paths[-1],
        old_mode,
        new_mode,
        old_id,
        new_id,
        paths[0] if renamed else None,
        int(score) if renamed else None,
    )
    return change, at


def _numstat_entry(output: bytes, at: int) -> tuple[LineChange, int] | None:
    """The numstat entry at `at` and where the next starts, or None if none starts there."""
    counts = _NUMSTAT.match(output, at)
    if counts is None:
        return None
    added, removed = (None if c == b"-" else int(c) for c in counts.groups())
    at = counts.end()
    # A rename's paths each end with a NUL, after an empty field; another's ends with one.
    renamed = output[at : at + 1] == b"\0"
    paths: list[str] = []
    at += renamed
    for _ in range(2 if renamed else 1):
        end = output.find(b"\0", at)
        if end <= at:
            return None
        paths.append(decode(output[at:end]))
        at = end + 1
    return LineChange(paths[-1], added, removed, paths[0] if renamed else None), at


@dataclass(frozen=True)
class TreeEntry:
    """An entry of a tree, as `git ls-tree` gives it: its mode (as TreeChange's), its type
    ("blob" a file or symlink, "tree" a directory, "commit" a submodule), its object id, and
    its path from the tree's top."""

    mode: str
    type: Literal["blob", "tree", "commit"]
    id: str
    path: str


@record_read("git")
def ls_tree(
    git: ReadOnlyGit,
    tree: Rev,
    paths: Sequence[str] = (),
    *,
    recursive: bool = False,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> list[TreeEntry]:
    """The entries of `tree` (a `Rev` that names a tree or a commit), in git's order, from
    one `git ls-tree -z`: those at its top, or with `recursive`, every file (`-r`, which lists
    no directories). With `paths` (each from the top, literally), only those: a directory's
    entry, or with `recursive` or a path ending in "/", its files. In-process (see the
    client's `backend`), without `paths`, for a revision libgit2 reads as git does (see
    `rev_parse`); else one process for each, as git's ls-tree takes one tree: with `paths`
    (git's pathspecs), and where `tree` names nothing or a blob, of which git says. Raises
    UnknownRevisionError if `tree` names nothing, WrongTypeError if it names a blob, and
    ValueError, starting no git, for a str that isn't only a name (see `Rev`)."""
    name = revision_arg(tree)
    check_on_branch(git, tree, timeout=timeout)

    def libgit2() -> list[TreeEntry]:
        if paths:
            raise native.Unanswerable("ls-tree's paths are git's pathspecs")
        return [
            TreeEntry(mode, cast(Literal["blob", "tree", "commit"], type), id, decode(path))
            for mode, type, id, path in native.ls_tree(
                git.directory, added_environment(git), name, recursive=recursive
            )
        ]

    if (entries := libgit2_read(git, ("ls-tree",), libgit2)) is not GIT_NEEDED:
        return entries
    args = ("ls-tree", "-z", "--full-tree", *(["-r"] if recursive else []))
    # Not "--", which after --end-of-options is a path; nothing after it is an option.
    args += ("--end-of-options", name, *paths)
    # Paths as they are, whatever the environment says; --full-tree takes them from the top.
    env = {"GIT_LITERAL_PATHSPECS": "1", "GIT_ICASE_PATHSPECS": "0"}
    found: list[TreeEntry] = []
    try:
        output = read_output(git, *args, env=env, timeout=timeout)
    except GitError as error:
        if _NOT_A_TREE.search(error.stderr):
            raise WrongTypeError(error.command, error.returncode, error.stderr) from None
        raise
    for field in output.split(b"\0")[:-1]:
        entry = _TREE_ENTRY.fullmatch(field)
        if entry is None:
            raise GitError(args, 0, f"ls-tree printed what it doesn't document: {field!r}")
        mode, type, id, path = (decode(f) for f in entry.groups())
        found.append(TreeEntry(mode, cast(Literal["blob", "tree", "commit"], type), id, path))
    return found
