"""`branch`, one `git branch` in one of its modes (deleting many branches in one), the
symbolic refs `symbolic_ref` reads and makes, and whether a name is a branch's, as `git
check-ref-format --branch` says."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, overload

from git_client.client import (
    CLIENT_TIMEOUT,
    FATAL,
    Git,
    ReadOnlyGit,
    Timeout,
    decode,
    error_from,
    git_process,
    read_process,
    stdout_of,
    writer,
)
from git_client.current import check_on_branch
from git_client.errors import GitError
from git_client.performance import record_read
from git_client.revisions import Head, Rev, refuse_none_for_head, revision_arg

# What `git branch --delete` prints of each branch it deleted, in English (see git_process),
# with core.abbrev=no: what it pointed at is a full id (a symbolic ref's target, or "broken").
_DELETED = re.compile(r"Deleted branch (.+) \(was (.+)\)\.")
# git branch's exit status when it deleted some of the branches, but not all.
_SOME_NOT_DELETED = 1


@dataclass(frozen=True)
class DeletedBranches:
    """What `branch(delete=...)` did: `deleted`, each branch git deleted, by its name as git
    printed it, and what it pointed at (a full object id; for a symbolic ref, the ref it
    pointed to; "broken" for a ref git couldn't read); `returncode`, git's exit status, 1 if
    it didn't delete them all; and `stderr`, what git said: why it didn't delete each branch
    it didn't, and its warnings."""

    deleted: dict[str, str]
    returncode: int
    stderr: str


@dataclass(frozen=True)
class CreateBranch:
    """`branch(create=...)`, `switch(create=...)` and `worktree_add(create=...)`'s branch:
    `name`, at `start_point` (a `Rev`: by default `Head()`, HEAD's commit, where git starts one
    given none, held as a value so a plan reads HEAD for it; or `CurrentBranch()`, the branch
    checked out, never a detached HEAD). With `force`, an existing branch of that name is moved
    there (git refuses to move the branch checked out in a worktree); without, git refuses.
    `track`: whether the new branch's upstream is `start_point` (True, `--track`: a
    remote-tracking or local branch, or `CurrentBranch()`), none (False, `--no-track`),
    `start_point`'s own upstream ("inherit"), or as git's config `branch.autoSetupMerge` says
    (None). A `Head()` start point with `track` True or "inherit" raises ValueError: it names
    HEAD's commit, not a branch (though git, given "HEAD", would track HEAD's branch), and
    `CurrentBranch()` says the branch. With `track` None, git still reads "HEAD" as it does
    given no start point (`branch.autoSetupMerge=always` tracking HEAD's branch), a plan's
    too (see plan.head)."""

    name: str
    start_point: Rev = Head()
    force: bool = False
    track: bool | Literal["inherit"] | None = None

    def __post_init__(self) -> None:
        refuse_none_for_head(self.start_point, self)
        if isinstance(self.start_point, Head) and self.track in (True, "inherit"):
            raise ValueError(
                f"{self!r}: Head() names HEAD's commit, not a branch to track: track the"
                " current branch with CurrentBranch() as the start point"
            )


def new_branch(create: str | CreateBranch) -> CreateBranch:
    """`create`, a name (a branch at HEAD's commit: `CreateBranch(name)`) or a `CreateBranch`,
    as a `CreateBranch`."""
    return CreateBranch(create) if isinstance(create, str) else create


def track_options(track: bool | Literal["inherit"] | None) -> list[str]:
    """The command line's switches for a `CreateBranch`'s `track`, which `git branch`, `git
    switch` and `git worktree add` all take."""
    if track is None:
        return []
    if track == "inherit":
        return ["--track=inherit"]
    return ["--track" if track else "--no-track"]


@dataclass(frozen=True)
class DeleteBranches:
    """`branch(delete=...)`'s branches: `names`, a name or names (a str is one name, not its
    characters; `names` is then always a tuple); with `force`, even those not merged into their
    upstream or HEAD (`-D`)."""

    names: str | Sequence[str]
    force: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.names, str):
            object.__setattr__(self, "names", (self.names,))


@dataclass(frozen=True)
class MoveBranch:
    """`branch(move=...)`'s rename of the branch `old` to `new`; with `force`, a branch named
    `new` is replaced (`-M`)."""

    old: str
    new: str
    force: bool = False


