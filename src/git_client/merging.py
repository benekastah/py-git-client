"""Merges of commits without a worktree or an index: many `git merge-tree --write-tree` in one
process, after a CatFile resolves their names."""

import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass

from git_client.cat_file import CatFile
from git_client.client import (
    CLIENT_TIMEOUT,
    OBJECT_ID,
    Arg,
    Git,
    Timeout,
    decode,
    error_from,
    git_process,
)
from git_client.current import check_on_branch
from git_client.errors import (
    CorruptObjectError,
    GitError,
    UnknownRevisionError,
    WrongTypeError,
)
from git_client.revisions import Rev, revision_arg

# The options that make merge-tree merge two commits and write the result (git 2.38), and
# take many pairs on its stdin (git 2.39); and the merge base, as an option and on a line of
# stdin, before the pair (git 2.40). Variables, so a test can have git refuse each, as an
# older git does.
_WRITE_TREE = "--write-tree"
_STDIN = "--stdin"
_MERGE_BASE = "--merge-base"
_BASE_SEPARATOR = "--"

# What git before 2.40 says of a line of stdin with a merge base.
_MALFORMED = "fatal: malformed input line"

# What merge_tree asks of every merge: conflicted paths, each once, and not the messages
# ("Auto-merging a", "CONFLICT (content): ..."), which git's documentation says aren't made
# to be parsed (a submodule's conflict adds lines of plain text among them).
_OUTPUT = ("--name-only", "--no-messages")

# git's exit status for a usage error: an option it doesn't know.
_USAGE = 129

# The errors that are about the pair git stopped at: an id that names no commit, or one that
# names another object (e.g. a tree), and a damaged object of its history. Not
# MissingObjectError: a partial clone that can't fetch one object (most often, as its remote
# can't be reached) can't fetch the next pair's either.
_ABOUT_THE_PAIR = (UnknownRevisionError, WrongTypeError, CorruptObjectError)

# What else git says of the pair it stopped at: commits that share no history, and an object
# lost from their history: a blob it merges, a subtree, a blob it reads to find renames, and a
# commit or a commit's tree.
_SAYS_OF_THE_PAIR = re.compile(
    "^fatal: refusing to merge unrelated histories$"
    r"|^fatal: unable to read blob object [0-9a-f]+$"
    r"|^fatal: unable to read tree \([0-9a-f]+\)$"
    r"|^fatal: unable to read [0-9a-f]+$"
    r"|^error: Could not read [0-9a-f]+$",
    re.MULTILINE,
)


@dataclass(frozen=True)
class Merge:
    """A merge for `merge_tree`, of revisions (`Rev`s): theirs into ours, as `git merge-tree
    --write-tree [--merge-base=<base>] <ours> <theirs>` merges them. With no `base`, git finds
    their merge base, as for a pair (ours, theirs). With one, git takes it as their only merge
    base: a cherry-pick of commit C onto ours is `Merge(ours, C, base=<C's parent>)`. From git
    2.45, with a base, all three can be trees."""

    ours: Rev
    theirs: Rev
    base: Rev | None = None


@dataclass(frozen=True)
class MergeTreeResult:
    """What `merge_tree` gives for one pair, as `git merge-tree --write-tree` gives it.
    `clean`: whether the merge had no conflicts (True or False), or None if git couldn't merge
    the pair at all, in which case `error` says why. `tree`: the id of the merged tree (None if
    git couldn't merge), with conflict markers in conflicted files, which name the commits by
    their ids (a name is resolved to its id first): so a conflicted tree differs from one `git
    merge-tree --write-tree` makes of branch names, though a clean one is the same.
    `conflicts`: the paths with conflicts, each once, in git's order, relative to the client's
    directory (`../a` from a subdirectory), as git gives them. A merge with conflicts can have
    none to list (e.g. some conflicts of directory renames): `clean` is what says whether it
    had any."""

    clean: bool | None
    tree: str | None
    conflicts: tuple[str, ...] = ()
    error: GitError | None = None


