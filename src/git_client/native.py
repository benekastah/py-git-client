"""libgit2 reads: opening a client's repository as git would find it (`open_repository`),
objects by full SHA-1 id (`read_local_objects`), revision walks (`walk`), and
`read_repository_state`; and the one libgit2 write, of the repository's own config
(`write_config`).

Each raises Unanswerable where libgit2 would answer (or write) differently from git, saying why; the
client's backend then runs git or raises NeedsGitError (see client.libgit2_read). Each call
opens the repository afresh, so it sees whatever git wrote before it: libgit2 keeps nothing
between calls."""

import os
import re
import stat
import sys
from collections.abc import Callable, Mapping, Sequence
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, NoReturn, cast

from git_client.config_file import ConfigResult, ConfigSet, ConfigUnset
from git_client.errors import GitError
from git_client.performance import note_backend_read

if TYPE_CHECKING:
    import pygit2

_OBJECT_NAME = re.compile(r"([0-9a-fA-F]{40})(?:\^\{(blob|commit|tag|tree)\})?")
_SHA256_NAME = re.compile(r"[0-9a-fA-F]{64}(?:\^\{(?:blob|commit|tag|tree)\})?")

# What changes repository discovery, the object database, or revision interpretation for git,
# which libgit2 reads differently or not at all: with GIT_REPOSITORY_OPEN_FROM_ENV it reads
# GIT_DIR, GIT_WORK_TREE and GIT_COMMON_DIR relative to the process's directory, not to the
# client's (as `git -C` does), and the rest not at all.
_GIT_OVERRIDES = frozenset(
    {
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_CONFIG",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_PARAMETERS",
        "GIT_DIR",
        "GIT_GRAFT_FILE",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_NAMESPACE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_QUARANTINE_PATH",
        "GIT_REPLACE_REF_BASE",
        "GIT_SHALLOW_FILE",
        "GIT_WORK_TREE",
    }
)

