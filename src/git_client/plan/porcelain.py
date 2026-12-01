"""Nodes for git's porcelain writes (switch, reset, merge, cherry-pick, revert, rebase, commit)
and its worktree commands (worktree add, remove and list), and the reads of a worktree (its
status, and what operation is stopped in it).

Each write is a group of its own: git makes one a process, and they run hooks. Each declares
what git touches for it: the worktree (WORKTREE: its files, index and stopped operation), HEAD
and the refs it may move, the objects it adds, and what it reads (config, and the other
worktrees, WORKTREES, where git refuses a branch checked out in one). So a read runs before
one only where it reads none of that, and nothing else moves past one.

A node runs in the plan's client's worktree, or with `git=`, another's (a client of a linked
worktree, say): such a node declares nothing (see Node.reads), so it runs alone, in program
order, as the plan's resources are of its client's worktree, whose HEAD isn't the other's.

A write git stops part-way (a conflict, or an empty commit, in a rebase, cherry-pick, revert
or merge, or going on with one: Sequence) fails with OperationStopped, which holds the
operation (`stopped`, a StoppedRebase, ...) to go on with or abort, and git's error. Any
other failure is git's error alone (see WorktreeWrite._stop_after).

The writes whose typed functions take `inherit_output` (Switch, Reset, Merge, CherryPick,
Revert, Rebase, Commit and Sequence) take it too: git's output, and its input for prompts, are
then the tool's as it runs (normally without `--quiet`), and the node runs as Node.inherit_output says. Its
result is the same, read from the repository; its failure is the typed function's then: a
conflict still fails it with OperationStopped (from git's exit status and the unmerged paths),
but an empty commit is a plain GitError, git's message having gone to the terminal."""

from collections import abc
from collections.abc import Hashable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Literal, Self, cast, override

from git_client.bisect import Bisect
from git_client.branches import CreateBranch, new_branch
from git_client.client import Backend, Git, check_sequence
from git_client.errors import ConflictError, EmptyCherryPickError, GitError
from git_client.history import Signature
from git_client.plan import cost as plan_cost
from git_client.plan.head import ReadHead
from git_client.plan.history import IN_PROCESS_READS, history_reads
from git_client.plan.nodes import (
    Effect,
    Node,
    described,
    lift,
    resolved,
    says_something,
    shown,
)
from git_client.plan.resources import (
    CONFIG,
    OBJECTS,
    WORKTREE,
    WORKTREES,
    LocalRef,
    RefPattern,
    Resource,
)
from git_client.porcelain import (
    Amend,
    MergeResult,
    Message,
    RebaseResult,
    SequenceAction,
    SequenceOperation,
    cherry_pick,
    commit,
    merge,
    rebase,
    refuse_current_branch_target,
    reset,
    revert,
    sequence,
    switch,
)
from git_client.revisions import CurrentBranch, Head, Rev, Upstream, refuse_none_for_head
from git_client.stopped import (
    StoppedAm,
    StoppedCherryPick,
    StoppedMerge,
    StoppedRebase,
    StoppedRevert,
)
from git_client.worktree import InProgress as _Operation
from git_client.worktree import RepositoryState as _State
from git_client.worktree import Status as _StatusResult
from git_client.worktree import Worktree as _WorktreeRecord
from git_client.worktree import (
    am_in_progress,
    bisect_in_progress,
    cherry_pick_in_progress,
    in_progress,
    merge_in_progress,
    rebase_in_progress,
    repository_state,
    revert_in_progress,
    status,
    worktree_add,
    worktree_list,
    worktree_remove,
)

if TYPE_CHECKING:
    import os

    from git_client.plan.running import Plan
    from git_client.porcelain import Stdout

# Every ref, HEAD and the pseudo-refs (ORIG_HEAD, MERGE_HEAD, CHERRY_PICK_HEAD, ...): what a
# write that moves HEAD's branch (which may be any ref), or one it can't name before it runs,
# writes.
_EVERY_REF = RefPattern("")
_BRANCHES = RefPattern("refs/heads/")

type Stopped = (
    StoppedRebase[Git]
    | StoppedCherryPick[Git]
    | StoppedRevert[Git]
    | StoppedMerge[Git]
    | StoppedAm[Git]
)
"""An operation git stopped part-way in a worktree."""


class OperationStopped(Exception):  # noqa: N818: it names what happened, as git's errors do
    """A write's operation that git stopped part-way (a conflict, or an empty commit: a
    ConflictError or EmptyCherryPickError, the operation left in progress), as the node's
    failure: `stopped` is the operation, holding the node's client, to go on with
    (`continue_`) or abort; `error` is git's, also the exception's cause. The plan halts, as
    at any failure. A retry runs the node again: abort the operation first, or, having gone on
    with it, make a new plan of what's left."""

    def __init__(self, stopped: Stopped, error: GitError) -> None:
        super().__init__(f"git stopped {type(stopped).__name__}: {error}")
        self.stopped = stopped
        self.error = error
        self.__cause__ = error


