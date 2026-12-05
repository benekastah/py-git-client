"""Nodes that read refs and what names them: `rev_parse` (RevParse, RepositoryPath),
`for_each_ref` (ForEachRef), `symbolic_ref` (SymbolicRef), `check_ref_format`
(CheckRefFormat) and `git var` (Var), each a round's members in as few reads as the typed
function allows; and `rev_reads`, what reading a revision reads."""

import copy
import re
from collections.abc import Hashable, Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Self, overload, override

from git_client.batch import (
    Ref,
    SortKey,
    check_git_path,
    for_each_ref,
    moved_by_config,
    rev_parse,
)
from git_client.branches import check_ref_format, symbolic_ref
from git_client.client import OBJECT_ID, Backend, check_spread
from git_client.plan import cost as plan_cost
from git_client.plan.arguments import run_argument_batches
from git_client.plan.nodes import Node, described, lift, says_something, shown
from git_client.plan.resources import (
    CONFIG,
    OBJECTS,
    REPLACE_REFS,
    LocalRef,
    RefPattern,
    Resource,
)
from git_client.plan.would_be import Answer, State, by_ids
from git_client.revisions import (
    Ancestor,
    CurrentBranch,
    Head,
    IndexPath,
    Parent,
    Peel,
    PreviousBranch,
    Push,
    Reflog,
    Rev,
    TreePath,
    Upstream,
    many,
)

if TYPE_CHECKING:
    from git_client.plan.running import Plan

type Revs = Rev | Sequence[Rev]
"""One revision or several, as `for_each_ref`'s filters take them."""

# The refs a symbolic ref may point at, or an upstream be: any (HEAD points under refs/).
_ANY_REF = RefPattern("refs/")
# HEAD, and the ref it points at, which may be any.
_HEAD = frozenset({LocalRef("HEAD"), _ANY_REF})
# A name that may be an object's id, full or abbreviated (git takes 4 hex digits at least).
_HEX = re.compile(r"[0-9a-fA-F]{4,64}")


def ref_reads(ref: str) -> frozenset[Resource]:
    """What reading the ref of the full name `ref` reads: it, and where it points if it may
    be symbolic (see docs/plan.md, Assumptions): a ref named HEAD; a remote's
    (refs/remotes/<remote>/HEAD) points under refs/remotes/<remote>/, any other anywhere.
    So also what a write of it writes, as git writes through a symbolic ref (ref_writes)."""
    if ref != "HEAD" and not ref.endswith("/HEAD"):
        return frozenset({LocalRef(ref)})
    if ref.startswith("refs/remotes/"):
        return frozenset({LocalRef(ref), RefPattern(ref.removesuffix("HEAD"))})
    return frozenset({LocalRef(ref), _ANY_REF})


def _name_reads(name: str) -> frozenset[Resource]:
    """What reading `name` (a ref's name, full or as git expands it, or an object's id) reads:
    each ref gitrevisions' rules may find it as, in turn (`<name>`, `refs/<name>`,
    `refs/tags/<name>`, `refs/heads/<name>`, `refs/remotes/<name>`,
    `refs/remotes/<name>/HEAD`), as which exists decides; and the objects, for a name that
    may be an id. A full object id is read as one, never as a ref's name (git reads it so;
    see docs/plan.md, Assumptions): it reads the objects alone."""
    if OBJECT_ID.fullmatch(name):
        return frozenset({OBJECTS})
    candidates = ("", "refs/", "refs/tags/", "refs/heads/", "refs/remotes/")
    found = {r for prefix in candidates for r in ref_reads(prefix + name)}
    found |= ref_reads(f"refs/remotes/{name}/HEAD")
    if _HEX.fullmatch(name):
        found.add(OBJECTS)
    return frozenset(found)


def rev_reads(rev: Rev) -> frozenset[Resource] | None:
    """What reading `rev` reads, as a node that reads it declares: the refs its names may be
    found as (and what they point at), the config an upstream or push destination is read
    from, and the replace refs for what's read past a name. None (undeclared: it may conflict
    with anything) for an `IndexPath`, as the plan has no resource for the index."""
    match rev:
        case str():
            return _name_reads(rev)
        case CurrentBranch() | Head():
            # A plan reads them as it resolves them (see plan.head): this is for one left in.
            return _HEAD
        case Upstream(branch) | Push(branch):
            # The branch's config says the ref, which may be any (remote ".": a local one).
            current = isinstance(branch, CurrentBranch)
            branch_reads = _HEAD if current else ref_reads(f"refs/heads/{branch}")
            return branch_reads | {CONFIG, _ANY_REF}
        case Parent(base) | Ancestor(base) | Peel(base) | TreePath(base):
            inner = rev_reads(base)
            return None if inner is None else inner | {REPLACE_REFS}
        case Reflog(ref):
            # A ref's reflog changes with it: what names the ref names its reflog.
            return _HEAD if isinstance(ref, CurrentBranch) else _name_reads(ref)
        case PreviousBranch():
            # HEAD's reflog names a branch (any) or a commit.
            return _HEAD | {OBJECTS}
        case IndexPath():
            return None


