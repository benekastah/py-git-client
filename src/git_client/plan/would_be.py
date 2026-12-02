"""What a dry run knows of the writes it doesn't make: the state each would leave (`WouldBe`),
and the state they'd leave together before a node (`State`), which the reads after them answer
as if they had run (see docs/plan.md, Dry runs: "As if the writes had run").

A write a dry run doesn't make (or makes only as its git's dry run, `Fetch`) may say exactly
what it would do to refs and HEAD (`Node.would_be`): the refs it would leave at an id, or
delete, and where HEAD would point; and what else it would write that the dry run can't say
(`besides`: the worktree, the config, the refs a commit would move, ...). A read after such
writes that conflicts with them only through what they say exactly answers as if they had run
(`Node.as_if`): by the ids they'd leave in place of the names of the refs they'd move (a twin
of it, reading by id), by putting theirs in its answer (`ReadHead`), or as it is, where what it
reads is none of theirs (`ForEachRef`).
Whatever it reads still must not conflict with what they write `besides`, or it stays unknown.

This module never decides what git would do: the ids are git's (a fetch's report, a revision
`rev_parse` resolves), and a name is replaced only where it is the full name of a ref the
writes would leave, which git reads as that ref before any other (gitrevisions: the first of
its rules is the name itself)."""

import copy
import enum
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from typing import TYPE_CHECKING, Any, Final, Self, cast, override

from git_client.batch import CommitPatches, DiffPatch, rev_parse
from git_client.history import Revisions
from git_client.merging import Merge
from git_client.plan.nodes import Node, Value, resolved
from git_client.plan.resources import LocalRef, Resource, overlap
from git_client.revisions import (
    AllParents,
    Ancestor,
    CurrentBranch,
    Head,
    MergeBase,
    Parent,
    Peel,
    Rev,
    SymmetricDifference,
    TreePath,
)

if TYPE_CHECKING:
    from git_client.client import ReadOnlyGit
    from git_client.plan.running import Plan


class Unknown(enum.Enum):
    """A value a dry run can't know: a ref a commit would move, say."""

    UNKNOWN = enum.auto()


UNKNOWN: Final = Unknown.UNKNOWN

type RefValue = str | None | Unknown
"""What a ref would be: its id, None if it wouldn't exist, or UNKNOWN."""


@dataclass(frozen=True)
class Branch:
    """HEAD pointing at the branch `ref` (a full name)."""

    ref: str


@dataclass(frozen=True)
class Detached:
    """HEAD detached at `commit` (None on no commit, UNKNOWN if a dry run can't say)."""

    commit: str | None | Unknown


class Keep(enum.Enum):
    """HEAD pointing where it did, at a commit that changes: a commit, merge, ..."""

    KEEP = enum.auto()


KEEP: Final = Keep.KEEP

type HeadState = Branch | Detached
"""Where HEAD points."""


@dataclass(frozen=True)
class WouldBe:
    """What a write a dry run doesn't make would do, as far as it can say exactly (see the
    module): `refs`, each ref it would write by its full name and its id after (None, deleted;
    UNKNOWN, written to what can't be told); `head`, where HEAD would point (None: where it
    did, at the same commit; KEEP: where it did, at another commit); and `besides`, what else
    it would write, which a read after it must not read."""

    refs: Mapping[str, RefValue] = field(default_factory=dict[str, RefValue])
    head: HeadState | Keep | None = None
    besides: frozenset[Resource] = frozenset()


