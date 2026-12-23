"""git's porcelain writes (switch, reset, merge, cherry-pick, revert, rebase, commit), typed: each
starts one git, its hooks running, raises what stopped or failed it, and returns what it did,
read from the repository afterwards."""

import enum
import re
import shlex
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Literal, overload

from git_client import native
from git_client.ancestry import IsAncestor, merge_base
from git_client.batch import for_each_ref, resolve_with_git, rev_parse
from git_client.branches import CreateBranch, new_branch, track_options
from git_client.client import (
    CLIENT_TIMEOUT,
    GIT_NEEDED,
    Arg,
    EnvValue,
    Git,
    Timeout,
    added_environment,
    check_sequence,
    check_spread,
    encode,
    error_from,
    git_process,
    libgit2_read,
)
from git_client.current import check_on_branch
from git_client.errors import ConflictError, GitError
from git_client.history import Signature
from git_client.objects import identity_variables
from git_client.revisions import (
    Ancestor,
    CurrentBranch,
    Head,
    Parent,
    Peel,
    Rev,
    Upstream,
    commit_arg,
    revision_arg,
)

type Stdout = int | IO[bytes] | IO[str] | None
"""Where git's stdout goes with `inherit_output` (None: the tool's), e.g. sys.stderr."""

# What rebase's stop_at takes: a full id, which an abbreviated one in the todo list begins.
_FULL_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# The sequence editor that marks rebase's stop_at "edit", run by its path.
_SEQUENCE_EDITOR = (Path(__file__).parent / "_sequence_editor.py").as_posix()

# git's exit status for a stop: a conflict, or a hook's or an empty commit's.
_STOPPED = 1


type Cleanup = Literal["strip", "whitespace", "verbatim", "scissors", "default"]


@dataclass(frozen=True)
class Message:
    """A message for a commit, a merge or an annotated tag (`commit`, `merge`, `tag`), which
    take a str for one with git's cleanup: `text`, and `cleanup`, how git cleans it up
    (`--cleanup`: "verbatim" keeps it as it is, "strip" drops comment lines and surrounding
    blank lines, ...), or git's default (None: for a commit or a merge, as git's config
    `commit.cleanup` says; for a tag, "strip"). A bytes `text` goes on stdin as it is
    (`--file=-`; not to `merge`, which reads no message there). A message holding a NUL
    raises ValueError."""

    text: str | bytes
    cleanup: Cleanup | None = None

    def __post_init__(self) -> None:
        text = self.text
        if "\0" in text if isinstance(text, str) else b"\0" in text:
            raise ValueError("a message can't hold a NUL")


def message_args(
    message: str | bytes | Message, *, stdin: bool
) -> tuple[tuple[str, ...], bytes | None]:
    """The command line's options for a message, and what goes on stdin: a str on the command
    line (`--message`), unless `stdin`, and bytes always on stdin (`--file=-`)."""
    if not isinstance(message, Message):
        message = Message(message)
    cleanup = () if message.cleanup is None else (f"--cleanup={message.cleanup}",)
    if isinstance(message.text, bytes):
        return (*cleanup, "--file=-"), message.text
    if stdin:
        return (*cleanup, "--file=-"), encode(message.text)
    return (*cleanup, f"--message={message.text}"), None


@dataclass(frozen=True)
class Amend:
    """`commit(amend=...)`: replace HEAD's commit (`--amend`); with `no_edit`, keeping its
    message (`--no-edit`), which takes no new one."""

    no_edit: bool = False


class MergeKind(enum.Enum):
    """How `merge` or `pull` brought the commit it merged into the current branch, as HEAD
    before and after says: UP_TO_DATE, it was there already (HEAD didn't move); FAST_FORWARD,
    HEAD moved to it; MERGE, a merge commit (or, with `no_commit`, one left in progress, HEAD
    not moved yet); REBASE, a rebasing `pull`'s commits replayed onto it (`merge` never)."""

    UP_TO_DATE = "up to date"
    FAST_FORWARD = "fast-forward"
    MERGE = "merge"
    REBASE = "rebase"


@dataclass(frozen=True)
class MergeResult:
    """What `merge` or `pull` did: `head`, HEAD's commit afterwards, and `kind`, how."""

    head: str
    kind: MergeKind


@dataclass(frozen=True)
class RebaseResult:
    """What `rebase` did: `head`, HEAD's commit afterwards (where it stopped, for a `stop_at`),
    and `moved_refs`, each other branch it moved (`update_refs`), by full name, to its new
    commit: empty where it moved none."""

    head: str
    moved_refs: dict[str, str] = field(default_factory=dict[str, str])


def _write(
    git: Git,
    args: tuple[Arg, ...],
    *,
    inherit_output: bool,
    stdout: Stdout,
    timeout: Timeout,
    env: Mapping[str, EnvValue] | None = None,
    can_conflict: bool = False,
    input: bytes | None = None,
) -> None:
    """Run a write through the client's `_process`, so FakeGit and `git_calls` see it, with
    `env` added to git's environment and `input` on git's stdin, if given. What git printed
    is read only for an error's message (see `merge`)."""
    if not inherit_output:
        if stdout is not None:
            raise ValueError("stdout is where an inherited output goes: give inherit_output")
        result = git_process(git, *args, capture_output=True, input=input, env=env, timeout=timeout)
        if result.returncode:
            raise error_from(args, result)
        return
    result = git_process(git, *args, input=input, stdout=stdout, env=env, timeout=timeout)
    if not result.returncode:
        return
    if can_conflict and result.returncode == _STOPPED and _unmerged(git, env, timeout):
        raise ConflictError(args, result.returncode, "")
    raise GitError(args, result.returncode, "")


def _unmerged(git: Git, env: Mapping[str, EnvValue] | None, timeout: Timeout) -> bool:
    """Whether the index has unmerged paths, anywhere in the worktree (`:/`)."""
    args = ("ls-files", "--unmerged", "-z", "--", ":/")
    result = git_process(git, *args, capture_output=True, env=env, timeout=timeout)
    if result.returncode:
        raise error_from(args, result)
    return bool(result.stdout)


def _head(git: Git, timeout: Timeout) -> str | None:
    """HEAD's commit, or None on a branch with no commits yet (see `rev_parse`)."""
    [found] = rev_parse(git, "HEAD", timeout=timeout)
    return found


def _after(git: Git, command: str, *names: Rev, timeout: Timeout) -> tuple[str, list[str | None]]:
    """HEAD's commit after git `command` succeeded, which leaves one, and what each of `names`
    names, from one `rev_parse`. Raises GitError if HEAD names no commit."""
    head, *named = rev_parse(git, "HEAD", *names, timeout=timeout)
    if head is None:
        raise GitError(("rev-parse", "HEAD"), None, f"HEAD names no commit after git {command}")
    return head, named


# How many commits `_new_commits` asks for at first when it can't tell how many there are.
_FIRST_ASKED = 8


