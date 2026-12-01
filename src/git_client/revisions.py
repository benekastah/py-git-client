"""Revisions as objects, not git's syntax: a `str` is only a name, and each of git's operators
(`gitrevisions(7)`) is an object, written as the syntax git accepts by `revision_arg`, which
every function that gives git a revision goes through."""

import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from typing import Literal, Self, assert_never, cast, get_args

# What git's revision syntax gives a meaning to, which git's ref-name rules
# (`git check-ref-format`) forbid in a ref's name: "~", "^" and ":" (rule 4), ".." (rule 3) and
# "@{" (rule 8). So no ref's name holds one, and a str that does is syntax, not a name.
_OPERATORS = ("~", "^", ":", "..", "@{")
# Control characters, which rule 4 forbids too: a line break or NUL would end the line a name
# is given to git on (rev-list's and cat-file's stdin).
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class _Operators:
    """git's operators after a revision, as methods that make its objects: `rev - n` an
    `Ancestor` (git's `<rev>~<n>`), `rev.parent(n)` a `Parent`, `rev.peel(type)` a `Peel`,
    `rev / "path"` a `TreePath`, and `a ^ b` a `SymmetricDifference` (a walk's `a...b`). Each
    object it makes has them too, but a TreePath, after which git takes no operator. As in
    Python `/` binds tighter than `-`, and `^` looser than both, `(Name("main") - 1) / "src"`
    needs its parentheses."""

    __slots__ = ()

    def parent(self, n: int = 1) -> Parent:
        """`Parent(self, n)`: git's `<rev>^<n>`."""
        return Parent(_this(self), n)

    def peel(self, type: PeelType | None = None) -> Peel:
        """`Peel(self, type)`: git's `<rev>^{<type>}`."""
        return Peel(_this(self), type)

    def __sub__(self, n: int) -> Ancestor:
        """`Ancestor(self, n)`: git's `<rev>~<n>`."""
        return Ancestor(_this(self), n)

    def __truediv__(self, path: str) -> TreePath:
        """`TreePath(self, path)`: git's `<rev>:<path>`."""
        return TreePath(_this(self), path)

    def __xor__(self, other: Rev) -> SymmetricDifference:
        """`SymmetricDifference(self, other)`: a walk's `<self>...<other>`."""
        return SymmetricDifference(_this(self), other)

    def __rxor__(self, other: Rev) -> SymmetricDifference:
        """`SymmetricDifference(other, self)`, for a str on the left: `"main" ^ Name("a")`."""
        return SymmetricDifference(other, _this(self))


def _this(rev: _Operators) -> Rev:
    """`rev`, an object or a Name, as the Rev it is."""
    return cast("Rev", rev)


class Name(str, _Operators):
    """A name, as a str is (see `Rev`), and checked as one (ValueError otherwise), with git's
    operators (see `_Operators`) and `upstream` and `push`: `Name("HEAD") - 2` is
    `Ancestor("HEAD", 2)`, `Name("feat").upstream` is `Upstream("feat")`. It equals the str it
    holds, and goes wherever a str name does."""

    __slots__ = ()

    def __new__(cls, name: str) -> Self:
        check_name(name)
        return super().__new__(cls, name)

    def __repr__(self) -> str:
        return f"Name({str(self)!r})"

    @property
    def upstream(self) -> Upstream:
        """`Upstream(self)`, git's `<branch>@{upstream}`, a branch's bare name: not "HEAD"
        (ValueError: the current branch's is `CurrentBranch().upstream`)."""
        return Upstream(str(self))

    @property
    def push(self) -> Push:
        """`Push(self)`, git's `<branch>@{push}`, as `upstream`."""
        return Push(str(self))


