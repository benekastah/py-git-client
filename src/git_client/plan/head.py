"""`ReadHead`: what `CurrentBranch()` and `Head()` are in a plan, a read of HEAD where they're
given.

They name the current state, HEAD as it is when the node that takes them runs, so a plan
makes each a node of its own (`lift` does, for any node's argument holding one, at any depth,
e.g. `Upstream(CurrentBranch())` or a `PushUpdate` from `Head()`): placed in program
order just before the node it's given to (as an input is), it reads HEAD, so it's ordered after
every earlier node that writes HEAD (a `Switch`, `Reset`, `Rebase`, `Commit`, `UpdateRef` of
HEAD's branch, ...), and never hoisted before one. Its result is the argument with each
resolved, which the node then takes, as running the plan line by line would give it: a write of
HEAD after it changes nothing of what it resolved.

- `CurrentBranch()` is the branch HEAD points at: a `Name` of its full ref
  ("refs/heads/feat", which no tag or remote's branch can shadow), but in `Upstream` and
  `Push`, its bare name (git's `feat@{upstream}`), and where a node takes a branch's bare
  name (`short_branch`: `Push`'s str update, `Rebase`'s branch). Where HEAD is detached, it
  fails with DetachedHeadError: a read, so alone (see Plan.execute), what needs it left.
- `Head()` is HEAD's commit, its full id, where git takes what it's given as a commit (reset's,
  tag's, a fork point's, ...): UnknownRevisionError on a branch with no commits yet.
- But a `CreateBranch` at `Head()` is left as it is, no ReadHead made: git is given "HEAD",
  which it reads symbolically there (with `branch.autoSetupMerge=always`, tracking HEAD's
  branch, as for no start point), where an id would track nothing; and Switch, WorktreeAdd
  and BranchCreate read HEAD themselves (they declare it), so they're ordered as a ReadHead
  is.

A round's ReadHeads of one client are one group, reading HEAD once (where the branch, and
where the commit, is asked): in-process under Backend.SMART, a `git symbolic-ref` and a `git
rev-parse` (as needed) under Backend.GIT. That's exact: two of them run in one round only if no
write of HEAD comes between them in program order, as a node that writes HEAD conflicts with
every ReadHead after it, which then waits for it, and every ReadHead before it, which it then
waits for; so they read what each would alone.
"""

import enum
from collections.abc import Hashable, Iterable, Mapping, Sequence
from dataclasses import fields, is_dataclass, replace
from typing import TYPE_CHECKING, Final, Self, cast, override

from git_client.batch import rev_parse
from git_client.branches import CreateBranch
from git_client.client import Backend
from git_client.current import detached, head_branch
from git_client.errors import DetachedHeadError, UnknownRevisionError
from git_client.plan.nodes import Node, shown
from git_client.plan.refs import ref_reads, rev_reads
from git_client.plan.resources import Resource
from git_client.plan.would_be import UNKNOWN, Branch, Detached, State
from git_client.revisions import CurrentBranch, Head, Name, Push, Reflog, Upstream, held

if TYPE_CHECKING:
    from git_client.plan.running import Plan


def reads_head(value: object) -> bool:
    """Whether `value` holds a `CurrentBranch()` or a `Head()`, at any depth (see `held`), for
    the plan to resolve: not a `CreateBranch` at `Head()`, which git is given as "HEAD" (see
    the module)."""
    if _symbolic_head(value):
        return False
    return any(isinstance(found, CurrentBranch | Head) for found in held(value))


class ReadHead[T](Node[T]):
    """`template` with each `CurrentBranch()` and `Head()` in it resolved from HEAD as it runs
    (see the module): `short_branch` gives a bare `CurrentBranch()` as the branch's bare name,
    not its full ref. It reads the assigned client's HEAD and every ref it may point at."""

    def __init__(self, template: T, *, short_branch: bool = False) -> None:
        self.template = template
        self.short_branch = short_branch

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return None

    @override
    def reads(self, plan: Plan) -> Iterable[Resource] | None:
        return rev_reads("HEAD")

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def starts_process(cls, plan: Plan) -> bool:
        return plan.git.backend is Backend.GIT

    @override
    @classmethod
    def disk_reads(cls, nodes: Sequence[Node[object]], plan: Plan) -> int:
        # Opening the repository and reading HEAD, for the branch and for the commit.
        return 0 if cls.starts_process(plan) else 2

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        git = plan.git
        found = [held(node.template) for node in nodes]
        wanted = {type(value) for each in found for value in each}
        branch = head_branch(git) if CurrentBranch in wanted else None
        [commit] = rev_parse(git, "HEAD") if Head in wanted else [None]
        for node in nodes:
            try:
                resolved = _resolve(node.template, branch, commit, short=node.short_branch)
            except (DetachedHeadError, UnknownRevisionError) as error:
                plan.fail(node, error)
            else:
                plan.set_result(node, resolved)

    @override
    def as_if(self, plan: Plan, state: State) -> Node[T] | None:
        # HEAD as the writes before it would leave it: its branch where HEAD would point at
        # one (detached: a CurrentBranch() fails), and its commit the id they'd leave the
        # branch at, or the branch's now (read as it runs) where they'd leave it as it is.
        wanted = {type(value) for value in held(self.template)}
        branch: str | None = None
        commit: str | None | _Read = None
        match state.head:
            case None:
                return None
            case Branch(ref):
                branch = ref
                if Head in wanted:
                    value = state.refs.get(ref, _READ)
                    if value is UNKNOWN:
                        return None
                    commit = value
            case Detached(found):
                if found is UNKNOWN and Head in wanted:
                    return None
                commit = None if found is UNKNOWN else found
        return _HeadAsIf(self.template, branch, commit, short_branch=self.short_branch)

    @override
    def describe(self) -> str:
        return f"ReadHead {_text(self.template)}"

    @override
    def __repr__(self) -> str:
        return f"ReadHead({self.template!r})"


