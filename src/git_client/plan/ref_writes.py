"""Nodes that write refs: `update_ref` (UpdateRef, a round's in one transaction), `branch`'s
modes (BranchCreate, BranchDelete, a round's in one `git branch`, BranchMove and
BranchSetUpstream), `symbolic_ref`'s write (SymbolicRefWrite); and VerifyRefs, a check that
refs are where a caller expects them (a `ref_transaction` prepared, then aborted).
`RefTransaction` verifies refs and may make a leased update under those same locks."""

from collections.abc import Hashable, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Self, override

from git_client.batch import RefUpdate, for_each_ref, rev_parse, update_ref
from git_client.branches import (
    CreateBranch,
    DeleteBranches,
    DeletedBranches,
    MoveBranch,
    SetUpstream,
    branch,
    new_branch,
    symbolic_ref,
)
from git_client.client import check_spread, limit_batch_arguments, read_process
from git_client.errors import ArgumentListTooLongError, GitError
from git_client.plan.arguments import run_argument_batches
from git_client.plan.history import run_isolated
from git_client.plan.nodes import Effect, Node, described, lift, shown
from git_client.plan.refs import ref_reads, rev_reads
from git_client.plan.resources import (
    CONFIG,
    CONFIG_BESIDES_BRANCHES,
    REPLACE_REFS,
    WORKTREES,
    BranchConfig,
    LocalRef,
    RefPattern,
    Resource,
)
from git_client.plan.would_be import UNKNOWN, State, WouldBe
from git_client.revisions import Rev, revision_arg
from git_client.transaction import ref_transaction

if TYPE_CHECKING:
    from git_client.plan.running import Plan

_HEAD = LocalRef("HEAD")
# What every ref write reads: config besides the branches' sections (core.hooksPath, for the
# reference-transaction hook; core.logAllRefUpdates, for the reflogs), and HEAD, as config
# depends on its branch (includeIf "onbranch:").
_WRITER_READS = frozenset({CONFIG_BESIDES_BRANCHES, _HEAD})


def _revs_reads(revs: Iterable[Rev | None]) -> frozenset[Resource] | None:
    """What resolving each of `revs` (None: nothing) reads, as `rev_reads` says, or None if
    any is undeclared."""
    found: set[Resource] = set()
    for rev in revs:
        if rev is None:
            continue
        if (reads := rev_reads(rev)) is None:
            return None
        found |= reads
    return frozenset(found)


def _check_ref(ref: str) -> None:
    """Raise ValueError, as `update_ref` and `ref_transaction` do before git starts, for a
    ref git's -z input can't hold as it is: empty, or holding a NUL."""
    if not ref or "\0" in ref:
        raise ValueError(f"not a ref git reads as it is: {ref!r}")


class RefWrite[T](Effect[T]):
    """A node whose git writes refs, so runs the reference-transaction hook (`runs_hooks`).
    It reads config besides the branches' sections (core.hooksPath, core.logAllRefUpdates)
    and HEAD (config depends on its branch), on top of what each class says."""

    runs_hooks = True