def merge_tree(
    git: Git, pairs: Sequence[tuple[Rev, Rev] | Merge], *, timeout: Timeout = CLIENT_TIMEOUT
) -> list[MergeTreeResult]:
    """Merge each pair of commits (ours, theirs), each a `Rev`, as `git merge-tree --write-tree
    <ours> <theirs>` does, or each Merge (which can give a merge base), and give a
    MergeTreeResult for each, in order, with one `git merge-tree --stdin` for them all, so many
    pairs cost one process. Revisions that aren't full object ids are resolved to theirs first,
    all of them by one CatFile (in-process where libgit2 answers, see the client's `backend`;
    else one `git cat-file`, within the client's timeout, not `timeout`, which the merges'
    gits take), as merge-tree's stdin takes no name safely (a `TreePath` may hold
    a space, which ends the name there); full ids go to git as they are, with no read. It takes
    a Git, not a ReadOnlyGit, as merge-tree writes the merged trees and blobs to the object
    database (no ref points to them, so `git gc` removes them in time).

    A pair git can't merge gets a MergeTreeResult whose `clean` is None and whose `error` says
    why: an UnknownRevisionError for a revision that names nothing (for a name, the CatFile's,
    with git's reason; for a full id, merge-tree's), a WrongTypeError for one that names
    another object (e.g. a tree) or that the CatFile can't peel as asked (`Peel`), and a
    GitError for commits that share no history (which merge-tree refuses, as `git merge` does)
    or whose objects it can't read (e.g. a damaged object store). git stops at such a pair, so
    the pairs after it are merged by another process: each pair git can't merge costs one. Any
    other failure, which isn't about one pair, is raised, wherever it comes: e.g.
    NotARepositoryError, no room to write objects, or MissingObjectError, for an object a
    partial clone couldn't fetch, as each pair after it would wait to fail the same way.

    With a base, git doesn't check that ours and theirs share history, and ours or theirs that
    names nothing gets an UnknownRevisionError, as for a pair. From git 2.45, any of the three
    can be a tree, and a base git can't read as a tree (e.g. one that names nothing) gets a
    GitError of its own. Before 2.45, a base that is a tree gets a WrongTypeError, but one that
    names nothing stops git (`could not lookup commit`), which is raised, losing the other
    merges' results too.

    Raises ValueError, starting no git, for a pair that isn't two, or a str that isn't only a
    name (see `Rev`): so nothing given can be read as an option or as more than one name.
    Needs git 2.38 (merge-tree's `--write-tree`), else raises GitError. On git 2.38,
    whose merge-tree takes no `--stdin` (2.39's), each pair takes a process of its own, with
    the same results, after the batch was tried once and refused. A Merge with a base needs git
    2.40 (merge-tree's merge base), else raises GitError."""
    merges: list[Merge] = []
    for pair in pairs:
        if isinstance(pair, Merge):
            merges.append(pair)
        else:
            ours, theirs = pair  # a tuple of another length raises ValueError
            merges.append(Merge(ours, theirs))
    for merge in merges:
        for rev in (merge.ours, merge.theirs, merge.base):
            if rev is not None:
                revision_arg(rev)  # raises for a str that isn't a name, before any git starts
    check_on_branch(git, merges, timeout=timeout)
    resolved = _resolve(git, merges)
    merged = iter(_merge_ids(git, [m for m in resolved if isinstance(m, _Ids)], timeout))
    return [
        MergeTreeResult(None, None, (), m) if isinstance(m, GitError) else next(merged)
        for m in resolved
    ]


@dataclass(frozen=True)
class _Ids:
    """A Merge by full object ids, as merge-tree takes it."""

    ours: str
    theirs: str
    base: str | None


def _id(rev: Rev | None) -> str | None:
    """`rev` if it's a full object id, which merge-tree takes as it is, else None."""
    return rev if isinstance(rev, str) and OBJECT_ID.fullmatch(rev) else None


def _resolve(git: Git, merges: Sequence[Merge]) -> list[_Ids | GitError]:
    """Each of `merges` by full object ids, or the error of its first revision that names no
    object it can merge (as `_ABOUT_THE_PAIR` says), from one CatFile for all the names that
    aren't full ids, if any."""
    revs = [rev for merge in merges for rev in (merge.ours, merge.theirs, merge.base)]
    found: dict[Rev, str | GitError] = {
        rev: object_id for rev in revs if rev is not None and (object_id := _id(rev))
    }
    if names := [rev for rev in revs if rev is not None and rev not in found]:
        with CatFile(git) as cat:
            for name in dict.fromkeys(names):
                try:
                    found[name] = cat.verify(name)
                except _ABOUT_THE_PAIR as error:
                    found[name] = error
    results: list[_Ids | GitError] = []
    for merge in merges:
        ours, theirs = found[merge.ours], found[merge.theirs]
        base = None if merge.base is None else found[merge.base]
        match ours, theirs, base:
            case str(), str(), str() | None:
                results.append(_Ids(ours, theirs, base))
            case _:
                results.append(next(e for e in (ours, theirs, base) if isinstance(e, GitError)))
    return results