@dataclass(frozen=True)
class SetUpstream:
    """`branch(set_upstream=...)`: the branch `branch`'s upstream becomes `upstream` (a
    remote-tracking or local branch), or none, given None."""

    branch: str
    upstream: str | None


@overload
def branch(git: Git, *, create: str | CreateBranch, timeout: Timeout = CLIENT_TIMEOUT) -> None: ...
@overload
def branch(
    git: Git, *, delete: str | Sequence[str] | DeleteBranches, timeout: Timeout = CLIENT_TIMEOUT
) -> DeletedBranches: ...
@overload
def branch(git: Git, *, move: MoveBranch, timeout: Timeout = CLIENT_TIMEOUT) -> None: ...
@overload
def branch(git: Git, *, set_upstream: SetUpstream, timeout: Timeout = CLIENT_TIMEOUT) -> None: ...
def branch(
    git: Git,
    *,
    create: str | CreateBranch | None = None,
    delete: str | Sequence[str] | DeleteBranches | None = None,
    move: MoveBranch | None = None,
    set_upstream: SetUpstream | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> DeletedBranches | None:
    """One `git branch`, in one of its modes, given exactly one (else ValueError):

    - `create`: create the branch (a `CreateBranch`, which says where, or a name alone,
      `CreateBranch(name)`, at `Head()`). Raises GitError if git refuses, e.g. for a name git
      doesn't take as a branch's (see `check_ref_format`).
    - `delete`: delete the branches (a name, names, or a `DeleteBranches`), with their config
      (`branch.<name>.*`) and reflogs, with `git branch --delete`, which deletes each it can
      and says why not of the others: a branch that doesn't exist, isn't merged, or is
      checked out in a worktree. The others are deleted in one transaction, so if git fails
      to delete them (e.g. a ref is locked, or a name is given twice), it deletes none of
      them. A name that git expands (`@{-1}`, the branch checked out before) is deleted under
      the name it expands to. Returns what it deleted (`DeletedBranches`); no names: no
      process. Raises ValueError for a name with a line ending (git couldn't print it
      plainly), and GitError if git deletes nothing for a reason not of one branch (exit
      status other than 0 or 1, e.g. not a repository). A `FakeGit` test responds to `["-c",
      "core.abbrev=no", "branch", "--delete"]` (`-D` with `force`) with a line `Deleted
      branch <name> (was <id>).` for each branch deleted.
    - `move`: rename a branch (`MoveBranch`), with its config and reflog (`--move`; in a
      worktree it's checked out in, it stays checked out). Raises GitError if git refuses.
    - `set_upstream`: set a branch's upstream (`SetUpstream`), which git writes as
      `branch.<branch>.remote` and `.merge` (`--set-upstream-to`), or remove it
      (`--unset-upstream`). Raises GitError if git refuses: e.g. a branch that doesn't exist,
      or, to remove, one with no upstream."""
    given = [mode for mode in (create, delete, move, set_upstream) if mode is not None]
    if len(given) != 1:
        raise ValueError("branch takes exactly one of create, delete, move and set_upstream")
    if create is not None:
        new = new_branch(create)
        check_on_branch(git, new, timeout=timeout)
        args = [
            "branch",
            "--quiet",
            *(["--force"] if new.force else []),
            *track_options(new.track),
            "--end-of-options",
            new.name,
            revision_arg(new.start_point),
        ]
    elif delete is not None:
        return _delete(git, delete, timeout)
    elif move is not None:
        args = ["branch", "-M" if move.force else "--move", "--end-of-options", move.old, move.new]
    else:
        assert set_upstream is not None
        if set_upstream.upstream is None:
            to = ["--unset-upstream"]
        else:
            to = ["--quiet", f"--set-upstream-to={set_upstream.upstream}"]
        args = ["branch", *to, "--end-of-options", set_upstream.branch]
    stdout_of(args, git_process(git, *args, capture_output=True, timeout=timeout))
    return None


def _delete(
    git: Git, delete: str | Sequence[str] | DeleteBranches, timeout: Timeout
) -> DeletedBranches:
    """`branch(delete=...)`."""
    if not isinstance(delete, DeleteBranches):
        delete = DeleteBranches(delete)
    names = list(delete.names)
    if not names:
        return DeletedBranches({}, 0, "")
    # git refuses such a name as a branch's, but a ref file of that name (made by hand) is one
    # it deletes, printing "Deleted branch a\nb (was broken)." across two lines.
    if any("\n" in name for name in names):
        raise ValueError(f"branch can't delete a name with a line ending: {names!r}")
    args = ("-c", "core.abbrev=no", "branch", "-D" if delete.force else "--delete")
    args += ("--end-of-options", *names)
    result = git_process(git, *args, capture_output=True, timeout=timeout)
    if result.returncode not in (0, _SOME_NOT_DELETED):
        raise error_from(args, result)
    deleted: dict[str, str] = {}
    # Lines end at "\n" alone: splitlines() also splits at characters a name can hold (U+2028).
    for line in filter(None, decode(result.stdout).split("\n")):
        if not (found := _DELETED.fullmatch(line)):
            raise GitError(args, result.returncode, f"git branch printed {line!r}")
        deleted[found[1]] = found[2]
    return DeletedBranches(deleted, result.returncode, decode(result.stderr))


@record_read("git")
def check_ref_format(git: ReadOnlyGit, name: str, *, timeout: Timeout = CLIENT_TIMEOUT) -> bool:
    """Whether a branch can have the name `name`, as git decides it (`git check-ref-format
    --branch`): not `HEAD`, nor starting with `-`, and a valid ref name under `refs/heads/`.
    A name that git expands (`@{-1}`, the branch checked out before) isn't one, though it
    names one: git printing back a name other than `name` says it expanded it. One process.
    Raises GitError if git fails other than to say no."""
    args = ("check-ref-format", "--branch", name)
    result = read_process(git, *args, capture_output=True, timeout=timeout)
    if result.returncode == FATAL:  # git's no: not a branch's name, or one it can't expand
        return False
    return decode(stdout_of(args, result)).removesuffix("\n") == name


@overload
def symbolic_ref(
    git: ReadOnlyGit, name: str, *, short: bool = False, timeout: Timeout = CLIENT_TIMEOUT
) -> str | None: ...
@overload
def symbolic_ref(
    git: Git,
    name: str,
    target: str,
    *,
    message: str | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None: ...
def symbolic_ref(
    git: ReadOnlyGit,
    name: str,
    target: str | None = None,
    *,
    message: str | None = None,
    short: bool = False,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> str | None:
    """`git symbolic-ref`, one git per ref (git takes one).

    Without `target`, a read: the full name of the ref the ref `name` (e.g. "HEAD",
    "refs/remotes/origin/HEAD") points at, or with `short`, that name as git shortens it
    (`--short`: "origin/main"), as git gives it whether or not that ref exists; None where
    `name` isn't symbolic (a detached HEAD, a ref to an object) or doesn't exist. Raises
    GitError if git fails otherwise (e.g. for a name that can't be a ref's).

    With `target`, a write (from a Git): make the ref `name` (e.g. "HEAD", "refs/heads/sym")
    symbolic, pointing at the ref `target` (which needn't exist: HEAD at a branch with no
    commits is unborn); `message` goes in the reflog. HEAD changes without a checkout: the
    index and worktree stay as they were. Raises GitError if git refuses: e.g. a target
    outside `refs/` for HEAD.

    ValueError, starting no git, for `short` with a target, or `message` without one."""
    if target is None:
        if message is not None:
            raise ValueError("symbolic_ref takes a message only to write a symbolic ref")
        args = ["symbolic-ref", "--quiet", *(["--short"] * short), "--end-of-options", name]
        result = read_process(git, *args, capture_output=True, timeout=timeout)
        if result.returncode == 1:  # git's no: not a symbolic ref, or no ref
            return None
        return decode(stdout_of(args, result)).removesuffix("\n")
    if short:
        raise ValueError("symbolic_ref takes short only to read a symbolic ref")
    args = [
        "symbolic-ref",
        *(["-m", message] if message is not None else []),
        "--end-of-options",
        name,
        target,
    ]
    stdout_of(args, git_process(writer(git), *args, capture_output=True, timeout=timeout))
    return None