# What libgit2 reads as git does, but only from the process's environment (with
# GIT_REPOSITORY_OPEN_FROM_ENV: libgit2's repository.c, find_repo and config_path_*), never
# from a client's `env`.
_READ_FROM_ENV = frozenset(
    {
        "GIT_CEILING_DIRECTORIES",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_CONFIG_SYSTEM",
        "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    }
)

# Where git finds the user's config. libgit2 reads them once, as it starts (sysdir.c), where git
# reads them each time it runs.
_HOME = ("HOME", "XDG_CONFIG_HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH")

# _HOME's values as libgit2 started (see _pygit2).
_home_at_start: dict[str, str | None] | None = None

# The config that makes libgit2 read a repository differently from git, or not at all: SHA-256
# (or a second format), a partial clone, and reftable.
_UNLIKE_GIT = (
    "extensions.objectformat",
    "extensions.compatobjectformat",
    "extensions.partialclone",
)
_REFTABLE = "extensions.refstorage"


class Unanswerable(Exception):
    """libgit2 can't answer this read as git would: `reason` says why."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _answers[**P, R](read: Callable[P, R]) -> Callable[P, R]:
    """`read`, raising Unanswerable for whatever libgit2 fails at that `read` doesn't catch
    itself (a pygit2.GitError, e.g. for a corrupt packed-refs): git says what's wrong."""

    @wraps(read)
    def answering(*args: P.args, **kwargs: P.kwargs) -> R:
        pygit2 = _pygit2()
        try:
            return read(*args, **kwargs)
        except (pygit2.GitError, OSError) as error:
            raise Unanswerable(f"libgit2 failed: {error}") from error

    return answering


class NativeObject(NamedTuple):
    """An object header and, if requested, its raw contents."""

    id: str
    kind: str
    size: int
    content: bytes


def _pygit2():
    """pygit2, imported here, not at the top: it takes about 25ms, which would make importing
    git_client (about 39ms) 65% slower for a tool that never reads in-process. Notes _HOME's
    values the first time, which is as close as the library can come to when libgit2 read
    them (as pygit2 is imported): if the tool imported pygit2 itself and changed HOME before
    this first call, the change goes unseen."""
    global _home_at_start
    import pygit2

    if _home_at_start is None:
        _home_at_start = {name: os.environ.get(name) for name in _HOME}
    return pygit2


def open_repository(directory: str, env: Mapping[str, str | bytes]) -> pygit2.Repository:
    """The repository `git -C <directory>` finds, with the client's `env`, opened afresh.
    Raises Unanswerable where libgit2 would find another, or read it differently: where
    the client's environment sets what libgit2 can't be given (_GIT_OVERRIDES, _READ_FROM_ENV,
    _HOME), the process's sets what libgit2 reads otherwise (_GIT_OVERRIDES), or _HOME changed
    since libgit2 started; for a path that's no directory, which `git -C` fails at; where
    libgit2 can't open the repository (none there, a broken config, an extension it doesn't
    know, ownership git would refuse too: git says why); and for a shallow clone, a partial
    one, SHA-256, reftable, or config git wouldn't read (system-wide config, under
    GIT_CONFIG_NOSYSTEM, from Windows' ProgramData; the XDG one, under GIT_CONFIG_GLOBAL)."""
    if given := sorted({*_GIT_OVERRIDES, *_READ_FROM_ENV, *_HOME} & set(env)):
        raise Unanswerable(
            f"the client's environment sets {', '.join(given)}, which libgit2 can't be given"
        )
    if given := sorted(_GIT_OVERRIDES & set(os.environ)):
        raise Unanswerable(
            f"the environment sets {', '.join(given)}, which libgit2 reads unlike git"
        )
    pygit2 = _pygit2()
    if _home_at_start != {name: os.environ.get(name) for name in _HOME}:
        raise Unanswerable(
            "HOME or XDG_CONFIG_HOME changed since libgit2 started, which reads them once"
        )
    directory = directory or "."
    if not os.path.isdir(directory):
        raise Unanswerable(f"{directory} isn't a directory")
    try:
        repository = pygit2.Repository(directory, flags=pygit2.enums.RepositoryOpenFlag.FROM_ENV)
        entries = [(entry.name, entry.level) for entry in repository.config]
        shallow = repository.is_shallow
    except (pygit2.GitError, KeyError, ValueError, OSError) as error:
        raise Unanswerable(f"libgit2 can't open the repository: {error}") from error
    keys = {name for name, _ in entries}
    levels = {level for _, level in entries}
    level = pygit2.enums.ConfigLevel
    if shallow:
        raise Unanswerable("it's a shallow clone")
    if found := [key for key in (*_UNLIKE_GIT, _REFTABLE) if key in keys]:
        raise Unanswerable(f"its config sets {found[0]}")
    if any(key.startswith("remote.") and key.endswith(".promisor") for key in keys):
        raise Unanswerable("it's a partial clone (a promisor remote)")
    if "GIT_CONFIG_NOSYSTEM" in os.environ and level.PROGRAMDATA in levels:
        raise Unanswerable("libgit2 reads ProgramData's config under GIT_CONFIG_NOSYSTEM")
    if "GIT_CONFIG_GLOBAL" in os.environ and level.XDG in levels:
        raise Unanswerable("libgit2 reads the XDG config under GIT_CONFIG_GLOBAL")
    return repository


def is_full_sha1_name(name: str) -> bool:
    """Whether read_local_objects takes `name`."""
    return _OBJECT_NAME.fullmatch(name) is not None


def is_full_sha256_name(name: str) -> bool:
    """Whether `name` is a full SHA-256 id, maybe `^{<type>}` after it: what a SHA-256
    repository's read_local_objects would take, if libgit2 could read one."""
    return _SHA256_NAME.fullmatch(name) is not None


def refuse_sha256() -> NoReturn:
    """Raise Unanswerable for a SHA-256 id, which libgit2 (pygit2) reads in no repository."""
    raise Unanswerable("libgit2 reads no SHA-256 object id")


def read_local_objects(
    directory: str,
    env: Mapping[str, str | bytes],
    names: Sequence[str],
    *,
    contents: bool,
    replace_refs_checked: bool = False,
) -> list[NativeObject | None]:
    """The object each of `names` (each a full SHA-1 id, maybe `^{<type>}` after it) names, or
    None where the repository has no object of that id, opening the repository once for all
    of them. Raises ValueError for another name, and Unanswerable where libgit2 would answer
    differently from git (see open_repository): replace refs, a ref whose name is one of the
    ids (which git warns of), a peel to the wrong type or a damaged object (git says what's
    wrong), and anything libgit2 fails at (e.g. a corrupt packed-refs: git says what's
    wrong). With `replace_refs_checked`, the caller has found no replace refs already (see
    CatFile), and they aren't looked for again."""
    matches = [_OBJECT_NAME.fullmatch(name) for name in names]
    if None in matches:
        raise ValueError(f"{names[matches.index(None)]!r} isn't a full SHA-1 id")
    repository = open_repository(directory, env)
    pygit2 = _pygit2()
    try:
        # Once for all the names: listing the refs costs time in proportion to how many
        # there are. A replacement ref can use any hex case, and peeling can meet a
        # replacement beyond the requested id, e.g. at a commit's tree.
        if not replace_refs_checked:
            _refuse_replace_refs(repository)
        return [_read_object(repository, match, contents=contents) for match in matches if match]
    except (pygit2.GitError, KeyError, ValueError, OSError) as error:
        raise Unanswerable(f"libgit2 can't read the repository: {error}") from error


def _read_object(
    repository: pygit2.Repository, match: re.Match[str], *, contents: bool
) -> NativeObject | None:
    """The object one of read_local_objects' names (`match`) names, or None."""
    pygit2 = _pygit2()
    name = match.group()
    object_id, requested_type = match.groups()
    try:
        repository.lookup_reference_dwim(object_id)
    except KeyError:
        pass
    else:
        raise Unanswerable(f"a ref is named {object_id}")
    oid = pygit2.Oid(hex=object_id)
    if not repository.odb.exists(oid):
        return None
    try:
        if requested_type is not None:
            # Peels to the requested type or raises (a GitError: an InvalidSpecError for a
            # commit's ^{blob}), never to another type.
            oid = repository.revparse_single(name).id
        if contents:
            kind, content = repository.odb.read(oid)
            size = len(content)
        else:
            kind, size = repository.odb.read_header(oid)
            content = b""
    except (pygit2.GitError, KeyError, ValueError, OSError) as error:
        raise Unanswerable(f"libgit2 can't read {name}: {error}") from error
    return NativeObject(str(oid), kind.name.lower(), size, content)


def _refuse_replace_refs(repository: pygit2.Repository) -> None:
    """Raise Unanswerable if the repository has replace refs (`git replace`), which git applies
    to every object it reads (a replaced commit's parents, tree and message are the
    replacement's), and libgit2 never does."""
    if any(ref.startswith(b"refs/replace/") for ref in repository.raw_listall_references()):
        raise Unanswerable("the repository has replace refs, which libgit2 doesn't apply")


# The revision syntax libgit2's revparse (revparse.c) answers as git's (sha1-name.c,
# Documentation/revisions.txt) does, decided from both sources. Anything else is git's:
#
# - a base, then any `^`, `^<n>`, `~`, `~<n>` and `^{commit|tree|blob|tag|}`, then maybe
#   `:<path>`: both peel and walk to the same objects, first parents for `~`.
# - the base: a full id; a short one (both need a unique prefix of 4 or more; where it's
#   ambiguous, git may still choose by context or core.disambiguate, but libgit2 raises, which
#   sends the name to git); or a ref's name, which both look up by the same rules in the same
#   order (`<name>`, `refs/<name>`, `refs/tags/`, `refs/heads/`, `refs/remotes/`,
#   `refs/remotes/<name>/HEAD`). Not a one-level name in capitals but HEAD (FETCH_HEAD,
#   ORIG_HEAD, MERGE_HEAD...: git reads FETCH_HEAD's first line, libgit2 any such file as a
#   ref), and not what looks like `git describe`'s output (git takes only a commit's id from
#   it). Accepted as insignificant: git also reads a lowercase one-level name from a file of
#   that name at the top of the git directory (`.git/foo`, which nothing git documents
#   writes), first, and libgit2 doesn't, so where such a file exists, libgit2 gives the ref's
#   object (or nothing) where git gives the file's.
# - `@` for HEAD (git's shortcut; libgit2 takes it only alone, so it's given HEAD).
# - `@{u}`, `@{upstream}`: both read branch.<name>.remote and .merge, and map them through the
#   remote's fetch refspecs, of HEAD's branch (no name, or HEAD) or of a branch's name, which
#   git takes as a branch's alone (`refs/heads/<name>`): so only where libgit2 expands the name
#   to that branch first (see _refuse_unlike_upstream; `heads/feat@{u}` is git's, which
#   refuses it). `@{n}` (n > 0) of HEAD or the current branch (no name): both read
#   the n-th entry of the same reflog. Not of another name (git reads the log of the first
#   candidate that has one, without following a symbolic ref; libgit2 the resolved ref's), nor
#   `@{0}` (git reads the newest entry, libgit2 the ref); and where libgit2 finds no entry, git
#   answers (with n entries, git gives the oldest's old value).
# - a path: as it's written. Not `./` or `../` (git takes them from the client's directory,
#   libgit2 as written), nor `/`, `//`, a `.` or `..` part, or a trailing `/`.
#
# git's alone: `@{push}`, `@{-n}`, reflog dates (`@{yesterday}`: libgit2 doesn't read git's
# approxidate as git does, nor take the oldest entry's old value before the log starts),
# `^{/regex}` and `:/regex` (another regex flavor and walk), `:<path>` and `:<n>:<path>` (the
# index), `^@`, `^!`, `^-`, ranges, and names libgit2 errs on where git might not.
_REF_PART = r"(?:[^\x00-\x20\x7f~^:?*\[\\@{}]|@(?!\{))+"
_REVISION = re.compile(
    rf"(?P<base>{_REF_PART})?"
    r"(?P<at>@\{(?:u|upstream|[1-9][0-9]*)\})?"
    r"(?P<suffixes>(?:\^[0-9]*|~[0-9]*|\^\{(?:commit|tree|blob|tag|)\})*)"
    r"(?::(?P<path>.*))?",
    re.DOTALL,
)
_PSEUDO_REF = re.compile(r"[A-Z_]+")
_DESCRIBED = re.compile(r".*-[0-9]+-g[0-9a-fA-F]+")
_BAD_PATH = re.compile(r"^\.{1,2}/|^/|//|/$|(?:^|/)\.{1,2}(?:/|$)")


def _revision(name: str) -> str:
    """`name` as libgit2 is to read it (see _REVISION). Raises Unanswerable where only git
    answers it as git does."""
    return _parse(name)[0]


def _parse(name: str) -> tuple[str, re.Match[str]]:
    """_revision's answer, and `name`'s _REVISION match."""
    match = _REVISION.fullmatch(name)
    why = f"libgit2 doesn't read {name!r} as git does"
    if match is None:
        raise Unanswerable(why)
    base, at, path = match["base"], match["at"], match["path"]
    if base is None and (path is not None or not (at or match["suffixes"])):
        raise Unanswerable(why)  # `:<path>`, `:/text`: the index, or a search
    if base is not None and (
        ".." in base
        or base.endswith((".", "/", ".lock"))
        or (base != "HEAD" and _PSEUDO_REF.fullmatch(base))
        or _DESCRIBED.fullmatch(base)
    ):
        raise Unanswerable(why)
    if at is not None and at[2].isdigit() and base not in (None, "HEAD"):
        raise Unanswerable(why)
    if path is not None and _BAD_PATH.search(path):
        raise Unanswerable(why)
    return ("HEAD" + name[1:] if base == "@" else name), match


_UPSTREAM = ("@{u}", "@{upstream}")


def _refuse_unlike_upstream(repository: pygit2.Repository, revision: str) -> None:
    """Raise Unanswerable where `revision` asks for the upstream (`@{u}`) of a name git takes
    for a branch's (`refs/heads/<name>`) and libgit2 expands to another ref first, or to none
    (`refs/heads/feat@{u}`, `heads/feat@{u}`, a tag's name): git refuses it, or takes the
    branch."""
    match = _REVISION.fullmatch(revision)
    assert match is not None
    base = match["base"]
    if (
        match["at"] in _UPSTREAM
        and base not in (None, "HEAD")
        and _candidates(repository, base)[:1] != [f"refs/heads/{base}"]
    ):
        raise Unanswerable(f"git takes {base!r} in {revision!r} for a branch's name")


@_answers
def rev_parse_names(
    directory: str, env: Mapping[str, str | bytes], names: Sequence[str]
) -> list[str | None]:
    """The id of the object each of `names` names, or None (see batch.rev_parse), from
    libgit2's revparse. A name of nothing (empty, a line ending, a NUL) is None. Raises
    Unanswerable where libgit2 would answer differently from git, for the repository (see
    open_repository, and replace refs) or for any name (see _REVISION), or where libgit2 errs
    or finds no reflog entry or upstream (git says what's wrong, or answers)."""
    revisions = [
        None if not name or any(c in name for c in "\n\r\0") else _revision(name) for name in names
    ]
    repository = open_repository(directory, env)
    _refuse_replace_refs(repository)
    found: list[str | None] = []
    for revision in revisions:
        if revision is None:
            found.append(None)
            continue
        named = _lookup(repository, revision)
        found.append(None if named is None else str(named.id))
    return found


def _lookup(repository: pygit2.Repository, revision: str) -> pygit2.Object | None:
    """The object `revision` (_revision's answer for a name) names, from libgit2's revparse,
    or None where it names nothing, as git finds nothing either. Raises Unanswerable for the
    upstream of a name git takes otherwise (see _refuse_unlike_upstream), where libgit2 finds
    no reflog entry or upstream (git may find one, or says why), and where it errs."""
    pygit2 = _pygit2()
    _refuse_unlike_upstream(repository, revision)
    try:
        return repository.revparse_single(revision)
    except KeyError:
        if "@{" in revision:
            raise Unanswerable(f"libgit2 found nothing for {revision!r}") from None
        return None
    except (pygit2.GitError, ValueError, UnicodeError) as error:
        raise Unanswerable(f"libgit2 can't read {revision!r}: {error}") from error


# How libgit2 expands a ref's short name (refs.c's git_reference_dwim), as git does (refs.c's
# ref_rev_parse_rules), in order.
_DWIM = (
    "{}",
    "refs/{}",
    "refs/tags/{}",
    "refs/heads/{}",
    "refs/remotes/{}",
    "refs/remotes/{}/HEAD",
)


@_answers
def symbolic_full_names(
    directory: str, env: Mapping[str, str | bytes], names: Sequence[str]
) -> list[str | None]:
    """Each name's full ref name, as `git rev-parse --verify --symbolic-full-name` gives it
    (see batch.rev_parse), from libgit2: the ref the name expands to, resolved as git resolves
    it, "HEAD" for a detached HEAD, or None for a name that names no ref, or a symbolic one that
    names nothing (HEAD on an unborn branch). Raises Unanswerable for a name with more than a
    ref's name (`main@{u}`, `HEAD~1`: git expands some), one that expands to several refs (git
    says nothing of an ambiguous one; this leaves git to tell), and where open_repository does."""
    for name in names:
        if (
            _REVISION.fullmatch(name) is None
            or _revision(name) != name
            or any(c in name for c in "@^~:")
        ):
            raise Unanswerable(f"libgit2 doesn't expand {name!r} as git does")
    repository = open_repository(directory, env)
    pygit2 = _pygit2()
    # libgit2 reads past a damaged packed-refs looking up one ref (git fails), but not listing
    # them all, which raises (see _answers).
    repository.raw_listall_references()
    found: list[str | None] = []
    for name in names:
        candidates = _candidates(repository, name)
        if len(candidates) > 1:
            raise Unanswerable(f"{name!r} names several refs")
        try:
            found.append(repository.lookup_reference_dwim(name).name if candidates else None)
        except KeyError:
            found.append(None)
        except (pygit2.GitError, ValueError) as error:
            raise Unanswerable(f"libgit2 can't expand {name!r}: {error}") from error
    return found


def _candidates(repository: pygit2.Repository, name: str) -> list[str]:
    """The refs `name` expands to (see _DWIM), in order."""
    found: list[str] = []
    for rule in _DWIM:
        try:
            if repository.references.get(rule.format(name)) is not None:
                found.append(rule.format(name))
        except ValueError:  # pygit2's InvalidSpecError: no ref's name
            pass
    return found


def _real(path: str | None) -> Path:
    """`path`, a git directory or worktree libgit2 gives, which git gives as a real path (its
    strbuf_realpath, which resolves symbolic links). Raises Unanswerable on Windows where
    it isn't one: libgit2 resolves links on Linux and macOS (git_fs_path_prettify_dir, with
    realpath(3)), but not on Windows (with GetFullPathNameW), where Git for Windows does.
    A real path spelled otherwise there (e.g. with an 8.3 short name, such as RUNNER~1) goes
    to git too, deliberately: git's spelling of it is git's to say, and asking costs a
    process, never a wrong answer."""
    assert path is not None
    found = Path(path)
    if sys.platform == "win32" and found != Path(os.path.realpath(found)):
        raise Unanswerable(f"libgit2 doesn't resolve a symbolic link in {path} on Windows")
    return found


@_answers
def git_dir(directory: str, env: Mapping[str, str | bytes]) -> Path:
    """The client's own git directory, as `git rev-parse --path-format=absolute --git-dir`
    gives it: libgit2's, which both resolve to a real path (see _real). Raises Unanswerable
    where _real or open_repository does."""
    return _real(open_repository(directory, env).path)


@_answers
def object_format(directory: str, env: Mapping[str, str | bytes]) -> bytes:
    """The repository's object format, as `git rev-parse --show-object-format` gives it:
    "sha1", git's where `extensions.objectFormat` is unset, as it is in every repository
    open_repository opens: it raises Unanswerable where the config sets it, whatever to
    (libgit2 reads no SHA-256 repository), and git answers instead."""
    open_repository(directory, env)
    return b"sha1"


@_answers
def git_common_dir(directory: str, env: Mapping[str, str | bytes]) -> Path:
    """The repository's common directory, as `git rev-parse --path-format=absolute
    --git-common-dir` gives it: the git directory, where the repository has no linked
    worktrees. Raises Unanswerable where it has some (pygit2 gives no common directory, so
    libgit2 can't tell a linked worktree's from the main one's), and where _real or
    open_repository does."""
    repository = open_repository(directory, env)
    if repository.list_worktrees():
        raise Unanswerable(
            "the repository has linked worktrees, whose common directory pygit2 doesn't give"
        )
    return _real(repository.path)


@_answers
def show_toplevel(directory: str, env: Mapping[str, str | bytes]) -> Path | None:
    """The top of the client's worktree, as `git rev-parse --show-toplevel` gives it: libgit2's
    working directory (from discovery, or core.worktree, which both read alike, as a real
    path), or None for a bare repository. Raises Unanswerable from in its git directory, where
    git knows no worktree and libgit2 still gives one; where a worktree's own config
    (config.worktree, under extensions.worktreeConfig) sets core.worktree, which git reads
    for a linked worktree too, and libgit2 only for the main one (its repository.c,
    load_workdir, takes a linked worktree's from its gitdir file), as pygit2 can't tell a
    linked worktree from the main one; and where _real or open_repository does."""
    repository = open_repository(directory, env)
    if repository.is_bare:  # libgit2's: no working directory
        return None
    worktree_level = _pygit2().enums.ConfigLevel.WORKTREE
    if any(
        entry.name == "core.worktree" and entry.level == worktree_level
        for entry in repository.config
    ):
        raise Unanswerable("the worktree's own config sets core.worktree")
    git_dir = _real(repository.path)
    inside = Path(os.path.realpath(directory or "."))
    if inside == git_dir or git_dir in inside.parents:
        raise Unanswerable("the client's directory is in the git directory")
    return _real(repository.workdir)


@_answers
def head_target(directory: str, env: Mapping[str, str | bytes]) -> str | None:
    """The full name of the ref HEAD points at (whether or not it exists: an unborn branch's
    too), as `git symbolic-ref HEAD` gives it, or None for a detached HEAD: libgit2 reads HEAD
    as git does, a symbolic ref or an id, in the repositories open_repository opens. Raises
    Unanswerable where open_repository does."""
    pygit2 = _pygit2()
    head = open_repository(directory, env).lookup_reference("HEAD")
    if head.type != pygit2.enums.ReferenceType.SYMBOLIC:
        return None
    return cast(str, head.target)


@_answers
def operation_state(directory: str, env: Mapping[str, str | bytes]) -> str:
    """libgit2's `git_repository_state` of the client's worktree (pygit2's RepositoryState's
    name, e.g. "MERGE"). Raises Unanswerable where open_repository does, and where git knows
    no worktree (a bare repository, or from in the git directory), where `git status` fails,
    and where _real does."""
    repository = open_repository(directory, env)
    git_dir = _real(repository.path)
    inside = Path(os.path.realpath(directory or "."))
    if repository.is_bare or inside == git_dir or git_dir in inside.parents:
        raise Unanswerable("git knows no worktree there, which git status needs")
    return repository.state().name


@_answers
def read_object_info(
    directory: str, env: Mapping[str, str | bytes], name: str, *, replace_refs_checked: bool = False
) -> NativeObject | None:
    """The object `name` names (its header: no content), as `git cat-file --batch-command`'s
    `info` finds it, or None if it names nothing. A full SHA-1 id is read_local_objects';
    another name is libgit2's revparse's, in the syntax it reads as git does (see _REVISION),
    for a name git would warn nothing of: a ref's name that's no hex (a short id may be read
    as one), and expands to one ref at most (else git warns that it's ambiguous). Raises
    Unanswerable for the rest, and where rev_parse_names does. `replace_refs_checked` is
    read_local_objects'."""
    if is_full_sha1_name(name):
        return read_local_objects(
            directory, env, [name], contents=False, replace_refs_checked=replace_refs_checked
        )[0]
    revision, match = _parse(name)
    base = "HEAD" if match["base"] == "@" else match["base"]
    if base is not None and re.fullmatch(r"[0-9a-fA-F]{4,}", base):
        raise Unanswerable(f"git warns of {base!r} where a ref has that name")
    repository = open_repository(directory, env)
    if not replace_refs_checked:
        _refuse_replace_refs(repository)
    pygit2 = _pygit2()
    if base is not None and len(_candidates(repository, base)) > 1:
        raise Unanswerable(f"git warns that {base!r} is ambiguous")
    if (found := _lookup(repository, revision)) is None:
        return None
    try:
        kind, size = repository.odb.read_header(found.id)
    except (pygit2.GitError, KeyError, ValueError) as error:
        raise Unanswerable(f"libgit2 can't read {revision!r}: {error}") from error
    return NativeObject(str(found.id), kind.name.lower(), size, b"")


@_answers
def ls_tree(
    directory: str, env: Mapping[str, str | bytes], tree: str, *, recursive: bool
) -> list[tuple[str, str, str, bytes]]:
    """Each entry (mode, type, id, path) of the tree `tree` names (or a commit's), as `git
    ls-tree --full-tree` lists them: at its top, or with `recursive`, every file below it
    (`-r`, no directories). Tree order is the order of the paths' bytes, as in an index, which
    a tree read into an empty in-memory index lists recursively (libgit2's own walk, not
    ours). Raises Unanswerable where rev_parse_names does, and where `tree` names nothing or
    a blob (git says so), or names a tree whose entry for a file has a mode git reads as
    another (a legacy 100664: git gives the canonical 100644, as libgit2's tree entries do,
    but its index keeps the mode as written) that libgit2 can't look up again."""
    if "\0" in tree:  # no process takes it, for git to say so
        raise Unanswerable(f"{tree!r} has a NUL")
    revision = _revision(tree)
    repository = open_repository(directory, env)
    _refuse_replace_refs(repository)
    pygit2 = _pygit2()
    try:
        if (named := _lookup(repository, revision)) is None:
            raise Unanswerable(f"{tree!r} names nothing (git says so)")
        found = named.peel(pygit2.Tree)
    except (KeyError, pygit2.GitError, ValueError) as error:
        raise Unanswerable(f"libgit2 found no tree for {tree!r}: {error}") from error
    if not recursive:
        return [
            (f"{entry.filemode:06o}", entry.type_str, str(entry.id), entry.raw_name or b"")
            for entry in found
        ]
    index = pygit2.Index()
    index.read_tree(found)
    files: list[tuple[str, str, str, bytes]] = []
    modes = pygit2.enums.FileMode
    canonical = {modes.BLOB, modes.BLOB_EXECUTABLE, modes.LINK, modes.COMMIT}
    for position in range(len(index)):
        try:
            entry: pygit2.IndexEntry = index[position]
        except UnicodeDecodeError as error:
            # pygit2 decodes the path as a file name: on Windows, UTF-8 alone.
            raise Unanswerable(f"pygit2 can't decode a path in {tree!r}: {error}") from error
        mode = entry.mode
        if mode not in canonical:  # the tree entry's mode, which libgit2 reads as git does
            try:
                mode = found[os.fspath(entry.path)].filemode
            except (KeyError, ValueError, UnicodeError) as error:
                raise Unanswerable(f"libgit2 can't read {entry.path!r}'s mode: {error}") from error
        kind = "commit" if mode == modes.COMMIT else "blob"
        # libgit2's bytes, as pygit2 decoded them.
        files.append((f"{mode:06o}", kind, str(entry.id), os.fsencode(entry.path)))
    return files


def _commits(repository: pygit2.Repository, names: Sequence[str]) -> list[pygit2.Oid]:
    """The commit each of `names` names (peeling a tag), in the syntax libgit2 reads as git
    does (see _REVISION). Raises Unanswerable for other syntax, and for a name that names
    nothing or no commit (git says which)."""
    pygit2 = _pygit2()
    found: list[pygit2.Oid] = []
    for name in names:
        try:
            if (named := _lookup(repository, _revision(name))) is None:
                raise Unanswerable(f"{name!r} names nothing (git says so)")
            found.append(named.peel(pygit2.Commit).id)
        except (KeyError, pygit2.GitError, ValueError) as error:
            raise Unanswerable(f"libgit2 finds no commit for {name!r}: {error}") from error
    return found


def _ancestry(
    directory: str, env: Mapping[str, str | bytes], names: Sequence[str]
) -> tuple[pygit2.Repository, list[pygit2.Oid]]:
    """The repository, opened for an ancestry read, and the commits `names` name. Raises
    Unanswerable where open_repository does, and for replace refs, which git applies to the
    commits it walks and libgit2 doesn't. (libgit2 reads grafts, info/grafts, as git does, and
    a shallow clone is git's: see open_repository.)"""
    repository = open_repository(directory, env)
    _refuse_replace_refs(repository)
    return repository, _commits(repository, names)


@_answers
def merge_base(
    directory: str, env: Mapping[str, str | bytes], first: str, second: str
) -> list[str]:
    """`git merge-base <first> <second>`'s answer, from libgit2's git_merge_base: [] where they
    have no common ancestor, and [the base] where it's one of them (one is the other's
    ancestor: then it's their only merge base). Raises Unanswerable where the base is neither,
    as there may be several (after criss-cross merges), of which git and libgit2 may pick
    different ones and pygit2 can't list them all, and where _ancestry does."""
    repository, (one, two) = _ancestry(directory, env, [first, second])
    # None for no merge base, which pygit2's types leave out.
    base = cast("pygit2.Oid | None", repository.merge_base(one, two))
    if base is None:
        return []
    if base not in (one, two):
        raise Unanswerable("libgit2 can't tell whether there are several merge bases")
    return [str(base)]


@_answers
def is_ancestor(
    directory: str, env: Mapping[str, str | bytes], ancestor: str, descendant: str
) -> bool:
    """`git merge-base --is-ancestor <ancestor> <descendant>`'s answer: whether they're the same
    commit or libgit2's git_graph_descendant_of says so. Raises Unanswerable where _ancestry
    does."""
    repository, (older, newer) = _ancestry(directory, env, [ancestor, descendant])
    return older == newer or repository.descendant_of(newer, older)


@_answers
def independent(directory: str, env: Mapping[str, str | bytes], names: Sequence[str]) -> list[str]:
    """`git merge-base --independent`'s answer: each commit of `names` that none of the others
    descends from (libgit2's git_graph_descendant_of), each once, in the order given, as git
    gives them. Raises Unanswerable where _ancestry does."""
    repository, found = _ancestry(directory, env, names)
    commits = list(dict.fromkeys(found))
    return [
        str(commit)
        for commit in commits
        if not any(other != commit and repository.descendant_of(other, commit) for other in commits)
    ]


# The walks libgit2's revwalk (revwalk.c, commit_list.c, at 1.9) lists as `git rev-list`
# (revision.c, commit.c) does, in the same order, decided from both sources: one included
# commit, any excluded (`^<rev>`, `^<rev>^@`), unsorted (GIT_SORT_NONE, git's default order),
# maybe first parents only (git_revwalk_simplify_first_parent), and then filtered by number of
# parents and cut to a count, as git's --merges, --no-merges and --max-count do to what it
# lists. Both pop the newest commit (by committer date) from a list each commit's parents are
# inserted into by date, after any of the same date (commit_list_insert_by_date in each); the
# parents of a commit already excluded all, of one included only the first with first parents
# only (as git without --exclude-first-parent-only). With nothing excluded, neither limits the
# walk: each lists commits as it pops them, the same. With an exclude, each first limits it
# (limit_list), the same way, then lists what was left included, in that order: an included
# commit is only ever inserted by an included child, so the order of those is the same
# whatever order the excluded commits are popped in, which differs: git sorts the commits given
# by date first, libgit2 takes them as pushed; and libgit2 inserts an excluded commit again for
# each excluded child it's reached from, git once. Both stop limiting once only excluded
# commits are left, older than the last included one, five pops later (SLOP); where commit
# dates follow history (none before a parent's), nothing that stop leaves unvisited can reach
# an included commit, so both list the same commits. Accepted as insignificant: where a commit
# is dated before its parent (a wrong clock), git's stop can leave included a commit an
# excluded one reaches (its documented heuristic), and libgit2's extra inserts can make it stop
# at another point, so the two may then list different commits, each as git's heuristic would.
#
# git's alone: more than one included commit (git sorts them by date first, libgit2 doesn't, so
# their histories interleave otherwise), `^@` included, a symmetric difference, --topo-order
# (git's and libgit2's topological sorts break ties otherwise), and every other option.
# Replace refs (which git applies, libgit2 doesn't) and a shallow clone are git's (see
# open_repository, _ancestry); grafts both read.


@_answers
def walk(
    directory: str,
    env: Mapping[str, str | bytes],
    include: str,
    exclude: Sequence[str],
    *,
    exclude_parents: Sequence[str] = (),
    first_parent: bool = False,
    merges: bool | None = None,
    max_count: int | None = None,
) -> list[str]:
    """The ids of the commits `git rev-list` lists, in its order, for the walk
    from `include` excluding `exclude` and the parents of each of `exclude_parents` (as
    `^<name>^@`), in the syntax libgit2 reads as git does (see _REVISION): with
    `first_parent` (`--first-parent`), then only merges where `merges` is True (`--merges`),
    none where it's False (`--no-merges`), and at most `max_count` (`--max-count`, 0 or more),
    from libgit2's revwalk (see above). Raises Unanswerable where _ancestry does, and where
    libgit2 fails walking (e.g. a missing commit, which git may walk past)."""
    pygit2 = _pygit2()
    repository, [tip, *hidden] = _ancestry(directory, env, [include, *exclude])
    for named in _commits(repository, exclude_parents):
        hidden.extend(cast("pygit2.Commit", repository[named]).parent_ids)
    found: list[str] = []
    if max_count == 0:
        return found
    try:
        walker = repository.walk(tip, pygit2.enums.SortMode.NONE)
        if first_parent:
            walker.simplify_first_parent()
        for commit in hidden:
            walker.hide(commit)
        for commit in walker:
            # git's --merges keeps a commit of two parents or more, --no-merges one of one or
            # none, counting all its parents, with first parents only too.
            if merges is not None and (len(commit.parent_ids) > 1) != merges:
                continue
            found.append(str(commit.id))
            if len(found) == max_count:
                break
    except (KeyError, ValueError) as error:  # pygit2's for a missing or invalid object
        raise Unanswerable(f"libgit2 can't walk from {include!r}: {error}") from error
    return found


@_answers
def branch_heads(directory: str, env: Mapping[str, str | bytes]) -> dict[str, str]:
    """Each branch's object, by full name (`refs/heads/...`), as `git for-each-ref refs/heads/`
    gives its objectname (a symbolic ref's target's), loose or packed, from libgit2's refs.
    Raises Unanswerable where open_repository does, and for a symbolic ref libgit2 can't
    resolve (git says what it makes of one)."""
    repository = open_repository(directory, env)
    found: dict[str, str] = {}
    for name in repository.references:
        if name.startswith("refs/heads/"):
            try:
                found[name] = str(repository.references[name].resolve().target)
            except KeyError as error:
                raise Unanswerable(f"libgit2 can't resolve {name}") from error
    return found


def system_config_files() -> list[str]:
    """Where libgit2 looks for the system-wide config file: `gitconfig` in each directory of
    its search path, in order (sysdir.c, as it started: /etc off Windows), of which it reads
    the first there is."""
    pygit2 = _pygit2()
    directories = pygit2.settings.search_path[pygit2.enums.ConfigLevel.SYSTEM]
    return [os.path.join(found, "gitconfig") for found in directories.split(os.pathsep) if found]


@_answers
def config_list(directory: str, env: Mapping[str, str | bytes]) -> list[tuple[bytes, bytes | None]]:
    """Every config entry (key, value; None for a key with no value) git reads for the
    repository, in the order it reads them: libgit2 reads the same files, lowest level first
    (config.c's all_iter_next: system, XDG, global, local), each in its order, and keys as git
    prints them (section and name lower case). Raises Unanswerable where open_repository
    does, and where an include (include.path, includeIf.*: libgit2 doesn't take every
    condition git does, e.g. hasconfig:) or worktree config (extensions.worktreeConfig) is
    set."""
    repository = open_repository(directory, env)
    entries = [(entry.raw_name, entry.raw_value) for entry in repository.config]
    for key, _ in entries:
        if key.startswith((b"include.", b"includeif.")) or key == b"extensions.worktreeconfig":
            raise Unanswerable(f"the config sets {key.decode(errors='replace')}")
    return entries


# How `git config` sets and unsets a key of the repository's own config (git's config.c,
# repo_config_set_multivar_in_file_gently, from builtin/config.c), and how libgit2 does
# (config_file.c: config_file_set, config_file_delete, config_file_write), decided from their
# sources (git 2.56, libgit2 1.9). Both lock the file (config.lock beside it), read it under
# the lock, write it whole to the lock file and rename that over it. write_config has libgit2
# make a change where git would read what it writes as it reads what git writes, and raises
# Unanswerable, for git to make it, where they would differ:
#
# - The key. libgit2 refuses some keys git takes (a section starting with "-") and takes some
#   git refuses (a name starting with a digit, "a.1b": git wants a letter): a key libgit2
#   refuses, or whose name starts with a digit, is git's, which makes it or says why. A
#   subsection with a tab or a backspace is git's: libgit2 escapes them in a new section's
#   header ("\t"), which git reads as the letter. Otherwise both match a key as config_key
#   says (section and name in any case, the subsection as written).
# - The value. Both escape a newline, a tab, '"' and '\', and quote a value with ';' or '#' in
#   it or a space at either end. libgit2 also escapes a backspace ("\b", which git reads as
#   one) and quotes an empty value (`""`, which git reads as empty): insignificant. git quotes
#   a carriage return, libgit2 doesn't, and git reads an unquoted one before the line's end
#   as part of the line's end: a value with one is git's.
# - Text that isn't UTF-8, or has a NUL (no process takes one: git's raises as it does).
# - Several values of the key in the file: git refuses to set the key, and unsets one value
#   of several by matching it exactly, which libgit2 does only by a regex: both are git's.
#   An unset of a key with one value, or none, and a set of a key with one or none, are
#   libgit2's; one of several values (SEVERAL_VALUES) or none (NOT_FOUND) is said without
#   writing, as git writes nothing then.
# - An include in the file (include.path, includeIf.*.path): libgit2 counts the values of the
#   files it includes as the file's (refusing to set a key one sets), git the file's alone,
#   and where a new key goes relative to an include decides which wins: git's.
# - The file's permissions. git gives the file it writes the old one's (a chmod of the lock),
#   libgit2 0666 less the umask: a file with other permissions is git's (on Windows, a
#   read-only one).
# - A symbolic link: both write the file it leads to, but follow a chain of links unlike each
#   other past five: git's.
# - A held lock: libgit2 fails at once, git 2.56 waits core.configLockTimeout, and
#   write_configs tries git again: git's. libgit2 fails at nothing else but before it
#   renames its lock over the file (a failure re-reading what it wrote can't happen to a file
#   with no includes, but for want of memory), so any failure is git's, which says why.
# - Insignificant: libgit2 leaves a key's value as it is where it's set to it (git writes it
#   again), puts a new key at the end of its section's first block (git after the last entry
#   of its last), leaves a section an unset empties (git removes it if nothing comments on
#   it), and writes a line it replaces in its own form: git reads the same values from either.
# - No difference: extensions.worktreeConfig. libgit2 writes only the local level
#   (repository.c's load_config sets that write order), as git config does without
#   --worktree; and this writes the file it's given, the repository's own. Nor a file with
#   CRLF line endings: both copy the lines they don't change as they are, end their own with
#   LF, and read a value before a CRLF without the CR (git's get_next_char, libgit2's parser
#   trimming the line's end).
# - Accepted: a write another process makes after libgit2 has read the file to check it and
#   before it has locked it (git checks under the lock). A write while another process holds
#   the lock is git's, above; tools that write the config take turns (see the Plan).
# - Accepted, by the maintainer's choice (libgit2 writes them, with no detection): a section
#   header sharing its line with an entry (`[a] b = 1`), which git never writes, so only a
#   hand-edited file has one: libgit2's set or unset of any key copies or keeps that entry
#   where git rewrites it as it should; a value with an unterminated quote (`b = "x`), which
#   git refuses as an invalid file and libgit2 reads and writes back repaired; and a
#   deprecated `[a.x]` header, which git takes as the subsection "x" in any case: a set of
#   "a.X.b" goes into it for git, into a new `[a "X"]` for libgit2. See docs/issues.md.
# - What this reads of the git directory itself is metadata, to detect a difference, as the
#   reads' detections do: whether the config is a symbolic link, and its permissions (and the
#   umask, from /proc or a file made for it in the temporary directory). Never its content.
# - A client whose settings give git config (`config=`, `global_config=`, ...) has git write:
#   open_repository refuses that environment, and a `-c` value (core.sharedRepository, say)
#   could change how git writes.


def _created_mode() -> int:
    """The permissions a file libgit2 creates gets: 0666 less the process's umask (POSIX's
    open(2)); on Windows, where Python gives a writable file 0666, that. On Linux the umask
    is read from /proc; elsewhere it's _probed_mode's. A default ACL on the git directory,
    which would give libgit2's file other permissions, isn't seen."""
    if sys.platform == "win32":
        return 0o666
    try:
        with open("/proc/self/status", encoding="ascii") as status:
            for line in status:
                if line.startswith("Umask:"):
                    return 0o666 & ~int(line.split()[1], 8)
    except OSError:
        pass
    return _probed_mode()


def _probed_mode() -> int:
    """The permissions of a file created with 0666 in the temporary directory, for
    _created_mode: setting the umask to read it back would change it for every thread
    meanwhile."""
    import tempfile  # here, not at the top: it takes a few milliseconds to import

    probe = os.path.join(tempfile.gettempdir(), f"git-client-umask-{os.urandom(8).hex()}")
    descriptor = os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        return stat.S_IMODE(os.fstat(descriptor).st_mode)
    finally:
        os.close(descriptor)
        os.unlink(probe)


def _refuse_unlike_text(change: ConfigSet | ConfigUnset) -> tuple[bytes, bytes | None]:
    """The change's key, and value, as UTF-8. Raises Unanswerable for text git and libgit2
    would take or write differently (see write_config)."""
    value = change.value
    texts = (change.key,) if value is None else (change.key, value)
    if any("\0" in text for text in texts):
        raise Unanswerable("the change has a NUL")
    try:
        encoded = [text.encode("utf-8") for text in texts]
    except UnicodeEncodeError:
        raise Unanswerable("the change isn't UTF-8") from None
    name = change.key.rpartition(".")[2]
    if name[:1].isascii() and name[:1].isdigit():
        raise Unanswerable("git refuses a key's name starting with a digit, libgit2 takes it")
    _, dot, rest = change.key.partition(".")
    if dot and any(c in rest.rpartition(".")[0] for c in "\t\b"):
        raise Unanswerable("libgit2 escapes a tab or backspace in a subsection, which git reads")
    if isinstance(change, ConfigSet) and "\r" in change.value:
        raise Unanswerable("libgit2 doesn't quote a value's carriage return, as git does")
    return encoded[0], encoded[1] if len(encoded) > 1 else None


@_answers
def write_config(
    directory: str,
    env: Mapping[str, str | bytes],
    own_config: Callable[[], Path | None],
    change: ConfigSet | ConfigUnset,
) -> ConfigResult:
    """Make `change` to the repository's own config file, which `own_config` gives (its
    common directory's `config`, asked only once the change and the repository pass, as it
    may take git), through libgit2, as `git config` would make it (see Git.write_configs), and
    say what it did; or raise Unanswerable where libgit2 would write it otherwise, or can't:
    where open_repository does, where `own_config` gives None (git can't tell), and for the
    cases above. Opens the file afresh, so it sees what was written before it."""
    key, value = _refuse_unlike_text(change)
    open_repository(directory, env)  # where git config would write elsewhere, or not at all
    if (file := own_config()) is None:
        raise Unanswerable("git can't tell where the repository's config is")
    if os.path.islink(file):
        raise Unanswerable("the config is a symbolic link")
    if stat.S_IMODE(os.stat(file).st_mode) != _created_mode():
        raise Unanswerable("libgit2 wouldn't keep the config's permissions")
    pygit2 = _pygit2()
    config = pygit2.Config(file)  # the file alone, at the local level
    for entry in config:
        if entry.raw_name.startswith((b"include.", b"includeif.")):
            raise Unanswerable("the config has an include")
    try:
        values = list(config.get_multivar(key))
    except UnicodeDecodeError:
        raise Unanswerable("a value of the key isn't UTF-8") from None
    if isinstance(change, ConfigSet):
        assert value is not None
        if len(values) > 1:
            raise Unanswerable("the key has several values")
        config[key] = value
        return ConfigResult.CHANGED
    # git matches a key with no value whatever value an unset gives (from 2.46.1).
    wanted = change.value
    removing = [found for found in values if wanted is None or found in (None, wanted)]
    if not removing:
        return ConfigResult.NOT_FOUND
    if len(removing) > 1:
        return ConfigResult.SEVERAL_VALUES
    if len(values) > 1:
        raise Unanswerable("the key has several values, one of which to remove")
    del config[key]
    return ConfigResult.CHANGED


# What makes git -C <directory> find another worktree's state than libgit2 would discover from
# the directory (GIT_DIR, which names the repository, is read instead): repository_state
# refuses them rather than answer for another.
_DISCOVERY_OVERRIDES = {"GIT_COMMON_DIR", "GIT_WORK_TREE"}


def read_repository_state(directory: str, env: Mapping[str, str | bytes]) -> str | None:
    """The name of libgit2's `git_repository_state` (pygit2's `RepositoryState`, e.g.
    "MERGE") for the repository git -C `directory` finds (a linked worktree's own), or the
    one GIT_DIR names (a relative one from `directory`, as git reads it), or None if there's
    none. Raises ValueError if the environment names a common directory or work tree
    (GIT_COMMON_DIR, GIT_WORK_TREE), which git would read and libgit2 wouldn't, and GitError
    if libgit2 can't open the repository (a reftable or SHA-256 one, which it doesn't
    support)."""
    if overrides := sorted(_DISCOVERY_OVERRIDES & {*os.environ, *env}):
        raise ValueError(f"libgit2 can't read the repository {', '.join(overrides)} names")
    pygit2 = _pygit2()

    directory = directory or "."
    # git -C fails for a file (NotARepositoryError), where libgit2 would discover the
    # repository the file is in. (A missing path discovers nothing either way.)
    if not os.path.isdir(directory):
        return None
    note_backend_read()
    # The client's own environment first, as git gets it.
    git_dir = env.get("GIT_DIR", os.environ.get("GIT_DIR"))
    try:
        if git_dir is not None:
            path = os.path.join(directory, os.fsdecode(git_dir))
            # An empty or missing one is no repository, as for git.
            if not git_dir or not os.path.exists(path):
                return None
        else:
            ceilings = env.get(
                "GIT_CEILING_DIRECTORIES", os.environ.get("GIT_CEILING_DIRECTORIES", "")
            )
            path = pygit2.discover_repository(directory, False, os.fsdecode(ceilings))
            if path is None:
                return None
        return pygit2.Repository(path).state().name
    except (pygit2.GitError, pygit2.InvalidError) as error:
        raise GitError(
            (), None, str(error), message=f"libgit2 can't read this repository: {error}"
        ) from error