class UpdateRef(RefWrite[None]):
    """Make `updates` (RefUpdates: a ref pointed at `new`, or deleted, if it's at `old` when
    given) in one transaction, all or none, `message` in the reflogs, as `update_ref` does
    (`git update-ref --stdin`, which writes through a symbolic ref: HEAD's branch, for HEAD).

    The UpdateRefs of a round with one `message` are one `update_ref`, one transaction of all
    their updates. Each node is a transaction of its own all the same: where git fails the
    group's (an `old` not met, a lock, the reference-transaction hook refusing), it makes none
    of them, and each node runs again alone, in program order, up to the first that fails
    (see run_isolated's `halt`): so only the culprit fails, and those after it are left
    without an outcome, as a halt would leave them, at the cost of a git each, only on
    failure. No two of a group write one ref, nor a ref and one under it (`refs/heads/a`
    and `refs/heads/a/b`, which git can't have at once): they'd conflict. With
    `Plan(safe_hooks=True)` (the
    default), the reference-transaction hook sees the group's updates as one transaction, and
    again one node's at a time where that failed.

    It writes each ref, and where a ref named HEAD points (see `ref_reads`); its reflog,
    which a Reflog of it reads, with it. It reads what its `new` and `old` revisions read
    (`rev_reads`)."""

    def __init__(
        self,
        *updates: RefUpdate | Node[RefUpdate],
        message: str | None | Node[str | None] = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        check_spread(updates, "plan.UpdateRef's updates")
        super().__init__(after)
        self.updates = tuple(lift(update) for update in updates)
        self.message = lift(message)

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (*self.updates, self.message)

    def _updates(self) -> list[RefUpdate]:
        return [update.get() for update in self.updates]

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return self.message.get()

    @override
    def reads(self, plan: Plan) -> Iterable[Resource] | None:
        revs = _revs_reads(rev for update in self._updates() for rev in (update.new, update.old))
        return None if revs is None else _WRITER_READS | revs

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return frozenset(found for update in self._updates() for found in ref_reads(update.ref))

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        def check(node: Self) -> None:
            for update in node._updates():
                _check_ref(update.ref)
                for rev in (update.new, update.old):
                    if rev is not None:
                        revision_arg(rev)

        def run(group: Sequence[Self]) -> list[None]:
            updates = [update for node in group for update in node._updates()]
            update_ref(plan.git, updates, message=group[0].message.get())
            return [None] * len(group)

        run_isolated(nodes, plan, check, run, halt=True)

    @override
    def would_be(self, plan: Plan, state: State) -> WouldBe | None:
        """Predict an atomic update of direct refs, conditional on the write succeeding."""
        git = plan.git
        updates = self._updates()
        if not updates:
            return WouldBe()
        names = [update.ref for update in updates]
        # Pseudo-refs, symbolic aliases and replace refs can affect reads of other refs or objects.
        if any(not ref.startswith("refs/") or ref.startswith("refs/replace/") for ref in names):
            return None
        if any(
            LocalRef(ref).overlaps(LocalRef(other))
            for i, ref in enumerate(names)
            for other in names[:i]
        ):
            return None

        present = for_each_ref(git, *names)
        zero = "0" * git.object_id_length()
        predicted: dict[str, str | None] = {}
        for update in updates:
            ref = update.ref
            if state.conflicts((LocalRef(ref),), handles_refs=True):
                return None
            existing = present.get(ref)
            if existing is None:
                # A dangling symbolic ref isn't in for-each-ref's output.
                if symbolic_ref(git, ref) is not None:
                    return None
                if (
                    ref not in state.refs
                    and read_process(git, "check-ref-format", ref, capture_output=True).returncode
                ):
                    return None
            elif existing.symref:
                return None
            previous = state.refs.get(ref, existing.object if existing is not None else None)
            if previous is UNKNOWN:
                return None
            if update.old is not None:
                expected = None if update.old == zero else state.resolve(git, update.old, rev_reads)
                if (
                    (expected is None and update.old != zero)
                    or expected is UNKNOWN
                    or expected != previous
                ):
                    return None
            if update.new is None or update.new == zero:
                predicted[ref] = None
                continue
            tip = state.resolve(git, update.new, rev_reads)
            if not isinstance(tip, str):
                return None
            if (
                ref.startswith("refs/heads/")
                and state.resolve(git, tip, rev_reads, peel_to_commit=True) != tip
            ):
                return None
            predicted[ref] = tip
        return WouldBe(predicted)

    git_command = "update-ref --stdin"

    @override
    def describe(self) -> str:
        return described("UpdateRef", *(shown(u, _update_text) for u in self.updates))

    @override
    def __repr__(self) -> str:
        return f"UpdateRef({', '.join(repr(update) for update in self.updates)})"


def _update_text(update: RefUpdate) -> str:
    """An update as UpdateRef's description shows it, as `git update-ref` takes it: the ref,
    then its new value and its old one, if given, or `-d` and the ref."""
    old = "" if update.old is None else f" {shown(update.old)}"
    if update.new is None:
        return f"-d {update.ref}{old}"
    return f"{update.ref} {shown(update.new)}{old}"


def _branch_ref(name: str) -> LocalRef:
    """The branch `name`'s ref. Raises ValueError, as `revision_arg` does, for a name git
    would read as more than a branch's name (e.g. `@{-1}`, which `git branch` expands to the
    branch checked out before), whose ref the plan couldn't name before git runs."""
    revision_arg(name)
    return LocalRef(f"refs/heads/{name}")


class BranchCreate(RefWrite[None]):
    """Create a branch (a CreateBranch, or a name: `CreateBranch(name)`, at `Head()`), as
    `branch(create=...)` does (a git each: git creates one branch a process). It writes the
    branch, and its config section (its upstream) unless `track` is False. It reads its start
    point (a `Head()` or `CurrentBranch()` read where it's given: see plan.head), and config:
    all of it, where its upstream may be the start point's own (`track` "inherit", or None, as
    branch.autoSetupMerge may say "inherit"), else all but the branches' sections; with
    `force`, the worktrees (WORKTREES: git refuses to move a branch checked out in another). A
    name git would expand (`@{-1}`) fails it (see `_branch_ref`)."""

    def __init__(
        self,
        create: str | CreateBranch | Node[str | CreateBranch],
        *,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(after)
        # A name is a branch at Head(), which is read where it's given (see plan.head).
        self.create = lift(create if isinstance(create, Node) else new_branch(create))

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.create,)

    def _branch(self) -> CreateBranch:
        return new_branch(self.create.get())

    @override
    def reads(self, plan: Plan) -> Iterable[Resource] | None:
        new = self._branch()
        start = rev_reads(new.start_point)
        if start is None:
            return None
        config = CONFIG if new.track in (None, "inherit") else CONFIG_BESIDES_BRANCHES
        # With force, git refuses a branch checked out in another worktree.
        found = start | _WRITER_READS | {config}
        return found | {WORKTREES} if new.force else found

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        new = self._branch()
        ref = _branch_ref(new.name)
        return (ref,) if new.track is False else (ref, BranchConfig(new.name))

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            branch(plan.git, create=node._branch())
            plan.set_result(node, None)

    @override
    def describe(self) -> str:
        def text(create: str | CreateBranch) -> str:
            new = new_branch(create)
            return f"{new.name} {shown(new.start_point)}"

        return f"BranchCreate {shown(self.create, text)}"

    @override
    def __repr__(self) -> str:
        return f"BranchCreate({self.create!r})"


class BranchDelete(RefWrite[str]):
    """Delete the branch `name`, with its config section and reflog, as `branch(delete=...)`
    does (`git branch --delete`, `-D` with `force`), giving what it pointed at (see
    DeletedBranches). Where git doesn't delete it (it doesn't exist, isn't merged, or is
    checked out), it fails, with git's GitError.

    The BranchDeletes of a round with one `force` are one `branch(delete=...)` of all their
    names. Of those git didn't say it deleted (git says why of each only in prose, which the
    library doesn't split), each runs again alone, in program order, so each fails, or not,
    with its own error, up to the first that fails: those after it are left without an
    outcome, as a halt would leave them (`Plan.leave`). Where git fails the call (e.g. the
    reference-transaction hook refusing), it deleted none of them, as one transaction; so
    those branches are read once more, and one gone all the same (a git that deletes one at a
    time, failing part way, deleted it) fails with the call's error, as what it pointed at is
    unknown. That costs a git each, and that read, only on failure. A branch after the first
    refused, in program order, that git deleted keeps its result, though program order would
    have halted before it: inherent to running them in one git.

    It writes the branch and its config section, and reads HEAD and the worktrees (WORKTREES:
    git won't delete the branch checked out here or in another worktree). Without `force`, it
    reads every ref too (whether the branch is merged into its upstream, which may be any, or
    HEAD) and the replace refs, so each waits for every ref write before it: only deletes
    with `force` share a git, as git checks every branch before it deletes any, which the
    plan can't tell from what nodes declare."""

    def __init__(
        self, name: str | Node[str], *, force: bool = False, after: Iterable[Node[object]] = ()
    ) -> None:
        super().__init__(after)
        self.name = lift(name)
        self.force = force

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.name,)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return self.force

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        if self.force:
            return _WRITER_READS | {WORKTREES}
        return _WRITER_READS | {
            BranchConfig(self.name.get()),
            RefPattern("refs/"),
            REPLACE_REFS,
            WORKTREES,
        }

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return _branch_ref(self.name.get()), BranchConfig(self.name.get())

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        run_argument_batches(nodes, plan, lambda group: cls._execute_chunk(group, plan))

    @classmethod
    def _execute_chunk(cls, nodes: Sequence[Self], plan: Plan) -> None:
        if len(nodes) == 1:
            [node] = nodes
            node._give(cls._delete(nodes, plan), plan)
            return
        failed: GitError | None = None
        try:
            deleted = cls._delete(nodes, plan)
        except GitError as error:
            failed, deleted = error, DeletedBranches({}, 1, "")
        left = [node for node in nodes if node.name.get() not in deleted.deleted]
        for node in nodes:
            if node not in left:
                plan.set_result(node, deleted.deleted[node.name.get()])
        # Where git failed the call, it deleted nothing (one transaction); a branch gone all
        # the same was deleted by a git that deletes one at a time, failing part way, and
        # what it pointed at is unknown: it fails with the call's error.
        gone: set[Self] = set()
        if failed is not None:
            try:
                gone = {
                    node for node, tip in zip(left, cls._tips(left, plan), strict=True) if not tip
                }
            except ArgumentListTooLongError as error:
                # The failed delete may already have had effects. Do not replay it.
                for node in left:
                    plan.fail(node, error)
                return
        # Each of the others runs alone, in program order, up to the first that fails,
        # leaving the rest, as a halt would.
        halted = False
        for node in left:
            if halted:
                plan.leave(node)
            elif failed is not None and node in gone:
                plan.fail(node, failed)
                halted = True
            elif plan.aborting:  # each starts git: give up once the plan says so
                return
            else:
                try:
                    with limit_batch_arguments(False):
                        halted = not node._give(cls._delete([node], plan), plan)
                except (GitError, ArgumentListTooLongError) as error:
                    plan.fail(node, error)
                    halted = True

    @classmethod
    def _tips(cls, nodes: Sequence[Self], plan: Plan) -> list[str | None]:
        """What each node's branch points at now, or None if it doesn't exist."""
        return rev_parse(plan.git, *(f"refs/heads/{node.name.get()}" for node in nodes))

    @classmethod
    def _delete(cls, nodes: Sequence[Self], plan: Plan) -> DeletedBranches:
        names = [node.name.get() for node in nodes]
        return branch(plan.git, delete=DeleteBranches(names, force=nodes[0].force))

    def _give(self, deleted: DeletedBranches, plan: Plan) -> bool:
        """Give the node its outcome from what its own git deleted: what its branch pointed
        at, if git deleted it, else git's refusal. Whether it succeeded."""
        name = self.name.get()
        if name in deleted.deleted:
            plan.set_result(self, deleted.deleted[name])
            return True
        args = ["branch", "-D" if self.force else "--delete", "--end-of-options", name]
        plan.fail(self, GitError(args, deleted.returncode, deleted.stderr))
        return False

    @override
    def describe(self) -> str:
        return f"{super().describe()}{' --force' if self.force else ''}"

    @override
    @classmethod
    def describe_group(cls, nodes: Sequence[Self], plan: Plan) -> str:
        return "git branch -D" if nodes[0].force else "git branch -d"

    @override
    def __repr__(self) -> str:
        return f"BranchDelete({self.name!r})"


