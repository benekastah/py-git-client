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

A write git stops part-way (a conflict, or a hook's refusal, in a rebase, cherry-pick,
revert or merge) fails with OperationStopped, which holds the operation (`stopped`, a
StoppedRebase, ...) to go on with or abort, and git's error."""

from collections.abc import Hashable, Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Literal, Self, override

from git_client.bisect import Bisect
from git_client.branches import CreateBranch
from git_client.client import Backend, Git
from git_client.errors import GitError, OperationInProgressError, UnmergedPathsError
from git_client.history import Signature
from git_client.plan import cost as plan_cost
from git_client.plan.history import IN_PROCESS_READS, history_reads
from git_client.plan.nodes import Effect, Node, lift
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
    cherry_pick,
    commit,
    merge,
    rebase,
    reset,
    revert,
    switch,
)
from git_client.revisions import Rev
from git_client.stopped import (
    StoppedAm,
    StoppedCherryPick,
    StoppedMerge,
    StoppedRebase,
    StoppedRevert,
)
from git_client.worktree import InProgress as Operation
from git_client.worktree import RepositoryState as State
from git_client.worktree import Status as StatusResult
from git_client.worktree import Worktree as WorktreeRecord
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

# Every ref, HEAD and the pseudo-refs (ORIG_HEAD, MERGE_HEAD, CHERRY_PICK_HEAD, ...): what a
# write that moves HEAD's branch (which may be any ref), or one it can't name before it runs,
# writes.
_EVERY_REF = RefPattern("")
_BRANCHES = RefPattern("refs/heads/")

type Stopped = StoppedRebase[Git] | StoppedCherryPick[Git] | StoppedRevert[Git] | StoppedMerge[Git]
"""An operation git stopped part-way in a worktree."""