def _new_commits(git: Git, before: str | None, given: int | None, timeout: Timeout) -> list[str]:
    """The commits a cherry-pick, revert or am made on HEAD, which was `before` (None on a
    branch with no commits yet), oldest first: HEAD and its first parents, back to `before`
    or the root. Asked as `HEAD~0`, `HEAD~1`, ... in one `rev_parse` of `given` + 1 names (the
    commits given each make at most one), or _FIRST_ASKED where none are (an am, or going on),
    and again, for twice as many, until it reaches `before`."""
    found: list[str] = []
    start, count = 0, _FIRST_ASKED if given is None else given + 1
    while True:
        names = [Ancestor("HEAD", n) for n in range(start, start + count)]
        for commit in rev_parse(git, *names, timeout=timeout):
            if commit is None or commit == before:
                return found[::-1]
            found.append(commit)
        start, count = start + count, count * 2


def _branches(git: Git) -> dict[str, str]:
    """Each branch's commit, by full name: in-process (see the client's `backend`), else from
    one `git for-each-ref`."""
    found = libgit2_read(
        git,
        ("for-each-ref", "refs/heads/"),
        lambda: native.branch_heads(git.directory, added_environment(git)),
    )
    if found is GIT_NEEDED:
        return {name: ref.object for name, ref in for_each_ref(git, "refs/heads/").items()}
    return found


def _rebased(git: Git, before: dict[str, str] | None, timeout: Timeout) -> RebaseResult:
    """What a rebase did, given the branches before it (`_branches`), or None where it could
    move none: those whose commit it changed, but HEAD's (which `head` gives)."""
    names = list(before or {})
    head, after = _after(git, "rebase", *names, timeout=timeout)
    moved = {
        name: commit
        for name, commit in zip(names, after, strict=True)
        if commit is not None and before is not None and commit != before[name]
    }
    if moved:
        [own] = rev_parse(git, "HEAD", symbolic_full_name=True, timeout=timeout)
        moved.pop(own or "", None)
    return RebaseResult(head, moved)


def _identities(author: Signature | None, committer: Signature | None) -> dict[str, str] | None:
    """The variables that give git `author` and `committer`, each whole, for the commits a
    write makes (as `commit_tree` takes them), or None for git's own. Raises ValueError for
    one with no date, or a date git can't take (see `commit_tree`)."""
    variables: dict[str, str] = {}
    for role, who in (("AUTHOR", author), ("COMMITTER", committer)):
        if who is not None:
            variables |= identity_variables(role, who)
    return variables or None


def _refuse_edit(edit: bool, inherit_output: bool) -> None:
    """Refuse an editor git would start with no terminal: a terminal editor (e.g. vim) would
    wait for one, forever without a timeout."""
    if edit and not inherit_output:
        raise ValueError("edit opens the editor, which needs the terminal: give inherit_output")


def _commits(command: str, commits: tuple[Rev, ...]) -> list[str]:
    """`commits` as git's syntax, which revision_arg never starts with "-" (git 2.36 reads
    that as an option, even after `--end-of-options`, in reset, cherry-pick and revert), and
    no path, which names no commit (TypeError: cherry-pick and revert walk their commits, so
    git would read a `..` in one as a range; see `commit_arg`)."""
    if not commits:
        raise ValueError(f"{command} was given no commits")
    return [commit_arg(commit) for commit in commits]