class BranchMove(RefWrite[None]):
    """Rename a branch (a MoveBranch), with its config section and reflog, as
    `branch(move=...)` does (a git each: git renames one branch a process). It writes both
    names' refs and config sections, HEAD, which git points at the new name where it was on
    the old one (whether it was, the plan can't tell before git runs), and the worktrees
    (WORKTREES), whose HEADs git moves likewise, and which it reads (it won't move over a
    branch checked out in another)."""

    def __init__(
        self, move: MoveBranch | Node[MoveBranch], *, after: Iterable[Node[object]] = ()
    ) -> None:
        super().__init__(after)
        self.move = lift(move)

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.move,)

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        # git refuses to move over a branch checked out in another worktree.
        return _WRITER_READS | {WORKTREES}

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        move = self.move.get()
        return (
            _branch_ref(move.old),
            _branch_ref(move.new),
            BranchConfig(move.old),
            BranchConfig(move.new),
            _HEAD,
            WORKTREES,
        )

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            branch(plan.git, move=node.move.get())
            plan.set_result(node, None)

    @override
    def describe(self) -> str:
        return f"BranchMove {shown(self.move, lambda move: f'{move.old} {move.new}')}"

    @override
    def __repr__(self) -> str:
        return f"BranchMove({self.move!r})"


