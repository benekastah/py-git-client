"""Nodes that read trees and objects, or merge them: merges without a worktree
(`merge_tree`, a round's in one git), what diffs change (`diff_tree`, a round's of one kind in
one call), what a tree holds (`ls_tree`) and objects' contents (a round's through one
CatFile)."""

from collections.abc import Hashable, Iterable, Sequence
from typing import TYPE_CHECKING, Literal, Self, cast, overload, override

from git_client.cat_file import CatFile, ObjectType
from git_client.client import OBJECT_ID, Backend
from git_client.diffs import (
    Diff,
    FilePatch,
    LineChange,
    Patch,
    TreeChange,
    TreeEntry,
    diff_tree,
    ls_tree,
)
from git_client.errors import GitError
from git_client.merging import Merge, MergeTreeResult, merge_tree
from git_client.plan import cost as plan_cost
from git_client.plan.history import IN_PROCESS_READS, HistoryRead, InProcessRead, run_isolated
from git_client.plan.nodes import Node, lift
from git_client.revisions import MergeBase, Rev, revision_arg

if TYPE_CHECKING:
    from git_client.plan.running import Plan


def _is_id(rev: object) -> bool:
    """Whether `rev` is a full object id, or None: what merge_tree resolves no name for."""
    return rev is None or (isinstance(rev, str) and OBJECT_ID.fullmatch(rev) is not None)


class MergeTree(HistoryRead[MergeTreeResult]):
    """Merge `pair` (ours, theirs: each a `Rev`), or a `Merge`, as `merge_tree` does: its
    MergeTreeResult, which says why where git couldn't merge it (e.g. unrelated histories, or
    a name that names nothing). A round's MergeTrees are one `merge_tree`: one CatFile for
    the names that aren't full object ids (in-process under Backend.SMART, where libgit2
    answers; one `git cat-file` under Backend.GIT; none for ids alone), and one `git
    merge-tree --stdin` (and one more after each pair git can't merge). A pair merge_tree
    refuses (not two, or a str that isn't only a name) fails alone; where git fails the call,
    each runs again alone (see run_isolated). It needs git 2.38, as merge_tree does: on 2.38, whose merge-tree takes no
    `--stdin`, each pair takes a process of its own.

    It reads what its revisions name (see `history_reads`: a full id reads the objects,
    OBJECTS, as it may name one a later node adds, a fetch's; a name, the refs it may be found
    as). It writes the merged trees and blobs to the object database, but declares no write of
    them: their ids are known only from its result (they're a merge's), so only a node that
    takes its result can read them, which waits for it anyway; and declared, every MergeTree
    would wait for the one before it, reading what it writes, so no two would share a
    process. It reads the repository's attributes too (the worktree's `.gitattributes`:
    WORKTREE)."""

    reads_attributes = True

    def __init__(self, pair: tuple[Rev, Rev] | Merge | Node[tuple[Rev, Rev] | Merge]) -> None:
        self.pair = lift(pair)

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.pair,)

    @override
    def _revisions(self) -> Iterable[object]:
        pair = self.pair.get()
        return (pair.ours, pair.theirs, pair.base) if isinstance(pair, Merge) else pair

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return None

    @override
    @classmethod
    def group_cost(cls, nodes: Sequence[Node[object]], plan: Plan) -> float:
        named = any(
            isinstance(node, MergeTree)
            and node.pair.done
            and any(not _is_id(rev) for rev in node._revisions())
            for node in nodes
        )
        by_git = plan.git.backend is Backend.GIT
        # The merge-tree, after a CatFile for the names, in-process but under Backend.GIT.
        starts = 1 + (1 if named and by_git else 0)
        reads = IN_PROCESS_READS if named and not by_git else 0
        return (
            plan_cost.process_start() * starts
            + plan_cost.disk_io() * reads
            + plan_cost.node_base_cost * len(nodes)
        )

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        def check(node: Self) -> None:
            pair = node.pair.get()
            revs = (pair.ours, pair.theirs, pair.base) if isinstance(pair, Merge) else pair
            if not isinstance(pair, Merge) and len(pair) != 2:
                raise ValueError(f"a pair is two revisions, not {pair!r}")
            for rev in revs:
                if rev is not None:
                    revision_arg(rev)  # raises for a str that isn't a name

        def run(group: Sequence[Self]) -> list[MergeTreeResult]:
            return merge_tree(plan.git, [node.pair.get() for node in group])

        run_isolated(nodes, plan, check, run)

    git_command = "merge-tree --stdin"

    @override
    def __repr__(self) -> str:
        return f"MergeTree({self.pair!r})"


