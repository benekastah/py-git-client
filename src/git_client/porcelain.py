"""git's porcelain writes (switch, reset, merge, cherry-pick, revert, rebase, commit), typed: each
starts one git, its hooks running, and raises what stopped or failed it."""

import re
import shlex
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Literal

from git_client.branches import CreateBranch, track_options
from git_client.client import (
    CLIENT_TIMEOUT,
    Arg,
    EnvValue,
    Git,
    Timeout,
    decode,
    encode,
    error_from,
    git_process,
)
from git_client.errors import ConflictError, GitError
from git_client.history import Signature
from git_client.objects import identity_variables
from git_client.revisions import Rev, revision_arg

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


@dataclass(frozen=True)
class CommandOutput:
    """What a write printed, as text (see `decode`): each None with `inherit_output`, which
    left git's output to the tool's own streams."""

    stdout: str | None
    stderr: str | None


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
) -> CommandOutput:
    """Run a write through the client's `_process`, so FakeGit and `git_calls` see it, with
    `env` added to git's environment and `input` on git's stdin, if given."""
    if not inherit_output:
        if stdout is not None:
            raise ValueError("stdout is where an inherited output goes: give inherit_output")
        result = git_process(git, *args, capture_output=True, input=input, env=env, timeout=timeout)
        if result.returncode:
            raise error_from(args, result)
        return CommandOutput(decode(result.stdout), decode(result.stderr))
    result = git_process(git, *args, input=input, stdout=stdout, env=env, timeout=timeout)
    if not result.returncode:
        return CommandOutput(None, None)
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
    that as an option, even after `--end-of-options`, in reset, cherry-pick and revert)."""
    if not commits:
        raise ValueError(f"{command} was given no commits")
    return [revision_arg(commit) for commit in commits]


def switch(
    git: Git,
    target: Rev | None = None,
    *,
    create: str | CreateBranch | None = None,
    orphan: str | None = None,
    detach: bool = False,
    force: bool = False,
    quiet: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> CommandOutput:
    """Switch with one `git switch`, given exactly one of these (else ValueError): `target`,
    the branch to switch to, or with `detach`, the commit to check out, HEAD detached
    (`--detach`); `create`, a new branch (a name, or a `CreateBranch`: `--create`, `--force-create`
    with its `force`) to create and switch to; or `orphan`, a new branch with no commits yet to
    switch to, its worktree and index emptied of tracked files (`--orphan`). `detach` takes
    only a `target`. `force` throws away changes and untracked files in the way
    (`--discard-changes`); without, git refuses to lose them, or to overwrite an untracked
    file. `quiet` has git print nothing (`--quiet`). See `merge` for `inherit_output`,
    `stdout` and what's raised. The post-checkout hook runs.

    A `target` (a `Rev`) reaches git as it is, which decides what it means: one that names no
    branch but a remote's (e.g. `origin/feat` for "feat") has git create that branch tracking
    it (`checkout.guess`, true by default); `PreviousBranch()` is the branch switched from."""
    if sum(mode is not None for mode in (target, create, orphan)) != 1:
        raise ValueError("switch takes exactly one of a target, create and orphan")
    if detach and target is None:
        raise ValueError("switch detaches only at a target")
    switches = {"--quiet": quiet, "--detach": detach, "--discard-changes": force}
    if create is not None:
        new = CreateBranch(create) if isinstance(create, str) else create
        option = "--force-create" if new.force else "--create"
        names = (
            *track_options(new.track),
            f"{option}={new.name}",
            "--end-of-options",
            *(() if new.start_point is None else (revision_arg(new.start_point),)),
        )
    elif orphan is not None:
        names = (f"--orphan={orphan}", "--end-of-options")
    else:
        assert target is not None
        names = ("--end-of-options", revision_arg(target))
    args = ("switch", *(switch for switch, on in switches.items() if on), *names)
    return _write(git, args, inherit_output=inherit_output, stdout=stdout, timeout=timeout)


def reset(
    git: Git,
    commit: Rev | None = None,
    *,
    mode: Literal["soft", "mixed", "hard", "keep", "merge"] = "mixed",
    quiet: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> CommandOutput:
    """Point the current branch (or a detached HEAD) at `commit` (HEAD if None) with one `git
    reset --<mode>`: `soft` leaves the index and worktree alone, `mixed` resets the index,
    `hard` both, throwing away changes; `keep` resets both but refuses (raising GitError,
    changing nothing) to lose a change, and `merge` keeps changes that aren't staged.
    `quiet` has git print nothing (`--quiet`). See `merge` for `inherit_output`, `stdout` and
    what's raised. Raises ValueError for a str commit that isn't only a name (see `Rev`)."""
    args = (
        "reset",
        f"--{mode}",
        *(("--quiet",) if quiet else ()),
        *(() if commit is None else (*_commits("reset", (commit,)), "--")),
    )
    return _write(git, args, inherit_output=inherit_output, stdout=stdout, timeout=timeout)


type SequenceOperation = Literal["merge", "cherry-pick", "revert", "rebase", "am"]
"""An operation that can stop part-way for the user, for `sequence` to go on with or undo."""

type SequenceAction = Literal["continue", "abort", "skip"]
"""What `sequence` does with a stopped operation: git's `--continue`, `--abort` or `--skip`."""