class BranchSetUpstream(Effect[None]):
    """Set a branch's upstream, or remove it (a SetUpstream), as `branch(set_upstream=...)`
    does (a git each: git sets one a process). It writes the branch's config section, and no
    ref, so runs no hook; and reads the branch, the upstream's ref (as `rev_reads` finds a
    name), config besides the branches' sections (which remote's fetch refspecs it falls
    under), and HEAD (config depends on its branch). A name git would expand (`@{-1}`) fails
    it."""

    def __init__(
        self, set_upstream: SetUpstream | Node[SetUpstream], *, after: Iterable[Node[object]] = ()
    ) -> None:
        super().__init__(after)
        self.set_upstream = lift(set_upstream)

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.set_upstream,)

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        given = self.set_upstream.get()
        found = _WRITER_READS | {_branch_ref(given.branch)}
        if given.upstream is None:
            return found
        revision_arg(given.upstream)
        return found | _name_reads_of(given.upstream)

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return (BranchConfig(self.set_upstream.get().branch),)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            branch(plan.git, set_upstream=node.set_upstream.get())
            plan.set_result(node, None)

    @override
    def describe(self) -> str:
        def text(set_upstream: SetUpstream) -> str:
            upstream = set_upstream.upstream
            return f"{set_upstream.branch} {'--unset' if upstream is None else upstream}"

        return f"BranchSetUpstream {shown(self.set_upstream, text)}"

    @override
    def __repr__(self) -> str:
        return f"BranchSetUpstream({self.set_upstream!r})"