class State:
    """The state the writes a dry run doesn't make would leave, before a node (see the
    module): the refs they'd write (`refs`, by full name: those not in it are as they are),
    where HEAD would point (`head`: None where that can't be told; where none of them moves
    it, as `head_now` reads it, once asked), and what else they'd write (`besides`).
    `config_follows_branch` says whether git's config may depend on HEAD's branch (once
    asked)."""

    def __init__(
        self,
        head_now: Callable[[], HeadState | None],
        config_follows_branch: Callable[[], bool],
    ) -> None:
        self._head_now = head_now
        self._config_follows_branch = config_follows_branch
        self._head: HeadState | None | Unknown = UNKNOWN  # not read yet
        self.refs: dict[str, RefValue] = {}
        self.besides: set[Resource] = set()
        self.moved_head = False  # whether a write would move HEAD (not where it starts)
        self._follows_branch: bool | None = None

    @property
    def head(self) -> HeadState | None:
        if self._head is UNKNOWN:
            self._head = self._head_now()
        return self._head

    @head.setter
    def head(self, head: HeadState | None) -> None:
        self._head = head

    def then(self, would_be: WouldBe) -> None:
        """Take in what the next write in program order would do."""
        for ref in self.refs:
            if overlap(would_be.besides, [LocalRef(ref)]):
                self.refs[ref] = UNKNOWN
        self.refs.update(would_be.refs)
        self.besides |= would_be.besides
        match would_be.head:
            case None:
                pass
            case Keep.KEEP:  # HEAD's branch, or HEAD itself if detached, moves
                if isinstance(self.head, Branch):
                    self.refs[self.head.ref] = UNKNOWN
                elif isinstance(self.head, Detached):
                    self.head = Detached(UNKNOWN)
            case _:
                self.head, self.moved_head = would_be.head, True
        if overlap(would_be.besides, [LocalRef("HEAD")]):
            self.head = None

    def name(self, name: str) -> str | None:
        """What git would read `name` as once the writes had run, as a name or id it reads
        the same now: the id of a ref they'd write (by its full name), HEAD's branch, or
        commit if detached, for "HEAD", else `name` itself. None where that can't be told (a
        ref they'd delete, which git would look for under its other names, or move to an
        unknown id)."""
        if name == "HEAD":
            match self.head:
                case Branch(ref):
                    return self.name(ref)
                case Detached(str() as commit):
                    return commit
                case _:
                    return None
        if name not in self.refs:
            return name
        value = self.refs[name]
        return value if isinstance(value, str) else None

    def resolve(
        self,
        git: ReadOnlyGit,
        rev: Rev,
        reads: Callable[[Rev], Iterable[Resource] | None],
        *,
        peel_to_commit: bool = False,
    ) -> str | None | Unknown:
        """The id `rev` would name once the writes had run, as `rev_parse` gives it after
        substituting (see `substitute`): None where it would name nothing, UNKNOWN where that
        can't be told. `reads` says what reading a revision reads, which mustn't be what they
        write `besides`. With `peel_to_commit`, return the commit the object peels to.
        """
        found = substitute(rev, self.name)
        if found is None:
            return UNKNOWN
        declared = reads(cast(Rev, found))
        if declared is None or self.conflicts(declared, handles_refs=False):
            return UNKNOWN
        [oid] = rev_parse(git, cast(Rev, found))
        if oid is None or not peel_to_commit:
            return oid
        # A suffix can be part of the original revision's search or tree path.
        peeled = Peel(oid, "commit")
        declared = reads(peeled)
        if declared is None or self.conflicts(declared, handles_refs=False):
            return UNKNOWN
        [commit] = rev_parse(git, peeled)
        return commit

    def _reads_refs(self, declared: Iterable[Resource], *, head_for_config_only: bool) -> bool:
        """Whether `declared` may read a ref the writes would write, or HEAD where they move
        it: unless it reads HEAD only for git's config (`head_for_config_only`), which has no
        `includeIf "onbranch:"` to make it follow HEAD's branch."""
        refs: list[Resource] = [LocalRef(ref) for ref in self.refs]
        if self.moved_head and not (head_for_config_only and not self._follows()):
            refs.append(LocalRef("HEAD"))
        return overlap(refs, declared)

    def _follows(self) -> bool:
        if self._follows_branch is None:
            self._follows_branch = self._config_follows_branch()
        return self._follows_branch

    def conflicts(
        self,
        reads: Iterable[Resource],
        *,
        handles_refs: bool,
        head_for_config_only: bool = False,
    ) -> bool:
        """Whether a node reading `reads` may read what the writes would write and the state
        can't say (`besides`), or, unless it puts their refs and HEAD in its answer itself
        (`handles_refs`), a ref they'd write, or HEAD where they'd move it (where it reads
        HEAD, but for config that doesn't follow the branch: `head_for_config_only`)."""
        reads = list(reads)
        if overlap(self.besides, reads):
            return True
        return not handles_refs and self._reads_refs(
            reads, head_for_config_only=head_for_config_only
        )