def _all_reads(revs: Iterable[Rev]) -> frozenset[Resource] | None:
    """What reading every one of `revs` reads, or None if any is undeclared."""
    found: set[Resource] = set()
    for rev in revs:
        if (reads := rev_reads(rev)) is None:
            return None
        found |= reads
    return frozenset(found)


class RevParse(Node[str | None]):
    """What `name` names, as `rev_parse` finds it: the object's id, or with
    `symbolic_full_name`, the full name of its ref ("refs/heads/main" for "main", or for HEAD
    on main; "HEAD" for a detached HEAD); None where it names nothing (see rev_parse). The
    RevParses of a round with one `symbolic_full_name` are one `rev_parse` of all their names:
    in-process under the client's Backend.SMART (where libgit2 reads the names as git does,
    else one git for them all), one git under Backend.GIT; but with `symbolic_full_name`, where
    git answers, one `git rev-parse` a name, as it takes one (and as it weighs: see
    group_cost). It reads what `rev_reads` says."""

    def __init__(self, name: Rev | Node[Rev], *, symbolic_full_name: bool = False) -> None:
        self.name = lift(name)
        self.symbolic_full_name = symbolic_full_name

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.name,)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return self.symbolic_full_name

    @override
    def reads(self, plan: Plan) -> Iterable[Resource] | None:
        return rev_reads(self.name.get())

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def starts_process(cls, plan: Plan) -> bool:
        # The estimate takes libgit2 to answer where it may: a fallback isn't foreseen.
        return plan.git.backend is Backend.GIT

    @override
    @classmethod
    def disk_reads(cls, nodes: Sequence[Node[object]], plan: Plan) -> int:
        # Opening the repository once, and a ref each (unmeasured).
        return 0 if cls.starts_process(plan) else 1 + len(nodes)

    @override
    @classmethod
    def group_cost(cls, nodes: Sequence[Node[object]], plan: Plan) -> float:
        # With symbolic_full_name, git takes one name a process: one start a name (each name
        # not known yet counted apart), as rev_parse runs them.
        reads = [node for node in nodes if isinstance(node, RevParse)]
        if not cls.starts_process(plan) or not any(node.symbolic_full_name for node in reads):
            return super().group_cost(nodes, plan)
        known = {node.name.get() for node in reads if node.name.done}
        starts = len(known) + sum(1 for node in reads if not node.name.done)
        return plan_cost.process_start() * starts + plan_cost.node_base_cost * len(nodes)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        names = list(dict.fromkeys(node.name.get() for node in nodes))
        if nodes[0].symbolic_full_name:
            found = rev_parse(plan.git, *names, symbolic_full_name=True)
        else:
            found = rev_parse(plan.git, *names)
        by_name = dict(zip(names, found, strict=True))
        for node in nodes:
            plan.set_result(node, by_name[node.name.get()])

    git_command = "rev-parse"

    @override
    def as_if(self, plan: Plan, state: State) -> Node[str | None] | None:
        if not self.symbolic_full_name:
            return by_ids(self, state)
        # A ref's full name: a name the writes would leave at an id is that ref's (git reads
        # the name as itself first); any other name's is git's now, as the writes don't write
        # it (HEAD's is a ReadHead's to say, CurrentBranch()).
        name = self.name.get()
        if not isinstance(name, str) or name == "HEAD":
            return None
        if name in state.refs:
            return Answer(name) if isinstance(state.refs[name], str) else None
        return RevParse(name, symbolic_full_name=True)

    @override
    def describe(self) -> str:
        flag = " --symbolic-full-name" if self.symbolic_full_name else ""
        return f"{super().describe()}{flag}"

    @override
    def __repr__(self) -> str:
        return f"RevParse({self.name!r})"


type Location = Literal["git_dir", "git_common_dir", "show_toplevel"]
"""Which of the client's directories a RepositoryPath reads (rev_parse's modes)."""


