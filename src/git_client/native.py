"""libgit2 reads: opening a client's repository as git would find it (`open_repository`),
objects by full SHA-1 id (`read_local_objects`), and `read_repository_state`.

Each raises Unanswerable where libgit2 would answer differently from git, saying why; the
client's backend then runs git or raises NeedsGitError (see client.libgit2_read). Each call
opens the repository afresh, so it sees whatever git wrote before it: libgit2 keeps nothing
between calls."""

import os
import re
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, NamedTuple

from git_client.errors import GitError
from git_client.performance import note_backend_read

if TYPE_CHECKING:
    import pygit2

_OBJECT_NAME = re.compile(r"([0-9a-fA-F]{40})(?:\^\{(blob|commit|tag|tree)\})?")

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


def read_local_objects(
    directory: str, env: Mapping[str, str | bytes], names: Sequence[str], *, contents: bool
) -> list[NativeObject | None]:
    """The object each of `names` (each a full SHA-1 id, maybe `^{<type>}` after it) names, or
    None where the repository has no object of that id, opening the repository once for all
    of them. Raises ValueError for another name, and Unanswerable where libgit2 would answer
    differently from git (see open_repository): replace refs, a ref whose name is one of the
    ids (which git warns of), a peel to the wrong type or a damaged object (git says what's
    wrong), and anything libgit2 fails at (e.g. a corrupt packed-refs: git says what's
    wrong)."""
    matches = [_OBJECT_NAME.fullmatch(name) for name in names]
    if None in matches:
        raise ValueError(f"{names[matches.index(None)]!r} isn't a full SHA-1 id")
    repository = open_repository(directory, env)
    pygit2 = _pygit2()
    try:
        # Once for all the names: listing the refs costs time in proportion to how many
        # there are. A replacement ref can use any hex case, and peeling can meet a
        # replacement beyond the requested id, e.g. at a commit's tree.
        if any(ref.startswith(b"refs/replace/") for ref in repository.raw_listall_references()):
            raise Unanswerable("the repository has replace refs, which libgit2 doesn't apply")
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
            oid = repository.revparse_single(name).id
        if contents:
            kind, content = repository.odb.read(oid)
            size = len(content)
        else:
            kind, size = repository.odb.read_header(oid)
            content = b""
    except (pygit2.GitError, KeyError, ValueError, OSError) as error:
        raise Unanswerable(f"libgit2 can't read {name}: {error}") from error
    object_type = kind.name.lower()
    if requested_type is not None and requested_type != object_type:
        raise Unanswerable(f"{name} peels to a {object_type}")
    return NativeObject(str(oid), object_type, size, content)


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