class _Read(enum.Enum):
    """A branch's commit to read as a _HeadAsIf runs."""

    READ = enum.auto()


_READ: Final = _Read.READ


class _HeadAsIf[T](Node[T]):
    """A ReadHead as it would answer once the writes before it a dry run doesn't make had run
    (see ReadHead.as_if, and plan.would_be): `branch` HEAD's branch (None: detached), and
    `commit` its commit, or _READ, the branch's commit as it runs. It reads that branch alone
    (nothing where it needn't), and is alone in its group."""

    handles_refs = True

    def __init__(
        self, template: T, branch: str | None, commit: str | None | _Read, *, short_branch: bool
    ) -> None:
        self.template = template
        self.short_branch = short_branch
        self.branch = branch
        self.commit = commit

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return id(self)

    @override
    def reads(self, plan: Plan) -> Iterable[Resource] | None:
        return () if self.commit is not _READ or self.branch is None else ref_reads(self.branch)

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            commit = node.commit
            if commit is _READ and node.branch is not None:
                [commit] = rev_parse(plan.git, node.branch)
            try:
                found = None if commit is _READ else commit
                resolved = _resolve(node.template, node.branch, found, short=node.short_branch)
            except (DetachedHeadError, UnknownRevisionError) as error:
                plan.fail(node, error)
            else:
                plan.set_result(node, resolved)


def _symbolic_head(value: object) -> bool:
    """Whether `value` is a `CreateBranch` at `Head()`, which goes to git as "HEAD": git reads
    it symbolically there (it tracks HEAD's branch, with `branch.autoSetupMerge=always`, as for
    no start point), which its commit's id wouldn't, and the node taking it reads HEAD itself
    (Switch, WorktreeAdd and BranchCreate declare it), so it's ordered as a ReadHead is."""
    return isinstance(value, CreateBranch) and isinstance(value.start_point, Head)


def _text(value: object) -> str:
    """`value` as a ReadHead's description shows it: one alone by its own name, which git's
    syntax would show as "HEAD"."""
    if isinstance(value, CurrentBranch | Head):
        return f"{type(value).__name__}()"
    return shown(value)


def _resolve(value: object, branch: str | None, commit: str | None, *, short: bool) -> object:
    """`value` with each CurrentBranch() as `branch` (a full ref, None if HEAD is on none) and
    each Head() as `commit` (None if HEAD has none). Raises DetachedHeadError, or
    UnknownRevisionError, for one it can't resolve."""

    def bare() -> str:
        return _branch(branch).removeprefix("refs/heads/")

    if _symbolic_head(value):
        return value
    match value:
        case CurrentBranch():
            return Name(bare() if short else _branch(branch))
        case Head():
            if commit is None:
                raise UnknownRevisionError(
                    ("rev-parse", "HEAD"), None, "", reason="HEAD names no commit yet"
                )
            return Name(commit)
        case Upstream(CurrentBranch()):
            return Upstream(bare())
        case Push(CurrentBranch()):
            return Push(bare())
        case Reflog(CurrentBranch(), n):
            return Reflog(_branch(branch), n)
        case str() | bytes():
            return value
        case list() | tuple():
            given = cast("Sequence[object]", value)
            items = [_resolve(item, branch, commit, short=False) for item in given]
            return items if isinstance(value, list) else tuple(items)
        case Mapping():
            mapping = cast("Mapping[object, object]", value)
            return {
                key: _resolve(item, branch, commit, short=False) for key, item in mapping.items()
            }
        case _ if is_dataclass(value) and not isinstance(value, type) and reads_head(value):
            changes = {
                field.name: _resolve(getattr(value, field.name), branch, commit, short=False)
                for field in fields(value)
                if field.init
            }
            return replace(value, **changes)
        case _:
            return value


def _branch(branch: str | None) -> str:
    """`branch`, the full ref HEAD's on: DetachedHeadError where it's None."""
    if branch is None:
        raise detached()
    return branch
