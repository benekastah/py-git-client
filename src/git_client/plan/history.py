"""Nodes that read history: how commits are related (`merge_base`'s modes), the commits a walk
lists (`rev_list`), reflogs (`reflog`, a round's in one git) and patch ids (`patch_id`, a
round's in one call); and what a read of history declares it reads (`history_reads`)."""

from collections.abc import Callable, Hashable, Iterable, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, ClassVar, Self, cast, override

from git_client import revisions as revs
from git_client.ancestry import ForkPoint as ForkPointQuestion
from git_client.ancestry import IsAncestor as IsAncestorQuestion
from git_client.ancestry import merge_base
from git_client.batch import CommitPatches, DiffPatch, patch_id, shared_patch_walks
from git_client.client import GIT_NEEDED, Backend, check_spread, limit_batch_arguments
from git_client.errors import ArgumentListTooLongError, GitError, NeedsGitError
from git_client.history import (
    Commit,
    ReflogEntry,
    Revisions,
    check_reflog_ref,
    rev_list,
    walk_in_process,
    walks_in_process,
)
from git_client.history import reflog as read_reflogs
from git_client.plan import cost as plan_cost
from git_client.plan.arguments import run_argument_batches
from git_client.plan.config import CONFIG_FILES
from git_client.plan.nodes import Node, lift
from git_client.plan.refs import rev_reads
from git_client.plan.resources import (
    CONFIG,
    REPLACE_REFS,
    WORKTREE,
    LocalRef,
    Resource,
    overlap,
)
from git_client.plan.would_be import by_ids

if TYPE_CHECKING:
    from git_client.plan.running import Plan
    from git_client.plan.would_be import State

IN_PROCESS_READS = CONFIG_FILES + 2
"""The small disk reads one in-process read of libgit2's makes, for the plan's costs: it opens
the repository afresh (its config files), then reads refs and objects. Unmeasured."""


def history_reads(*given: object) -> frozenset[Resource] | None:
    """What a read of history through `given` declares it reads: `Rev`s (see `rev_reads`),
    or what holds them (a `Revisions`, a `CommitPatches`, a `DiffPatch`, a diff's pair or
    `MergeBase`, an `AllParents` or a `SymmetricDifference`; None, nothing).

    Every one reads git's config (CONFIG, and HEAD, through includeIf "onbranch:"), which
    changes what such a command answers (e.g. `diff.renameLimit`, `core.abbrev`), and the
    replace refs (REPLACE_REFS), as it reads objects and history past its names; and what
    `rev_reads` says each revision reads: the refs a name may be found as, the objects for one
    that may be an id (a full id reads nothing else, so it hoists past every ref write). None,
    undeclared, for an `IndexPath` (no resource is the index)."""
    found: set[Resource] = {CONFIG, LocalRef("HEAD"), REPLACE_REFS}
    for item in given:
        if not _scan(item, found):
            return None
    return frozenset(found)


def _scan(given: object, found: set[Resource]) -> bool:
    """Add what reading `given` reads to `found`; False where it's undeclared."""
    match given:
        case None:
            return True
        case revs.AllParents():
            return _scan(given.rev, found)
        case revs.SymmetricDifference() | revs.MergeBase():
            return _scan(given.a, found) and _scan(given.b, found)
        case Revisions():
            return all(_scan(item, found) for item in (*given.include, *given.exclude))
        case CommitPatches():
            return _scan(given.revisions, found)
        case DiffPatch():
            return _scan(given.diff, found)
        case tuple():
            items: tuple[object, ...] = given  # pyright: ignore[reportUnknownVariableType]
            return all(_scan(item, found) for item in items)
        case _:
            reads = rev_reads(cast(revs.Rev, given))
            if reads is None:
                return False
            found.update(reads)
            return True


