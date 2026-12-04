"""Nodes that replay patches in their own temporary index (`read_tree`, `apply` and
`write_tree`): what a tool asks to tell whether commits are a rebased copy of others,
without a worktree."""

from collections.abc import Hashable, Iterable, Iterator, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from typing import TYPE_CHECKING, Self, cast, override

from git_client.batch import rev_parse
from git_client.client import Backend
from git_client.diffs import FilePatch, Patch, diff_tree
from git_client.errors import ConflictError, PatchFailedError
from git_client.index import TemporaryIndex, apply_from_top, read_tree, write_tree
from git_client.plan import cost as plan_cost
from git_client.plan.history import IN_PROCESS_READS, HistoryRead
from git_client.plan.nodes import Node, lift, shown
from git_client.plan.resources import OBJECTS, Resource
from git_client.revisions import Peel, Rev, revision_arg

if TYPE_CHECKING:
    from git_client.plan.running import Plan

type PatchText = bytes | Sequence[FilePatch]
"""A patch as `apply` takes it, or a diff's `FilePatch`es (`DiffTree(..., output=Patch(...))`'s
result), joined."""


@dataclass(frozen=True)
class AppliedPatches:
    """What `ApplyPatches` did: the id of the index's tree after each patch that applied, in
    order (`trees`), and, if one didn't, the error `apply` raised for it (`failed`: a
    PatchFailedError, nothing applied of that patch, or with `three_way` a ConflictError,
    a conflict left), the patch after the last of `trees`; the patches after it aren't
    applied."""

    trees: tuple[str, ...]
    failed: PatchFailedError | ConflictError | None = None

    @property
    def applied(self) -> bool:
        """Whether every patch applied."""
        return self.failed is None


def _patch(text: PatchText) -> bytes:
    """`text` as `apply` takes it."""
    if isinstance(text, bytes):
        return text
    return b"".join(part.patch for part in text)


def _replay_patches(plan: Plan, sources: list[Rev]) -> dict[Rev, bytes | Exception]:
    """Read one step's source patches together, isolating any bad revision."""
    try:
        patches = diff_tree(plan.git, sources, output=Patch(binary=True))
    except Exception as error:  # noqa: BLE001  # report each read's own failure
        if len(sources) == 1:
            return {sources[0]: error}
    else:
        return {source: _patch(patch) for source, patch in zip(sources, patches, strict=True)}

    results: dict[Rev, bytes | Exception] = {}
    for source in sources:
        if plan.aborting:
            break
        try:
            [patch] = diff_tree(plan.git, [source], output=Patch(binary=True))
        except Exception as error:  # noqa: BLE001  # this source alone failed
            results[source] = error
        else:
            results[source] = _patch(patch)
    return results