@dataclass(frozen=True)
class CurrentBranch(_Operators):
    """The branch HEAD points at, always a branch: wherever a function is given one (in any
    object, e.g. `Upstream(CurrentBranch())`), it raises DetachedHeadError, before git runs,
    if HEAD is detached (or points at a ref that's no branch), from one read of HEAD (see
    `check_on_branch`). Where git has a form for the current branch, it's written as that:
    `Upstream(CurrentBranch())` is `@{upstream}`, `Push(CurrentBranch())` `@{push}`,
    `Reflog(CurrentBranch(), n)` `@{n}` (the branch's reflog, never HEAD's), and `rebase`'s
    branch is no branch given; alone, as a revision, it's "HEAD" (its commit), after that
    check. `upstream` and `push` are `Upstream(self)` and `Push(self)`. In a `Plan`, it's a
    read of HEAD where it's given (see plan.head)."""

    @property
    def upstream(self) -> Upstream:
        """`Upstream(self)`: git's `@{upstream}`."""
        return Upstream(self)

    @property
    def push(self) -> Push:
        """`Push(self)`: git's `@{push}`."""
        return Push(self)


@dataclass(frozen=True)
class Head(_Operators):
    """HEAD's commit, whether HEAD is on a branch or detached: git's "HEAD", as a function
    that defaults to nothing takes it where git would (e.g. `reset(git, Head())`). The str
    "HEAD" is that name too, where a `Rev` is taken; `Head()` says the commit HEAD names
    now, which in a `Plan` is a read of HEAD where it's given (see plan.head)."""


@dataclass(frozen=True)
class Upstream(_Operators):
    """The branch `branch` builds on (its upstream): git's `<branch>@{upstream}`, or for
    `CurrentBranch()`, `@{upstream}`. `branch` is a branch's bare name ("feat", not
    "refs/heads/feat", which git doesn't take there; nor "HEAD": give CurrentBranch()), or
    `CurrentBranch()`. None raises TypeError."""

    branch: str | CurrentBranch

    def __post_init__(self) -> None:
        _check_branch(self.branch, self)


@dataclass(frozen=True)
class Push(_Operators):
    """Where `branch` pushes to, as a remote-tracking branch: git's `<branch>@{push}`, or for
    `CurrentBranch()`, `@{push}`. `branch` is as `Upstream`'s."""

    branch: str | CurrentBranch

    def __post_init__(self) -> None:
        _check_branch(self.branch, self)


@dataclass(frozen=True)
class Parent(_Operators):
    """The `n`th parent of the commit `rev` names (git's `<rev>^<n>`): 1, the first, the one a
    merge was made on; 0, the commit itself."""

    rev: Rev
    n: int = 1

    def __post_init__(self) -> None:
        _check_base(self.rev, self)
        _check_count(self.n, 0, self)


@dataclass(frozen=True)
class Ancestor(_Operators):
    """The commit `n` generations before the one `rev` names, by first parents (git's
    `<rev>~<n>`): 0, the commit itself."""

    rev: Rev
    n: int

    def __post_init__(self) -> None:
        _check_base(self.rev, self)
        _check_count(self.n, 0, self)


type PeelType = Literal["blob", "commit", "object", "tag", "tree"]
"""What `Peel` peels to: an object type, or "object", any object that exists."""

# PeelType's types, read from it (once, as a Peel checks its own), so the two can't drift.
_PEEL_TYPES: tuple[PeelType, ...] = get_args(PeelType.__value__)


@dataclass(frozen=True)
class Peel(_Operators):
    """The object of type `type` that what `rev` names peels to, dereferencing tags (and a
    commit to its tree), as git's `<rev>^{<type>}` does; None, whatever isn't a tag
    (`<rev>^{}`). "object" is `rev`'s object, which must exist."""

    rev: Rev
    type: PeelType | None = None

    def __post_init__(self) -> None:
        _check_base(self.rev, self)
        if self.type is not None and self.type not in _PEEL_TYPES:
            raise ValueError(f"not a type to peel to: {self!r}")


@dataclass(frozen=True)
class TreePath:
    """The blob or tree at `path` in the tree of what `rev` names (git's `<rev>:<path>`).
    `path` is from the top of the tree ("src/a.py", "src", "src/"): not "" (the whole tree is
    `Peel(rev, "tree")`), nor one starting with "/", nor "." or ".." or one starting with
    "./" or "../", which git would read from the client's directory. A TreePath names no
    commit, so it's no other object's `rev` (TypeError): git would read the rest as the
    path."""

    rev: Rev
    path: str

    def __post_init__(self) -> None:
        _check_base(self.rev, self)
        _check_path(self.path, self)