def _name_reads_of(name: str) -> frozenset[Resource]:
    """What finding the ref `name` reads (`rev_reads` of a str is never undeclared)."""
    found = rev_reads(name)
    assert found is not None
    return found


class SymbolicRefWrite(RefWrite[None]):
    """Make the ref `ref` symbolic, pointing at `target`, `message` in its reflog, as
    `symbolic_ref`'s write does (a git each: git writes one a process). HEAD changes without
    a checkout.

    A plan takes only refs named HEAD to be symbolic (see docs/plan.md, Assumptions), as
    what a read of a ref declares depends on it: so `ref` must be HEAD, or end in `/HEAD`,
    and a remote's (`refs/remotes/<remote>/HEAD`) must point under `refs/remotes/<remote>/`;
    else it fails, with a ValueError, before git runs. It writes the ref (and its reflog),
    which every read of it, or through it, declares; and reads nothing of the target, which
    needn't exist."""

    def __init__(
        self,
        ref: str | Node[str],
        target: str | Node[str],
        *,
        message: str | None | Node[str | None] = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(after)
        self.ref = lift(ref)
        self.target = lift(target)
        self.message = lift(message)

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.ref, self.target, self.message)

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return _WRITER_READS

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        ref, target = self.ref.get(), self.target.get()
        if ref != "HEAD" and not ref.endswith("/HEAD"):
            raise ValueError(f"a plan takes only refs named HEAD to be symbolic, not {ref!r}")
        if ref.startswith("refs/remotes/") and not target.startswith(ref.removesuffix("HEAD")):
            raise ValueError(f"a plan takes {ref!r} to point under its remote's refs: {target!r}")
        return (LocalRef(ref),)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            symbolic_ref(plan.git, node.ref.get(), node.target.get(), message=node.message.get())
            plan.set_result(node, None)

    @override
    def describe(self) -> str:
        return described("SymbolicRefWrite", self.ref, self.target)

    @override
    def __repr__(self) -> str:
        return f"SymbolicRefWrite({self.ref!r}, {self.target!r})"