class ApplyPatches(HistoryRead[AppliedPatches]):
    """Apply `patches` in turn to `tree`'s (a `Rev` naming a tree or a commit; None, an empty
    tree), in a temporary index of the node's own, and give the tree after each
    (`AppliedPatches`): `read_tree(tree, index=)`, then for each patch `apply(patch,
    cached=True, three_way=..., index=)` and `write_tree(index=)`, as a tool does in a `with
    TemporaryIndex(git)` block. Each patch is bytes, as `apply` takes one, or a diff's
    `FilePatch`es, joined (a `DiffTree(commit, output=Patch(binary=True))`'s result: a
    round's DiffTrees are one `git diff-tree --stdin`, all the replays' patches together).

    A patch that doesn't apply (`apply`'s PatchFailedError, or with `three_way` its
    ConflictError) is the result, not a failure: `failed`, the trees before it, and no patch
    after it applied. Any other failure (a tree that names nothing, a patch git can't read)
    fails the node alone, as any read's.

    One node mirrors the `with` block, not each typed function, so that the index is the
    node's alone: made as it starts and removed as it ends, whether it succeeds, fails or is
    interrupted, and read and written by no other node; so the node declares no resource of
    it, and nodes replaying into other indexes are independent (see docs/plan.md, Replaying
    patches).

    It runs alone: a group of its own, and gits of its own (git has no batch form of `apply` or
    `write-tree`): a `git read-tree`, then for each patch a `git apply` (and the `git rev-parse`
    of where the top of the worktree is, which `apply` needs, asked once for all the patches,
    and not where the client's cache knows it) and a `git write-tree` (none for an empty patch
    after another tree: the tree is the one before; its weight counts every patch as one that
    isn't empty). It never shares a git with another node, as no git command applies patches to
    several indexes. Its groups may run in threads beside others (each starts gits): each git it
    runs writes only its own index, a file in a directory of its own (git locks an index as
    `<index>.lock`, beside it: lockfile.c), and objects, which git writes each to a temporary
    file it then links or renames into place, an object that exists already being no error
    (object-file.c's `finalize_object_file`); so two at once, or another git reading objects,
    see what each alone would (`tests/test_plan_index.py` compares them with `optimize=False`).

    What it declares doesn't depend on its patches (`asked_after`: its tree alone), so it
    keeps no node after it from a round while they run: every branch's DiffTrees of a round
    are one git.

    It reads what `tree` names (see `history_reads`), the repository's attributes (WORKTREE: a
    three-way merge reads `.gitattributes`), and the objects (OBJECTS: the patches name the
    blobs they change by id, which a three-way apply reads). It writes trees and blobs to the
    object database, but declares no write of them, as MergeTree doesn't: their ids are known
    only from its result. So it's a read: a dry run runs it (it changes no ref, index or
    worktree of the repository), a Map that adds only reads may add it, and running it again
    does what it did. One caveat: with `core.splitIndex=true`, git writes the shared part of
    any index it writes, this one's too, into the git directory (`sharedindex.<id>` files,
    which git expires as `splitIndex.sharedIndexExpire` says), as `snapshot_tree`'s temporary
    index does: files of git's own, which no ref, index or worktree names."""

    reads_attributes = True

    def __init__(
        self,
        tree: Rev | None | Node[Rev | None],
        patches: Iterable[PatchText | Node[bytes] | Node[list[FilePatch]]],
        *,
        three_way: bool = False,
    ) -> None:
        self.tree = lift(tree)
        self.patches = tuple(cast(Node[PatchText], lift(patch)) for patch in patches)
        self.three_way = three_way

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.tree, *self.patches)

    @override
    def asked_after(self) -> Iterable[Node[object]]:
        return (self.tree,)  # what it reads, and its group, don't depend on its patches

    @override
    def _revisions(self) -> Iterable[object]:
        return (self.tree.get(),)

    @override
    def reads(self, plan: Plan) -> Iterable[Resource] | None:
        found = super().reads(plan)
        return None if found is None else {*found, OBJECTS}

    @override
    @classmethod
    def group_cost(cls, nodes: Sequence[Node[object]], plan: Plan) -> float:
        starts = sum(node._processes(plan) for node in nodes if isinstance(node, ApplyPatches))
        return plan_cost.process_start() * starts + plan_cost.node_base_cost * len(nodes)

    def _processes(self, plan: Plan) -> int:
        """The gits the node starts, each patch taken to apply, and not to be empty (which
        isn't known till its input has run, and the weight of a node mustn't change as it
        runs): a read-tree, an apply and a write-tree for each patch, and the one rev-parse of
        where the top of the worktree is that the applies need (none where the client's cache
        knows it: the estimate takes it not to)."""
        patches = len(self.patches)
        return 1 + 2 * patches + min(patches, 1)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            tree = node.tree.get()
            if tree is not None:
                revision_arg(tree)  # raises for a str that isn't a name, before any git
            patches = [_patch(patch.get()) for patch in node.patches]
            if plan.aborting:
                return
            with TemporaryIndex(plan.git) as index:
                read_tree(plan.git, tree, index=index)
                trees: list[str] = []
                failed: PatchFailedError | ConflictError | None = None
                last: str | None = None
                cdup: str | None = None  # asked once, for the first patch that isn't empty
                for patch in patches:
                    if plan.aborting:  # each starts git: give up once the plan says so
                        return
                    if patch:
                        if cdup is None:
                            cdup = plan.git.cdup()
                            if plan.aborting:
                                return
                        try:
                            apply_from_top(
                                plan.git,
                                cdup,
                                patch,
                                cached=True,
                                three_way=node.three_way,
                                index=index,
                            )
                        except (PatchFailedError, ConflictError) as error:
                            failed = error
                            break
                        last = None
                    if last is None:
                        last = write_tree(plan.git, index=index)
                    trees.append(last)
            plan.set_result(node, AppliedPatches(tuple(trees), failed))

    git_command = "apply --cached"

    @override
    def describe(self) -> str:
        count = len(self.patches)
        noun = "patch" if count == 1 else "patches"
        tree = self.tree if self.tree.done and self.tree.get() is None else None
        onto = "an empty tree" if tree is not None else shown(self.tree)
        three_way = " --3way" if self.three_way else ""
        return f"ApplyPatches {count} {noun} onto {onto}{three_way}"

    @override
    def __repr__(self) -> str:
        return f"ApplyPatches({self.tree!r}, {len(self.patches)} patches)"