@dataclass(frozen=True)
class IndexPath:
    """The blob staged at `path` in the index (git's `:<stage>:<path>`): at `stage` 0, or for
    a path with a conflict, 1 (the merge base's), 2 (ours) or 3 (theirs). `path` is from the
    top of the worktree, as `TreePath`'s is from the top of a tree, and like a TreePath, an
    IndexPath takes no operator after it (TypeError)."""

    path: str
    stage: int = 0

    def __post_init__(self) -> None:
        _check_path(self.path, self)
        if self.stage not in (0, 1, 2, 3):
            raise ValueError(f"an index stage is 0, 1, 2 or 3: {self!r}")


@dataclass(frozen=True)
class Reflog(_Operators):
    """Where the ref `ref` was `n` changes ago, by its reflog (git's `<ref>@{<n>}`): 0, now.
    `ref` is a ref's name ("HEAD" is HEAD's own reflog), or `CurrentBranch()`, the current
    branch's (`@{<n>}`, which never falls back to HEAD's: a detached HEAD raises
    DetachedHeadError). None raises TypeError."""

    ref: str | CurrentBranch
    n: int

    def __post_init__(self) -> None:
        if self.ref is None:  # pyright: ignore[reportUnnecessaryComparison]: a caller's
            why = "the current branch's reflog is Reflog(CurrentBranch(), n)"
            raise TypeError(f"{self!r}: {why}")
        if not isinstance(self.ref, CurrentBranch):
            check_name(self.ref)
        _check_count(self.n, 0, self)


@dataclass(frozen=True)
class PreviousBranch(_Operators):
    """The branch (or detached commit) checked out `n` switches ago (git's `@{-<n>}`): 1, the
    one before the current one."""

    n: int = 1

    def __post_init__(self) -> None:
        _check_count(self.n, 1, self)


type Rev = (
    str
    | CurrentBranch
    | Head
    | Upstream
    | Push
    | Parent
    | Ancestor
    | Peel
    | TreePath
    | IndexPath
    | Reflog
    | PreviousBranch
)
"""A revision: one object (see gitrevisions(7)). A str is a name, and only a name: a ref's (full,
e.g. "refs/heads/main", or as git expands it, e.g. "main", "origin/main", "origin" for its
HEAD), an object id (full or abbreviated), or "HEAD", e.g. a `Name`, a str with git's operators
as methods. Every other form is an object: `CurrentBranch` (the branch HEAD points at, never a
detached HEAD) and `Head` (HEAD's commit), and
`Parent`, `Ancestor`, `Peel`, `TreePath`, `IndexPath`, `Upstream`, `Push`, `Reflog` and
`PreviousBranch`, which nest where git's syntax does (e.g.
`Ancestor(Upstream(CurrentBranch()), 2)` is `@{upstream}~2`). A str holding an operator ("~",
"^", ":", "..", "@{"), which no ref's name can hold, raises ValueError, as do "", "@" (HEAD's
alias: give "HEAD"), one starting with "-" (an option; a ref named so is "refs/heads/-x", in
full), and a control character. To read git's syntax (e.g. what a user typed),
`parse_revision`. A message search (`:/text`, `rev^{/text}`) has no object."""


@dataclass(frozen=True)
class AllParents:
    """Every parent of the commit `rev` names, and not it (git's `<rev>^@`): only in a walk
    (`Revisions`), as its include or exclude."""

    rev: Rev

    def __post_init__(self) -> None:
        _check_base(self.rev, self)


@dataclass(frozen=True)
class SymmetricDifference:
    """The commits reachable from either `a` or `b` but not both (git's `<a>...<b>` in a walk):
    only as a `Revisions` include."""

    a: Rev
    b: Rev

    def __post_init__(self) -> None:
        _check_base(self.a, self)
        _check_base(self.b, self)