def switch(
    git: Git,
    target: Rev | None = None,
    *,
    create: str | CreateBranch | None = None,
    orphan: str | None = None,
    detach: bool = False,
    force: bool = False,
    quiet: bool = False,
    warn_ambiguous_refs: bool = True,
    inherit_output: bool = False,
    stdout: Stdout = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> str | None:
    """Switch with one `git switch`, given exactly one of these (else ValueError): `target`,
    the branch to switch to, or with `detach`, the commit to check out, HEAD detached
    (`--detach`); `create`, a new branch (a `CreateBranch`: `--create`, `--force-create` with
    its `force`; or a name, `CreateBranch(name)`, at `Head()`) to create and switch to; or
    `orphan`, a new branch with no commits yet to switch to, its worktree and index emptied of
    tracked files (`--orphan`). `detach` takes only a `target`. `force` throws away changes and
    untracked files in the way (`--discard-changes`); without, git refuses to lose them, or to
    overwrite an untracked file. `quiet` has git print nothing (`--quiet`) but its warnings.
    `warn_ambiguous_refs` False has git not warn that a `target` is ambiguous (`-c
    core.warnAmbiguousRefs=false`), e.g. where a tag has the branch's name, which git switch
    can't mean, as it takes only a branch (git passes the setting on to the gits its
    post-checkout hook runs, as for any `-c`). `target` `CurrentBranch()` raises ValueError:
    git would be given "HEAD", which it refuses. See `merge` for `inherit_output`, `stdout` and
    what's raised. The post-checkout hook runs. Returns HEAD's commit afterwards,
    or None on an `orphan` branch, which has none yet (see `merge` for how it's read).

    A `target` (a `Rev`) reaches git as it is, which decides what it means: one that names no
    branch but a remote's (e.g. `origin/feat` for "feat") has git create that branch tracking
    it (`checkout.guess`, true by default); `PreviousBranch()` is the branch switched from."""
    if sum(mode is not None for mode in (target, create, orphan)) != 1:
        raise ValueError("switch takes exactly one of a target, create and orphan")
    if detach and target is None:
        raise ValueError("switch detaches only at a target")
    switches = {"--quiet": quiet, "--detach": detach, "--discard-changes": force}
    refuse_current_branch_target(target)
    check_on_branch(git, target, create, timeout=timeout)
    if create is not None:
        new = new_branch(create)
        option = "--force-create" if new.force else "--create"
        names = (
            *track_options(new.track),
            f"{option}={new.name}",
            "--end-of-options",
            revision_arg(new.start_point),
        )
    elif orphan is not None:
        names = (f"--orphan={orphan}", "--end-of-options")
    else:
        assert target is not None
        names = ("--end-of-options", revision_arg(target))
    config = () if warn_ambiguous_refs else ("-c", "core.warnAmbiguousRefs=false")
    args = (*config, "switch", *(switch for switch, on in switches.items() if on), *names)
    _write(git, args, inherit_output=inherit_output, stdout=stdout, timeout=timeout)
    return _head(git, timeout)


def reset(
    git: Git,
    commit: Rev = Head(),
    *,
    mode: Literal["soft", "mixed", "hard", "keep", "merge"] = "mixed",
    quiet: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> str | None:
    """Point the current branch (or a detached HEAD) at `commit` (by default `Head()`, HEAD's,
    as git does given none) with one `git reset --<mode>`: `soft` leaves the index and worktree
    alone, `mixed` resets the index, `hard` both, throwing away changes; `keep` resets both but
    refuses (raising GitError, changing nothing) to lose a change, and `merge` keeps changes
    that aren't staged. `quiet` has git print nothing (`--quiet`). See `merge` for
    `inherit_output`, `stdout` and what's raised. Raises ValueError for a str commit that isn't
    only a name (see `Rev`), and TypeError for a path. Returns HEAD's commit afterwards, or
    None on a branch with no commits yet, whose index alone it resets (see `merge` for how it's
    read)."""
    quieter = ("--quiet",) if quiet else ()
    args = ("reset", f"--{mode}", *quieter, *_commits("reset", (commit,)), "--")
    check_on_branch(git, commit, timeout=timeout)
    _write(git, args, inherit_output=inherit_output, stdout=stdout, timeout=timeout)
    return _head(git, timeout)


type SequenceOperation = Literal["merge", "cherry-pick", "revert", "rebase", "am"]
"""An operation that can stop part-way for the user, for `sequence` to go on with or undo."""

type SequenceAction = Literal["continue", "abort", "skip"]
"""What `sequence` does with a stopped operation: git's `--continue`, `--abort` or `--skip`."""

type GoingOn = Literal["continue", "skip"]
"""The actions that go on with a stopped operation, making commits (all but "abort")."""


def refuse_current_branch_target(target: object) -> None:
    """Raise ValueError for a switch to `CurrentBranch()`, which would be "HEAD", which git
    refuses (a branch is expected): it's checked out already."""
    if target == CurrentBranch():
        raise ValueError(
            "switch to CurrentBranch(): it's checked out already, and git switch takes a"
            " branch's name, not HEAD"
        )


def _check_action(
    operation: SequenceOperation,
    action: SequenceAction,
    *,
    edit: bool,
    author: Signature | None,
    committer: Signature | None,
) -> None:
    """Raises ValueError for what `git <operation> --<action>` doesn't take: the one place
    `sequence` and each operation's function (through `_action`) check it."""
    if action == "skip" and operation == "merge":
        raise ValueError("git merge has no --skip")
    if edit and action != "continue":
        raise ValueError(f"edit opens the editor for a commit, which --{action} doesn't make")
    if edit and operation not in ("merge", "revert"):
        raise ValueError(f"edit isn't for continuing a {operation}")
    if action == "abort" and (author is not None or committer is not None):
        raise ValueError("--abort makes no commit: give no author or committer")
    if author is not None and operation not in ("merge", "revert"):
        raise ValueError(f"a {operation}'s commits keep their author: give no author")


def _action(
    operation: SequenceOperation,
    action: SequenceAction,
    *,
    edit: bool,
    inherit_output: bool,
    author: Signature | None,
    committer: Signature | None,
) -> tuple[tuple[str, str], dict[str, str] | None]:
    """`git <operation> --<action>`'s arguments and environment, for a general function given
    `action` (see `sequence`), with `author` and `committer` for the commits it makes. Raises
    ValueError for what the action doesn't take (`_check_action`), and as `_identities` does.
    Going on opens no editor (GIT_EDITOR=":") unless `edit`: --continue would for the message
    of the commit it makes, and --skip for the next one a revert or cherry-pick makes."""
    _check_action(operation, action, edit=edit, author=author, committer=committer)
    _refuse_edit(edit, inherit_output)
    identities = _identities(author, committer)
    if action == "abort" or edit:
        return (operation, f"--{action}"), identities
    return (operation, f"--{action}"), {**(identities or {}), "GIT_EDITOR": ":"}


def _refuse_with_action(action: SequenceAction | None, **given: object) -> None:
    """Refuse an operation's own arguments beside `action`, which takes none of them."""
    if action is not None and (named := [name for name, value in given.items() if value]):
        raise ValueError(f"--{action} takes none of {', '.join(named)}")


def _kind(before: str | None, after: str, merged: str | None) -> MergeKind:
    """How a merge of `merged` that took HEAD from `before` to `after` went, as far as those
    three tell: up to date, a fast-forward, or else a merge commit."""
    if after == before:
        return MergeKind.UP_TO_DATE
    if after == merged:
        return MergeKind.FAST_FORWARD
    return MergeKind.MERGE


@overload
def merge(
    git: Git,
    *,
    action: Literal["abort"],
    inherit_output: bool = False,
    stdout: Stdout = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None: ...
@overload
def merge(
    git: Git,
    commit: Rev | None = None,
    *,
    action: Literal["continue"] | None = None,
    ff: Literal["only", "no"] | None = None,
    message: str | Message | None = None,
    edit: bool = False,
    no_commit: bool = False,
    quiet: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    author: Signature | None = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> MergeResult: ...
def merge(
    git: Git,
    commit: Rev | None = None,
    *,
    action: SequenceAction | None = None,
    ff: Literal["only", "no"] | None = None,
    message: str | Message | None = None,
    edit: bool = False,
    no_commit: bool = False,
    quiet: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    author: Signature | None = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> MergeResult | None:
    """Merge `commit` into the current branch with one `git merge`. `ff` "only" fast-forwards
    or fails (`--ff-only`), "no" always makes a merge commit (`--no-ff`), and None does as
    `merge.ff` says. `message` is the merge commit's (`--message`; a `Message` with its
    `cleanup`, but no bytes, ValueError); `edit` opens the editor on
    it (`--edit`), which without is never opened (`--no-edit`), whatever git's default for a
    terminal (or `GIT_MERGE_AUTOEDIT`). `edit` needs `inherit_output` (ValueError without):
    an editor given no terminal (e.g. vim) would wait for one, forever without a timeout.
    `no_commit` stops before committing, the merge left in progress for `continue_` or a
    commit (`--no-commit`). `quiet` has git print nothing (`--quiet`). Hooks run:
    pre-merge-commit, prepare-commit-msg, commit-msg, post-merge.

    `author` and `committer` are the merge commit's, as `commit_tree` takes them (each whole,
    with its date, whatever the environment says; ValueError, before git starts, for one with
    no date), and git's own if None (user.name, GIT_AUTHOR_NAME and the like, and now). They
    reach what git runs (hooks) as git's variables for them (GIT_AUTHOR_NAME, ...).

    Returns a `MergeResult`: HEAD's commit afterwards, and the `MergeKind`, from what HEAD
    and `commit` (peeled to its commit: an annotated tag's) name before git runs and HEAD
    after, each read with `rev_parse`: in-process (see the client's `backend`), else one `git
    cat-file --batch-check` before and one after; with `no_commit`, where HEAD didn't move,
    whether it has the commit (`merge_base`'s `is_ancestor`; else the merge is in progress,
    kind MERGE).

    The writes all read what they return this way, so it's the same whatever the backend, and
    whether or not git's output is captured. They never read what git printed but for an
    error's message.

    With `inherit_output`, git's input and output are the tool's (its stdout going to `stdout`
    if given), as `git_passthrough` gives them, for git to show its progress and ask the user
    (e.g. in the editor). Without it, git's output is captured, and read only for an error,
    git reads nothing (an editor gets no terminal), and giving `stdout` raises ValueError.

    A conflict that stops the merge (git's exit status 1, the merge left for the user to
    resolve and commit, or `abort`) raises ConflictError: from what git says (a `CONFLICT (`
    line on stdout, in English: see `git_process`), or, with `inherit_output`, whose output
    the library doesn't see, from git's exit status 1 and unmerged paths in the index, asked
    with one more git (`ls-files --unmerged -z -- :/`) after a failure with exit status 1. So,
    with `inherit_output`, a conflict that `rerere.autoUpdate` resolved and staged (git still
    stops, exit status 1, leaving no unmerged path) raises a plain GitError, where captured
    output raises ConflictError. Any other failure raises
    GitError, as `git_run` does (e.g. UnknownRevisionError for a name that names nothing,
    OperationInProgressError for a refusal to start while another operation is in progress,
    or a plain GitError for a hook's refusal); with `inherit_output`, a plain GitError, its
    stderr empty (git printed it to the tool's).

    With `action`, go on with ("continue"), or abort, a stopped merge instead (`--continue`,
    `--abort`; see `sequence`), taking no commit; `edit` then opens the editor on the commit
    "continue" makes. "continue" returns the merge commit it made (kind MERGE), read after;
    "abort" returns None, reading nothing."""
    _refuse_with_action(
        action, commit=commit, ff=ff, message=message, no_commit=no_commit, quiet=quiet
    )
    env = _identities(author, committer)
    if action is not None:
        args, env = _action("merge", action, edit=edit, inherit_output=inherit_output,
                            author=author, committer=committer)  # fmt: skip
        _write(git, args, inherit_output=inherit_output, stdout=stdout, env=env,
               timeout=timeout, can_conflict=action != "abort")  # fmt: skip
        if action == "abort":
            return None
        return MergeResult(_after(git, "merge", timeout=timeout)[0], MergeKind.MERGE)
    if commit is None:
        raise ValueError("merge needs a commit, or an action")
    _refuse_edit(edit, inherit_output)
    given: tuple[str, ...] = ()
    if message is not None:
        given, stdin = message_args(message, stdin=False)
        if stdin is not None:
            raise ValueError("merge takes no bytes message: git merge reads none on stdin")
    switches = {
        "--quiet": quiet,
        "--ff-only": ff == "only",
        "--no-ff": ff == "no",
        "--no-commit": no_commit,
        "--edit": edit,
        "--no-edit": not edit,
    }
    args = (
        "merge",
        *(switch for switch, on in switches.items() if on),
        *given,
        "--end-of-options",
        revision_arg(commit),
    )
    check_on_branch(git, commit, timeout=timeout)
    # Its commit, peeled: an annotated tag's object is the tag, which HEAD never is.
    before, merged = rev_parse(git, "HEAD", Peel(commit, "commit"), timeout=timeout)
    _write(
        git,
        args,
        inherit_output=inherit_output,
        stdout=stdout,
        env=env,
        timeout=timeout,
        can_conflict=True,
    )
    head = _after(git, "merge", timeout=timeout)[0]
    kind = _kind(before, head, merged)
    if kind is MergeKind.UP_TO_DATE and no_commit and merged is not None:
        # HEAD didn't move: it had the commit, or git stopped before the merge commit.
        has = merge_base(git, is_ancestor=IsAncestor(merged, head), timeout=timeout)
        kind = MergeKind.UP_TO_DATE if has else MergeKind.MERGE
    return MergeResult(head, kind)


@overload
def cherry_pick(
    git: Git,
    *,
    action: Literal["abort"],
    inherit_output: bool = False,
    stdout: Stdout = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None: ...
@overload
def cherry_pick(
    git: Git,
    *commits: Rev,
    action: GoingOn | None = None,
    ff: bool = False,
    record_origin: bool = False,
    allow_empty: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> list[str]: ...
def cherry_pick(
    git: Git,
    *commits: Rev,
    action: SequenceAction | None = None,
    ff: bool = False,
    record_origin: bool = False,
    allow_empty: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> list[str] | None:
    """Apply each commit onto HEAD, in order, with one `git cherry-pick`. `ff` fast-forwards
    to a commit whose parent is HEAD rather than make a new one (`--ff`); `record_origin`
    adds "(cherry picked from commit <id>)" to each message (`-x`); `allow_empty` keeps a
    commit that was empty (`--allow-empty`), which otherwise stops the cherry-pick, as one
    whose change HEAD already has does even with it: EmptyCherryPickError (with captured
    output), the cherry-pick left to `skip` or `abort`. A conflict stops it, the rest left
    for `skip`, `abort`, or the user (`git cherry-pick --continue`): see `merge` for that, and
    for `inherit_output`, `stdout` and what's raised. Raises ValueError without a commit, and for
    a str that isn't only a name (see `Rev`): each commit is one, not a range; TypeError for
    a path (`TreePath`, `IndexPath`), which names no commit. `committer`
    is each new commit's (see `merge`); each keeps its author.

    Returns the commits it put on HEAD, oldest first (with `ff`, those it fast-forwarded to):
    HEAD and its first parents back to HEAD before git ran, read with `rev_parse` (see
    `merge`), as `HEAD~0` to `HEAD~<n>` for n commits given.

    With `action`, go on with ("continue"), abort or skip a stopped cherry-pick instead (see
    `sequence`), taking no commits: going on returns the commits it put on HEAD, read as
    above (`HEAD~0` to `HEAD~7` at first, and twice as many more each time until HEAD before
    git ran is among them), and "abort" None, reading nothing."""
    check_spread(commits, "cherry_pick's commits")
    _refuse_with_action(
        action, commits=commits, ff=ff, record_origin=record_origin, allow_empty=allow_empty
    )
    env = _identities(None, committer)
    given = None
    if action is not None:
        args, env = _action("cherry-pick", action, edit=False, inherit_output=inherit_output,
                            author=None, committer=committer)  # fmt: skip
    else:
        named = _commits("cherry_pick", commits)
        check_on_branch(git, commits, timeout=timeout)
        switches = {"--ff": ff, "-x": record_origin, "--allow-empty": allow_empty}
        args = ("cherry-pick", *(switch for switch, on in switches.items() if on), *named)
        given = len(commits)
    return _pick(git, args, given, action, inherit_output, stdout, env, timeout)


def _pick(
    git: Git,
    args: tuple[str, ...],
    given: int | None,
    action: SequenceAction | None,
    inherit_output: bool,
    stdout: Stdout,
    env: dict[str, str] | None,
    timeout: Timeout,
) -> list[str] | None:
    """Run a cherry-pick's, a revert's or an am's `args`, and return the commits it made (see
    `_new_commits`), or None for an abort, reading nothing."""
    if action == "abort":
        _write(git, args, inherit_output=inherit_output, stdout=stdout, env=env, timeout=timeout)
        return None
    before = _head(git, timeout)
    _write(git, args, inherit_output=inherit_output, stdout=stdout, env=env, timeout=timeout,
           can_conflict=True)  # fmt: skip
    return _new_commits(git, before, given, timeout)


@overload
def revert(
    git: Git,
    *,
    action: Literal["abort"],
    inherit_output: bool = False,
    stdout: Stdout = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None: ...
@overload
def revert(
    git: Git,
    *commits: Rev,
    action: GoingOn | None = None,
    edit: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    author: Signature | None = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> list[str]: ...
def revert(
    git: Git,
    *commits: Rev,
    action: SequenceAction | None = None,
    edit: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    author: Signature | None = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> list[str] | None:
    """Commit the reverse of each commit, in order, with one `git revert`, each with git's
    message ("Revert ..."), which `edit` opens the editor on (`--edit`, which needs
    `inherit_output`, as `merge`'s does; without, never: `--no-edit`). A conflict stops it, as
    for `cherry_pick`; see `merge` for that, and for `inherit_output`, `stdout` and what's
    raised. Raises ValueError without a commit, and for a str that isn't only a name (see
    `Rev`); TypeError for a path. `author` and `committer` are each reverting commit's (see
    `merge`). Returns the reverting commits, oldest first, read as `cherry_pick`'s are.

    With `action`, go on with ("continue"), abort or skip a stopped revert instead (see
    `sequence`), taking no commits; `edit` then opens the editor on the commit "continue"
    makes. Going on returns the commits it made, and "abort" None, as `cherry_pick`'s do."""
    check_spread(commits, "revert's commits")
    _refuse_with_action(action, commits=commits)
    env = _identities(author, committer)
    given = None
    if action is not None:
        args, env = _action("revert", action, edit=edit, inherit_output=inherit_output,
                            author=author, committer=committer)  # fmt: skip
    else:
        named = _commits("revert", commits)
        _refuse_edit(edit, inherit_output)
        check_on_branch(git, commits, timeout=timeout)
        args = ("revert", "--edit" if edit else "--no-edit", *named)
        given = len(commits)
    return _pick(git, args, given, action, inherit_output, stdout, env, timeout)


@overload
def rebase(
    git: Git,
    *,
    action: Literal["abort"],
    inherit_output: bool = False,
    stdout: Stdout = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None: ...
@overload
def rebase(
    git: Git,
    *,
    action: GoingOn,
    inherit_output: bool = False,
    stdout: Stdout = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> RebaseResult: ...
@overload
def rebase(
    git: Git,
    upstream: Rev | None,
    branch: Rev,
    *,
    root: bool = False,
    onto: Rev | None = None,
    update_refs: bool | None = None,
    rebase_merges: bool | None = None,
    stop_at: Sequence[str] = (),
    apply: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> RebaseResult: ...
def rebase(
    git: Git,
    upstream: Rev | None = None,
    branch: Rev | None = None,
    *,
    action: SequenceAction | None = None,
    root: bool = False,
    onto: Rev | None = None,
    update_refs: bool | None = None,
    rebase_merges: bool | None = None,
    stop_at: Sequence[str] = (),
    apply: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> RebaseResult | None:
    """Replay the commits of `branch` that `upstream` lacks onto `onto` (`--onto`; `upstream`
    if None) with one `git rebase`; with `root`, every commit, from the root (`--root`, with
    `upstream` None). `branch` is switched to first: `CurrentBranch()` is the branch checked
    out (git given no branch; DetachedHeadError if HEAD is detached), `Head()` HEAD's commit,
    which git rebases detached (as for any revision but a branch's name). Both are required:
    ValueError for `branch` None, and for `upstream` None without `root`, as git would
    otherwise take the current branch, or its upstream. `upstream=Upstream(CurrentBranch())`
    with `branch=CurrentBranch()` is git's own form, given neither (`git rebase`), which
    rebases onto the branch's upstream and assumes `--fork-point` (see git-rebase(1)); given
    with another branch, it's `@{upstream}`, which git reads before switching, with no fork
    point. `update_refs` True also moves the branches that
    point into what's replayed (`--update-refs`, git 2.38: older git refuses it, raising
    GitError), False never does (`-c rebase.updateRefs=false`, which older git, which never
    does, ignores), and None does as `rebase.updateRefs` says.
    `rebase_merges` True recreates merges with `--rebase-merges=no-rebase-cousins`.
    False explicitly flattens history, and None follows Git's configuration.
    Recreating merges can require resolving conflicts or reapplying edits made in the original merges.
    Only git's merge backend recreates them, so True with `apply` raises ValueError.

    `stop_at`, full commit ids, makes it an interactive rebase (`--interactive
    --no-autosquash`) whose sequence editor (the library's, as `GIT_SEQUENCE_EDITOR`) marks
    each of those commits "edit": it returns once git stops at the first, the rebase left for
    the user to change it and `git rebase --continue`. A commit that isn't replayed makes git
    stop the rebase before it starts, raising GitError. Raises ValueError for a stop that
    isn't a full id, and TypeError for a `stop_at` that isn't a sequence (see
    `check_sequence`: it's read twice, to check the ids and to tell the editor). git runs
    with `-c core.abbrev=no`, so the todo list gives each commit's full id, which the editor
    matches exactly; git passes that setting on to what it runs (hooks), whose own git
    commands then print full ids too.

    A conflict stops the rebase, the rest left for the user: see `merge` for the ConflictError
    that raises, and for `inherit_output`, `stdout` and what else is raised. With
    `inherit_output`, a rebase refused because the index already has unmerged paths (exit
    status 1 too) raises ConflictError as well, and a conflict `rerere.autoUpdate` resolved
    and staged (the rebase still stops, leaving no unmerged path) a plain GitError, where
    captured output raises ConflictError. Hooks run: pre-rebase (whose refusal raises
    GitError), post-checkout, post-commit, post-rewrite. `apply` uses git's
    apply backend (`--apply`) rather than its merge backend. `committer` is each replayed
    commit's (see `merge`); each keeps its author.

    Returns a `RebaseResult`: HEAD's commit afterwards, and the other branches it moved,
    each to its new commit, read as `merge` reads: the branches before git runs (from libgit2,
    else one `git for-each-ref refs/heads/`; not with `update_refs` False, as then git moves
    none), then HEAD and each branch, and, if one moved, HEAD's branch (`rev_parse`'s
    `symbolic_full_name`). git moves them as the rebase finishes, so one stopped (at a
    `stop_at`) has moved none yet: the `continue_` that finishes it returns them.

    With `action`, go on with ("continue"), abort or skip a stopped rebase instead (see
    `sequence`), taking none of the arguments above. Going on returns a `RebaseResult`, read
    as above (the branches always, as whether the rebase moves them isn't known), and "abort"
    None, reading nothing."""
    # Read twice below: each id checked, then the editor's arguments built from them.
    check_sequence(stop_at, "rebase's stop_at")
    _refuse_with_action(
        action, upstream=upstream, branch=branch, root=root, onto=onto,
        update_refs=update_refs is not None, rebase_merges=rebase_merges is not None,
        stop_at=stop_at, apply=apply,
    )  # fmt: skip
    if apply and rebase_merges:
        raise ValueError("rebase_merges needs git's merge backend, which apply turns off")
    env = _identities(None, committer)
    if action is not None:
        args, env = _action("rebase", action, edit=False, inherit_output=inherit_output,
                            author=None, committer=committer)  # fmt: skip
        if action == "abort":
            _write(git, args, inherit_output=inherit_output, stdout=stdout, env=env,
                   timeout=timeout)  # fmt: skip
            return None
    else:
        if root and upstream is not None:
            raise ValueError("a rebase from the root takes no upstream")
        if branch is None:
            raise ValueError("rebase takes a branch: CurrentBranch() for the one checked out")
        if upstream is None and not root:
            raise ValueError(
                "rebase takes an upstream (or root): Upstream(CurrentBranch()) for the branch's"
            )
        check_on_branch(git, upstream, branch, onto, timeout=timeout)
        for commit in stop_at:
            if not _FULL_ID.fullmatch(commit):
                raise ValueError(f"stop_at takes full commit ids, not {commit!r}")
        switches = {
            "--apply": apply,
            "--interactive": bool(stop_at),
            "--no-autosquash": bool(stop_at),
            "--update-refs": update_refs is True,
            "--rebase-merges=no-rebase-cousins": rebase_merges is True,
            "--no-rebase-merges": rebase_merges is False,
            "--root": root,
        }
        args = (
            *(("-c", "rebase.updateRefs=false") if update_refs is False else ()),
            # So the todo list names each commit by its full id, which the editor matches.
            *(("-c", "core.abbrev=no") if stop_at else ()),
            "rebase",
            *(switch for switch, on in switches.items() if on),
            *(() if onto is None else (f"--onto={revision_arg(onto)}",)),
            "--end-of-options",
            *_rebase_names(upstream, branch),
        )
        if stop_at:
            editor = [Path(sys.executable).as_posix(), "-I", _SEQUENCE_EDITOR, *stop_at]
            # git runs it with sh, on every system, the todo list's path after these arguments.
            env = {**(env or {}), "GIT_SEQUENCE_EDITOR": " ".join(map(shlex.quote, editor))}
    before = None if update_refs is False else _branches(git)
    _write(
        git,
        args,
        inherit_output=inherit_output,
        stdout=stdout,
        env=env,
        timeout=timeout,
        can_conflict=True,
    )
    return _rebased(git, before, timeout)


def _rebase_names(upstream: Rev | None, branch: Rev) -> tuple[str, ...]:
    """What `rebase` gives git after its options: the upstream, unless git's own (see
    `rebase`), then the branch, unless the current one, which git rebases given none."""
    current = isinstance(branch, CurrentBranch)
    if upstream is None or (current and upstream == Upstream(CurrentBranch())):
        names: tuple[str, ...] = ()
    else:
        names = (revision_arg(upstream),)
    return names if current else (*names, revision_arg(branch))


def commit(
    git: Git,
    message: str | bytes | Message | None = None,
    *,
    all: bool = False,
    amend: bool | Amend = False,
    allow_empty: bool = False,
    no_verify: bool = False,
    quiet: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    author: Signature | None = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> str:
    """Commit the index with one `git commit`, with `message` (`--message`, cleaned up as git
    does, or a `Message` with its `cleanup`), never opening the editor. `all` stages every
    change to a tracked file first (`--all`; untracked files stay out). `amend` (True, or an
    `Amend`) replaces HEAD's commit (`--amend`), with `message`, or with `Amend(no_edit=True)`
    and no message, HEAD's (`--no-edit`). `allow_empty` commits even if nothing changed
    (`--allow-empty`), which otherwise fails. Hooks run (pre-commit, prepare-commit-msg,
    commit-msg, post-commit): one that refuses raises GitError, unless `no_verify` skips
    pre-commit and commit-msg (`--no-verify`). `quiet` has git print nothing (`--quiet`). See
    `merge` for `inherit_output`, `stdout` and what's raised. Raises ValueError without a
    message, unless `Amend(no_edit=True)`, with a message and that, and for one holding a NUL.
    `author` and `committer` are the commit's (see `merge`); amending, git's own `author` is
    the amended commit's, and a given one replaces it (`--reset-author`, which takes it from
    the environment the library sets). Returns the new commit's id: HEAD's afterwards (see
    `merge` for how it's read).

    A bytes message is given as it is, on stdin (`--file=-`): git labels it as
    i18n.commitEncoding says, taking bytes that aren't UTF-8 as Latin-1 where that's UTF-8
    (as `commit_tree` describes)."""
    env = _identities(author, committer)
    if amend is True:
        amend = Amend()
    no_edit = isinstance(amend, Amend) and amend.no_edit
    if (message is None) != no_edit:
        raise ValueError("commit takes a message, or amends with no_edit, keeping HEAD's")
    switches = {
        "--quiet": quiet,
        "--all": all,
        "--amend": isinstance(amend, Amend),
        # Else git keeps the amended commit's author, whatever the environment says.
        "--reset-author": isinstance(amend, Amend) and author is not None,
        "--allow-empty": allow_empty,
        "--no-verify": no_verify,
        "--no-edit": no_edit,
    }
    given: tuple[str, ...] = ()
    stdin = None
    if message is not None:
        given, stdin = message_args(message, stdin=False)
    args = ("commit", *(switch for switch, on in switches.items() if on), *given)
    _write(
        git,
        args,
        inherit_output=inherit_output,
        stdout=stdout,
        env=env,
        timeout=timeout,
        input=stdin,
    )
    return _after(git, "commit", timeout=timeout)[0]


@overload
def sequence(
    git: Git,
    operation: SequenceOperation,
    action: Literal["abort"],
    *,
    inherit_output: bool = False,
    stdout: Stdout = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None: ...
@overload
def sequence(
    git: Git,
    operation: Literal["merge"],
    action: GoingOn,
    *,
    edit: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    author: Signature | None = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> MergeResult: ...
@overload
def sequence(
    git: Git,
    operation: Literal["rebase"],
    action: GoingOn,
    *,
    edit: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    author: Signature | None = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> RebaseResult: ...
@overload
def sequence(
    git: Git,
    operation: Literal["cherry-pick", "revert", "am"],
    action: GoingOn,
    *,
    edit: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    author: Signature | None = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> list[str]: ...
@overload
def sequence(
    git: Git,
    operation: SequenceOperation,
    action: SequenceAction,
    *,
    edit: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    author: Signature | None = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> MergeResult | RebaseResult | list[str] | None: ...
def sequence(
    git: Git,
    operation: SequenceOperation,
    action: SequenceAction,
    *,
    edit: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    author: Signature | None = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> MergeResult | RebaseResult | list[str] | None:
    """Go on with, abort or skip past the stopped `operation`, with one `git <operation>
    --<action>`, through the operation's own function (`merge`, `cherry_pick`, `revert`,
    `rebase` or `am`, given `action`): "continue" commits what the user resolved (and goes on
    with the rest), "abort" puts back what the operation changed, and "skip" drops the commit
    it stopped at and goes on (not for a merge, which has no --skip). `continue_`, `abort` and
    `skip` are this with each action. Returns what the operation's function returns: going
    on, a merge's `MergeResult`, a rebase's `RebaseResult`, or the commits a cherry-pick,
    revert or am made; aborting, None.

    Going on, git keeps the message it prepared, opening no editor (GIT_EDITOR=":") unless
    `edit`, which needs `inherit_output` (ValueError without), as `merge`'s does, and which
    only a merge's and a revert's continue take. Going on can stop again: see `merge` for the
    ConflictError that raises, and for `inherit_output` and `stdout`. Raises ValueError for a
    merge's skip, and a plain GitError if there's nothing to go on with (e.g. no such operation
    in progress, or unmerged paths left).

    `committer` is each commit's that going on makes (see `merge`), and `author` too, for a
    merge's or a revert's (ValueError for another's, whose commits keep their author, and for
    an abort, which makes none)."""
    # Checked before the operation's function is chosen, as some take no author or edit.
    _check_action(operation, action, edit=edit, author=author, committer=committer)
    if action != "abort":
        return _go_on(
            git, operation, action, edit=edit, author=author, committer=committer,
            inherit_output=inherit_output, stdout=stdout, timeout=timeout,
        )  # fmt: skip
    aborting = {"merge": merge, "revert": revert, "cherry-pick": cherry_pick,
                "rebase": rebase, "am": am}[operation]  # fmt: skip
    return aborting(
        git, action="abort", inherit_output=inherit_output, stdout=stdout, timeout=timeout
    )


def _go_on(
    git: Git,
    operation: SequenceOperation,
    action: GoingOn,
    *,
    edit: bool,
    inherit_output: bool,
    stdout: Stdout,
    author: Signature | None,
    committer: Signature | None,
    timeout: Timeout,
) -> MergeResult | RebaseResult | list[str]:
    """`sequence` for "continue" and "skip", through the operation's function, once
    `_check_action` has checked them."""
    match operation:
        case "merge":
            assert action == "continue"  # git merge has no --skip
            return merge(
                git,
                action=action,
                edit=edit,
                author=author,
                committer=committer,
                inherit_output=inherit_output,
                stdout=stdout,
                timeout=timeout,
            )
        case "revert":
            return revert(
                git,
                action=action,
                edit=edit,
                author=author,
                committer=committer,
                inherit_output=inherit_output,
                stdout=stdout,
                timeout=timeout,
            )
        case "cherry-pick":
            return cherry_pick(
                git,
                action=action,
                committer=committer,
                inherit_output=inherit_output,
                stdout=stdout,
                timeout=timeout,
            )
        case "rebase":
            return rebase(
                git,
                action=action,
                committer=committer,
                inherit_output=inherit_output,
                stdout=stdout,
                timeout=timeout,
            )
        case "am":
            return am(
                git,
                action=action,
                committer=committer,
                inherit_output=inherit_output,
                stdout=stdout,
                timeout=timeout,
            )


@overload
def continue_(
    git: Git,
    operation: Literal["merge"],
    *,
    edit: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    author: Signature | None = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> MergeResult: ...
@overload
def continue_(
    git: Git,
    operation: Literal["rebase"],
    *,
    edit: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    author: Signature | None = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> RebaseResult: ...
@overload
def continue_(
    git: Git,
    operation: Literal["cherry-pick", "revert", "am"],
    *,
    edit: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    author: Signature | None = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> list[str]: ...
@overload
def continue_(
    git: Git,
    operation: SequenceOperation,
    *,
    edit: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    author: Signature | None = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> MergeResult | RebaseResult | list[str]: ...
def continue_(
    git: Git,
    operation: SequenceOperation,
    *,
    edit: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    author: Signature | None = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> MergeResult | RebaseResult | list[str]:
    """`sequence(git, operation, "continue", ...)`: commit what the user resolved and go on
    (`git <operation> --continue`), returning what the operation's function does. Named with
    a trailing underscore, `continue` being Python's."""
    return _go_on(
        git, operation, "continue", edit=edit, author=author, committer=committer,
        inherit_output=inherit_output, stdout=stdout, timeout=timeout,
    )  # fmt: skip


def abort(
    git: Git,
    operation: SequenceOperation,
    *,
    inherit_output: bool = False,
    stdout: Stdout = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None:
    """`sequence(git, operation, "abort", ...)`: put back what the stopped operation changed
    (`git <operation> --abort`)."""
    sequence(
        git, operation, "abort", inherit_output=inherit_output, stdout=stdout, timeout=timeout,
    )  # fmt: skip


@overload
def skip(
    git: Git,
    operation: Literal["rebase"],
    *,
    inherit_output: bool = False,
    stdout: Stdout = None,
    author: Signature | None = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> RebaseResult: ...
@overload
def skip(
    git: Git,
    operation: Literal["cherry-pick", "revert", "am"],
    *,
    inherit_output: bool = False,
    stdout: Stdout = None,
    author: Signature | None = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> list[str]: ...
@overload
def skip(
    git: Git,
    operation: Literal["cherry-pick", "revert", "rebase", "am"],
    *,
    inherit_output: bool = False,
    stdout: Stdout = None,
    author: Signature | None = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> RebaseResult | list[str]: ...
def skip(
    git: Git,
    operation: Literal["cherry-pick", "revert", "rebase", "am"],
    *,
    inherit_output: bool = False,
    stdout: Stdout = None,
    author: Signature | None = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> RebaseResult | list[str]:
    """`sequence(git, operation, "skip", ...)`: drop the commit the stopped operation stopped
    at and go on with the rest (`git <operation> --skip`), returning what the operation's
    function does."""
    found = _go_on(
        git, operation, "skip", edit=False, author=author, committer=committer,
        inherit_output=inherit_output, stdout=stdout, timeout=timeout,
    )  # fmt: skip
    assert not isinstance(found, MergeResult)  # what a merge's continue gives: it has no skip
    return found


@overload
def am(
    git: Git,
    *,
    action: Literal["abort"],
    inherit_output: bool = False,
    stdout: Stdout = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None: ...
@overload
def am(
    git: Git,
    mailbox: bytes | None = None,
    *,
    action: GoingOn | None = None,
    inherit_output: bool = False,
    stdout: Stdout = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> list[str]: ...
def am(
    git: Git,
    mailbox: bytes | None = None,
    *,
    action: SequenceAction | None = None,
    inherit_output: bool = False,
    stdout: Stdout = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> list[str] | None:
    """Apply each patch in `mailbox` (as `git format-patch` writes them, e.g. `format_patch`'s)
    as a commit on HEAD, with one `git am`, which reads it from stdin. The applypatch-msg,
    pre-applypatch and post-applypatch hooks run. A patch that doesn't apply stops it, raising
    GitError, with the am in progress (see `in_progress`). With `action`, go on with
    ("continue"), abort or skip a stopped am instead (see `sequence`), taking no mailbox. See
    `merge` for `inherit_output` and `stdout`, and `committer`, each commit's; each takes its
    author from its patch. Returns the commits it made, oldest first, read as `cherry_pick`'s
    are when going on (`HEAD~0` to `HEAD~7` at first: the patches aren't counted), or None
    for an abort."""
    _refuse_with_action(action, mailbox=mailbox is not None)
    env = _identities(None, committer)
    if action is not None:
        args, env = _action("am", action, edit=False, inherit_output=inherit_output,
                            author=None, committer=committer)  # fmt: skip
        return _pick(git, args, None, action, inherit_output, stdout, env, timeout)
    if mailbox is None:
        raise ValueError("am needs a mailbox, or an action")
    before = _head(git, timeout)
    _write(git, ("am",), inherit_output=inherit_output, stdout=stdout, env=env,
           timeout=timeout, input=mailbox)  # fmt: skip
    return _new_commits(git, before, None, timeout)


def restore(
    git: Git,
    paths: Sequence[str],
    *,
    source: Rev | None = None,
    staged: bool = False,
    worktree: bool | None = None,
    side: Literal["ours", "theirs"] | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None:
    """Restore files with one `git restore` for all `paths` (each from the top of the worktree,
    exactly, not a pattern; none starts no process): in the worktree (`worktree`) and/or the
    index (`staged`), from `source`: a revision (`Head()` for HEAD's commit, where git
    restores the index from given none), or None, the index, which only the worktree is
    restored from (ValueError with `staged`). `worktree` None, as git: the worktree unless
    `staged`, so `staged` alone leaves the worktree as it is. For an unmerged path, `side`
    takes that side, "ours" or "theirs" (`--ours`, `--theirs`). Raises ValueError for another
    side, or neither staged nor worktree; GitError for what git refuses (e.g. a path it
    doesn't know). Moves no ref, so it returns nothing."""
    if side not in (None, "ours", "theirs"):
        raise ValueError(f"restore's side is ours or theirs, not {side!r}")
    if worktree is None:
        worktree = not staged
    if not (staged or worktree):
        raise ValueError("restore restores the index (staged), the worktree, or both")
    if staged and source is None:
        raise ValueError("restore restores the index (staged) from a source: Head() for HEAD's")
    if not paths:
        return
    check_on_branch(git, source, timeout=timeout)
    switches = {
        "--staged": staged,
        "--worktree": worktree and staged,  # git's default alone; both need saying
        "--ours": side == "ours",
        "--theirs": side == "theirs",
    }
    args = (
        "restore",
        *(switch for switch, on in switches.items() if on),
        *(() if source is None else (f"--source={revision_arg(source)}",)),
        "--pathspec-from-file=-",
        "--pathspec-file-nul",
    )
    specs = b"".join(b":(top,literal)" + encode(path) + b"\0" for path in paths)
    _write(git, args, inherit_output=False, stdout=None, timeout=timeout, input=specs)


def pull(
    git: Git,
    remote: str | Upstream,
    branches: Sequence[str] = (),
    *,
    rebase: bool | None = None,
    ff: Literal["only", "no"] | None = None,
    quiet: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    author: Signature | None = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> MergeResult:
    """Fetch and integrate into the current branch, with one `git pull`: `remote` (a remote's
    name or URL) and `branches`, the remote's branches to integrate (at least one), or
    `Upstream(CurrentBranch())` and no branches, the current branch's upstream as its config
    says (`git pull` given neither; DetachedHeadError, before git runs, if HEAD is detached).
    ValueError otherwise: git would take the current branch's config for what isn't given,
    and another branch's upstream has no form in git pull. It integrates by rebasing (`rebase`
    True, `--rebase`), merging (False, `--no-rebase`), or as pull.rebase says (None); `ff` as
    `merge`'s. A merge or rebase that stops raises ConflictError, as `merge` and `rebase` do;
    see `merge` for `inherit_output` and `stdout`. Raises GitError if git fails (e.g. a
    RemoteError, or no upstream to pull).

    `committer` is each commit's that pulling makes (see `merge`), and `author` a merge
    commit's (a rebase's commits keep their author: ValueError with `rebase` True; with None,
    it's used only if git merges).

    Returns a `MergeResult`: HEAD's commit afterwards, and the `MergeKind`: UP_TO_DATE where
    HEAD didn't move, FAST_FORWARD where it moved to the commit pulled (FETCH_HEAD's first,
    which git merges, peeled to its commit) and has HEAD before, MERGE where HEAD's first
    parent is HEAD before (a merge commit), and REBASE otherwise (whether git rebased because
    `rebase` said so or pull.rebase did; also where a rebase dropped every local commit, as
    each was upstream's already, leaving HEAD at the commit pulled). Read as `merge` reads:
    HEAD before git runs (in-process where libgit2 answers), and whether HEAD has it where
    HEAD is the commit pulled (`merge_base`'s `is_ancestor`, in-process too). But as only
    git reads FETCH_HEAD, HEAD, FETCH_HEAD and HEAD's first parent after take one `git
    cat-file --batch-check` whatever the backend, as part of the pull (so Backend.LIBGIT2
    doesn't refuse them): one process more than the other writes."""
    branches = list(branches)  # read once, here: checked, then given to git
    if isinstance(remote, Upstream):
        if remote != Upstream(CurrentBranch()) or branches:
            raise ValueError(
                "pull takes the current branch's upstream (Upstream(CurrentBranch())) and no"
                f" branches, or a remote and branches: not {remote!r}, {branches!r}"
            )
        check_on_branch(git, remote, timeout=timeout)
    elif not branches:
        raise ValueError(
            f"pull from {remote!r} takes the branches to integrate (Upstream(CurrentBranch())"
            " for the current branch's upstream)"
        )
    if author is not None and rebase is True:
        raise ValueError("a rebase's commits keep their author: give no author")
    env = _identities(author, committer)
    switches = {
        "--quiet": quiet,
        "--rebase": rebase is True,
        "--no-rebase": rebase is False,
        "--ff-only": ff == "only",
        "--no-ff": ff == "no",
        "--no-edit": True,
    }
    args = (
        "pull",
        *(switch for switch, on in switches.items() if on),
        *(() if isinstance(remote, Upstream) else ("--end-of-options", remote, *branches)),
    )
    before = _head(git, timeout)
    _write(
        git, args, inherit_output=inherit_output, stdout=stdout, env=env, timeout=timeout,
        can_conflict=True,
    )  # fmt: skip
    pulled_commit = Peel("FETCH_HEAD", "commit")  # an annotated tag's commit, as for merge
    names = [revision_arg(name) for name in ("HEAD", pulled_commit, Parent("HEAD"))]
    head, pulled, parent = resolve_with_git(git, names, timeout)
    if head is None:
        raise GitError(("rev-parse", "HEAD"), None, "HEAD names no commit after git pull")
    kind = _kind(before, head, pulled)
    if kind is MergeKind.MERGE and parent != before:
        kind = MergeKind.REBASE
    elif (
        kind is MergeKind.FAST_FORWARD
        and before is not None
        and not merge_base(git, is_ancestor=IsAncestor(before, head), timeout=timeout)
    ):
        # A rebase that dropped every local commit (each already upstream): HEAD is the
        # commit pulled, but what HEAD was isn't in it.
        kind = MergeKind.REBASE
    return MergeResult(head, kind)
