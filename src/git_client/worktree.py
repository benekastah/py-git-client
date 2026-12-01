"""What git says of a repository's worktrees (one's status, the operations in progress in one,
and the list of them), and adding and removing them."""

import os
import re
from collections.abc import Iterator
from dataclasses import KW_ONLY, dataclass
from enum import Enum
from itertools import takewhile
from pathlib import Path
from typing import Literal

from git_client import native
from git_client.batch import config_list
from git_client.bisect import Bisect
from git_client.branches import CreateBranch, new_branch, track_options
from git_client.client import (
    CLIENT_TIMEOUT,
    GIT_NEEDED,
    Git,
    ReadOnlyGit,
    Timeout,
    added_environment,
    decode,
    git_process,
    libgit2_read,
    read_output,
    refuse_if_stopping,
    stdout_of,
)
from git_client.current import check_on_branch
from git_client.errors import (
    GitError,
    NotARepositoryError,
)
from git_client.native import read_repository_state
from git_client.performance import record_read
from git_client.revisions import Rev, revision_arg
from git_client.stopped import (
    StoppedAm,
    StoppedCherryPick,
    StoppedMerge,
    StoppedRebase,
    StoppedRevert,
)


@dataclass(frozen=True)
class SubmoduleState:
    """What changed in a submodule, from git's `S<c><m><u>`: whether its commit isn't the one
    recorded, whether its tracked files changed, and whether it has untracked files."""

    commit_changed: bool
    modified: bool
    untracked: bool


@dataclass(frozen=True)
class Changed:
    """A tracked path that changed: its one-letter status in the index (against HEAD) and in
    the worktree (against the index), as git's short status prints them ("." for
    unchanged), and, for a submodule, what changed in it."""

    path: str
    index: str
    worktree: str
    submodule: SubmoduleState | None


@dataclass(frozen=True)
class Renamed(Changed):
    """A path renamed (index "R") or copied ("C") from `original`, `similarity` percent alike."""

    _: KW_ONLY
    original: str
    similarity: int


@dataclass(frozen=True)
class Unmerged:
    """A path with a conflict, and how each side changed it, as git's short status prints
    them (e.g. "U" and "U": both modified)."""

    path: str
    index: str
    worktree: str
    submodule: SubmoduleState | None


@dataclass(frozen=True)
class Untracked:
    """An untracked path: a directory, as git shows one, ends with "/"."""

    path: str


@dataclass(frozen=True)
class Ignored:
    """An ignored path: a directory, as git shows one, ends with "/"."""

    path: str


type StatusEntry = Changed | Renamed | Unmerged | Untracked | Ignored


@dataclass(frozen=True)
class StatusBranch:
    """HEAD's commit (None on an unborn branch), branch's short name (None if detached), the
    upstream's short name (None if none is set), and how many commits HEAD is ahead of it and
    behind it (None if it has no upstream, or its upstream is gone)."""

    commit: str | None
    head: str | None
    upstream: str | None
    ahead_behind: tuple[int, int] | None


@dataclass(frozen=True)
class Status:
    """A worktree's status: its entries in git's order, and its branch if asked for."""

    entries: tuple[StatusEntry, ...]
    branch: StatusBranch | None


def _submodule(field: bytes) -> SubmoduleState | None:
    if field[:1] != b"S":
        return None  # "N..."
    return SubmoduleState(field[1:2] == b"C", field[2:3] == b"M", field[3:4] == b"U")