@dataclass(frozen=True)
class MergeBase:
    """In a diff (`Diff`), from the merge base of `a` and `b` (one, as `git merge-base`
    picks it) to `b`: git's `git diff <a>...<b>`."""

    a: Rev
    b: Rev

    def __post_init__(self) -> None:
        _check_base(self.a, self)
        _check_base(self.b, self)


def check_name(name: str) -> None:
    """Raises ValueError unless `name` is only a name (see `Rev`)."""
    if (
        not name
        or name == "@"
        or name.startswith("-")
        or any(operator in name for operator in _OPERATORS)
        or _CONTROL.search(name)
    ):
        raise ValueError(
            f"{name!r} isn't a name: give revision syntax as objects (CurrentBranch, Head, Parent,"
            " Ancestor, Peel, TreePath, IndexPath, Upstream, Push, Reflog, PreviousBranch, and for"
            " ranges"
            ' Revisions, SymmetricDifference, MergeBase), "HEAD" for "@", and a ref starting'
            ' with "-" in full'
        )


# The objects that are ranges, not one revision, which `revision_arg` refuses.
_RANGES: tuple[type, ...] = (AllParents, SymmetricDifference, MergeBase)


def revision_arg(rev: Rev) -> str:
    """`rev` as git's syntax, which git reads as that revision alone, whatever the context:
    never an option (it can't start with "-"), and with no line break. Raises ValueError for a
    str that isn't only a name (see `Rev`), and TypeError for a range (`AllParents`,
    `SymmetricDifference`, `MergeBase`), which only a walk or a diff takes, each writing its
    own: given here, git would read it as a range where one revision was meant."""
    if isinstance(rev, _RANGES):  # not one of `rev`'s types, but a caller can give one anyway
        raise TypeError(f"a range where one revision was meant: {rev!r}")
    refuse_none_for_head(rev)
    match rev:
        case str():
            check_name(rev)
            return rev
        case CurrentBranch() | Head():
            # The current branch's commit, once the caller has checked HEAD is on one.
            return "HEAD"
        case Upstream(branch) | Push(branch):
            which = "upstream" if isinstance(rev, Upstream) else "push"
            return f"{_branch_prefix(branch)}@{{{which}}}"
        case Parent(base, n):
            return f"{revision_arg(base)}^{n}"
        case Ancestor(base, n):
            return f"{revision_arg(base)}~{n}"
        case Peel(base, type):
            return f"{revision_arg(base)}^{{{type or ''}}}"
        case TreePath(base, path):
            return f"{revision_arg(base)}:{path}"
        case IndexPath(path, stage):
            return f":{stage}:{path}"
        case Reflog(ref, n):
            return f"{_branch_prefix(ref)}@{{{n}}}"
        case PreviousBranch(n):
            return f"@{{-{n}}}"
        case _:
            assert_never(rev)


def many[T](given: T | Sequence[T]) -> tuple[T, ...]:
    """`given`, one revision or a sequence of them, as a tuple: where a parameter takes one or
    several, as a `Revisions`' include and `for_each_ref`'s filters do. A str is one revision
    (a name), not a sequence of its characters, and so is any other `Rev`, none being a
    Sequence. An iterable that isn't a sequence (a generator, a set) is neither one revision
    nor several of them, and raises TypeError rather than be taken for one revision."""
    if isinstance(given, str):
        return (cast(T, given),)
    if isinstance(given, Sequence):
        return tuple(cast(Sequence[T], given))
    if isinstance(given, Iterable):
        name = type(cast(object, given)).__name__
        raise TypeError(f"one revision or a sequence of them, not a {name}: give list(...) of it")
    return (cast(T, given),)


def walk_arg(rev: Rev | AllParents | SymmetricDifference) -> str:
    """`rev`, one item of a walk (`Revisions`' include or exclude), as git's syntax: as
    `commit_arg` writes it, or a walk's own range (`<rev>^@`, `<a>...<b>`)."""
    match rev:
        case AllParents(base):
            return f"{revision_arg(base)}^@"
        case SymmetricDifference(a, b):
            return f"{revision_arg(a)}...{revision_arg(b)}"
        case _:
            return commit_arg(rev)