def run_isolated[N: Node[object], R](
    nodes: Sequence[N],
    plan: Plan,
    check: Callable[[N], None],
    run: Callable[[Sequence[N]], Sequence[R]],
    *,
    halt: bool = False,
    split_launch: bool = False,
) -> None:
    """Run a group of `nodes` with one call, `run` (its results in order), so that one member
    that would fail it fails alone: first each is checked (`check`, which raises ValueError or
    TypeError, as the typed function would, before any git starts) and one that doesn't pass
    fails with that error; then if git fails the call (a GitError), each member runs again
    alone, failing or not on its own, which costs more only where a group fails. A batch
    of pure reads without hooks also splits on argument-size launch errors.
    A writer can opt in with `split_launch` when a launch rejection has no effects.

    With `halt` (a write's), members run as if one at a time, in program order (the group's
    order), up to the first that fails: the members after it are left without an outcome
    (`Plan.leave`), as a halt would leave them. So the group runs only the members before the
    first that fails its check, and where git fails their call (which made none of it: a
    transaction), each alone, up to the first git fails."""
    valid: list[N] = []
    for index, node in enumerate(nodes):
        try:
            check(node)
        except (ValueError, TypeError) as error:
            plan.fail(node, error)
            if halt:
                for later in nodes[index + 1 :]:
                    plan.leave(later)
                break
        else:
            valid.append(node)
    if not valid:
        return

    def execute(group: Sequence[N]) -> None:
        try:
            found = run(group)
        except GitError:
            if len(group) == 1:
                raise
            for index, node in enumerate(group):
                if plan.aborting:  # each starts git: give up once the plan says so
                    return
                try:
                    with limit_batch_arguments(False):
                        [result] = run([node])
                except (GitError, ArgumentListTooLongError) as error:
                    plan.fail(node, error)
                    if halt:
                        for later in group[index + 1 :]:
                            plan.leave(later)
                        return
                else:
                    plan.set_result(node, result)
            return
        for node, result in zip(group, found, strict=True):
            plan.set_result(node, result)

    if split_launch or all(node.pure and not node.runs_hooks for node in valid):
        run_argument_batches(valid, plan, execute)
    else:
        execute(valid)


class HistoryRead[T](Node[T]):
    """A read of history: it writes nothing, and reads what its revisions name (see
    `history_reads`), which `_revisions` gives once its inputs are done; and the worktree
    (WORKTREE) where its class `reads_attributes`."""

    reads_attributes: ClassVar[bool] = False
    """Whether git reads the repository's attributes for it (the worktree's `.gitattributes`):
    for diffs, patch ids and merges."""

    @override
    def reads(self, plan: Plan) -> Iterable[Resource] | None:
        found = history_reads(*self._revisions())
        if found is None or not type(self).reads_attributes:
            return found
        return found | {WORKTREE}

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    def _revisions(self) -> Iterable[object]:
        """What the node reads by, its inputs' values."""
        return (input.get() for input in self.inputs())

    @override
    def as_if(self, plan: Plan, state: State) -> Self | None:
        # By ids: a history read's answer is of the objects it reads, not of their names.
        return by_ids(self, state)

    @override
    def reads_head_for_config_only(self) -> bool:
        # history_reads declares HEAD for the config: where no revision reads it besides.
        found: set[Resource] = set()
        if not all(_scan(given, found) for given in self._revisions()):
            return False
        return not overlap(found, [LocalRef("HEAD")])


class InProcessRead[T](HistoryRead[T]):
    """A read libgit2 answers in-process under the client's Backend.SMART (or LIBGIT2), each
    node opening the repository afresh; one git process each under Backend.GIT. The estimate
    takes libgit2 to answer: a fallback to git isn't foreseen."""

    @override
    @classmethod
    def starts_process(cls, plan: Plan) -> bool:
        return plan.git.backend is Backend.GIT

    @override
    @classmethod
    def disk_reads(cls, nodes: Sequence[Node[object]], plan: Plan) -> int:
        return 0 if cls.starts_process(plan) else IN_PROCESS_READS * len(nodes)


class IsAncestor(InProcessRead[bool]):
    """Whether the commit `ancestor` names is in the history of the one `descendant` names
    (`merge_base(is_ancestor=...)`): in-process under Backend.SMART, else one `git merge-base
    --is-ancestor`. Each is a group of its own: git has no form for many pairs, and libgit2
    opens the repository for each."""

    def __init__(self, ancestor: revs.Rev | Node[revs.Rev], descendant: revs.Rev | Node[revs.Rev]):
        self.ancestor = lift(ancestor)
        self.descendant = lift(descendant)

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.ancestor, self.descendant)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            question = IsAncestorQuestion(node.ancestor.get(), node.descendant.get())
            plan.set_result(node, merge_base(plan.git, is_ancestor=question))

    @override
    def __repr__(self) -> str:
        return f"IsAncestor({self.ancestor!r}, {self.descendant!r})"


