"""git's revision syntax (`gitrevisions(7)`), e.g. what a user typed, read into the library's
objects: `parse_revision` for one revision, `parse_revisions` for a walk's.

This maps git's documented operators to objects and nothing more: every name is left as it is
(a `Name`), for git or libgit2 to resolve, so no rule git applies to names (which ref a short
name means, an abbreviated id) is ported here."""

import re
from collections.abc import Sequence

from git_client.history import Revisions, WalkRev
from git_client.revisions import (
    AllParents,
    Ancestor,
    CurrentBranch,
    IndexPath,
    Name,
    Parent,
    Peel,
    PeelType,
    PreviousBranch,
    Push,
    Reflog,
    Rev,
    SymmetricDifference,
    TreePath,
    Upstream,
)

# Where a name ends: at the first operator that can follow one.
_NAME_END = re.compile(r"[~^:]|@\{")
_DIGITS = re.compile(r"[0-9]+")
_PEEL_TYPES: tuple[PeelType, ...] = ("blob", "commit", "object", "tag", "tree")


def parse_revision(text: str) -> Rev:
    """The object for `text`, one revision in git's syntax: a name (a `Name`; "@" is "HEAD"),
    and after it `~<n>`, `^<n>` (`~` and `^` alone are 1), `^{<type>}` and `^{}`,
    `:<path>` (`:` alone, the tree: `Peel(rev, "tree")`); `<name>@{<n>}` and `@{<n>}` (the
    current branch's: `Reflog(CurrentBranch(), n)`), `@{-<n>}`, `[<branch>]@{upstream}`
    (`@{u}`, in any case; with no branch, or HEAD, `Upstream(CurrentBranch())`) and
    `[<branch>]@{push}`; or
    `:<path>` and `:<stage>:<path>`, the index's. Raises ValueError naming the form for what it
    doesn't read: a range or an exclude (`a..b`, `a...b`, `^a`, `a^@`, `a^!`, `a^-`: see
    `parse_revisions`), a message search (`:/<text>`, `<rev>^{/<text>}`), a reflog date
    (`@{yesterday}`), `@{...}` after anything but a name (`@{-1}@{upstream}`), and anything
    else git's documentation doesn't give; and as the objects do (e.g. a name starting with
    "-", a relative path)."""
    if text.startswith("^"):
        raise ValueError(f"{text!r} is an exclude (^<rev>), a walk's: use parse_revisions")
    if ".." in _before_path(text):
        raise ValueError(f"{text!r} is a range (a..b or a...b), a walk's: use parse_revisions")
    if text.startswith(":"):
        return _index_path(text)
    found = _NAME_END.search(text)
    end = len(text) if found is None else found.start()
    name, rest = text[:end], text[end:]
    rev: Rev
    if rest.startswith("@{"):
        inner, rest = _braced(rest, 2, text)
        rev = _at(name, inner, text)
    elif not name:
        raise ValueError(f"{text!r} has no revision before its operator")
    else:
        rev = Name("HEAD" if name == "@" else name)
    while rest:
        if rest.startswith("~"):
            n, rest = _count(rest)
            rev = Ancestor(rev, n)
        elif rest.startswith("^{"):
            inner, rest = _braced(rest, 2, text)
            if inner.startswith("/"):
                raise ValueError(f"{text!r}: a message search (^{{/<text>}}) isn't supported")
            if inner and inner not in _PEEL_TYPES:
                raise ValueError(f"{text!r}: ^{{{inner}}} peels to no type git has")
            rev = Peel(rev, next((t for t in _PEEL_TYPES if t == inner), None))
        elif rest.startswith(("^@", "^!", "^-")):
            raise ValueError(f"{text!r}: {rest[:2]} is a walk's range: use parse_revisions")
        elif rest.startswith("^"):
            n, rest = _count(rest)
            rev = Parent(rev, n)
        elif rest.startswith(":"):
            path = rest[1:]
            return TreePath(rev, path) if path else Peel(rev, "tree")
        elif rest.startswith("@{"):
            raise ValueError(f"{text!r}: @{{...}} is only supported right after a name")
        else:
            raise ValueError(f"{text!r}: {rest!r} isn't revision syntax git documents")
    return rev