def commit_arg(rev: Rev) -> str:
    """`rev`, a commit for a command that walks as `git rev-list` does (rev-list, log, blame,
    cherry-pick, revert), as `revision_arg` writes it. Raises TypeError for a TreePath or
    IndexPath, which names no commit, and whose path git would read as a range there if it
    held `..` (`HEAD:x..main` is `HEAD:x` to `main`), and as `revision_arg` does."""
    if isinstance(rev, TreePath | IndexPath):
        raise TypeError(f"a {type(rev).__name__} names no commit, so no walk takes it: {rev!r}")
    return revision_arg(rev)


def _branch_prefix(branch: str | CurrentBranch) -> str:
    """What's written before `@{...}` for `branch`: nothing for the current branch."""
    return "" if isinstance(branch, CurrentBranch) else branch


def _check_branch(branch: str | CurrentBranch, of: object) -> None:
    """Raises unless `branch` is CurrentBranch() or a branch's bare name: TypeError for None
    (once the current branch's), ValueError for another str."""
    if branch is None:  # pyright: ignore[reportUnnecessaryComparison]: a caller's
        raise TypeError(f"{of!r}: the current branch's is given as CurrentBranch(), not None")
    if isinstance(branch, CurrentBranch):
        return
    check_name(branch)
    if branch == "HEAD" or branch.startswith("refs/"):
        raise ValueError(
            f"not a branch's bare name: {branch!r} (CurrentBranch() for the current one)"
        )


def refuse_none_for_head(given: object, of: object = None) -> None:
    """Raise TypeError for None where a revision is meant (in `of`, if given): where it once
    meant HEAD's commit (reset's commit, tag's target, ...), that's `Head()`, their default
    now."""
    if given is None:
        where = "" if of is None else f" (in {of})"
        raise TypeError(f"None isn't a revision{where}: give Head() for HEAD's commit")


def uses_current_branch(value: object) -> bool:
    """Whether `value` holds a `CurrentBranch()`: it, or an object, sequence (not a str or
    bytes, nor an iterator, which this would use up), set or mapping holding one, at any
    depth."""
    return any(isinstance(found, CurrentBranch) for found in held(value))


def held(value: object) -> Iterator[object]:
    """`value`, and what it holds, at any depth: a dataclass's fields, a list's, tuple's or
    set's items, a mapping's keys and values. Not a str's characters, nor an iterator's items."""
    stack = [value]
    while stack:
        found = stack.pop()
        yield found
        if isinstance(found, str | bytes):
            continue
        if is_dataclass(found) and not isinstance(found, type):
            stack += [getattr(found, f.name) for f in fields(found)]
        elif isinstance(found, list | tuple | set | frozenset):
            stack += cast("Iterable[object]", found)
        elif isinstance(found, Mapping):
            stack += [*cast("Mapping[object, object]", found).items()]


def _check_path(path: str, of: object) -> None:
    """Raises ValueError unless `path` is one from the top that git reads as it is."""
    relative = path in (".", "..") or path.startswith(("./", "../", "/"))
    if not path or relative or any(c in path for c in "\0\n\r"):
        raise ValueError(f"not a path from the top: {of!r}")


def _check_base(rev: Rev, of: object) -> None:
    """Raises unless `rev` can have an operator after it in git's syntax: a name, or an object
    but a TreePath or IndexPath (TypeError), whose path would take the rest in."""
    if isinstance(rev, TreePath | IndexPath):
        raise TypeError(f"a {type(rev).__name__} names no commit, so takes no operator: {of!r}")
    if isinstance(rev, str):
        check_name(rev)


def _check_count(n: int, least: int, of: object) -> None:
    """Raises ValueError unless `n` is at least `least`."""
    if n < least:
        raise ValueError(f"a count of at least {least}, not {n!r}: {of!r}")