class MergeBases(InProcessRead[list[str]]):
    """A list of the ids of the best common ancestors of `commits` (`merge_base(*commits,
    all=, octopus=)`), always a list: of one, as git picks it, or with `all` of every one; []
    for none. In-process under Backend.SMART for
    two commits where libgit2 answers; else one `git merge-base`, as always for more than two
    commits or `octopus`. Each is a group of its own (git takes one question a process)."""

    def __init__(
        self, *commits: revs.Rev | Node[revs.Rev], all: bool = False, octopus: bool = False
    ) -> None:
        check_spread(commits, "plan.MergeBases's commits")
        self.commits = tuple(lift(commit) for commit in commits)
        self.all = all
        self.octopus = octopus

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return self.commits

    @override
    @classmethod
    def group_cost(cls, nodes: Sequence[Node[object]], plan: Plan) -> float:
        bases = [node for node in nodes if isinstance(node, MergeBases)]
        by_git = [node for node in bases if node.octopus or len(node.commits) != 2]
        if cls.starts_process(plan):
            by_git = bases
        in_process = len(bases) - len(by_git)
        return (
            plan_cost.process_start() * len(by_git)
            + plan_cost.disk_io() * IN_PROCESS_READS * in_process
            + plan_cost.node_base_cost * len(nodes)
        )

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            commits = [commit.get() for commit in node.commits]
            found = merge_base(plan.git, *commits, all=node.all, octopus=node.octopus)
            plan.set_result(node, found)

    @override
    def __repr__(self) -> str:
        return f"MergeBases{self.commits!r}"


class Independent(InProcessRead[list[str]]):
    """The ids of the `commits` none of the others reach (`merge_base(..., independent=True)`):
    in-process under Backend.SMART, else one `git merge-base --independent` for them all.
    Each is a group of its own (git takes one question a process)."""

    def __init__(self, *commits: revs.Rev | Node[revs.Rev]) -> None:
        check_spread(commits, "plan.Independent's commits")
        self.commits = tuple(lift(commit) for commit in commits)

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return self.commits

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            commits = [commit.get() for commit in node.commits]
            plan.set_result(node, merge_base(plan.git, *commits, independent=True))

    @override
    def __repr__(self) -> str:
        return f"Independent{self.commits!r}"


class ForkPoint(HistoryRead[str | None]):
    """Where the history of `commit` (by default `Head()`, read where it's given) forked from
    the ref `upstream` (`merge_base(fork_point=...)`, which reads upstream's reflog), or None:
    one `git merge-base --fork-point` each, whatever the backend."""

    def __init__(
        self,
        upstream: revs.Rev | Node[revs.Rev],
        commit: revs.Rev | Node[revs.Rev] = revs.Head(),
    ) -> None:
        revs.refuse_none_for_head(commit, "ForkPoint")
        self.upstream = lift(upstream)
        self.commit = lift(commit)

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.upstream, self.commit)

    @override
    def _revisions(self) -> Iterable[object]:
        # upstream is a ref (its reflog is read).
        return (self.upstream.get(), self.commit.get())

    @override
    def as_if(self, plan: Plan, state: State) -> None:
        return None  # it reads upstream's reflog, which a write would add to

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            question = ForkPointQuestion(node.upstream.get(), node.commit.get())
            plan.set_result(node, merge_base(plan.git, fork_point=question))

    @override
    def __repr__(self) -> str:
        return f"ForkPoint({self.upstream!r}, {self.commit!r})"