def _entries(fields: Iterator[bytes], args: tuple[str, ...]) -> Iterator[StatusEntry]:
    """The entries of `git status --porcelain=v2 -z`, but for its headers. Each field is one
    of git's NUL-separated fields; a rename's original path is the field after it. Raises
    GitError for an entry git doesn't document."""

    def columns(field: bytes, count: int) -> list[bytes]:
        """The entry's space-separated columns, the last (its path) whole."""
        found = field.split(b" ", count - 1)
        if len(found) != count or len(found[1]) != 2:
            raise GitError(args, 0, f"status printed an entry it doesn't document: {field!r}")
        return found

    for field in fields:
        kind = field[:2]
        if kind == b"1 ":
            _, xy, sub, *_, path = columns(field, 9)
            yield Changed(decode(path), chr(xy[0]), chr(xy[1]), _submodule(sub))
        elif kind == b"2 ":
            _, xy, sub, *_, score, path = columns(field, 10)
            original = next(fields, b"")
            if not original:
                raise GitError(args, 0, f"status printed a rename with no original: {field!r}")
            yield Renamed(
                decode(path),
                chr(xy[0]),
                chr(xy[1]),
                _submodule(sub),
                original=decode(original),
                similarity=int(score[1:]),
            )
        elif kind == b"u ":
            _, xy, sub, *_, path = columns(field, 11)
            yield Unmerged(decode(path), chr(xy[0]), chr(xy[1]), _submodule(sub))
        elif kind == b"? ":
            yield Untracked(decode(field[2:]))
        elif kind == b"! ":
            yield Ignored(decode(field[2:]))
        elif field and kind != b"# ":  # git documents that it may add headers, not entries
            raise GitError(args, 0, f"status printed an entry it doesn't document: {field!r}")