_REVISION_FIELDS: Mapping[type, tuple[str, ...]] = {
    Parent: ("rev",),
    Ancestor: ("rev",),
    Peel: ("rev",),
    TreePath: ("rev",),
    AllParents: ("rev",),
    SymmetricDifference: ("a", "b"),
    MergeBase: ("a", "b"),
    Merge: ("ours", "theirs", "base"),
    Revisions: ("include", "exclude"),
    CommitPatches: ("revisions",),
    DiffPatch: ("diff",),
}
"""The fields of what holds revisions that are revisions (or hold them), by its type: no
other field is a name (a TreePath's path isn't)."""


def substitute(value: object, name: Callable[[str], str | None]) -> object | None:
    """`value` with each name in it (a str where a revision is) as `name` gives it, or None
    where `name` gives None for one. What it doesn't know holds no revision it replaces: a
    node reading by such a value still declares the names it reads, which the plan checks."""
    match value:
        case str():
            return name(value)
        case CurrentBranch() | Head():
            return None  # a plan resolves them before (plan.head)
        case tuple() | list():
            items: list[object] = []
            for item in cast("Iterable[object]", value):
                found = substitute(item, name)
                if found is None and item is not None:
                    return None
                items.append(found)
            return tuple(items) if isinstance(value, tuple) else items
        case _ if type(value) in _REVISION_FIELDS:
            changes: dict[str, object] = {}
            for each in _REVISION_FIELDS[type(value)]:
                given = getattr(value, each)
                found = substitute(given, name)
                if found is None and given is not None:
                    return None
                changes[each] = found
            if all(f.init for f in fields(cast("Any", value)) if f.name in changes):
                return replace(cast("Any", value), **changes)
            made = copy.copy(value)  # Revisions: its fields are set by its own __init__
            for each, found in changes.items():
                object.__setattr__(made, each, found)
            return made
        case _:
            return value


def by_ids[N: Node[object]](node: N, state: State) -> N | None:
    """A copy of the read `node` whose inputs are Values of theirs with each name as `state`
    would read it (see `substitute`): the read by the ids the writes would leave. None where
    one can't be told. Its class reads what it's given by `inputs`, its attributes (a node,
    or a tuple of them), as the plan's reads do."""
    given = set(node.inputs())
    made = copy.copy(node)

    def by_id(input: Node[object]) -> Node[object] | None:
        value = resolved(input)
        found = substitute(value, state.name)
        return None if found is None and value is not None else Value(found)

    for key, value in vars(node).items():
        if isinstance(value, Node) and value in given:
            found = by_id(cast(Node[object], value))
            if found is None:
                return None
            object.__setattr__(made, key, found)
        elif isinstance(value, tuple) and _all_inputs(cast(tuple[object, ...], value), given):
            items = [by_id(cast(Node[object], item)) for item in cast(tuple[object, ...], value)]
            if any(item is None for item in items):
                return None
            object.__setattr__(made, key, tuple(items))
    return made


def _all_inputs(values: tuple[object, ...], given: set[Node[object]]) -> bool:
    """Whether `values` are inputs of a node, all of them (and some)."""
    return bool(values) and all(isinstance(v, Node) and v in given for v in values)


class Answer[T](Node[T]):
    """A read's answer that the writes before it a dry run doesn't make give, with nothing
    left to read (see Node.as_if): `RevParse("HEAD", symbolic_full_name=True)`'s branch."""

    handles_refs = True

    def __init__(self, answer: T) -> None:
        self.answer = answer

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def starts_process(cls, plan: Plan) -> bool:
        return False

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            plan.set_result(node, node.answer)