class DiffTree[T](HistoryRead[list[T]]):
    """What `diff` changes, as `diff_tree` gives it with `output` ("raw", TreeChanges;
    "numstat", LineChanges; or a `Patch`, FilePatches) and its other options. A round's
    DiffTrees with the same options are one `diff_tree`: a CatFile (in-process under
    Backend.SMART) to resolve their names, and one `git diff-tree --stdin`. One that isn't a
    diff fails alone, and where git fails the call (a name that names nothing, say), each
    runs again alone (see run_isolated). It reads the repository's attributes too (the
    worktree's `.gitattributes`: WORKTREE)."""

    reads_attributes = True

    @overload
    def __init__(
        self: DiffTree[TreeChange],
        diff: Diff | Node[Diff],
        *,
        output: Literal["raw"] = "raw",
        renames: bool = True,
        ignore_submodules: bool = False,
        paths: Sequence[str] = (),
        pathspecs: Sequence[str] = (),
    ) -> None: ...
    @overload
    def __init__(
        self: DiffTree[LineChange],
        diff: Diff | Node[Diff],
        *,
        output: Literal["numstat"],
        renames: bool = True,
        ignore_submodules: bool = False,
        paths: Sequence[str] = (),
        pathspecs: Sequence[str] = (),
    ) -> None: ...
    @overload
    def __init__(
        self: DiffTree[FilePatch],
        diff: Diff | Node[Diff],
        *,
        output: Patch,
        renames: bool = True,
        ignore_submodules: bool = False,
        paths: Sequence[str] = (),
        pathspecs: Sequence[str] = (),
    ) -> None: ...
    def __init__(
        self,
        diff: Diff | Node[Diff],
        *,
        output: Literal["raw", "numstat"] | Patch = "raw",
        renames: bool = True,
        ignore_submodules: bool = False,
        paths: Sequence[str] = (),
        pathspecs: Sequence[str] = (),
    ) -> None:
        self.diff = lift(diff)
        self.output = output
        self.renames = renames
        self.ignore_submodules = ignore_submodules
        self.paths = tuple(paths)
        self.pathspecs = tuple(pathspecs)

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.diff,)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return self.output, self.renames, self.ignore_submodules, self.paths, self.pathspecs

    @override
    @classmethod
    def group_cost(cls, nodes: Sequence[Node[object]], plan: Plan) -> float:
        by_git = plan.git.backend is Backend.GIT
        merge_bases = any(
            isinstance(node, DiffTree) and node.diff.done and isinstance(node.diff.get(), MergeBase)
            for node in nodes
        )
        # The diff-tree, after a CatFile and a rev-parse for the merge bases, in-process but
        # under Backend.GIT.
        starts = 1 + (1 + merge_bases if by_git else 0)
        reads = 0 if by_git else IN_PROCESS_READS
        return (
            plan_cost.process_start() * starts
            + plan_cost.disk_io() * reads
            + plan_cost.node_base_cost * len(nodes)
        )

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        first = nodes[0]

        def check(node: Self) -> None:
            diff = node.diff.get()
            revs = (diff.a, diff.b) if isinstance(diff, MergeBase) else diff
            for rev in revs if isinstance(revs, tuple) else (revs,):
                revision_arg(rev)  # raises for what isn't a revision

        def run(group: Sequence[Self]) -> Sequence[Sequence[object]]:
            return diff_tree(
                plan.git,
                [node.diff.get() for node in group],
                # Each overload's output: the node's, which its own overload took.
                output=cast(Literal["raw"], first.output),
                renames=first.renames,
                ignore_submodules=first.ignore_submodules,
                paths=first.paths,
                pathspecs=first.pathspecs,
            )

        run_isolated(nodes, plan, check, run)

    git_command = "diff-tree --stdin"

    @override
    def __repr__(self) -> str:
        return f"DiffTree({self.diff!r}, output={self.output!r})"


class LsTree(InProcessRead[list[TreeEntry]]):
    """The entries of `tree`, as `ls_tree` gives them (`paths` and `recursive` as its):
    in-process under Backend.SMART without paths, else one `git ls-tree` each, as git takes
    one tree a process."""

    def __init__(
        self, tree: Rev | Node[Rev], paths: Sequence[str] = (), *, recursive: bool = False
    ) -> None:
        self.tree = lift(tree)
        self.paths = tuple(paths)
        self.recursive = recursive

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.tree,)

    @override
    @classmethod
    def group_cost(cls, nodes: Sequence[Node[object]], plan: Plan) -> float:
        by_git = cls.starts_process(plan)
        processes = sum(1 for n in nodes if by_git or (isinstance(n, LsTree) and n.paths))
        in_process = len(nodes) - processes
        return (
            plan_cost.process_start() * processes
            + plan_cost.disk_io() * IN_PROCESS_READS * in_process
            + plan_cost.node_base_cost * len(nodes)
        )

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            found = ls_tree(plan.git, node.tree.get(), node.paths, recursive=node.recursive)
            plan.set_result(node, found)

    @override
    def __repr__(self) -> str:
        return f"LsTree({self.tree!r})"


class ReadObject(InProcessRead[tuple[str, bytes] | None]):
    """The type and content of the object `rev` names (e.g. a file at a commit,
    `TreePath(commit, "path")`), as a `CatFile` reads it, peeled to `type` if given (else
    WrongTypeError); None if `rev` names nothing. A round's ReadObjects are one CatFile: one
    `git cat-file --batch-command` under Backend.GIT, in-process under Backend.SMART where
    libgit2 answers (full ids, and the syntax `rev_parse` answers). Each fails alone, with
    the error git gave its request."""

    def __init__(self, rev: Rev | Node[Rev], type: ObjectType | None = None) -> None:
        self.rev = lift(rev)
        self.type: ObjectType | None = type

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.rev,)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return None

    @override
    @classmethod
    def group_cost(cls, nodes: Sequence[Node[object]], plan: Plan) -> float:
        # One CatFile process for the group, or each node's read in-process.
        if cls.starts_process(plan):
            return plan_cost.process_start() + plan_cost.node_base_cost * len(nodes)
        return super().group_cost(nodes, plan)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        with CatFile(plan.git) as cat_file:
            for node in nodes:
                # After a request git failed, the next may start another cat-file.
                if plan.aborting:
                    return
                try:
                    info = cat_file.info(node.rev.get())
                    found = None if info is None else cat_file.read(info.id, node.type)
                except GitError as error:
                    plan.fail(node, error)
                else:
                    plan.set_result(node, found)

    git_command = "cat-file --batch-command"

    @override
    def __repr__(self) -> str:
        return f"ReadObject({self.rev!r})"