class InWorktree[T](Node[T]):
    """A node run in a worktree: the plan's client's, or `git`'s if given and not that client.
    In another worktree it declares nothing (None: it runs alone, in program order); in the
    plan's, what `_reads_here` and `_writes_here` say."""

    git: Git | None = None

    def client(self, plan: Plan) -> Git:
        """The client the node runs with."""
        return plan.git if self.git is None else self.git

    def elsewhere(self, plan: Plan) -> bool:
        """Whether the node runs with a client other than the plan's."""
        return self.git is not None and self.git is not plan.git

    @override
    def reads(self, plan: Plan) -> Iterable[Resource] | None:
        return None if self.elsewhere(plan) else self._reads_here(plan)

    @override
    def writes(self, plan: Plan) -> Iterable[Resource] | None:
        return None if self.elsewhere(plan) else self._writes_here(plan)

    def _reads_here(self, plan: Plan) -> Iterable[Resource] | None:
        raise NotImplementedError

    def _writes_here(self, plan: Plan) -> Iterable[Resource]:
        return ()


class WorktreeWrite[T](InWorktree[T], Effect[T]):
    """A write of the porcelain or of worktrees: one typed function, a group of its own, which
    runs hooks. Its weight is its git's, and the reads around it (`reads_around`: the typed
    function's own, of what it did), a git each under Backend.GIT, in-process otherwise."""

    runs_hooks = True
    reads_around: ClassVar[int] = 1

    def __init__(self, git: Git | None, after: Iterable[Node[object]]) -> None:
        super().__init__(after)
        self.git = git

    @override
    @classmethod
    def group_cost(cls, nodes: abc.Sequence[Node[object]], plan: Plan) -> float:
        by_git = plan.git.backend is Backend.GIT
        starts = 1 + (cls.reads_around if by_git else 0)
        reads = 0 if by_git else IN_PROCESS_READS * cls.reads_around
        each = plan_cost.process_start() * starts + plan_cost.disk_io() * reads
        return (each + plan_cost.node_base_cost) * len(nodes)

    def _run(self, git: Git) -> T:
        """Run the typed function with `git`."""
        raise NotImplementedError

    def _stopped(self, git: Git) -> Stopped | None:
        """The operation this node's git may leave stopped, if one is stopped in `git`'s
        worktree (its `*_in_progress` read): None for a write that leaves none."""
        del git
        return None

    @override
    @classmethod
    def execute_group(cls, nodes: abc.Sequence[Self], plan: Plan) -> None:
        for node in nodes:  # one: each is a group of its own
            git = node.client(plan)
            try:
                result = node._run(git)
            except GitError as error:
                stopped = node._stop_after(git, error, plan)
                if stopped is None:
                    raise
                plan.fail(node, OperationStopped(stopped, error))
            else:
                plan.set_result(node, result)

    def _stop_after(self, git: Git, error: GitError, plan: Plan) -> Stopped | None:
        """The operation git stopped as it failed with `error`, if git says this command
        stopped it (ConflictError, EmptyCherryPickError: it got far enough to stop), as its
        `*_in_progress` read gives it. Any other failure is git's error alone, an operation
        stopped then being an earlier one's (git refusing to start beside it: local changes in
        the way, say), or one a hook's refusal left, which the caller reads (e.g.
        RebaseInProgress). The read may be a git, so not once the plan is aborting (see Plan).
        Where it raises, git's error is raised, from the read's."""
        if not isinstance(error, ConflictError | EmptyCherryPickError) or plan.aborting:
            return None
        try:
            return self._stopped(git)
        except Exception as other:
            raise error from other


def _with_head(*revs: object) -> frozenset[Resource] | None:
    """What reading `revs` and HEAD reads (history_reads: config, HEAD and the ref it points
    at, replace refs, and each revision's refs), with the worktree; None where a revision is
    undeclared (an IndexPath)."""
    found = history_reads("HEAD", *revs)
    return None if found is None else found | {WORKTREE}


class _Moving[T](WorktreeWrite[T]):
    """A write that moves HEAD's branch, whichever ref that is, or HEAD itself, and may write
    pseudo-refs (ORIG_HEAD, ...) and objects: it writes every ref, the objects and the
    worktree, and reads those and the config (and `reads_worktrees`, the other worktrees)."""

    reads_worktrees: ClassVar[bool] = False

    @override
    def _reads_here(self, plan: Plan) -> Iterable[Resource]:
        others = {WORKTREES} if self.reads_worktrees else set[Resource]()
        return {CONFIG, *self._writes_here(plan), *others}

    @override
    def _writes_here(self, plan: Plan) -> Iterable[Resource]:
        return _EVERY_REF, OBJECTS, WORKTREE