def _act(
    git: Git,
    operation: SequenceOperation,
    action: SequenceAction,
    *,
    edit: bool,
    inherit_output: bool,
    stdout: Stdout,
    identities: dict[str, str] | None,
    timeout: Timeout,
) -> CommandOutput:
    """`git <operation> --<action>`, for a general function given `action` (see `sequence`),
    with `identities` (`_identities`'), for the commits it makes."""
    if action == "skip" and operation == "merge":
        raise ValueError("git merge has no --skip")
    if action != "continue" and edit:
        raise ValueError(f"edit opens the editor for a commit, which --{action} doesn't make")
    if action == "abort" and identities:
        raise ValueError("--abort makes no commit: give no author or committer")
    _refuse_edit(edit, inherit_output)
    no_editor = action == "continue" and not edit
    return _write(
        git,
        (operation, f"--{action}"),
        inherit_output=inherit_output,
        stdout=stdout,
        env={**(identities or {}), "GIT_EDITOR": ":"} if no_editor else identities,
        timeout=timeout,
        can_conflict=action != "abort",
    )


def _refuse_with_action(action: SequenceAction | None, **given: object) -> None:
    """Refuse an operation's own arguments beside `action`, which takes none of them."""
    if action is not None and (named := [name for name, value in given.items() if value]):
        raise ValueError(f"--{action} takes none of {', '.join(named)}")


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
) -> CommandOutput:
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

    Returns what git printed, captured; or, with `inherit_output`, nothing, git's input and
    output being the tool's (its stdout going to `stdout` if given), as `git_passthrough`
    gives them, for git to show its progress and ask the user (e.g. in the editor). Without
    it, git reads nothing (an editor gets no terminal), and giving `stdout` raises ValueError.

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
    "continue" makes."""
    _refuse_with_action(
        action, commit=commit, ff=ff, message=message, no_commit=no_commit, quiet=quiet
    )
    env = _identities(author, committer)
    if action is not None:
        return _act(git, "merge", action, edit=edit, inherit_output=inherit_output,
                    stdout=stdout, identities=env, timeout=timeout)  # fmt: skip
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
    return _write(
        git,
        args,
        inherit_output=inherit_output,
        stdout=stdout,
        env=env,
        timeout=timeout,
        can_conflict=True,
    )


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
) -> CommandOutput:
    """Apply each commit onto HEAD, in order, with one `git cherry-pick`. `ff` fast-forwards
    to a commit whose parent is HEAD rather than make a new one (`--ff`); `record_origin`
    adds "(cherry picked from commit <id>)" to each message (`-x`); `allow_empty` keeps a
    commit that was empty (`--allow-empty`), which otherwise stops the cherry-pick, as one
    whose change HEAD already has does even with it: EmptyCherryPickError (with captured
    output), the cherry-pick left to `skip` or `abort`. A conflict stops it, the rest left
    for `skip`, `abort`, or the user (`git cherry-pick --continue`): see `merge` for that, and
    for `inherit_output`, `stdout` and what's raised. Raises ValueError without a commit, and for
    a str that isn't only a name (see `Rev`): each commit is one, not a range. `committer`
    is each new commit's (see `merge`); each keeps its author.

    With `action`, go on with ("continue"), abort or skip a stopped cherry-pick instead (see
    `sequence`), taking no commits."""
    _refuse_with_action(
        action, commits=commits, ff=ff, record_origin=record_origin, allow_empty=allow_empty
    )
    env = _identities(None, committer)
    if action is not None:
        return _act(git, "cherry-pick", action, edit=False, inherit_output=inherit_output,
                    stdout=stdout, identities=env, timeout=timeout)  # fmt: skip
    named = _commits("cherry_pick", commits)
    switches = {"--ff": ff, "-x": record_origin, "--allow-empty": allow_empty}
    args = ("cherry-pick", *(switch for switch, on in switches.items() if on), *named)
    return _write(
        git,
        args,
        inherit_output=inherit_output,
        stdout=stdout,
        env=env,
        timeout=timeout,
        can_conflict=True,
    )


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
) -> CommandOutput:
    """Commit the reverse of each commit, in order, with one `git revert`, each with git's
    message ("Revert ..."), which `edit` opens the editor on (`--edit`, which needs
    `inherit_output`, as `merge`'s does; without, never: `--no-edit`). A conflict stops it, as
    for `cherry_pick`; see `merge` for that, and for `inherit_output`, `stdout` and what's
    raised. Raises ValueError without a commit, and for a str that isn't only a name (see
    `Rev`). `author` and `committer` are each reverting commit's (see `merge`).

    With `action`, go on with ("continue"), abort or skip a stopped revert instead (see
    `sequence`), taking no commits; `edit` then opens the editor on the commit "continue"
    makes."""
    _refuse_with_action(action, commits=commits)
    env = _identities(author, committer)
    if action is not None:
        return _act(git, "revert", action, edit=edit, inherit_output=inherit_output,
                    stdout=stdout, identities=env, timeout=timeout)  # fmt: skip
    named = _commits("revert", commits)
    _refuse_edit(edit, inherit_output)
    args = ("revert", "--edit" if edit else "--no-edit", *named)
    return _write(
        git,
        args,
        inherit_output=inherit_output,
        stdout=stdout,
        env=env,
        timeout=timeout,
        can_conflict=True,
    )


def rebase(
    git: Git,
    upstream: Rev | None = None,
    branch: Rev | None = None,
    *,
    action: SequenceAction | None = None,
    root: bool = False,
    onto: Rev | None = None,
    update_refs: bool | None = None,
    stop_at: Sequence[str] = (),
    apply: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> CommandOutput:
    """Replay the commits of `branch` (switched to first; HEAD if None) that `upstream` lacks
    onto `onto` (`--onto`; `upstream` if None) with one `git rebase`; with `upstream` None,
    the branch's upstream, as git takes it; with `root`, every commit, from the root
    (`--root`, with no `upstream`). `update_refs` True also moves the branches that
    point into what's replayed (`--update-refs`, git 2.38: older git refuses it, raising
    GitError), False never does (`-c rebase.updateRefs=false`, which older git, which never
    does, ignores), and None does as `rebase.updateRefs` says.

    `stop_at`, full commit ids, makes it an interactive rebase (`--interactive
    --no-autosquash`) whose sequence editor (the library's, as `GIT_SEQUENCE_EDITOR`) marks
    each of those commits "edit": it returns once git stops at the first, the rebase left for
    the user to change it and `git rebase --continue`. A commit that isn't replayed makes git
    stop the rebase before it starts, raising GitError. Raises ValueError for a stop that
    isn't a full id. git runs with `-c core.abbrev=no`, so the todo list gives each commit's
    full id, which the editor matches exactly; git passes that setting on to what it runs
    (hooks), whose own git commands then print full ids too.

    A conflict stops the rebase, the rest left for the user: see `merge` for the ConflictError
    that raises, and for `inherit_output`, `stdout` and what else is raised. With
    `inherit_output`, a rebase refused because the index already has unmerged paths (exit
    status 1 too) raises ConflictError as well, and a conflict `rerere.autoUpdate` resolved
    and staged (the rebase still stops, leaving no unmerged path) a plain GitError, where
    captured output raises ConflictError. Hooks run: pre-rebase (whose refusal raises
    GitError), post-checkout, post-commit, post-rewrite. `apply` uses git's
    apply backend (`--apply`) rather than its merge backend. `committer` is each replayed
    commit's (see `merge`); each keeps its author.

    With `action`, go on with ("continue"), abort or skip a stopped rebase instead (see
    `sequence`), taking none of the arguments above."""
    _refuse_with_action(
        action, upstream=upstream, branch=branch, root=root, onto=onto,
        update_refs=update_refs is not None, stop_at=stop_at, apply=apply,
    )  # fmt: skip
    env = _identities(None, committer)
    if action is not None:
        return _act(git, "rebase", action, edit=False, inherit_output=inherit_output,
                    stdout=stdout, identities=env, timeout=timeout)  # fmt: skip
    if root and upstream is not None:
        raise ValueError("a rebase from the root takes no upstream")
    for commit in stop_at:
        if not _FULL_ID.fullmatch(commit):
            raise ValueError(f"stop_at takes full commit ids, not {commit!r}")
    switches = {
        "--apply": apply,
        "--interactive": bool(stop_at),
        "--no-autosquash": bool(stop_at),
        "--update-refs": update_refs is True,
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
        *(() if upstream is None else (revision_arg(upstream),)),
        *(() if branch is None else (revision_arg(branch),)),
    )
    if stop_at:
        editor = [Path(sys.executable).as_posix(), "-I", _SEQUENCE_EDITOR, *stop_at]
        # git runs it with sh, on every system, the todo list's path after these arguments.
        env = {**(env or {}), "GIT_SEQUENCE_EDITOR": " ".join(map(shlex.quote, editor))}
    return _write(
        git,
        args,
        inherit_output=inherit_output,
        stdout=stdout,
        env=env,
        timeout=timeout,
        can_conflict=True,
    )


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
) -> CommandOutput:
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
    the amended commit's.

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
        "--allow-empty": allow_empty,
        "--no-verify": no_verify,
        "--no-edit": no_edit,
    }
    given: tuple[str, ...] = ()
    stdin = None
    if message is not None:
        given, stdin = message_args(message, stdin=False)
    args = ("commit", *(switch for switch, on in switches.items() if on), *given)
    return _write(
        git,
        args,
        inherit_output=inherit_output,
        stdout=stdout,
        env=env,
        timeout=timeout,
        input=stdin,
    )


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
) -> CommandOutput:
    """Go on with, abort or skip past the stopped `operation`, with one `git <operation>
    --<action>`, through the operation's own function (`merge`, `cherry_pick`, `revert`,
    `rebase` or `am`, given `action`): "continue" commits what the user resolved (and goes on
    with the rest), "abort" puts back what the operation changed, and "skip" drops the commit
    it stopped at and goes on (not for a merge, which has no --skip). `continue_`, `abort` and
    `skip` are this with each action.

    Going on, git keeps the message it prepared, opening no editor (GIT_EDITOR=":") unless
    `edit`, which needs `inherit_output` (ValueError without), as `merge`'s does, and which
    only a merge's and a revert's continue take. Going on can stop again: see `merge` for the
    ConflictError that raises, and for `inherit_output` and `stdout`. Raises ValueError for a
    merge's skip, and a plain GitError if there's nothing to go on with (e.g. no such operation
    in progress, or unmerged paths left).

    `committer` is each commit's that going on makes (see `merge`), and `author` too, for a
    merge's or a revert's (ValueError for another's, whose commits keep their author, and for
    an abort, which makes none)."""
    if edit and operation not in ("merge", "revert"):
        raise ValueError(f"edit isn't for continuing a {operation}")
    if author is not None and operation not in ("merge", "revert"):
        raise ValueError(f"a {operation}'s commits keep their author: give no author")
    match operation:
        case "merge":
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
) -> CommandOutput:
    """`sequence(git, operation, "continue", ...)`: commit what the user resolved and go on
    (`git <operation> --continue`). Named with a trailing underscore, `continue` being
    Python's."""
    return sequence(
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
) -> CommandOutput:
    """`sequence(git, operation, "abort", ...)`: put back what the stopped operation changed
    (`git <operation> --abort`)."""
    return sequence(
        git, operation, "abort", inherit_output=inherit_output, stdout=stdout, timeout=timeout,
    )  # fmt: skip