class RevList(HistoryRead[list[Commit]]):
    """The commits `revisions` describes, as `rev_list` lists them (`max_count`, `reverse`,
    `topo_order`, `messages`, `short_ids` as its). Under Backend.GIT, one `git rev-list`
    each, as git takes one walk a process. Else a round's are one group: libgit2 walks those
    it walks as git does (see `history.walk_in_process`), in-process, and one `rev_list` of
    the commits they list (`Revisions(no_walk=True)`, each once) reads them all, as git
    formats them; each other is one `git rev-list`, which fails alone."""

    def __init__(
        self,
        revisions: Revisions | Node[Revisions],
        *,
        max_count: int | None = None,
        reverse: bool = False,
        topo_order: bool = False,
        messages: bool = False,
        short_ids: bool = False,
    ) -> None:
        self.revisions = lift(revisions)
        self.max_count = max_count
        self.reverse = reverse
        self.topo_order = topo_order
        self.messages = messages
        self.short_ids = short_ids

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.revisions,)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return id(self) if plan.git.backend is Backend.GIT else None

    def _walks_in_process(self, plan: Plan) -> bool:
        """Whether libgit2 is to walk it, as the estimate takes it (see walks_in_process)."""
        return (
            plan.git.backend is not Backend.GIT
            and self.revisions.done
            and walks_in_process(
                self.revisions.get(), max_count=self.max_count, topo_order=self.topo_order
            )
        )

    @override
    @classmethod
    def group_cost(cls, nodes: Sequence[Node[object]], plan: Plan) -> float:
        lists = [node for node in nodes if isinstance(node, RevList)]
        walked = sum(node._walks_in_process(plan) for node in lists)
        # A rev-list each walk git walks, and one for the commits of all libgit2 walks.
        starts = len(lists) - walked + (1 if walked else 0)
        return (
            plan_cost.process_start() * starts
            + plan_cost.disk_io() * IN_PROCESS_READS * walked
            + plan_cost.node_base_cost * len(nodes)
        )

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        walked: dict[Self, list[str]] = {}
        for node in nodes:
            if plan.aborting:  # each may start git: give up once the plan says so
                return
            try:
                ids = walk_in_process(
                    plan.git,
                    node.revisions.get(),
                    max_count=node.max_count,
                    reverse=node.reverse,
                    topo_order=node.topo_order,
                )
                if ids is not GIT_NEEDED:
                    walked[node] = ids
                    continue
                found = rev_list(
                    plan.git,
                    node.revisions.get(),
                    max_count=node.max_count,
                    reverse=node.reverse,
                    topo_order=node.topo_order,
                    messages=node.messages,
                    short_ids=node.short_ids,
                )
            except (ArgumentListTooLongError, GitError, NeedsGitError) as error:
                plan.fail(node, error)
            else:
                plan.set_result(node, found)
        commits = list(dict.fromkeys(commit for ids in walked.values() for commit in ids))
        if not commits:
            for node in walked:
                plan.set_result(node, [])
            return
        # Each commit as git formats it, by its full id, whatever order git gives them in.
        read = rev_list(
            plan.git,
            Revisions(commits, no_walk=True),
            messages=any(node.messages for node in walked),
            short_ids=any(node.short_ids for node in walked),
        )
        by_id = {commit.id: commit for commit in read}
        for node, ids in walked.items():
            plan.set_result(
                node,
                [
                    replace(
                        by_id[commit],
                        message=by_id[commit].message if node.messages else None,
                        short_id=by_id[commit].short_id if node.short_ids else None,
                    )
                    for commit in ids
                ],
            )

    @override
    def __repr__(self) -> str:
        return f"RevList({self.revisions!r})"


class RevCount(InProcessRead[int]):
    """How many commits `revisions` describes, at most `max_count` (`rev_list(count=True)`;
    `max_count=1` asks whether there are any): in-process under Backend.SMART where libgit2
    walks as git does (see `history.walks_in_process`), else one `git rev-list --count`. Each
    is a group of its own (git takes one walk a process, and libgit2 opens the repository for
    each)."""

    def __init__(
        self, revisions: Revisions | Node[Revisions], *, max_count: int | None = None
    ) -> None:
        self.revisions = lift(revisions)
        self.max_count = max_count

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.revisions,)

    @override
    @classmethod
    def group_cost(cls, nodes: Sequence[Node[object]], plan: Plan) -> float:
        counts = [node for node in nodes if isinstance(node, RevCount)]
        by_git = [
            node
            for node in counts
            if cls.starts_process(plan)
            or (
                node.revisions.done
                and not walks_in_process(node.revisions.get(), max_count=node.max_count)
            )
        ]
        in_process = len(counts) - len(by_git)
        return (
            plan_cost.process_start() * len(by_git)
            + plan_cost.disk_io() * IN_PROCESS_READS * in_process
            + plan_cost.node_base_cost * len(nodes)
        )

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            if plan.aborting:
                return
            try:
                found = rev_list(
                    plan.git, node.revisions.get(), count=True, max_count=node.max_count
                )
            except ArgumentListTooLongError as error:
                plan.fail(node, error)
            else:
                plan.set_result(node, found)

    @override
    def __repr__(self) -> str:
        return f"RevCount({self.revisions!r})"