class RepositoryPath(Node[Path | None]):
    """One of the client's directories, as `rev_parse` gives it with the mode `which`: its
    git directory (`git_dir`), the common one (`git_common_dir`), or the top of its worktree
    (`show_toplevel`, None where there's none); or with `which` "git_path", where git keeps
    `name` (`rev_parse(git_path=...)`, `git rev-parse --git-path`, e.g. "hooks", "HEAD").

    Those of a round with one `which` are one `rev_parse`: in-process under the client's
    Backend.SMART, one git under Backend.GIT; but a round's git_paths, one `git rev-parse` of
    all their names under every backend (libgit2 gives no path for a name in a git
    directory). git answers each `--git-path` alone, in order (rev-parse prints each name's
    path as it reads its argument, and fails none: builtin/rev-parse.c), so each gets what it
    would alone; a name with a line ending, which rev_parse refuses (ValueError), fails alone.
    rev_parse takes one mode a call, so each `which` is a call of its own.

    A directory reads nothing a plan's nodes write: where the client is doesn't change. A
    git_path reads the same, but under "hooks", which core.hooksPath moves (path.c's
    adjust_git_path: the others move only by the environment, which a plan doesn't change),
    and so reads config (and HEAD, for includeIf "onbranch:")."""

    @overload
    def __init__(self, which: Location) -> None: ...
    @overload
    def __init__(self, which: Literal["git_path"], name: str | Node[str]) -> None: ...
    def __init__(
        self, which: Location | Literal["git_path"], name: str | Node[str] | None = None
    ) -> None:
        if (which == "git_path") is (name is None):
            raise ValueError("RepositoryPath takes a name with git_path, and none otherwise")
        self.which: Location | Literal["git_path"] = which
        self.name = lift(name)

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.name,)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return self.which

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        name = self.name.get()
        return (CONFIG, LocalRef("HEAD")) if name is not None and moved_by_config(name) else ()

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def starts_process(cls, plan: Plan) -> bool:
        # The estimate takes libgit2 to answer the directories; git_paths start a git under
        # every backend (group_cost).
        return plan.git.backend is Backend.GIT

    @override
    @classmethod
    def disk_reads(cls, nodes: Sequence[Node[object]], plan: Plan) -> int:
        return 0 if cls.starts_process(plan) or cls._git_paths(nodes) else 1

    @staticmethod
    def _git_paths(nodes: Sequence[Node[object]]) -> bool:
        return any(isinstance(node, RepositoryPath) and node.which == "git_path" for node in nodes)

    @override
    @classmethod
    def group_cost(cls, nodes: Sequence[Node[object]], plan: Plan) -> float:
        if cls.starts_process(plan) or not cls._git_paths(nodes):
            return super().group_cost(nodes, plan)
        return plan_cost.process_start() + plan_cost.node_base_cost * len(nodes)

    @override
    @classmethod
    def describe_group(cls, nodes: Sequence[Self], plan: Plan) -> str:
        if cls._git_paths(nodes):
            return f"git {cls.git_command}"
        return super().describe_group(nodes, plan)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        match nodes[0].which:
            case "git_path":
                cls._execute_git_paths(nodes, plan)
                return
            case "git_dir":
                found: Path | None = rev_parse(plan.git, git_dir=True)
            case "git_common_dir":
                found = rev_parse(plan.git, git_common_dir=True)
            case "show_toplevel":
                found = rev_parse(plan.git, show_toplevel=True)
        for node in nodes:
            plan.set_result(node, found)

    @classmethod
    def _execute_git_paths(cls, nodes: Sequence[Self], plan: Plan) -> None:
        """A round's git_paths, in one rev_parse; a name rev_parse refuses before git starts
        (`check_git_path`) fails alone, with rev_parse's error."""
        names: dict[Self, str] = {}
        for node in nodes:
            name = node.name.get()
            assert name is not None  # a git_path's
            try:
                check_git_path(name)
            except ValueError as error:
                plan.fail(node, error)
            else:
                names[node] = name
        if not names:
            return

        def run(group: Sequence[Self]) -> None:
            paths = rev_parse(plan.git, git_path=[names[node] for node in group])
            for node, path in zip(group, paths, strict=True):
                plan.set_result(node, path)

        run_argument_batches(list(names), plan, run)

    git_command = "rev-parse"

    @override
    def describe(self) -> str:
        return described(f"RepositoryPath {self.which}", self.name)

    @override
    def __repr__(self) -> str:
        if self.which == "git_path":
            return f"RepositoryPath({self.which!r}, {self.name!r})"
        return f"RepositoryPath({self.which!r})"