class Switch(WorktreeWrite[str | None]):
    """`switch` with the given arguments (exactly one of `target`, `create` and `orphan`; see
    it), giving HEAD's commit afterwards (None on an orphan branch). It reads the config,
    HEAD, what names `target` (or `create`'s start point; for a name, the remote-tracking
    branches too, as `checkout.guess` may make it of one), the worktree and the other
    worktrees (git refuses a branch checked out in one); it writes HEAD and the worktree, and
    a branch it creates (`create`, or the one git makes of a remote's for a `target` name)
    and the config (that branch's upstream). With `force`, it can't be undone
    (`irreversible`): the changes it throws away are gone. `warn_ambiguous_refs` is switch's
    (its output is captured, as quiet, so a warning shows only in a failure's message)."""

    def __init__(
        self,
        target: Rev | Node[Rev] | None = None,
        *,
        create: str | CreateBranch | None = None,
        orphan: str | None = None,
        detach: bool = False,
        force: bool = False,
        warn_ambiguous_refs: bool = True,
        inherit_output: bool = False,
        git: Git | None = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(git, after)
        self.inherit_output = inherit_output
        refuse_current_branch_target(target)
        self.target = lift(target, git=git)
        # A name is a branch at Head(), which is read where it's given (see plan.head).
        self.create = lift(None if create is None else new_branch(create), git=git)
        self.orphan = orphan
        self.detach = detach
        self.force = force
        self.warn_ambiguous_refs = warn_ambiguous_refs
        # It throws away changes in the way, which nothing brings back.
        self.irreversible = force

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.target, self.create)

    @override
    def _arguments(self) -> Iterable[object]:
        return (self.target,)  # create's name is a flag (see describe)

    def _new(self) -> CreateBranch | None:
        return self.create.get()

    @override
    def _reads_here(self, plan: Plan) -> Iterable[Resource] | None:
        new = self._new()
        found = _with_head(self.target.get(), None if new is None else new.start_point)
        # HEAD's reads (every ref under refs/) cover the remote-tracking branches, where
        # `checkout.guess` looks for one of a target name's at any remote.
        return None if found is None else found | {WORKTREES}

    @override
    def _writes_here(self, plan: Plan) -> Iterable[Resource]:
        new, target = self._new(), self.target.get()
        branch = new.name if new is not None else target
        if isinstance(branch, str) and not self.detach:
            return LocalRef("HEAD"), WORKTREE, LocalRef(f"refs/heads/{branch}"), CONFIG
        return LocalRef("HEAD"), WORKTREE

    @override
    def _run(self, git: Git) -> str | None:
        return switch(
            git,
            self.target.get(),
            create=self._new(),
            orphan=self.orphan,
            detach=self.detach,
            force=self.force,
            quiet=not self.inherit_output,
            warn_ambiguous_refs=self.warn_ambiguous_refs,
            inherit_output=self.inherit_output,
        )

    @override
    def describe(self) -> str:
        create = _created(self.create)
        flags = [
            *([f"--create {create}"] if create is not None else []),
            *([f"--orphan {self.orphan}"] if self.orphan is not None else []),
            *(["--detach"] if self.detach else []),
            *(["--force"] if self.force else []),
            *([] if self.warn_ambiguous_refs else ["-c core.warnAmbiguousRefs=false"]),
        ]
        return " ".join([super().describe(), *flags])

    @override
    def __repr__(self) -> str:
        return f"Switch({self.target!r})"


def _created(create: Node[CreateBranch | None]) -> str | None:
    """The name of the branch `create` makes, as a description shows it: known as it's given,
    whether or not its start point is."""
    given = resolved(create)
    if isinstance(given, ReadHead):
        given = cast("ReadHead[CreateBranch]", given).template
    return None if given is None else cast("CreateBranch", given).name


type ResetMode = Literal["soft", "mixed", "hard", "keep", "merge"]