class Reflog(HistoryRead[list[ReflogEntry]]):
    """The reflog of the ref `ref` (a full name, as `reflog` takes it), newest first; [] for a
    ref with none. A round's Reflogs are one `reflog`, one `git log --walk-reflogs` for all
    of them. A name `reflog` refuses fails alone, and where git fails the call (a ref that
    names nothing), each runs again alone (see run_isolated).
    It reads what `history_reads` says of its ref: the refs git's rules may find it as; for
    HEAD, every ref too, as HEAD's reflog grows as its branch moves."""

    def __init__(self, ref: str | Node[str]) -> None:
        self.ref = lift(ref)

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.ref,)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return None

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        def check(node: Self) -> None:
            check_reflog_ref(node.ref.get())

        def run(group: Sequence[Self]) -> list[list[ReflogEntry]]:
            found = read_reflogs(plan.git, *(node.ref.get() for node in group))
            return [list(found[node.ref.get()]) for node in group]

        run_isolated(nodes, plan, check, run)

    git_command = "log --walk-reflogs"

    @override
    def as_if(self, plan: Plan, state: State) -> None:
        return None  # a write would add to the reflog what a dry run can't say

    @override
    def __repr__(self) -> str:
        return f"Reflog({self.ref!r})"


class PatchId(HistoryRead[list[tuple[str, str]]]):
    """The (patch id, commit) of each patch of `spec` (a `CommitPatches` or a `DiffPatch`), as
    `patch_id` gives them. A round's PatchIds are one `patch_id` call: one `git patch-id` for
    all of them. For eligible path-filtered full-diff walks, Git selects the commits and
    generates their whole patches with the other diff-tree requests, once per distinct diff
    and settings. The remaining Git walks use `git log -p`. See `patch_id` for the commands.
    Where git fails the call, each runs again alone (see run_isolated).
    It reads the repository's attributes too (the worktree's `.gitattributes`: WORKTREE)."""

    reads_attributes = True

    def __init__(self, spec: CommitPatches | DiffPatch | Node[CommitPatches | DiffPatch]) -> None:
        self.spec = lift(spec)

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.spec,)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return None

    @override
    @classmethod
    def group_cost(cls, nodes: Sequence[Node[object]], plan: Plan) -> float:
        specs = [node.spec.get() for node in nodes if isinstance(node, PatchId) and node.spec.done]
        by_git = plan.git.backend is Backend.GIT
        shared = shared_patch_walks(specs)
        walks = {spec.revisions for spec in shared}
        logs = 0
        diffs: set[tuple[bool, int]] = set()
        explicit = False
        for spec in specs:
            if isinstance(spec, DiffPatch):
                explicit = True
            elif spec not in shared and (by_git or not walks_in_process(spec.revisions)):
                logs += 1
                continue
            diffs.add((spec.reverse, spec.context))
        # A patch-id, each Git walk, a diff-tree per setting, and the object format and
        # explicit name resolution (both usually in-process under Backend.SMART).
        starts = 1 + len(walks) + logs + len(diffs) + (by_git and explicit) + by_git
        reads = 0 if by_git else IN_PROCESS_READS * (1 + explicit)
        return (
            plan_cost.process_start() * starts
            + plan_cost.disk_io() * reads
            + plan_cost.node_base_cost * len(nodes)
        )

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        def check(node: Self) -> None:
            del node  # a spec checks itself as it's made

        def run(group: Sequence[Self]) -> list[list[tuple[str, str]]]:
            return patch_id(plan.git, [node.spec.get() for node in group])

        run_isolated(nodes, plan, check, run)

    git_command = "patch-id"

    @override
    def __repr__(self) -> str:
        return f"PatchId({self.spec!r})"