class OperationStopped(Exception):  # noqa: N818: it names what happened, as git's errors do
    """A write's operation that git stopped part-way (a conflict, or a hook's refusal, with
    the operation left in progress), as the node's failure: `stopped` is the operation, holding
    the node's client, to go on with (`continue_`) or abort; `error` is git's (a ConflictError,
    say), also the exception's cause. The plan halts, as at any failure. A retry runs the node
    again: abort the operation first, or, having gone on with it, make a new plan of what's
    left."""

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
    def group_cost(cls, nodes: Sequence[Node[object]], plan: Plan) -> float:
        by_git = plan.git.backend is Backend.GIT
        starts = 1 + (cls.reads_around if by_git else 0)
        reads = 0 if by_git else IN_PROCESS_READS * cls.reads_around
        each = plan_cost.process_start() * starts + plan_cost.disk_io() * reads
        return (each + plan_cost.node_base_cost) * len(nodes)

    def _run(self, git: Git) -> T:
        """Run the typed function with `git`."""
        raise NotImplementedError

    def _stopped(self, git: Git) -> Stopped | None:
        """The operation left stopped in `git`'s worktree, after git failed: None by
        default, for a write that leaves none."""
        del git
        return None

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:  # one: each is a group of its own
            git = node.client(plan)
            try:
                result = node._run(git)
            except GitError as error:
                # A refusal to start changed nothing: an operation in progress is an earlier
                # one's. And the read of what stopped may be a git (see Plan).
                refused = isinstance(error, OperationInProgressError | UnmergedPathsError)
                if refused or plan.aborting:
                    raise
                stopped = node._stopped(git)
                if stopped is None:
                    raise
                plan.fail(node, OperationStopped(stopped, error))
            else:
                plan.set_result(node, result)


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
    HEAD, what names `target` (or `create`'s start point), the worktree and the other
    worktrees (git refuses a branch checked out in one); it writes HEAD and the worktree, and
    a branch it creates (`create`, or the one git makes of a remote's for a `target` name,
    `checkout.guess`) and the config (that branch's upstream)."""

    def __init__(
        self,
        target: Rev | Node[Rev] | None = None,
        *,
        create: str | CreateBranch | None = None,
        orphan: str | None = None,
        detach: bool = False,
        force: bool = False,
        git: Git | None = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(git, after)
        self.target = lift(target)
        self.create = create
        self.orphan = orphan
        self.detach = detach
        self.force = force

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.target,)

    def _new(self) -> CreateBranch | None:
        return CreateBranch(self.create) if isinstance(self.create, str) else self.create

    @override
    def _reads_here(self, plan: Plan) -> Iterable[Resource] | None:
        new = self._new()
        found = _with_head(self.target.get(), None if new is None else new.start_point)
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
            create=self.create,
            orphan=self.orphan,
            detach=self.detach,
            force=self.force,
            quiet=True,
        )

    @override
    def __repr__(self) -> str:
        return f"Switch({self.target!r})"


type ResetMode = Literal["soft", "mixed", "hard", "keep", "merge"]


class Reset(_Moving[str | None]):
    """`reset` to `commit` (HEAD if None) in `mode`, giving HEAD's commit afterwards (None on a
    branch with no commits yet). It moves HEAD's branch (and ORIG_HEAD), and resets the index
    and worktree as `mode` says."""

    def __init__(
        self,
        commit: Rev | None | Node[Rev | None] = None,
        *,
        mode: ResetMode = "mixed",
        git: Git | None = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(git, after)
        self.commit = lift(commit)
        self.mode: ResetMode = mode

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.commit,)

    @override
    def _run(self, git: Git) -> str | None:
        return reset(git, self.commit.get(), mode=self.mode, quiet=True)

    @override
    def __repr__(self) -> str:
        return f"Reset({self.commit!r}, mode={self.mode!r})"


class Merge(_Moving[MergeResult]):
    """`merge` of `commit` into HEAD's branch (`ff`, `message`, `no_commit`, `author` and
    `committer` as its), giving its MergeResult. A conflict fails it with OperationStopped,
    the merge left in progress (a StoppedMerge)."""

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
        git: Git | None = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(git, after)
        self.commit = lift(commit)
        self.ff: Literal["only", "no"] | None = ff
        self.message = message
        self.no_commit = no_commit
        self.author = author
        self.committer = committer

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
            quiet=True,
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
    it with OperationStopped, the cherry-pick left in progress (a StoppedCherryPick)."""

    reads_around = 2

    def __init__(
        self,
        *commits: Rev | Node[Rev],
        ff: bool = False,
        record_origin: bool = False,
        allow_empty: bool = False,
        committer: Signature | None = None,
        git: Git | None = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(git, after)
        self.commits = tuple(lift(commit) for commit in commits)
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
        git: Git | None = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(git, after)
        self.commits = tuple(lift(commit) for commit in commits)
        self.author = author
        self.committer = committer

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return self.commits

    @override
    def _run(self, git: Git) -> list[str]:
        commits = (commit.get() for commit in self.commits)
        return revert(git, *commits, author=self.author, committer=self.committer)

    @override
    def _stopped(self, git: Git) -> Stopped | None:
        return revert_in_progress(git)

    @override
    def __repr__(self) -> str:
        return f"Revert{self.commits!r}"


class Rebase(_Moving[RebaseResult]):
    """`rebase` (`upstream`, `branch`, `root`, `onto`, `update_refs`, `stop_at`, `apply` and
    `committer` as its), giving its RebaseResult. It may move any branch (`update_refs`, as
    the config says where None): it writes every ref, conservatively; it reads the other
    worktrees (git neither switches to nor moves a branch checked out in one). A conflict, or
    a hook's refusal, that stops it fails it with OperationStopped, the rebase left in
    progress (a StoppedRebase). With `stop_at`, it succeeds where git stops at the first, as
    `rebase` does, leaving the rebase in progress for the nodes after it."""

    reads_around = 2
    reads_worktrees = True

    def __init__(
        self,
        upstream: Rev | None | Node[Rev | None] = None,
        branch: Rev | None | Node[Rev | None] = None,
        *,
        root: bool = False,
        onto: Rev | None | Node[Rev | None] = None,
        update_refs: bool | None = None,
        stop_at: Sequence[str] | Node[Sequence[str]] = (),
        apply: bool = False,
        committer: Signature | None = None,
        git: Git | None = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(git, after)
        self.upstream = lift(upstream)
        self.branch = lift(branch)
        self.onto = lift(onto)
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
        return rebase(
            git,
            self.upstream.get(),
            self.branch.get(),
            root=self.root,
            onto=self.onto.get(),
            update_refs=self.update_refs,
            stop_at=self.stop_at.get(),
            apply=self.apply,
            committer=self.committer,
        )

    @override
    def _stopped(self, git: Git) -> Stopped | None:
        return rebase_in_progress(git)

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
        git: Git | None = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(git, after)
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
            quiet=True,
            author=self.author,
            committer=self.committer,
        )

    @override
    def __repr__(self) -> str:
        return f"Commit({self.message!r})"


class WorktreeAdd(WorktreeWrite[None]):
    """`worktree_add` of a worktree at `path` (`commit`, `create` and `detach` as its). It
    reads the config, what names `commit` (or `create`'s start point) and the worktrees; it
    writes the worktrees, and for a branch it checks out there (git refuses one checked out
    elsewhere), that branch and the config (its upstream, for one it creates, or makes of a
    remote's): `create`'s, or `commit`'s where it's a name, not detached."""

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
        self.commit = lift(commit)
        self.create = create
        self.detach = detach

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.commit,)

    def _new(self) -> CreateBranch | None:
        return CreateBranch(self.create) if isinstance(self.create, str) else self.create

    @override
    def _reads_here(self, plan: Plan) -> Iterable[Resource] | None:
        new = self._new()
        # A branch created at no start point starts at HEAD.
        found = history_reads("HEAD", self.commit.get(), None if new is None else new.start_point)
        return None if found is None else found | {WORKTREES}

    @override
    def _writes_here(self, plan: Plan) -> Iterable[Resource]:
        new, commit = self._new(), self.commit.get()
        branch = new.name if new is not None else commit
        if isinstance(branch, str) and not self.detach:
            return WORKTREES, LocalRef(f"refs/heads/{branch}"), CONFIG
        return (WORKTREES,)

    @override
    def _run(self, git: Git) -> None:
        worktree_add(git, self.path, self.commit.get(), create=self.create, detach=self.detach)

    @override
    def __repr__(self) -> str:
        return f"WorktreeAdd({self.path!r})"


class WorktreeRemove(WorktreeWrite[None]):
    """`worktree_remove` of the worktree at `path` (not the plan's client's), `force` as its.
    It reads and writes the worktrees, and frees the branch checked out there, whichever it
    is: it writes every branch, conservatively. It runs no hook (githooks names none), but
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
        return WORKTREES, _BRANCHES

    @override
    def _run(self, git: Git) -> None:
        worktree_remove(git, self.path, force=self.force)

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
    def disk_reads(cls, nodes: Sequence[Node[object]], plan: Plan) -> int:
        return 0 if cls.starts_process(plan) else IN_PROCESS_READS

    def _answer(self, git: Git) -> T:
        raise NotImplementedError

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        found = nodes[0]._answer(nodes[0].client(plan))
        for node in nodes:
            plan.set_result(node, found)


class Status(WorktreeRead[StatusResult]):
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
    def _answer(self, git: Git) -> StatusResult:
        return status(
            git,
            untracked=self.untracked,
            ignored=self.ignored,
            ignore_submodules=self.ignore_submodules,
            renames=self.renames,
            branch=self.branch,
            filters=self.filters,
        )

    @override
    def __repr__(self) -> str:
        return "Status()"


class InProgress(WorktreeRead[frozenset[Operation]]):
    """The operations stopped in the worktree, as `in_progress` says (one git status). It
    reads the worktree, and the config (its filter drivers)."""

    @override
    def _reads_here(self, plan: Plan) -> Iterable[Resource]:
        return WORKTREE, CONFIG

    @override
    def _answer(self, git: Git) -> frozenset[Operation]:
        return in_progress(git)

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


class RepositoryState(WorktreeRead[State]):
    """What libgit2 says the worktree is in the middle of (`repository_state`): in-process,
    whatever the backend. It reads the worktree."""

    in_process = "always"

    @override
    def _reads_here(self, plan: Plan) -> Iterable[Resource]:
        return (WORKTREE,)

    @override
    def _answer(self, git: Git) -> State:
        return repository_state(git)

    @override
    def __repr__(self) -> str:
        return "RepositoryState()"


class WorktreeList(WorktreeRead[list[WorktreeRecord]]):
    """The repository's worktrees (`worktree_list`): one git. It reads the worktrees, and
    every ref (each worktree's HEAD, and the commit of the branch it has checked out)."""

    @override
    def _reads_here(self, plan: Plan) -> Iterable[Resource]:
        return WORKTREES, _EVERY_REF

    @override
    def _answer(self, git: Git) -> list[WorktreeRecord]:
        return worktree_list(git)

    @override
    def __repr__(self) -> str:
        return "WorktreeList()"