class Reset(_Moving[str | None]):
    """`reset` to `commit` (by default `Head()`, read where it's given) in `mode`, giving
    HEAD's commit afterwards (None on a branch with no commits yet). It moves HEAD's branch
    (and ORIG_HEAD), and resets the index and worktree as `mode` says; "hard" can't be undone
    (`irreversible`): the changes it throws away are gone."""

    def __init__(
        self,
        commit: Rev | Node[Rev] = Head(),
        *,
        mode: ResetMode = "mixed",
        inherit_output: bool = False,
        git: Git | None = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(git, after)
        self.inherit_output = inherit_output
        refuse_none_for_head(commit, "Reset")
        self.commit = lift(commit, git=git)
        self.mode: ResetMode = mode
        # It throws away changes, which nothing brings back ("keep" and "merge" keep them).
        self.irreversible = mode == "hard"

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.commit,)

    @override
    def _run(self, git: Git) -> str | None:
        return reset(
            git,
            self.commit.get(),
            mode=self.mode,
            quiet=not self.inherit_output,
            inherit_output=self.inherit_output,
        )

    @override
    def describe(self) -> str:
        return f"{super().describe()} --{self.mode}"

    @override
    def __repr__(self) -> str:
        return f"Reset({self.commit!r}, mode={self.mode!r})"


class Merge(_Moving[MergeResult]):
    """`merge` of `commit` into HEAD's branch (`ff`, `message`, `no_commit`, `author` and
    `committer` as its), giving its MergeResult. `quiet` controls `--quiet` independently of
    output capture. Its default, None, uses `--quiet` when output is captured. A conflict
    fails it with OperationStopped, the merge left in progress (a StoppedMerge)."""

    reads_around = 2

    def __init__(
        self,
        commit: Rev | Node[Rev],
        *,
        ff: Literal["only", "no"] | None = None,
        message: str | Message | None = None,
        no_commit: bool = False,
        author: Signature | None = None,
        committer: Signature | None = None,
        quiet: bool | None = None,
        inherit_output: bool = False,
        git: Git | None = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(git, after)
        self.inherit_output = inherit_output
        self.commit = lift(commit, git=git)
        self.ff: Literal["only", "no"] | None = ff
        self.message = message
        self.no_commit = no_commit
        self.author = author
        self.committer = committer
        self.quiet = quiet

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.commit,)

    @override
    def _run(self, git: Git) -> MergeResult:
        return merge(
            git,
            self.commit.get(),
            ff=self.ff,
            message=self.message,
            no_commit=self.no_commit,
            quiet=not self.inherit_output if self.quiet is None else self.quiet,
            inherit_output=self.inherit_output,
            author=self.author,
            committer=self.committer,
        )

    @override
    def _stopped(self, git: Git) -> Stopped | None:
        return merge_in_progress(git)

    @override
    def __repr__(self) -> str:
        return f"Merge({self.commit!r})"