class CompareReplayedTrees(HistoryRead[bool]):
    """Replay each `(source, expected)` pair in order onto `tree` (None for an empty tree).
    Read the source commit's full binary patch, apply it three-way to the temporary index,
    and compare the resulting tree with the expected commit's tree before reading the next
    pair. Comparisons ready together share a diff-tree for each step they reach. The pairs'
    revisions are resolved as needed, with `Head()` or `CurrentBranch()` read where given
    (see plan.head).

    Return False on the first different tree (including a missing expected tree) or
    PatchFailedError from applying a patch. A ConflictError or other Git error fails the
    node. Like ApplyPatches, this is a read with its own temporary index and runs during
    a dry run."""

    reads_attributes = True
    git_command = "apply --cached --3way"

    def __init__(
        self, tree: Rev | None | Node[Rev | None], pairs: Iterable[tuple[Rev, Rev]]
    ) -> None:
        self.tree = lift(tree)
        given = tuple(pairs)
        self._count = len(given)  # its weight's, known before a ReadHead of them has run
        self.pairs = lift(given)

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.tree, self.pairs)

    @override
    def _revisions(self) -> Iterable[object]:
        return (self.tree.get(), *self.pairs.get())

    @override
    def reads(self, plan: Plan) -> Iterable[Resource] | None:
        found = super().reads(plan)
        return None if found is None else {*found, OBJECTS}

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return None

    @override
    @classmethod
    def group_cost(cls, nodes: Sequence[Node[object]], plan: Plan) -> float:
        counts = [node._count for node in nodes if isinstance(node, CompareReplayedTrees)]
        pairs = sum(counts)
        by_git = plan.git.backend is Backend.GIT
        # One read-tree per index, one diff-tree per step (and a CatFile under Git),
        # then cdup, apply, write-tree and, under Git, a lookup per pair.
        starts = len(counts) + (1 + by_git) * max(counts, default=0) + (3 + by_git) * pairs
        reads = 0 if by_git else 2 * IN_PROCESS_READS * pairs
        return (
            plan_cost.process_start() * starts
            + plan_cost.disk_io() * reads
            + plan_cost.node_base_cost * len(nodes)
        )

    @staticmethod
    def _compare_step(
        plan: Plan, index: TemporaryIndex, patch: bytes, expected: Rev
    ) -> bool | None:
        try:
            index.apply(patch, three_way=True)
        except PatchFailedError:
            return False
        if plan.aborting:
            return None
        actual = index.write_tree()
        if plan.aborting:
            return None
        [expected_tree] = rev_parse(plan.git, Peel(expected, "tree"))
        return actual == expected_tree

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        with ExitStack() as resources:
            pending: dict[Self, tuple[TemporaryIndex, Iterator[tuple[Rev, Rev]]]] = {}
            for node in nodes:
                if plan.aborting:
                    return
                try:
                    index = resources.enter_context(TemporaryIndex(plan.git))
                    index.read_tree(node.tree.get())
                except Exception as error:  # noqa: BLE001  # this index alone failed
                    plan.fail(node, error)
                else:
                    pending[node] = (index, iter(node.pairs.get()))

            while pending and not plan.aborting:
                step: list[tuple[Self, TemporaryIndex, Rev, Rev]] = []
                for node, (index, pairs) in list(pending.items()):
                    if (pair := next(pairs, None)) is None:
                        plan.set_result(node, True)
                        del pending[node]
                    else:
                        source, expected = pair
                        try:
                            revision_arg(source)
                        except (TypeError, ValueError) as error:
                            plan.fail(node, error)
                            del pending[node]
                            continue
                        step.append((node, index, source, expected))
                if not step:
                    break
                patches = _replay_patches(
                    plan, list(dict.fromkeys(source for _, _, source, _ in step))
                )
                for node, index, source, expected in step:
                    if plan.aborting:
                        return
                    patch = patches[source]
                    try:
                        if isinstance(patch, Exception):
                            raise patch
                        matches = cls._compare_step(plan, index, patch, expected)
                    except Exception as error:  # noqa: BLE001  # report this replay's failure
                        plan.fail(node, error)
                        del pending[node]
                    else:
                        if matches is False:
                            plan.set_result(node, False)
                            del pending[node]

    @override
    def describe(self) -> str:
        return f"CompareReplayedTrees {self._count} commit pairs onto {shown(self.tree)}"

    @override
    def __repr__(self) -> str:
        return f"CompareReplayedTrees({self.tree!r}, {self._count} pairs)"