# Where a for-each-ref pattern's literal start ends (a glob's first special character).
_GLOB = re.compile(r"[*?\[\\]")


def _pattern_reads(pattern: str) -> frozenset[Resource]:
    """What listing the refs `pattern` keeps reads: those under its literal start (before any
    glob character), and what a remote's HEAD among them points at (see `ref_reads`), where
    that start ends in the HEAD's own name."""
    prefix = _GLOB.split(pattern, maxsplit=1)[0]
    found: set[Resource] = {RefPattern(prefix)}
    directory, _, last = prefix.rpartition("/")
    if last and "HEAD".startswith(last):
        found |= ref_reads(f"{directory}/HEAD")
    return frozenset(found)


class ForEachRef(Node[dict[str, Ref]]):
    """The refs `patterns` keep (every ref under refs/ if none), by full name, in git's
    order, as `for_each_ref` gives them with these filters and fields (see it; all of them
    but `count`). The ForEachRefs of a round with the same patterns, filters and fields are
    one `for_each_ref`, each given its whole answer: which of a list's refs another's patterns
    keep is git's to say. A process each, whatever the client's backend (for_each_ref is
    git's). It reads its patterns' refs (those under a glob's literal start), HEAD (the HEAD
    marker), config (upstreams), what the filters' revisions read (as `rev_reads`), the
    replace refs where it reads commits (a filter, `track`, `push_track`, `dates`,
    `ahead_behind`), and every ref where a field reads what each ref tracks (`track`,
    `push_track`, `ahead_behind`) or is shortened (`short_names`: git shortens a name only
    while no other ref makes it ambiguous)."""

    def __init__(
        self,
        *patterns: str | Node[str],
        contains: Revs | Node[Revs] | None = None,
        no_contains: Revs | Node[Revs] | None = None,
        merged: Revs | Node[Revs] | None = None,
        no_merged: Revs | Node[Revs] | None = None,
        points_at: Revs | Node[Revs] | None = None,
        sort: Sequence[SortKey] = (),
        remotes: bool = False,
        track: bool = False,
        push_track: bool = False,
        dates: bool = False,
        ahead_behind: Rev | Node[Rev] | None = None,
        short_names: bool = False,
    ) -> None:
        check_spread(patterns, "plan.ForEachRef's patterns")
        self.patterns = tuple(lift(pattern) for pattern in patterns)
        self.contains = lift(contains)
        self.no_contains = lift(no_contains)
        self.merged = lift(merged)
        self.no_merged = lift(no_merged)
        self.points_at = lift(points_at)
        self.sort = tuple(sort)
        self.remotes = remotes
        self.track = track
        self.push_track = push_track
        self.dates = dates
        self.ahead_behind = lift(ahead_behind)
        self.short_names = short_names

    def _filters(self) -> tuple[tuple[Rev, ...] | None, ...]:
        """contains, no_contains, merged, no_merged and points_at, each as a tuple (or None)."""
        return tuple(
            None if (given := node.get()) is None else many(given)
            for node in (
                self.contains,
                self.no_contains,
                self.merged,
                self.no_merged,
                self.points_at,
            )
        )

    def _patterns(self) -> tuple[str, ...]:
        return tuple(pattern.get() for pattern in self.patterns)

    def _options(self) -> tuple[object, ...]:
        """Everything but the patterns: what nodes that share a git must agree on."""
        fields = (self.remotes, self.track, self.push_track, self.dates, self.short_names)
        return (*self._filters(), self.sort, *fields, self.ahead_behind.get())

    @override
    def inputs(self) -> Iterable[Node[object]]:
        filters = (self.contains, self.no_contains, self.merged, self.no_merged, self.points_at)
        return (*self.patterns, *filters, self.ahead_behind)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return self._patterns(), self._options()

    @override
    def reads(self, plan: Plan) -> Iterable[Resource] | None:
        found: set[Resource] = {CONFIG, LocalRef("HEAD")}
        for pattern in self._patterns() or ("refs/",):
            found |= _pattern_reads(pattern)
        base = self.ahead_behind.get()
        revs = [rev for revs in self._filters() if revs is not None for rev in revs]
        revs += [] if base is None else [base]
        if (rev_resources := _all_reads(revs)) is None:
            return None
        found |= rev_resources
        if revs or self.track or self.push_track or self.dates:
            found.add(REPLACE_REFS)
        if self.track or self.push_track or base is not None or self.short_names:
            found.add(_ANY_REF)
        return found

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        first = nodes[0]
        contains, no_contains, merged, no_merged, points_at = first._filters()
        found = for_each_ref(
            plan.git,
            *first._patterns(),
            contains=contains,
            no_contains=no_contains,
            merged=merged,
            no_merged=no_merged,
            points_at=points_at,
            sort=first.sort,
            remotes=first.remotes,
            track=first.track,
            push_track=first.push_track,
            dates=first.dates,
            ahead_behind=first.ahead_behind.get(),
            short_names=first.short_names,
        )
        for node in nodes:
            plan.set_result(node, dict(found))

    git_command = "for-each-ref"

    @override
    def as_if(self, plan: Plan, state: State) -> ForEachRef:
        # As it is, where it may keep no ref the writes would write (else its twin conflicts,
        # and it's unknown): which refs its patterns keep is git's to say, so their refs
        # aren't put in its answer.
        return copy.copy(self)

    @override
    def describe(self) -> str:
        filters = {
            "--contains": self.contains,
            "--no-contains": self.no_contains,
            "--merged": self.merged,
            "--no-merged": self.no_merged,
            "--points-at": self.points_at,
        }
        found = [shown(pattern) for pattern in self.patterns]
        found += [f"{flag}={shown(rev)}" for flag, rev in filters.items() if says_something(rev)]
        return " ".join(["ForEachRef", *found])

    @override
    def __repr__(self) -> str:
        return f"ForEachRef({', '.join(repr(pattern) for pattern in self.patterns)})"