def parse_revisions(texts: str | Sequence[str]) -> Revisions:
    """The walk (`Revisions`) for `texts`, each a revision (as `parse_revision` reads it) or
    one of a walk's forms, as `git rev-list` takes them on its command line: `<a>..<b>` (b,
    excluding a), `<a>...<b>` (a `SymmetricDifference`), either side left out for HEAD,
    `^<rev>` (an exclude), `<rev>^@` (`AllParents`; `^<rev>^@` excludes them). Raises
    ValueError naming the form for `<rev>^!` and `<rev>^-`, which aren't supported, for
    `^@^@`, which git refuses (`^HEAD^@` excludes HEAD's parents), for a
    path (`<rev>:<path>`, `:<path>`: a blob or tree, no commit, even one holding `..`, which
    git's walk would read as a range: `HEAD:x..main` is a path here), for `..` or `...` alone, and as `parse_revision` does; and as `Revisions` does (e.g. for
    no include). For its other options, give `Revisions(walk.include, walk.exclude, ...)`."""
    include: list[WalkRev] = []
    exclude: list[Rev | AllParents] = []
    for text in [texts] if isinstance(texts, str) else texts:
        # Where a path would start: no walk takes one (ValueError, below), so a `..` after
        # it is the path's, not a range, which `git rev-list` would split it at.
        head = _before_path(text)
        if head.endswith("^!") or re.search(r"\^-[0-9]*$", head):
            raise ValueError(f"{text!r}: ^! and ^- aren't supported: give their ranges")
        if text.startswith("^"):
            if text == "^@^@":
                # git reads "@^@" as HEAD's parents, but refuses to exclude them so.
                raise ValueError(f"{text!r}: git refuses it: give ^HEAD^@")
            exclude.append(_walk_item(text[1:]))
            continue
        if text in ("..", "..."):
            raise ValueError(f"{text!r}: a range with no revision on either side")
        if (at := head.find("...")) >= 0:
            a, b = text[:at], text[at + 3 :]
            include.append(SymmetricDifference(_side(a), _side(b)))
        elif (at := head.find("..")) >= 0:
            a, b = text[:at], text[at + 2 :]
            include.append(_side(b))
            exclude.append(_side(a))
        else:
            include.append(_walk_item(text))
    return Revisions(include, exclude)


def _count(rest: str) -> tuple[int, str]:
    """The count after the operator `rest` starts with (1 if none), and what follows it."""
    digits = _DIGITS.match(rest, 1)
    return (1, rest[1:]) if digits is None else (int(digits[0]), rest[digits.end() :])


def _walk_item(text: str) -> Rev | AllParents:
    """One revision, or `<rev>^@`'s AllParents (not in a path, which takes it in)."""
    if _before_path(text) == text and text.endswith("^@"):
        return AllParents(_commit(text[:-2]))
    return _commit(text)


def _side(text: str) -> Rev:
    """A side of a range: HEAD if left out."""
    return Name("HEAD") if not text else _commit(text)


def _commit(text: str) -> Rev:
    """The revision `text` is, for a walk: ValueError for a path, which names no commit."""
    rev = parse_revision(text)
    if isinstance(rev, TreePath | IndexPath):
        # ValueError, not TypeError: what's wrong is the text the caller gave, as for the rest.
        why = f"{text!r} is a path, which names no commit, so no walk takes it"
        raise ValueError(why)  # noqa: TRY004
    return rev


def _before_path(text: str) -> str:
    """`text` up to where a path (`:<path>`) would start: in a path, ".." and every operator
    are the path's, as git reads one revision (`rev-parse --verify`, cat-file), though not a
    walk, which splits at `..` first (so no walk takes a path)."""
    return "" if text.startswith(":") else text.partition(":")[0]


def _braced(rest: str, start: int, text: str) -> tuple[str, str]:
    """What's between `rest[start:]` and the next "}", and what follows it."""
    close = rest.find("}", start)
    if close < 0:
        raise ValueError(f"{text!r}: no }} after {rest[:start]}")
    return rest[start:close], rest[close + 1 :]


def _at(name: str, inner: str, text: str) -> Rev:
    """The object for `<name>@{<inner>}`: with no name, the current branch's (`@{1}` its
    reflog, not HEAD's, which is `HEAD@{1}`, or `@@{1}`); `HEAD@{upstream}` and `@@{push}`
    the current branch's too, as git reads them."""
    if _DIGITS.fullmatch(inner):
        ref = "HEAD" if name == "@" else name or CurrentBranch()
        return Reflog(ref, int(inner))
    if inner.startswith("-") and _DIGITS.fullmatch(inner, 1):
        if name:
            raise ValueError(f"{text!r}: @{{-<n>}} takes no name before it")
        return PreviousBranch(int(inner[1:]))
    branch = CurrentBranch() if name in ("", "@", "HEAD") else name
    if inner.lower() in ("u", "upstream"):
        return Upstream(branch)
    if inner.lower() == "push":
        return Push(branch)
    raise ValueError(f"{text!r}: @{{{inner}}} (e.g. a reflog date) isn't supported")


def _index_path(text: str) -> IndexPath:
    """The object for `:<path>` or `:<stage>:<path>`."""
    if text.startswith(":/"):
        raise ValueError(f"{text!r}: a message search (:/<text>) isn't supported")
    staged = re.match(r":([0-3]):", text)
    if staged is not None:
        return IndexPath(text[staged.end() :], int(staged[1]))
    return IndexPath(text[1:])