def _merge_ids(git: Git, merges: Sequence[_Ids], timeout: Timeout) -> list[MergeTreeResult]:
    """merge_tree of `merges`."""
    results: list[MergeTreeResult] = []
    while len(results) < len(merges):
        rest = merges[len(results) :]
        args = ("merge-tree", _WRITE_TREE, _STDIN, *_OUTPUT)
        lines = "".join(map(_line, rest)).encode()
        result = git_process(git, *args, capture_output=True, input=lines, timeout=timeout)
        if result.returncode == _USAGE:
            return _one_at_a_time(git, merges, timeout)
        merged = _merges(args, result, result.stdout)
        results += merged
        if result.returncode == 0 and len(merged) == len(rest):
            break
        if result.returncode == 0 or len(merged) >= len(rest):
            why = f"merge-tree gave {len(merged)} results for {len(rest)} pairs"
            raise _unexpected(args, result, why)
        # git stopped at the next pair.
        if rest[len(merged)].base is not None and decode(result.stderr).startswith(_MALFORMED):
            error = error_from(args, result)
            error.add_note("merge_tree needs git 2.40 or newer for a merge base")
            raise error
        results.append(_failed(args, result))
    return results


def _line(merge: _Ids) -> str:
    """merge's line of `merge-tree --stdin`'s input."""
    base = "" if merge.base is None else f"{merge.base} {_BASE_SEPARATOR} "
    return f"{base}{merge.ours} {merge.theirs}\n"


def _one_at_a_time(
    git: Git, merges: Sequence[_Ids], timeout: Timeout = CLIENT_TIMEOUT
) -> list[MergeTreeResult]:
    """merge_tree for a git whose merge-tree takes no --stdin: a process for each merge."""
    results: list[MergeTreeResult] = []
    for merge in merges:
        base = () if merge.base is None else (f"{_MERGE_BASE}={merge.base}",)
        args = ("merge-tree", _WRITE_TREE, "-z", *_OUTPUT, *base, "--end-of-options")
        args += (merge.ours, merge.theirs)
        result = git_process(git, *args, capture_output=True, timeout=timeout)
        if result.returncode == _USAGE:
            needs = (
                "merge_tree needs git 2.38 or newer, whose merge-tree has --write-tree"
                if merge.base is None
                else "merge_tree needs git 2.40 or newer for a merge base"
            )
            raise GitError(args, result.returncode, decode(result.stderr) + needs)
        # Exit status 1 is a conflict, but also a commit git can't find, for which it prints
        # nothing.
        if result.returncode in (0, 1) and result.stdout:
            clean = b"1" if result.returncode == 0 else b"0"
            [merged] = _merges(args, result, clean + b"\0" + result.stdout + b"\0")
            results.append(merged)
        else:
            results.append(_failed(args, result))
    return results


def _merges(
    args: Sequence[Arg], result: subprocess.CompletedProcess[bytes], output: bytes
) -> list[MergeTreeResult]:
    """The merges in `merge-tree --stdin --name-only --no-messages`'s output (`result`'s, or
    made from it) that git finished printing: for each, its status (1 if clean, 0 if not), its
    tree and its conflicted paths, each ended by a NUL, then a NUL."""
    fields = output.split(b"\0")
    # What's after the last NUL: git hadn't finished it.
    finished = len(fields) - 1
    merges: list[MergeTreeResult] = []
    start = 0
    while start + 1 < finished:
        status, tree = fields[start], fields[start + 1]
        if status not in (b"0", b"1") or not OBJECT_ID.fullmatch(decode(tree)):
            raise _unexpected(args, result, "merge-tree printed what merge_tree can't read")
        end = start + 2
        while end < finished and fields[end]:
            end += 1
        if end == finished:
            break
        paths = tuple(decode(path) for path in fields[start + 2 : end])
        merges.append(MergeTreeResult(status == b"1", decode(tree), paths))
        start = end + 1
    return merges


def _failed(args: Sequence[Arg], result: subprocess.CompletedProcess[bytes]) -> MergeTreeResult:
    """The MergeTreeResult of a pair git stopped at, saying why. Raises git's error instead if it
    isn't known to be about the pair (e.g. not a repository)."""
    # Not its stdout, the earlier pairs' results.
    error = error_from(
        args, subprocess.CompletedProcess(args, result.returncode, b"", result.stderr)
    )
    if not isinstance(error, _ABOUT_THE_PAIR) and not _SAYS_OF_THE_PAIR.search(error.stderr):
        raise error
    return MergeTreeResult(None, None, (), error)


def _unexpected(
    args: Sequence[Arg], result: subprocess.CompletedProcess[bytes], why: str
) -> GitError:
    """The GitError for output of git's that merge_tree can't take, saying why in a note."""
    error = GitError(args, result.returncode, decode(result.stderr), decode(result.stdout))
    error.add_note(why)
    return error