@record_read("git")
def status(
    git: ReadOnlyGit,
    *,
    untracked: Literal["no", "normal", "all"] | None = None,
    ignored: Literal["no", "traditional", "matching"] = "no",
    ignore_submodules: Literal["none", "untracked", "dirty", "all"] | None = None,
    renames: bool | None = None,
    branch: bool = False,
    filters: bool | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> Status:
    """The status of the client's worktree, from one `git status --porcelain=v2 -z`, with paths
    from its top, whatever the client's directory.

    Each switch is git's (`--untracked-files`, `--ignored`, `--ignore-submodules`,
    `--[no-]renames`); None leaves it to git's config (`status.showUntrackedFiles`, a
    submodule's `ignore`, `status.renames`). With `branch`, `Status.branch` says where HEAD is.

    git runs with `--no-optional-locks`, so it doesn't refresh the index (git would write the
    files whose stat it found stale), which makes it a read a ReadOnlyGit offers; a
    ReadOnlyGit's `-c core.fsmonitor=false` (see ReadOnlyGit) keeps the fsmonitor hook from
    speeding it up.

    `filters` says whether git runs filter drivers' programs (`filter.<driver>.clean` or
    `.process`, the driver a file's attributes name), which it runs to compare a file whose
    stat changed. By default a Git (or a subclass of one) runs them, as git does, so status
    answers exactly; a ReadOnlyGit (a Git's `read_only()` too), the client for a repository
    the tool may not trust, runs none, so its status runs no program the repository names.
    To run none, the drivers the config defines (config_list: in-process, or one `git config
    --list`) are turned off (see filters_off); a file such a driver would change (e.g.
    git-lfs's) is then compared as it is on disk, and may be reported modified where git,
    filtering it, wouldn't. Submodules' own config isn't read: git's status of a submodule
    (unless `ignore_submodules` is "dirty" or "all") still runs the drivers only it defines.

    So a FakeGit test responds to `["--no-optional-locks", "status", "--porcelain=v2", "-z"]`,
    and with `filters=False` to `["config", "--list"]` too (the status command then starts
    with filters_off's `-c`s, if the config it gives defines a driver). Raises GitError if
    git fails (e.g. in a bare repository), or prints an entry its documentation doesn't
    describe, and as filters_off does; a header it doesn't describe is skipped, as git says
    it may add some."""
    args = ("--no-optional-locks", "status", "--porcelain=v2", "-z")
    if untracked is not None:
        args += (f"--untracked-files={untracked}",)
    if ignored != "no":
        args += (f"--ignored={ignored}",)
    if ignore_submodules is not None:
        args += (f"--ignore-submodules={ignore_submodules}",)
    if renames is not None:
        args += ("--renames" if renames else "--no-renames",)
    if branch:
        args += ("--branch",)
    if not (isinstance(git, Git) if filters is None else filters):
        args = (*filters_off(git, timeout), *args)
    fields = read_output(git, *args, timeout=timeout).split(b"\0")
    return Status(tuple(_entries(iter(fields), args)), _branch(fields) if branch else None)


def filters_off(git: ReadOnlyGit, timeout: Timeout) -> tuple[str, ...]:
    """The `-c`s that turn off each filter driver git's config gives a program (its `clean`
    or `process`), for a git that compares files in the worktree (status) to run none: an
    empty `clean` and `process` (which git takes as no program), and `required=false`
    (else git fails on a file the driver, gone, didn't clean). Empty where none is defined.
    The config is config_list's. Raises GitError for a driver whose name holds a "=", which
    `-c` can't name (it would set another key, and leave the driver on)."""
    names: set[str] = set()
    for key in config_list(git, timeout=timeout):
        # filter.<name>.<variable>, the name as written: git lowers only the others.
        section, _, rest = key.partition(".")
        name, dot, variable = rest.rpartition(".")
        if section == "filter" and dot and variable in ("clean", "process"):
            names.add(name)
    args: list[str] = []
    for name in sorted(names):
        if "=" in name:
            raise GitError(
                ("config", "--list"),
                0,
                "",
                message=f"the filter driver {name!r} can't be turned off: its name holds a '='",
            )
        for variable, value in (("clean", ""), ("process", ""), ("required", "false")):
            args += ("-c", f"filter.{name}.{variable}={value}")
    return tuple(args)


def _branch(fields: list[bytes]) -> StatusBranch:
    """The branch from `git status --porcelain=v2 --branch`'s headers ("# <key> <value>")."""
    # Only those before the entries: a rename's original path could look like one.
    headers: dict[str, str] = {}
    for field in takewhile(lambda f: f.startswith(b"# "), fields):
        key, _, value = decode(field[2:]).partition(" ")
        headers[key] = value
    commit, head = headers["branch.oid"], headers["branch.head"]
    counts = None
    if "branch.ab" in headers:  # "+<ahead> -<behind>"
        ahead, _, behind = headers["branch.ab"].partition(" ")
        counts = (int(ahead), -int(behind))
    return StatusBranch(
        None if commit == "(initial)" else commit,
        None if head == "(detached)" else head,
        headers.get("branch.upstream"),
        counts,
    )


@dataclass(frozen=True)
class Worktree:
    """A worktree of the repository: its path; its HEAD's commit (None if bare, or on an
    unborn branch); the full name of its branch (None if detached or bare); whether it's the
    bare repository or detached; and the reason it's locked and the reason git would prune
    it, each "" if git gives none, and None if it isn't."""

    path: Path
    head: str | None
    branch: str | None
    bare: bool
    detached: bool
    locked: str | None
    prunable: str | None


@record_read("git")
def worktree_list(git: ReadOnlyGit, *, timeout: Timeout = CLIENT_TIMEOUT) -> list[Worktree]:
    """The repository's worktrees, the main one first, from one `git worktree list
    --porcelain -z` (git 2.36). Raises GitError if git fails (e.g. NotARepositoryError)."""
    found: list[Worktree] = []
    attributes: dict[str, str] = {}
    for field in decode(
        read_output(git, "worktree", "list", "--porcelain", "-z", timeout=timeout)
    ).split("\0"):
        if field:
            key, _, value = field.partition(" ")
            attributes[key] = value
        elif attributes:  # an empty field ends each worktree's
            head = attributes.get("HEAD")
            found.append(
                Worktree(
                    Path(attributes["worktree"]),
                    None if head is None or not head.strip("0") else head,
                    attributes.get("branch"),
                    "bare" in attributes,
                    "detached" in attributes,
                    attributes.get("locked"),
                    attributes.get("prunable"),
                )
            )
            attributes = {}
    return found


class RepositoryState(Enum):
    """What libgit2 says a worktree is in the middle of (`git_repository_state`, which pygit2
    gives as its RepositoryState), one state at a time, with the same names: NONE, MERGE,
    REVERT and REVERT_SEQUENCE (of several commits), CHERRYPICK and CHERRYPICK_SEQUENCE,
    BISECT, REBASE (the apply backend's), REBASE_INTERACTIVE (the merge backend's, with or
    without --interactive), REBASE_MERGE, APPLY_MAILBOX (`git am`) and
    APPLY_MAILBOX_OR_REBASE."""

    NONE = 0
    MERGE = 1
    REVERT = 2
    REVERT_SEQUENCE = 3
    CHERRYPICK = 4
    CHERRYPICK_SEQUENCE = 5
    BISECT = 6
    REBASE = 7
    REBASE_INTERACTIVE = 8
    REBASE_MERGE = 9
    APPLY_MAILBOX = 10
    APPLY_MAILBOX_OR_REBASE = 11


@record_read("git")
def repository_state(git: ReadOnlyGit) -> RepositoryState:
    """What the client's worktree (a linked worktree's own; NONE in a bare repository) is in
    the middle of, as libgit2 reads it, in-process: no git starts. Reads the repository the
    client's `git_dir` names, or the environment's GIT_DIR; raises ValueError for a client
    with a `work_tree`, or an environment that names a common directory or work tree
    (GIT_COMMON_DIR, GIT_WORK_TREE), GitError if libgit2 can't open the
    repository (reftable or SHA-256), and NotARepositoryError if there's none. Not faked by
    FakeGit: it reads the repository on disk, so give the FakeGit a real one's directory.

    libgit2 sees a cherry-pick or revert only while CHERRY_PICK_HEAD or REVERT_HEAD exists, so
    it says NONE for one of several commits that stopped before changing anything (a file in
    the way) or whose conflict was resolved with `git commit`, not `--continue`, where git
    leaves only its sequencer state: `in_progress` sees those. And it gives one
    state, the first of rebase, `git am`, merge, revert, cherry-pick and bisect: a merge
    stopped during a bisect is MERGE. See the README's "Operations in progress"."""
    refuse_if_stopping(git, ("repository_state",))
    name = read_repository_state(git.directory, added_environment(git))
    if name is None:
        raise NotARepositoryError(
            (), None, "", message=f"not a git repository: {git.directory or '.'}"
        )
    return RepositoryState[name]


type InProgress = Literal["merge", "cherry-pick", "revert", "rebase", "am", "bisect"]
"""An operation `git status` says is in progress in a worktree."""

# What in_progress has git status run with: its long format's headlines, as git
# prints them with neither comment prefix nor color, and nothing it needn't work out
# (untracked files, renames, how far the branch is from its upstream, the stash, submodules).
_STATUS = (
    "-c",
    "status.displayCommentPrefix=false",
    "-c",
    "color.status=false",
    "-c",
    "advice.statusHints=false",
    "-c",
    "status.aheadBehind=false",
    "-c",
    "status.showStash=false",
    "-c",
    "status.submoduleSummary=false",
    "--no-optional-locks",
    "status",
    "--long",
    "--untracked-files=no",
    "--no-renames",
    "--ignore-submodules=all",
)
# The first line of git status's long format: where HEAD is.
_STATUS_HEAD = re.compile(
    r"On branch |HEAD detached (?:at|from) |Not currently on any branch\.$"
    r"|(?:interactive )?rebase in progress; onto "
)
# What git status says of each operation in progress (2.36 to 2.56), at the start of a line.
_IN_PROGRESS: dict[InProgress, re.Pattern[str]] = {
    "rebase": re.compile(
        r"(?:interactive )?rebase in progress; onto "
        r"|You are currently (?:rebasing|editing a commit|splitting a commit)"
    ),
    "am": re.compile(r"You are in the middle of an am session\.$"),
    "merge": re.compile(
        r"You have unmerged paths\.$|All conflicts fixed but you are still merging\.$"
    ),
    "cherry-pick": re.compile(
        r"Cherry-pick currently in progress\.$|You are currently cherry-picking commit "
    ),
    "revert": re.compile(r"Revert currently in progress\.$|You are currently reverting commit "),
    "bisect": re.compile(r"You are currently bisecting"),
}
# A line like those, which a git that says something new of an operation might print.
_SAYS_IN_PROGRESS = re.compile(r"You are (?:currently|in the middle)|in progress")


@record_read("git")
def in_progress(git: ReadOnlyGit, *, timeout: Timeout = CLIENT_TIMEOUT) -> frozenset[InProgress]:
    """The operations stopped in the client's worktree, as one `git status` (its long format,
    in English) says: "merge", "cherry-pick", "revert", "rebase" (either backend, interactive,
    at a `break` or a failed `exec`), "am" and "bisect"; empty if none. That's what git itself
    reads, so it sees what `repository_state` doesn't: a cherry-pick or revert of several
    commits that only git's sequencer state says is in progress; and every one at once (a
    bisect with a merge stopped in it is both).

    git works out the worktree's status too, so this costs what `git status` costs (but for
    untracked files, which it doesn't look for), and it runs no filter driver's program,
    whatever the client (unlike `status`, whose `filters` see), which costs reading the config
    and changes nothing it says here.
    Raises GitError for a line of git's that says something is in progress but isn't one it
    knows, or a first line that isn't where HEAD is, rather than say nothing is; as git
    fails, e.g. NotARepositoryError, or a plain GitError in a bare repository; and as
    filters_off does. A FakeGit test responds to `["config", "--list"]`, and to `["-c",
    "status.displayCommentPrefix=false", ...]` (the arguments in _STATUS) with git's output."""
    args = (*filters_off(git, timeout), *_STATUS)
    lines = decode(read_output(git, *args, timeout=timeout)).splitlines()
    if not lines or not _STATUS_HEAD.match(lines[0]):
        raise GitError(
            _STATUS,
            0,
            "",
            message=f"git status began {lines[0] if lines else ''!r}, not with where HEAD is",
        )
    found: set[InProgress] = set()
    # Paths and commit subjects are indented: only git's own lines start a line.
    for line in lines:
        said: set[InProgress] = {
            operation for operation, pattern in _IN_PROGRESS.items() if pattern.match(line)
        }
        if said:
            found |= said
        elif _SAYS_IN_PROGRESS.search(line) and not line[:1].isspace():
            raise GitError(
                _STATUS, 0, "", message=f"git status said {line!r}, of no operation it knows"
            )
    return frozenset(found)


# The order libgit2 looks for operations in (repository.c's git_repository_state), giving the
# first it finds, and the operation each of its states is, as git status sees it: libgit2 and
# git look for the same files (rebase-merge, rebase-apply and its `applying`, MERGE_HEAD,
# REVERT_HEAD, CHERRY_PICK_HEAD, BISECT_LOG), but for the sequencer state alone, by which git
# also sees a cherry-pick or revert, and which libgit2 doesn't read. So libgit2's state answers
# for its own operation (True) and those after it in this order (False), but not those before
# it: they're git's, as is a cherry-pick or revert wherever libgit2 found neither (the
# sequencer state, if any, is the one it found's).
_LIBGIT2_ORDER: tuple[InProgress, ...] = (
    "rebase",
    "am",
    "merge",
    "revert",
    "cherry-pick",
    "bisect",
)
_OPERATION_OF: dict[str, InProgress] = {
    "REBASE": "rebase",
    "REBASE_INTERACTIVE": "rebase",
    "REBASE_MERGE": "rebase",
    # rebase-apply without `applying`: git takes it for a rebase too.
    "APPLY_MAILBOX_OR_REBASE": "rebase",
    "APPLY_MAILBOX": "am",
    "MERGE": "merge",
    "REVERT": "revert",
    "REVERT_SEQUENCE": "revert",
    "CHERRYPICK": "cherry-pick",
    "CHERRYPICK_SEQUENCE": "cherry-pick",
    "BISECT": "bisect",
}


def _libgit2_says(git: ReadOnlyGit, operation: InProgress) -> bool:
    """Whether `operation` is in progress, from libgit2 (see _LIBGIT2_ORDER). Raises
    Unanswerable where it can't tell as git would."""
    state = native.operation_state(git.directory, added_environment(git))
    found = _OPERATION_OF.get(state)
    if found == operation:
        return True
    if found is not None and _LIBGIT2_ORDER.index(found) < _LIBGIT2_ORDER.index(operation):
        raise native.Unanswerable(
            f"libgit2 gives one state, {state}, so it can't say whether a {operation} is in"
            " progress too"
        )
    sequenced = ("revert", "cherry-pick")
    if operation in sequenced and found not in sequenced:
        raise native.Unanswerable(f"git's sequencer state alone can say a {operation} is")
    return False


def _one_in_progress(git: ReadOnlyGit, operation: InProgress, timeout: Timeout) -> bool:
    """Whether `operation` is in progress, from libgit2, or from in_progress (one git status)
    where libgit2 can't tell as git would (see the client's `backend`)."""
    found = libgit2_read(git, _STATUS, lambda: _libgit2_says(git, operation))
    return operation in in_progress(git, timeout=timeout) if found is GIT_NEEDED else found


@record_read("git")
def rebase_in_progress[C: ReadOnlyGit](
    git: C, *, timeout: Timeout = CLIENT_TIMEOUT
) -> StoppedRebase[C] | None:
    """The rebase (either backend, interactive or not) stopped in the client's worktree, as a
    `StoppedRebase` holding `git`, to go on with or abort; None if there's none, as
    `in_progress` would say. In-process: libgit2 looks for a rebase first, as git does; one
    `git status` only in a repository libgit2 reads unlike git (see the client's `backend`).
    The object holds the client given: one holding a `ReadOnlyGit` says what's stopped, but
    only one holding a `Git` goes on with it or aborts it (see `stopped.py`)."""
    return StoppedRebase(git) if _one_in_progress(git, "rebase", timeout) else None


@record_read("git")
def am_in_progress[C: ReadOnlyGit](
    git: C, *, timeout: Timeout = CLIENT_TIMEOUT
) -> StoppedAm[C] | None:
    """The `git am` stopped in the client's worktree, as a `StoppedAm` (see
    `rebase_in_progress`), or None. In-process; one `git status` (see `in_progress`) during a
    rebase, or in a repository libgit2 reads unlike git (see the client's `backend`)."""
    return StoppedAm(git) if _one_in_progress(git, "am", timeout) else None


@record_read("git")
def merge_in_progress[C: ReadOnlyGit](
    git: C, *, timeout: Timeout = CLIENT_TIMEOUT
) -> StoppedMerge[C] | None:
    """The merge stopped in the client's worktree (MERGE_HEAD; not a `--squash` one, which git
    doesn't record), as a `StoppedMerge` (see `rebase_in_progress`), or None. In-process; one
    `git status` (see `in_progress`) during a rebase or `git am` (a rebase with
    --rebase-merges stops in merges), or in a repository libgit2 reads unlike git (see the
    client's `backend`)."""
    return StoppedMerge(git) if _one_in_progress(git, "merge", timeout) else None


@record_read("git")
def revert_in_progress[C: ReadOnlyGit](
    git: C, *, timeout: Timeout = CLIENT_TIMEOUT
) -> StoppedRevert[C] | None:
    """The revert stopped in the client's worktree, as a `StoppedRevert` (see
    `rebase_in_progress`), or None. In-process where libgit2 sees a revert or cherry-pick
    stopped (REVERT_HEAD or CHERRY_PICK_HEAD); else one `git status` (see `in_progress`), as
    git's sequencer state alone, which libgit2 doesn't read, can say a revert is (one of
    several commits may leave only that), and during a rebase, `git am` or merge, or in a
    repository libgit2 reads unlike git (see the client's `backend`)."""
    return StoppedRevert(git) if _one_in_progress(git, "revert", timeout) else None


@record_read("git")
def cherry_pick_in_progress[C: ReadOnlyGit](
    git: C, *, timeout: Timeout = CLIENT_TIMEOUT
) -> StoppedCherryPick[C] | None:
    """The cherry-pick stopped in the client's worktree, as a `StoppedCherryPick` (see
    `rebase_in_progress`), or None. In-process where libgit2 sees a cherry-pick stopped
    (CHERRY_PICK_HEAD), or a revert (REVERT_HEAD: then there's none); else one `git status`
    (see `in_progress`), as git's sequencer state alone, which libgit2 doesn't read, can say a
    cherry-pick is (one of several commits may leave only that), and during a rebase, `git am`
    or merge, or in a repository libgit2 reads unlike git (see the client's `backend`)."""
    return StoppedCherryPick(git) if _one_in_progress(git, "cherry-pick", timeout) else None


@record_read("git")
def bisect_in_progress[C: ReadOnlyGit](
    git: C, *, timeout: Timeout = CLIENT_TIMEOUT
) -> Bisect[C] | None:
    """The bisect under way in the client's worktree, as a `Bisect` holding `git` (its
    `first_step` empty), to mark commits or reset (a `Git`'s: see `rebase_in_progress`); None
    if there's none, as `in_progress` would say. In-process, where nothing else is in
    progress; one `git status` (see `in_progress`) during another operation (libgit2 looks
    for a bisect last), or in a repository libgit2 reads unlike git (see the client's
    `backend`)."""
    return Bisect(git) if _one_in_progress(git, "bisect", timeout) else None


def worktree_add(
    git: Git,
    path: str | os.PathLike[str],
    commit: Rev | None = None,
    *,
    create: str | CreateBranch | None = None,
    detach: bool = False,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None:
    """Add a worktree at `path` (from the client's directory), with `commit` checked out:
    a branch's name checks the branch out there (which git refuses if it's checked out in
    another worktree), unless `detach`, which detaches HEAD at its commit, as any other
    revision does. With `create` (a `CreateBranch`: `-b`, `-B` with its `force`; or a name,
    `CreateBranch(name)`, at `Head()`), a new
    branch is created and checked out there instead, at its start point. ValueError for
    `create` with a `commit` (its start point is the `CreateBranch`'s), with `detach`, or with
    a `track` of "inherit", which `git worktree add` doesn't take; and for neither `create` nor
    `commit`. One `git worktree add`, which runs the post-checkout hook. Raises
    UnknownRevisionError if `commit` names nothing, and GitError for what else git refuses
    (e.g. a path that exists and isn't empty). If the post-checkout hook fails, it raises
    GitError (with the hook's exit status) though git has added the worktree, which stays: the
    caller removes it if it doesn't want it (`worktree_remove(..., force=True)`)."""
    check_on_branch(git, commit, create, timeout=timeout)
    if create is not None:
        new = new_branch(create)
        if commit is not None:
            raise ValueError("worktree_add with create takes no commit: give a start_point")
        if detach:
            raise ValueError("worktree_add with create takes no detach")
        if new.track == "inherit":
            raise ValueError("git worktree add doesn't take a CreateBranch's track='inherit'")
        options = ["-B" if new.force else "-b", new.name, *track_options(new.track)]
        start = [revision_arg(new.start_point)]
    elif commit is None:
        raise ValueError("worktree_add takes a commit to check out, or a branch to create")
    else:
        options = ["--detach"] if detach else []
        start = [revision_arg(commit)]
    args = ("worktree", "add", *options, "--", os.fsencode(path), *start)
    stdout_of(args, git_process(git, *args, capture_output=True, timeout=timeout))


def worktree_remove(
    git: Git,
    path: str | os.PathLike[str],
    *,
    force: bool = False,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None:
    """Remove the worktree at `path` (from the client's directory), its files and git's
    record of it, with one `git worktree remove`. git refuses one with changes or untracked
    files unless `force`, and a locked one, or the main one, either way: it then raises
    GitError."""
    args = ("worktree", "remove", *(["--force"] if force else []), "--", os.fsencode(path))
    stdout_of(args, git_process(git, *args, capture_output=True, timeout=timeout))


def worktree_prune(git: Git, *, timeout: Timeout = CLIENT_TIMEOUT) -> None:
    """Forget the worktrees git would prune (e.g. one whose directory is gone, unless it's
    locked: see `Worktree.prunable`), with one `git worktree prune`."""
    args = ("worktree", "prune")
    stdout_of(args, git_process(git, *args, capture_output=True, timeout=timeout))


def worktree_lock(
    git: Git,
    path: str | os.PathLike[str],
    *,
    reason: str | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None:
    """Lock the linked worktree at `path`, so that `worktree_prune` keeps it even if its
    directory is gone and `worktree_remove` refuses it, with one `git worktree lock`, giving
    `reason` (`--reason`, kept as it is). Raises GitError if git refuses: e.g. one locked
    already ("already locked"), or the main worktree."""
    args = ["worktree", "lock", *(["--reason", reason] if reason is not None else [])]
    args += ["--", os.fspath(path)]
    stdout_of(args, git_process(git, *args, capture_output=True, timeout=timeout))