class VerifyRefs(Effect[None]):
    """Check that each ref of `refs` is where it maps to (a `Rev`; None: that it doesn't
    exist), and that git can lock it, as a `ref_transaction` that verifies them, prepares,
    then aborts, changing nothing (the reference-transaction hook runs, as prepared then
    aborted, and may refuse). Fails with git's GitError if not. A guard: a node that must run
    only once it passed takes it as an input, or `after=` it, as any node not ordered after
    it may run before it.

    The VerifyRefs of a round are one transaction; where git fails it, each runs again alone
    (see run_isolated), so only the culprit fails. It reads each ref (what a ref named HEAD
    points at too: git verifies through it), what its revisions read, config besides the
    branches' sections and HEAD; it writes nothing (a lock it takes it lets go of). Under the
    plan's assumption of no concurrent writers, a check followed by an UpdateRef `after=` it
    is what one transaction of both would be. Use `RefTransaction` to verify and update
    atomically with other writers. It can't run with a `FakeGit`, which can't start a ref
    transaction."""

    runs_hooks = True

    def __init__(
        self,
        refs: Mapping[str, Rev | None] | Node[Mapping[str, Rev | None]],
        *,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(after)
        self.refs = lift(refs)

    @property
    @override
    def logged_if_unused(self) -> bool:
        """A check is kept for what it checks: its result (None) is never wanted."""
        return False

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.refs,)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return None

    @override
    def reads(self, plan: Plan) -> Iterable[Resource] | None:
        refs = self.refs.get()
        revs = _revs_reads(refs.values())
        if revs is None:
            return None
        return _WRITER_READS | revs | {found for ref in refs for found in ref_reads(ref)}

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        def check(node: Self) -> None:
            for ref, old in node.refs.get().items():
                _check_ref(ref)
                if old is not None:
                    revision_arg(old)

        def run(group: Sequence[Self]) -> list[None]:
            # A ref verified twice alike once: git takes a ref once a transaction.
            pairs = dict.fromkeys(
                (ref, old) for node in group for ref, old in node.refs.get().items()
            )
            with ref_transaction(plan.git) as transaction:
                for ref, old in pairs:
                    transaction.verify(ref, old)
                transaction.prepare()
                transaction.abort()
            return [None] * len(group)

        run_isolated(nodes, plan, check, run)

    git_command = "update-ref --stdin"

    @override
    def __repr__(self) -> str:
        return f"VerifyRefs({self.refs!r})"


class RefTransaction(RefWrite[None]):
    """Verify `refs` (each a full refname and its expected revision) and optionally make one
    leased `update` while those refs are locked.

    The update's ref must be omitted from `refs`: its expected value is `update.old`
    (required). None in `refs` or an all-zero `update.old` requires the ref to resolve to
    no object ID. A dangling symbolic ref does for git older than 2.52; git 2.52 and newer
    refuse it ("dangling symref already exists"), as the symbolic ref itself exists and an
    update would clobber it. The transaction prepares and
    commits the update, or prepares and aborts if there is no update. With `--no-deref`,
    Git compares a symbolic ref's resolved object ID and locks the named ref. An update
    replaces or deletes the named ref. Git may reject a transaction that verifies
    `HEAD` and updates the checked-out branch, since the branch update can also update
    the `HEAD` reflog.

    Each node is a separate transaction and declares its locks so it cannot run alongside
    another node that locks an overlapping ref. A `FakeGit` can't start the transaction."""

    git_command = "update-ref --no-deref --stdin"

    def __init__(
        self,
        refs: Mapping[str, Rev | None] | Node[Mapping[str, Rev | None]],
        *,
        update: RefUpdate | None | Node[RefUpdate | None] = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(after)
        self.refs = lift(refs)
        self.update = lift(update)

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.refs, self.update)

    @override
    def reads(self, plan: Plan) -> Iterable[Resource] | None:
        refs = self.refs.get()
        names, revisions = list(refs), list(refs.values())
        if (update := self.update.get()) is not None:
            names.append(update.ref)
            revisions.extend((update.new, update.old))
        revs = _revs_reads(revisions)
        if revs is None:
            return None
        return _WRITER_READS | revs | {found for ref in names for found in ref_reads(ref)}

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        # A verification holds an exclusive lock too, even though it leaves the ref intact.
        yield from (LocalRef(ref) for ref in self.refs.get())
        if (update := self.update.get()) is not None:
            yield LocalRef(update.ref)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        (node,) = nodes
        refs, update = node.refs.get(), node.update.get()
        if update is not None:
            if update.old is None:
                raise ValueError("a RefTransaction update requires an old value")
            if update.ref in refs:
                raise ValueError(f"the update already verifies {update.ref!r}")
        with ref_transaction(plan.git, deref=False) as transaction:
            for ref, old in refs.items():
                transaction.verify(ref, old)
            if update is not None:
                if update.new is None:
                    transaction.delete(update.ref, update.old)
                else:
                    transaction.update(update.ref, update.new, update.old)
            transaction.prepare()
            if update is None:
                transaction.abort()
            else:
                transaction.commit()
        plan.set_result(node, None)

    @override
    def __repr__(self) -> str:
        return f"RefTransaction({self.refs!r}, update={self.update!r})"
