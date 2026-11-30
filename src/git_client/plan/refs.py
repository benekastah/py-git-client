"""Nodes that read refs and what names them: `rev_parse` (RevParse, RepositoryPath),
`for_each_ref` (ForEachRef, SymbolicRef), `check_ref_format` (CheckRefFormat) and `git var`
(Var), each a round's members in as few reads as the typed function allows; and `rev_reads`,
what reading a revision reads."""

import re
from collections.abc import Hashable, Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Self, override

from git_client.batch import Ref, SortKey, for_each_ref, rev_parse
from git_client.branches import check_ref_format
from git_client.client import Backend
from git_client.plan.nodes import Node, lift
from git_client.plan.resources import CONFIG, OBJECTS, LocalRef, RefPattern, Resource
from git_client.revisions import (
    Ancestor,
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
# What replaces objects as git reads them (`git replace`): a read past a name (a parent, a
# peel, a path in a tree, a walk) reads them.
_REPLACE = RefPattern("refs/replace/")
# HEAD, and the ref it points at, which may be any.
_HEAD = frozenset({LocalRef("HEAD"), _ANY_REF})
# A name that may be an object's id, full or abbreviated (git takes 4 hex digits at least).
_HEX = re.compile(r"[0-9a-fA-F]{4,64}")


def _ref_reads(ref: str) -> frozenset[Resource]:
    """What reading the ref of the full name `ref` reads: it, and where it points if it may
    be symbolic (see docs/plan.md, Assumptions): a ref named HEAD; a remote's
    (refs/remotes/<remote>/HEAD) points under refs/remotes/<remote>/, any other anywhere."""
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
    may be an id."""
    candidates = ("", "refs/", "refs/tags/", "refs/heads/", "refs/remotes/")
    found = {r for prefix in candidates for r in _ref_reads(prefix + name)}
    found |= _ref_reads(f"refs/remotes/{name}/HEAD")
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
        case Upstream(branch) | Push(branch):
            # The branch's config says the ref, which may be any (remote ".": a local one).
            branch_reads = _HEAD if branch is None else _ref_reads(f"refs/heads/{branch}")
            return branch_reads | {CONFIG, _ANY_REF}
        case Parent(base) | Ancestor(base) | Peel(base) | TreePath(base):
            inner = rev_reads(base)
            return None if inner is None else inner | {_REPLACE}
        case Reflog(ref):
            # A ref's reflog changes with it: what names the ref names its reflog.
            return _HEAD if ref is None else _name_reads(ref)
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
    else one git for them all), one git under Backend.GIT. It reads what `rev_reads` says."""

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
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        names = list(dict.fromkeys(node.name.get() for node in nodes))
        if nodes[0].symbolic_full_name:
            found = rev_parse(plan.git, *names, symbolic_full_name=True)
        else:
            found = rev_parse(plan.git, *names)
        by_name = dict(zip(names, found, strict=True))
        for node in nodes:
            plan.set_result(node, by_name[node.name.get()])

    @override
    def __repr__(self) -> str:
        return f"RevParse({self.name!r})"


type Location = Literal["git_dir", "git_common_dir", "show_toplevel"]
"""Which of the client's directories a RepositoryPath reads (rev_parse's modes)."""


class RepositoryPath(Node[Path | None]):
    """One of the client's directories, as `rev_parse` gives it with the mode `which`: its
    git directory (`git_dir`), the common one (`git_common_dir`), or the top of its worktree
    (`show_toplevel`, None where there's none). Those of a round with one `which` are one
    `rev_parse`: in-process under the client's Backend.SMART, one git under Backend.GIT. It
    reads nothing a plan's nodes write: where the client is doesn't change."""

    def __init__(self, which: Location) -> None:
        self.which: Location = which

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return self.which

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return ()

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
        return 0 if cls.starts_process(plan) else 1

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        match nodes[0].which:
            case "git_dir":
                found: Path | None = rev_parse(plan.git, git_dir=True)
            case "git_common_dir":
                found = rev_parse(plan.git, git_common_dir=True)
            case "show_toplevel":
                found = rev_parse(plan.git, show_toplevel=True)
        for node in nodes:
            plan.set_result(node, found)

    @override
    def __repr__(self) -> str:
        return f"RepositoryPath({self.which!r})"


# What makes a for-each-ref pattern a glob (wildmatch's), not a literal name.
_GLOB = re.compile(r"[*?\[\\]")


def _matches(pattern: str, name: str) -> bool:
    """Whether the literal (not glob) `pattern` keeps the ref `name`, as git-for-each-ref says:
    it matches "completely or from the beginning up to a slash"."""
    if name == pattern:
        return True
    return name.startswith(pattern) and (pattern.endswith("/") or name[len(pattern)] == "/")


def _pattern_reads(pattern: str) -> frozenset[Resource]:
    """What listing the refs `pattern` keeps reads: those under its literal start (before any
    glob character), and what a remote's HEAD among them points at (see `_ref_reads`), where
    that start ends in the HEAD's own name."""
    prefix = _GLOB.split(pattern, maxsplit=1)[0]
    found: set[Resource] = {RefPattern(prefix)}
    directory, _, last = prefix.rpartition("/")
    if last and "HEAD".startswith(last):
        found |= _ref_reads(f"{directory}/HEAD")
    return frozenset(found)


class ForEachRef(Node[dict[str, Ref]]):
    """The refs `patterns` keep (every ref under refs/ if none), by full name, in git's
    order, as `for_each_ref` gives them with these filters and fields (see it; all of them
    but `count`). The ForEachRefs of a round with the same filters and fields are one
    `for_each_ref` of all their patterns, each given the refs its own keep, by git's rule for
    a literal pattern (a name, matched whole or up to a slash): one with a glob pattern
    (`*`, `?`, `[`) shares only with those of the same patterns. A process each, whatever
    the client's backend (for_each_ref is git's). It reads its patterns' refs, HEAD (the HEAD
    marker), config (upstreams), what the filters' revisions read (as `rev_reads`) and the
    replace refs where a filter or a count walks the commits, and every ref where a field
    reads what each ref tracks (`track`, `push_track`, `ahead_behind`)."""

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
        patterns = self._patterns()
        globs = patterns if any(_GLOB.search(pattern) for pattern in patterns) else None
        return self._options(), globs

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
        if revs:
            found.add(_REPLACE)
        if self.track or self.push_track or base is not None:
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
        asked = [node._patterns() for node in nodes]
        # No patterns lists every ref: so does the group, if a member asks that.
        patterns = () if () in asked else dict.fromkeys(p for ps in asked for p in ps)
        found = for_each_ref(
            plan.git,
            *patterns,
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
        for node, own in zip(nodes, asked, strict=True):
            if not own or tuple(dict.fromkeys(own)) == tuple(patterns):
                plan.set_result(node, dict(found))
            else:  # literal patterns, as glob ones share only with the same patterns
                kept = {n: ref for n, ref in found.items() if any(_matches(p, n) for p in own)}
                plan.set_result(node, kept)

    @override
    def __repr__(self) -> str:
        return f"ForEachRef({', '.join(repr(pattern) for pattern in self.patterns)})"


class SymbolicRef(Node[str | None]):
    """The full name of the ref the symbolic ref `ref` points at (e.g. "refs/remotes/origin/
    main" for "refs/remotes/origin/HEAD"), or None where `ref` isn't symbolic, doesn't exist,
    or points at a ref that doesn't exist (which `git symbolic-ref` would name): what
    `for_each_ref` gives as its `symref`. `ref` is a full name under refs/ (ValueError
    otherwise, which fails the node): for HEAD's branch, `RevParse("HEAD",
    symbolic_full_name=True)`. The SymbolicRefs of a round are one `for_each_ref` of all
    their refs, a git process whatever the client's backend."""

    def __init__(self, ref: str | Node[str]) -> None:
        self.ref = lift(ref)

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.ref,)

    def _ref(self) -> str:
        ref = self.ref.get()
        if not ref.startswith("refs/") or _GLOB.search(ref):
            raise ValueError(f"SymbolicRef reads a ref by its full name under refs/: {ref!r}")
        return ref

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        self._ref()  # fails the node, not its group
        return None

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return _ref_reads(self._ref())

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        found = for_each_ref(plan.git, *dict.fromkeys(node._ref() for node in nodes))
        for node in nodes:
            ref = found.get(node._ref())
            plan.set_result(node, None if ref is None else ref.symref or None)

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

    @override
    def __repr__(self) -> str:
        return f"Var({self.name!r})"