def skip(
    git: Git,
    operation: Literal["cherry-pick", "revert", "rebase", "am"],
    *,
    inherit_output: bool = False,
    stdout: Stdout = None,
    author: Signature | None = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> CommandOutput:
    """`sequence(git, operation, "skip", ...)`: drop the commit the stopped operation stopped
    at and go on with the rest (`git <operation> --skip`)."""
    return sequence(
        git, operation, "skip", author=author, committer=committer,
        inherit_output=inherit_output, stdout=stdout, timeout=timeout,
    )  # fmt: skip


def am(
    git: Git,
    mailbox: bytes | None = None,
    *,
    action: SequenceAction | None = None,
    inherit_output: bool = False,
    stdout: Stdout = None,
    committer: Signature | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> CommandOutput:
    """Apply each patch in `mailbox` (as `git format-patch` writes them, e.g. `format_patch`'s)
    as a commit on HEAD, with one `git am`, which reads it from stdin. The applypatch-msg,
    pre-applypatch and post-applypatch hooks run. A patch that doesn't apply stops it, raising
    GitError, with the am in progress (see `in_progress`). With `action`, go on with
    ("continue"), abort or skip a stopped am instead (see `sequence`), taking no mailbox. See
    `merge` for `inherit_output` and `stdout`, and `committer`, each commit's; each takes its
    author from its patch."""
    _refuse_with_action(action, mailbox=mailbox is not None)
    env = _identities(None, committer)
    if action is not None:
        return _act(git, "am", action, edit=False, inherit_output=inherit_output,
                    stdout=stdout, identities=env, timeout=timeout)  # fmt: skip
    if mailbox is None:
        raise ValueError("am needs a mailbox, or an action")
    return _write(git, ("am",), inherit_output=inherit_output, stdout=stdout, env=env,
                  timeout=timeout, input=mailbox)  # fmt: skip


def restore(
    git: Git,
    paths: Sequence[str],
    *,
    source: Rev | None = None,
    staged: bool = False,
    worktree: bool | None = None,
    side: Literal["ours", "theirs"] | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> CommandOutput:
    """Restore files with one `git restore` for all `paths` (each from the top of the worktree,
    exactly, not a pattern; none starts no process): in the worktree (`worktree`) and/or the
    index (`staged`), from `source` (a revision; else the index for the worktree, HEAD for the
    index). `worktree` None, as git: the worktree unless `staged`, so `staged` alone leaves
    the worktree as it is. For an unmerged path, `side` takes that side, "ours" or "theirs"
    (`--ours`, `--theirs`). Raises ValueError for another side, or neither staged nor
    worktree; GitError for what git refuses (e.g. a path it doesn't know)."""
    if side not in (None, "ours", "theirs"):
        raise ValueError(f"restore's side is ours or theirs, not {side!r}")
    if worktree is None:
        worktree = not staged
    if not (staged or worktree):
        raise ValueError("restore restores the index (staged), the worktree, or both")
    if not paths:
        return CommandOutput("", "")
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
    return _write(git, args, inherit_output=False, stdout=None, timeout=timeout, input=specs)


def pull(
    git: Git,
    remote: str | None = None,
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
) -> CommandOutput:
    """Fetch from `remote` (the branch's upstream remote if None) and integrate `branches` (its
    upstream if none) into the current branch, with one `git pull`: by rebasing (`rebase`
    True, `--rebase`), merging (False, `--no-rebase`), or as pull.rebase says (None); `ff` as
    `merge`'s. A merge or rebase that stops raises ConflictError, as `merge` and `rebase` do;
    see `merge` for `inherit_output` and `stdout`. Raises GitError if git fails (e.g. a
    RemoteError, or no upstream to pull).

    `committer` is each commit's that pulling makes (see `merge`), and `author` a merge
    commit's (a rebase's commits keep their author: ValueError with `rebase` True; with None,
    it's used only if git merges)."""
    if branches and remote is None:
        raise ValueError("pull takes branches only from a remote it's given")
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
        *(() if remote is None else ("--end-of-options", remote, *branches)),
    )
    return _write(
        git, args, inherit_output=inherit_output, stdout=stdout, env=env, timeout=timeout,
        can_conflict=True,
    )  # fmt: skip