class SymbolicRef(Node[str | None]):
    """What the symbolic ref `ref` (e.g. "refs/remotes/origin/HEAD", "HEAD") points at, as
    `symbolic_ref` reads it (`git symbolic-ref`): the ref's full name, or with `short`, as git
    shortens it ("origin/main"), whether or not that ref exists; None where `ref` isn't
    symbolic or doesn't exist. A git each ref (git takes one), and one for a round's nodes of
    one ref and `short`. It reads the ref alone (where it points is in it, whether or not the
    target exists), and with `short`, every ref, as git shortens a name only while no other
    makes it ambiguous."""

    def __init__(self, ref: str | Node[str], *, short: bool = False) -> None:
        self.ref = lift(ref)
        self.short = short

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.ref,)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return self.ref.get(), self.short

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        ref = LocalRef(self.ref.get())
        return (ref, _ANY_REF) if self.short else (ref,)

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        found = symbolic_ref(plan.git, nodes[0].ref.get(), short=nodes[0].short)
        for node in nodes:
            plan.set_result(node, found)

    git_command = "symbolic-ref"

    @override
    def describe(self) -> str:
        return f"{super().describe()}{' --short' if self.short else ''}"

    @override
    def __repr__(self) -> str:
        return f"SymbolicRef({self.ref!r})"


class CheckRefFormat(Node[bool]):
    """Whether a branch can have the name `name`, as `check_ref_format` says (`git
    check-ref-format --branch`): a git process for each name (git checks one at a time), and
    one for all a round's nodes of one name. It reads nothing of the repository (a name git
    would expand, as `@{-1}`, isn't one, whatever it expands to)."""

    def __init__(self, name: str | Node[str]) -> None:
        self.name = lift(name)

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.name,)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return self.name.get()

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        valid = check_ref_format(plan.git, nodes[0].name.get())
        for node in nodes:
            plan.set_result(node, valid)

    git_command = "check-ref-format"

    @override
    def __repr__(self) -> str:
        return f"CheckRefFormat({self.name!r})"


class Var(Node[str | None]):
    """git's value for one of its variables, as the client's `var` gives it (`git var`, e.g.
    GIT_AUTHOR_IDENT), or None where no identity is set for it: a git process for each name
    (git var takes one), and one for all a round's nodes of one name (so an identity's date is
    the same for each). It reads config (and HEAD, as config depends on its branch), not the
    environment, which the plan doesn't change."""

    def __init__(self, name: str | Node[str]) -> None:
        self.name = lift(name)

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.name,)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return self.name.get()

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return CONFIG, LocalRef("HEAD")

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        value = plan.git.var(nodes[0].name.get())
        for node in nodes:
            plan.set_result(node, value)

    git_command = "var"

    @override
    def __repr__(self) -> str:
        return f"Var({self.name!r})"
