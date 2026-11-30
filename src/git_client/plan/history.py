"""Nodes that read history: how commits are related (`merge_base`'s modes), the commits a walk
lists (`rev_list`), reflogs (`reflog`, a round's in one git) and patch ids (`patch_id`, a
round's in one call); and what a revision read declares it reads (`revision_reads`)."""

import re
from collections.abc import Callable, Hashable, Iterable, Sequence
from typing import TYPE_CHECKING, Self, override

from git_client import revisions as revs
from git_client.ancestry import ForkPoint as ForkPointQuestion
from git_client.ancestry import IsAncestor as IsAncestorQuestion
from git_client.ancestry import merge_base
from git_client.batch import CommitPatches, DiffPatch, patch_id
from git_client.client import OBJECT_ID, Backend
from git_client.errors import GitError
from git_client.history import Commit, ReflogEntry, Revisions, check_reflog_ref, rev_list
from git_client.history import reflog as read_reflogs
from git_client.plan import cost as plan_cost
from git_client.plan.config import CONFIG_FILES
from git_client.plan.nodes import Node, lift
from git_client.plan.resources import (
    ALL_REFS,
    CONFIG,
    OBJECTS,
    REPLACE_REFS,
    LocalRef,
    Resource,
)

if TYPE_CHECKING:
    from git_client.plan.running import Plan

IN_PROCESS_READS = CONFIG_FILES + 2
"""The small disk reads one in-process read of libgit2's makes, for the plan's costs: it opens
the repository afresh (its config files), then reads refs and objects. Unmeasured."""


def revision_reads(*given: object) -> tuple[Resource, ...] | None:
    """What a read of `given` (revisions, `Rev`s, or what holds them: a `Revisions`, a
    `CommitPatches`, a `DiffPatch`, a diff's pair or `MergeBase`, an `AllParents` or a
    `SymmetricDifference`; None, nothing) declares it reads.

    Every one reads git's config (CONFIG, and HEAD, through includeIf "onbranch:") and the
    replace refs (REPLACE_REFS), which change the objects and history git sees by an id. A
    name that may be an object's id, full or abbreviated (4 hex digits or more), reads the
    objects (OBJECTS), as one a later node adds (e.g. a fetch's) names nothing before it: so
    such a read waits for an earlier write of objects. A revision of full object ids only (and
    operators on them, e.g. `Ancestor(<id>, 2)`) reads nothing more: an object never changes,
    so it hoists past every ref write. Any other name (a ref's, short or full, "HEAD",
    `Upstream()`, a `Reflog`...) reads every ref (ALL_REFS): what git finds for it is git's to
    say (a short name's rules, a symbolic ref, which may point at any ref, HEAD's branch). An
    `IndexPath` reads the index, which no resource names: None, undeclared, so nothing moves
    past it."""
    found: set[Resource] = {CONFIG, LocalRef("HEAD"), REPLACE_REFS}
    for item in given:
        if not _scan(item, found):
            return None
    return tuple(sorted(found, key=repr))


# A name that may be an object's id, full or abbreviated (git takes 4 hex digits at least).
_HEX = re.compile(r"[0-9a-fA-F]{4,64}")


def _scan(given: object, found: set[Resource]) -> bool:
    """Add what reading `given` reads to `found`; False for the index, which no resource
    names."""
    match given:
        case None:
            return True
        case str():
            if not OBJECT_ID.fullmatch(given):
                found.add(ALL_REFS)
            if _HEX.fullmatch(given):
                found.add(OBJECTS)
            return True
        case revs.Parent() | revs.Ancestor() | revs.Peel() | revs.TreePath() | revs.AllParents():
            return _scan(given.rev, found)
        case revs.SymmetricDifference() | revs.MergeBase():
            return _scan(given.a, found) and _scan(given.b, found)
        case revs.IndexPath():
            return False
        case Revisions():
            return all(_scan(item, found) for item in (*given.include, *given.exclude))
        case CommitPatches():
            return _scan(given.revisions, found)
        case DiffPatch():
            return _scan(given.diff, found)
        case tuple():
            items: tuple[object, ...] = given  # pyright: ignore[reportUnknownVariableType]
            return all(_scan(item, found) for item in items)
        case revs.PreviousBranch():
            found.update((ALL_REFS, OBJECTS))  # HEAD's reflog names a branch, or a commit
            return True
        case _:  # Upstream, Push, Reflog: refs, and config
            found.add(ALL_REFS)
            return True


def run_isolated[N: Node[object], R](
    nodes: Sequence[N],
    plan: Plan,
    check: Callable[[N], None],
    run: Callable[[Sequence[N]], Sequence[R]],
) -> None:
    """Run a group of `nodes` with one call, `run` (its results in order), so that one member
    that would fail it fails alone: first each is checked (`check`, which raises ValueError or
    TypeError, as the typed function would, before any git starts) and one that doesn't pass
    fails with that error; then if git fails the call (a GitError), each member runs again
    alone, failing or not on its own, which costs more only where a group fails."""
    valid: list[N] = []
    for node in nodes:
        try:
            check(node)
        except (ValueError, TypeError) as error:
            plan.fail(node, error)
        else:
            valid.append(node)
    if not valid:
        return
    try:
        found = run(valid)
    except GitError:
        if len(valid) == 1:
            raise
        for node in valid:
            if plan.aborting:  # each starts git: give up once the plan says so
                return
            try:
                [result] = run([node])
            except GitError as error:
                plan.fail(node, error)
            else:
                plan.set_result(node, result)
        return
    for node, result in zip(valid, found, strict=True):
        plan.set_result(node, result)