class CherryPick(_Moving[list[str]]):
    """`cherry_pick` of `commits` onto HEAD (`ff`, `record_origin`, `allow_empty` and
    `committer` as its), giving the commits it made. A conflict (or an empty commit) fails
    it with OperationStopped, the cherry-pick left in progress (a StoppedCherryPick).
    With `inherit_output`, `stdout` sets where git's stdout goes."""

    reads_around = 2

    def __init__(
        self,
        *commits: Rev | Node[Rev],
        ff: bool = False,
        record_origin: bool = False,
        allow_empty: bool = False,
        committer: Signature | None = None,
        inherit_output: bool = False,
        stdout: Stdout = None,
        git: Git | None = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(git, after)
        if stdout is not None and not inherit_output:
            raise ValueError("stdout is where an inherited output goes: give inherit_output")
        self.inherit_output = inherit_output
        self.stdout = stdout
        self.commits = tuple(lift(commit, git=git) for commit in commits)
        self.ff = ff
        self.record_origin = record_origin
        self.allow_empty = allow_empty
        self.committer = committer

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return self.commits

    @override
    def _run(self, git: Git) -> list[str]:
        return cherry_pick(
            git,
            *(commit.get() for commit in self.commits),
            ff=self.ff,
            record_origin=self.record_origin,
            allow_empty=self.allow_empty,
            committer=self.committer,
            inherit_output=self.inherit_output,
            stdout=self.stdout,
        )

    @override
    def _stopped(self, git: Git) -> Stopped | None:
        return cherry_pick_in_progress(git)

    @override
    def __repr__(self) -> str:
        return f"CherryPick{self.commits!r}"


class Revert(_Moving[list[str]]):
    """`revert` of `commits` (`author` and `committer` as its), giving the reverting commits.
    A conflict fails it with OperationStopped, the revert left in progress (a
    StoppedRevert)."""

    reads_around = 2

    def __init__(
        self,
        *commits: Rev | Node[Rev],
        author: Signature | None = None,
        committer: Signature | None = None,
        inherit_output: bool = False,
        git: Git | None = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(git, after)
        self.inherit_output = inherit_output
        self.commits = tuple(lift(commit, git=git) for commit in commits)
        self.author = author
        self.committer = committer

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return self.commits

    @override
    def _run(self, git: Git) -> list[str]:
        commits = (commit.get() for commit in self.commits)
        return revert(
            git,
            *commits,
            author=self.author,
            committer=self.committer,
            inherit_output=self.inherit_output,
        )

    @override
    def _stopped(self, git: Git) -> Stopped | None:
        return revert_in_progress(git)

    @override
    def __repr__(self) -> str:
        return f"Revert{self.commits!r}"


class Rebase(_Moving[RebaseResult]):
    """`rebase` (`upstream`, `branch`, `root`, `onto`, `update_refs`, `stop_at`, `apply` and
    `committer` as its), giving its RebaseResult. A `CurrentBranch()` (or `Head()`) in them is
    read where it's given (see plan.head), its branch a bare name; but
    `Upstream(CurrentBranch())` with `CurrentBranch()` is git's own form, given neither (with
    `--fork-point`: see `rebase`), which it runs as such, once those reads are done (they order
    it, and fail where HEAD is detached). It may move any branch (`update_refs`, as
    the config says where None): it writes every ref, conservatively; it reads the other
    worktrees (git neither switches to nor moves a branch checked out in one). A conflict that
    stops it fails it with OperationStopped, the rebase left in progress (a StoppedRebase).
    With `stop_at` (a sequence, or a node of one: an iterator raises TypeError), it succeeds
    where git stops at the first, as `rebase` does, leaving the rebase in progress for the
    nodes after it. With `inherit_output`, `stdout` sets where git's stdout goes."""

    reads_around = 2
    reads_worktrees = True

    def __init__(
        self,
        upstream: Rev | None | Node[Rev | None],
        branch: Rev | Node[Rev],
        *,
        root: bool = False,
        onto: Rev | None | Node[Rev | None] = None,
        update_refs: bool | None = None,
        stop_at: abc.Sequence[str] | Node[abc.Sequence[str]] = (),
        apply: bool = False,
        committer: Signature | None = None,
        inherit_output: bool = False,
        stdout: Stdout = None,
        git: Git | None = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(git, after)
        if stdout is not None and not inherit_output:
            raise ValueError("stdout is where an inherited output goes: give inherit_output")
        self.inherit_output = inherit_output
        self.stdout = stdout
        if not isinstance(stop_at, Node):
            # rebase reads it twice: refused now, before the plan runs, not as the node runs.
            check_sequence(stop_at, "Rebase's stop_at")
        # git's own form, given neither (see rebase): kept for it, though each is read here too.
        self.own_form = upstream == Upstream(CurrentBranch()) and branch == CurrentBranch()
        self.upstream = lift(upstream, git=git)
        # A branch to switch to is a bare name (git detaches at a full ref's commit).
        self.branch = lift(branch, short_branch=True, git=git)
        self.onto = lift(onto, git=git)
        self.stop_at = lift(stop_at)
        self.root = root
        self.update_refs = update_refs
        self.apply = apply
        self.committer = committer

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.upstream, self.branch, self.onto, self.stop_at)

    @override
    def _run(self, git: Git) -> RebaseResult:
        upstream, branch = self.upstream.get(), self.branch.get()
        if self.own_form:
            upstream, branch = Upstream(CurrentBranch()), CurrentBranch()
        return rebase(
            git,
            upstream,
            branch,
            root=self.root,
            onto=self.onto.get(),
            update_refs=self.update_refs,
            stop_at=self.stop_at.get(),
            apply=self.apply,
            committer=self.committer,
            inherit_output=self.inherit_output,
            stdout=self.stdout,
        )

    @override
    def _stopped(self, git: Git) -> Stopped | None:
        return rebase_in_progress(git)

    @override
    def describe(self) -> str:
        found = ["Rebase", *([shown(self.branch)] if says_something(self.branch) else [])]
        if self.root:
            found.append("--root")
        if says_something(self.onto):
            found += ["onto", shown(self.onto)]
            if says_something(self.upstream):
                found += ["from", shown(self.upstream)]
        elif says_something(self.upstream):
            found += ["onto", shown(self.upstream)]
        if self.update_refs is not None:
            found.append("--update-refs" if self.update_refs else "--no-update-refs")
        if self.apply:
            found.append("--apply")
        if says_something(self.stop_at):
            found.append(f"--stop-at={shown(self.stop_at)}")
        return " ".join(found)

    @override
    def __repr__(self) -> str:
        return f"Rebase({self.upstream!r}, {self.branch!r})"


class Commit(_Moving[str]):
    """`commit` of the index (`message`, `all`, `amend`, `allow_empty`, `no_verify`, `author`
    and `committer` as its), giving the new commit's id. It moves HEAD's branch, adds objects
    (which a caller may know the ids of: a blob it hashed), and ends a merge, cherry-pick or
    revert stopped in the worktree."""

    def __init__(
        self,
        message: str | bytes | Message | None = None,
        *,
        all: bool = False,
        amend: bool | Amend = False,
        allow_empty: bool = False,
        no_verify: bool = False,
        author: Signature | None = None,
        committer: Signature | None = None,
        inherit_output: bool = False,
        git: Git | None = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(git, after)
        self.inherit_output = inherit_output
        self.message = message
        self.all = all
        self.amend = amend
        self.allow_empty = allow_empty
        self.no_verify = no_verify
        self.author = author
        self.committer = committer

    @override
    def _run(self, git: Git) -> str:
        return commit(
            git,
            self.message,
            all=self.all,
            amend=self.amend,
            allow_empty=self.allow_empty,
            no_verify=self.no_verify,
            quiet=not self.inherit_output,
            inherit_output=self.inherit_output,
            author=self.author,
            committer=self.committer,
        )

    @override
    def describe(self) -> str:
        flags = {
            "--all": self.all,
            "--amend": self.amend is not False,
            "--allow-empty": self.allow_empty,
            "--no-verify": self.no_verify,
        }
        return " ".join(["Commit", *(flag for flag, given in flags.items() if given)])

    @override
    def __repr__(self) -> str:
        return f"Commit({self.message!r})"


class Sequence(_Moving[MergeResult | RebaseResult | list[str] | None]):
    """`sequence` of the operation stopped in the worktree (`operation`: "merge",
    "cherry-pick", "revert", "rebase" or "am"): go on with it (`action` "continue"), abort it
    or skip past where it stopped, giving what `sequence` gives (`author` and `committer` as
    its). It may move any branch and make commits, as the operation does: it writes every ref,
    the objects and the worktree (and reads the other worktrees, as a rebase does). Going on
    can stop again (at the next commit's conflict): that fails it with OperationStopped. An
    abort can't be undone (`irreversible`): the resolution work it throws away is gone."""

    reads_around = 2
    reads_worktrees = True

    def __init__(
        self,
        operation: SequenceOperation,
        action: SequenceAction,
        *,
        author: Signature | None = None,
        committer: Signature | None = None,
        inherit_output: bool = False,
        git: Git | None = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(git, after)
        self.inherit_output = inherit_output
        self.operation: SequenceOperation = operation
        self.action: SequenceAction = action
        self.author = author
        self.committer = committer
        # It throws away what was resolved, as reset --hard does.
        self.irreversible = action == "abort"

    @override
    def _run(self, git: Git) -> MergeResult | RebaseResult | list[str] | None:
        return sequence(
            git,
            self.operation,
            self.action,
            author=self.author,
            committer=self.committer,
            inherit_output=self.inherit_output,
        )

    @override
    def _stopped(self, git: Git) -> Stopped | None:
        if self.action == "abort":
            return None  # it leaves nothing stopped of its own
        reads = {
            "merge": merge_in_progress,
            "cherry-pick": cherry_pick_in_progress,
            "revert": revert_in_progress,
            "rebase": rebase_in_progress,
            "am": am_in_progress,
        }
        return reads[self.operation](git)

    @override
    def describe(self) -> str:
        return f"Sequence {self.operation} --{self.action}"

    @override
    def __repr__(self) -> str:
        return f"Sequence({self.operation!r}, {self.action!r})"


class WorktreeAdd(WorktreeWrite[None]):
    """`worktree_add` of a worktree at `path` (`commit`, `create` and `detach` as its). It
    reads the config, what names `commit` (or `create`'s start point; for a name, the
    remote-tracking branches too, as `checkout.guess` may make it of one) and the worktrees; it
    writes the worktrees and WORKTREE (its path may be under the plan's worktree), and for a
    branch it checks out there (git refuses one checked out elsewhere), that branch and the
    config (its upstream, for one it creates, or makes of a remote's): `create`'s, or
    `commit`'s where it's a name, not detached."""

    reads_around = 0

    def __init__(
        self,
        path: str | os.PathLike[str],
        commit: Rev | None | Node[Rev | None] = None,
        *,
        create: str | CreateBranch | None = None,
        detach: bool = False,
        git: Git | None = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(git, after)
        self.path = Path(path)
        self.commit = lift(commit, git=git)
        self.create = lift(None if create is None else new_branch(create), git=git)
        self.detach = detach

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.commit, self.create)

    def _new(self) -> CreateBranch | None:
        return self.create.get()

    @override
    def _reads_here(self, plan: Plan) -> Iterable[Resource] | None:
        new = self._new()
        found = history_reads("HEAD", self.commit.get(), None if new is None else new.start_point)
        # HEAD's reads (every ref under refs/) cover the remote-tracking branches, where
        # `checkout.guess` looks for one of a name's at any remote.
        return None if found is None else found | {WORKTREES}

    @override
    def _writes_here(self, plan: Plan) -> Iterable[Resource]:
        new, commit = self._new(), self.commit.get()
        branch = new.name if new is not None else commit
        # Its files may be in the plan's worktree (a path under it), whose status then has them.
        if isinstance(branch, str) and not self.detach:
            return WORKTREE, WORKTREES, LocalRef(f"refs/heads/{branch}"), CONFIG
        return WORKTREE, WORKTREES

    @override
    def _run(self, git: Git) -> None:
        worktree_add(git, self.path, self.commit.get(), create=self._new(), detach=self.detach)

    @override
    def describe(self) -> str:
        create = _created(self.create)
        flags = [
            *([f"-b {create}"] if create is not None else []),
            *(["--detach"] if self.detach else []),
        ]
        return described("WorktreeAdd", self.path, self.commit, *flags)

    @override
    def __repr__(self) -> str:
        return f"WorktreeAdd({self.path!r})"


class WorktreeRemove(WorktreeWrite[None]):
    """`worktree_remove` of the worktree at `path` (not the plan's client's), `force` as its.
    It reads and writes the worktrees and WORKTREE (its path may be under the plan's
    worktree), and frees the branch checked out there, whichever it is: it writes every
    branch, conservatively. It runs no hook (githooks names none), but
    can't be undone: the worktree's files go."""

    runs_hooks = False
    irreversible = True
    reads_around = 0

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        force: bool = False,
        git: Git | None = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(git, after)
        self.path = Path(path)
        self.force = force

    @override
    def _reads_here(self, plan: Plan) -> Iterable[Resource]:
        return (WORKTREES,)

    @override
    def _writes_here(self, plan: Plan) -> Iterable[Resource]:
        # Its files may be in the plan's worktree (a path under it), as WorktreeAdd's.
        return WORKTREE, WORKTREES, _BRANCHES

    @override
    def _run(self, git: Git) -> None:
        worktree_remove(git, self.path, force=self.force)

    @override
    def describe(self) -> str:
        return described("WorktreeRemove", self.path, "--force" if self.force else None)

    @override
    def __repr__(self) -> str:
        return f"WorktreeRemove({self.path!r})"


class WorktreeRead[T](InWorktree[T]):
    """A read of a worktree, or of the worktrees: a round's of one class and `_options` are
    one call of the typed function, each given its answer. One git, unless `in_process` says
    libgit2 answers it under the client's backend."""

    in_process: ClassVar[Literal["never", "smart", "always"]] = "never"

    def __init__(self, *, git: Git | None = None) -> None:
        self.git = git

    def _options(self) -> Hashable:
        return None

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return id(self) if self.elsewhere(plan) else self._options()

    @override
    @classmethod
    def starts_process(cls, plan: Plan) -> bool:
        # The estimate takes libgit2 to answer where it may: a fallback isn't foreseen.
        return cls.in_process == "never" or (
            cls.in_process == "smart" and plan.git.backend is Backend.GIT
        )

    @override
    @classmethod
    def disk_reads(cls, nodes: abc.Sequence[Node[object]], plan: Plan) -> int:
        return 0 if cls.starts_process(plan) else IN_PROCESS_READS

    def _answer(self, git: Git) -> T:
        raise NotImplementedError

    @override
    @classmethod
    def execute_group(cls, nodes: abc.Sequence[Self], plan: Plan) -> None:
        found = nodes[0]._answer(nodes[0].client(plan))
        for node in nodes:
            plan.set_result(node, found)


class Status(WorktreeRead[_StatusResult]):
    """The worktree's `status` (`untracked`, `ignored`, `ignore_submodules`, `renames`,
    `branch` and `filters` as its): one git. It reads the worktree, the config, HEAD and what
    it points at, and the replace refs (git compares HEAD's tree), and with `branch`, every ref
    (the upstream's, as the config names it)."""

    def __init__(
        self,
        *,
        untracked: Literal["no", "normal", "all"] | None = None,
        ignored: Literal["no", "traditional", "matching"] = "no",
        ignore_submodules: Literal["none", "untracked", "dirty", "all"] | None = None,
        renames: bool | None = None,
        branch: bool = False,
        filters: bool | None = None,
        git: Git | None = None,
    ) -> None:
        super().__init__(git=git)
        self.untracked: Literal["no", "normal", "all"] | None = untracked
        self.ignored: Literal["no", "traditional", "matching"] = ignored
        self.ignore_submodules: Literal["none", "untracked", "dirty", "all"] | None = (
            ignore_submodules
        )
        self.renames = renames
        self.branch = branch
        self.filters = filters

    @override
    def _options(self) -> Hashable:
        return (
            self.untracked,
            self.ignored,
            self.ignore_submodules,
            self.renames,
            self.branch,
            self.filters,
        )

    @override
    def _reads_here(self, plan: Plan) -> Iterable[Resource] | None:
        # HEAD's reads (HEAD, and any ref it may point at) cover an upstream's too.
        return _with_head()

    @override
    def _answer(self, git: Git) -> _StatusResult:
        return status(
            git,
            untracked=self.untracked,
            ignored=self.ignored,
            ignore_submodules=self.ignore_submodules,
            renames=self.renames,
            branch=self.branch,
            filters=self.filters,
        )

    git_command = "status"

    @override
    def __repr__(self) -> str:
        return "Status()"


class InProgress(WorktreeRead[frozenset[_Operation]]):
    """The operations stopped in the worktree, as `in_progress` says (one git status). It
    reads the worktree, and the config (its filter drivers)."""

    @override
    def _reads_here(self, plan: Plan) -> Iterable[Resource]:
        return WORKTREE, CONFIG

    @override
    def _answer(self, git: Git) -> frozenset[_Operation]:
        return in_progress(git)

    git_command = "status"

    @override
    def __repr__(self) -> str:
        return "InProgress()"


class _OneInProgress[T](WorktreeRead[T | None]):
    """Whether an operation is stopped in the worktree, as its `*_in_progress` read gives it
    (an object holding the node's client, or None): in-process under Backend.SMART (one git
    status where libgit2 can't tell as git would), one git under Backend.GIT. It reads the
    worktree."""

    in_process = "smart"

    @override
    def _reads_here(self, plan: Plan) -> Iterable[Resource]:
        return (WORKTREE,)

    @override
    def __repr__(self) -> str:
        return f"{type(self).__name__}()"


class RebaseInProgress(_OneInProgress[StoppedRebase[Git]]):
    """The rebase stopped in the worktree (`rebase_in_progress`), or None."""

    @override
    def _answer(self, git: Git) -> StoppedRebase[Git] | None:
        return rebase_in_progress(git)


class CherryPickInProgress(_OneInProgress[StoppedCherryPick[Git]]):
    """The cherry-pick stopped in the worktree (`cherry_pick_in_progress`), or None."""

    @override
    def _answer(self, git: Git) -> StoppedCherryPick[Git] | None:
        return cherry_pick_in_progress(git)


class RevertInProgress(_OneInProgress[StoppedRevert[Git]]):
    """The revert stopped in the worktree (`revert_in_progress`), or None."""

    @override
    def _answer(self, git: Git) -> StoppedRevert[Git] | None:
        return revert_in_progress(git)


class MergeInProgress(_OneInProgress[StoppedMerge[Git]]):
    """The merge stopped in the worktree (`merge_in_progress`), or None."""

    @override
    def _answer(self, git: Git) -> StoppedMerge[Git] | None:
        return merge_in_progress(git)


class AmInProgress(_OneInProgress[StoppedAm[Git]]):
    """The `git am` stopped in the worktree (`am_in_progress`), or None."""

    @override
    def _answer(self, git: Git) -> StoppedAm[Git] | None:
        return am_in_progress(git)


class BisectInProgress(_OneInProgress[Bisect[Git]]):
    """The bisect under way in the worktree (`bisect_in_progress`), or None."""

    @override
    def _answer(self, git: Git) -> Bisect[Git] | None:
        return bisect_in_progress(git)


class RepositoryState(WorktreeRead[_State]):
    """What libgit2 says the worktree is in the middle of (`repository_state`): in-process,
    whatever the backend. It reads the worktree."""

    in_process = "always"

    @override
    def _reads_here(self, plan: Plan) -> Iterable[Resource]:
        return (WORKTREE,)

    @override
    def _answer(self, git: Git) -> _State:
        return repository_state(git)

    @override
    def __repr__(self) -> str:
        return "RepositoryState()"


class WorktreeList(WorktreeRead[list[_WorktreeRecord]]):
    """The repository's worktrees (`worktree_list`): one git. It reads the worktrees, and
    every ref (each worktree's HEAD, and the commit of the branch it has checked out)."""

    @override
    def _reads_here(self, plan: Plan) -> Iterable[Resource]:
        return WORKTREES, _EVERY_REF

    @override
    def _answer(self, git: Git) -> list[_WorktreeRecord]:
        return worktree_list(git)

    git_command = "worktree list"

    @override
    def __repr__(self) -> str:
        return "WorktreeList()"