class HistoryRead[T](Node[T]):
    """A read of history: it writes nothing, and reads what its revisions name (see
    `revision_reads`), which `_revisions` gives once its inputs are done."""

    @override
    def reads(self, plan: Plan) -> Iterable[Resource] | None:
        return revision_reads(*self._revisions())

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    def _revisions(self) -> Iterable[object]:
        """What the node reads by, its inputs' values."""
        return (input.get() for input in self.inputs())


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
    """The best common ancestors of `commits` (`merge_base(*commits, all=, octopus=)`): one,
    as git picks it, or with `all` every one; [] for none. In-process under Backend.SMART for
    two commits where libgit2 answers; else one `git merge-base`, as always for more than two
    commits or `octopus`. Each is a group of its own (git takes one question a process)."""

    def __init__(
        self, *commits: revs.Rev | Node[revs.Rev], all: bool = False, octopus: bool = False
    ) -> None:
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
    """Where the history of `commit` (HEAD if None) forked from the ref `upstream`
    (`merge_base(fork_point=...)`, which reads upstream's reflog), or None: one `git
    merge-base --fork-point` each, whatever the backend."""

    def __init__(
        self,
        upstream: revs.Rev | Node[revs.Rev],
        commit: revs.Rev | None | Node[revs.Rev | None] = None,
    ) -> None:
        self.upstream = lift(upstream)
        self.commit = lift(commit)

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.upstream, self.commit)

    @override
    def _revisions(self) -> Iterable[object]:
        # upstream is a ref (its reflog is read), and no commit is HEAD.
        return (self.upstream.get(), "HEAD" if self.commit.get() is None else self.commit.get())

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
    `topo_order`, `messages`, `short_ids` as its): one `git rev-list` each, whatever the
    backend, as git takes one walk a process."""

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
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            found = rev_list(
                plan.git,
                node.revisions.get(),
                max_count=node.max_count,
                reverse=node.reverse,
                topo_order=node.topo_order,
                messages=node.messages,
                short_ids=node.short_ids,
            )
            plan.set_result(node, found)

    @override
    def __repr__(self) -> str:
        return f"RevList({self.revisions!r})"


class RevCount(HistoryRead[int]):
    """How many commits `revisions` describes, at most `max_count` (`rev_list(count=True)`;
    `max_count=1` asks whether there are any): one `git rev-list --count` each."""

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
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            found = rev_list(plan.git, node.revisions.get(), count=True, max_count=node.max_count)
            plan.set_result(node, found)

    @override
    def __repr__(self) -> str:
        return f"RevCount({self.revisions!r})"


class Reflog(HistoryRead[list[ReflogEntry]]):
    """The reflog of the ref `ref` (a full name, as `reflog` takes it), newest first; [] for a
    ref with none. A round's Reflogs are one `reflog`, one `git log --walk-reflogs` for all
    of them. A name `reflog` refuses fails alone, and where git fails the call (a ref that
    names nothing), each runs again alone (see run_isolated).
    It reads every ref: HEAD's reflog grows as its branch moves, and a name that isn't a
    ref's is read as git's rules for a short one say."""

    def __init__(self, ref: str | Node[str]) -> None:
        self.ref = lift(ref)

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.ref,)

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return CONFIG, LocalRef("HEAD"), REPLACE_REFS, ALL_REFS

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
            return [found[node.ref.get()] for node in group]

        run_isolated(nodes, plan, check, run)

    @override
    def __repr__(self) -> str:
        return f"Reflog({self.ref!r})"


class PatchId(HistoryRead[list[tuple[str, str]]]):
    """The (patch id, commit) of each patch of `spec` (a `CommitPatches` or a `DiffPatch`), as
    `patch_id` gives them. A round's PatchIds are one `patch_id` call: one `git patch-id` for
    all of them, with a `git log -p` for each CommitPatches, and for the DiffPatches a
    `git diff-tree -p --stdin` for each `reverse` and `context` among them, after a CatFile
    (in-process under Backend.SMART) resolves their names. Where git fails the call, each
    runs again alone (see run_isolated).
    It reads the repository's attributes too (the worktree's `.gitattributes`), which only
    nodes that declare nothing write."""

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
        walks = sum(isinstance(spec, CommitPatches) for spec in specs)
        diffs = {(s.reverse, s.context) for s in specs if isinstance(s, DiffPatch)}
        by_git = plan.git.backend is Backend.GIT
        # The patch-id; a log each walk; a diff-tree each kind of diff, after a CatFile,
        # in-process but under Backend.GIT.
        starts = 1 + walks + len(diffs) + (1 if diffs and by_git else 0)
        reads = 0 if by_git or not diffs else IN_PROCESS_READS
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

    @override
    def __repr__(self) -> str:
        return f"PatchId({self.spec!r})"
