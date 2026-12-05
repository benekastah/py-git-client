"""Commits git lists by a revision walk, with one `git rev-list` for each question (or libgit2's
walk, where it walks as git does), and where refs have been, from their reflogs, with one `git
log --walk-reflogs`."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import Literal, overload

from git_client import native
from git_client.client import (
    CLIENT_TIMEOUT,
    GIT_NEEDED,
    Arg,
    EnvValue,
    GitNeeded,
    ReadOnlyGit,
    Timeout,
    added_environment,
    check_sequence,
    check_spread,
    decode,
    encode,
    libgit2_read,
    read_arguments_fit,
    read_output,
)
from git_client.current import check_on_branch
from git_client.errors import ArgumentListTooLongError, GitError
from git_client.performance import record_read
from git_client.revisions import (
    AllParents,
    Rev,
    SymmetricDifference,
    many,
    revision_arg,
    walk_arg,
)

# Each commit's fields, each ended by a NUL, which none of them can hold (git stops a message at
# one); rev-list ends each commit's with a newline.
_FIELDS = ("%H", "%P", "%an", "%ae", "%ad", "%cn", "%ce", "%cd", "%s")
_FORMAT = "".join(f"{field}%x00" for field in _FIELDS)

# A date as `--date=raw` prints it, with a zone a datetime can hold: git prints what the commit
# records, which can be anything (fsck only warns of a bad zone, or no date at all).
_RAW_DATE = re.compile(r"(\d+) ([+-])([01]\d|2[0-3])([0-5]\d)")

# Each reflog entry's fields, apart by a NUL, and each entry ended by one (-z): its selector
# (`<the ref as given>@{<index>}`), the commit, who moved the ref, and why. None can hold a
# NUL, and git writes a reflog's message on one line.
_REFLOG_FIELDS = ("%gD", "%H", "%gn", "%ge", "%gs")
_SELECTOR = re.compile(r"(.*)@\{(\d+)\}", re.ASCII | re.DOTALL)


@dataclass(frozen=True)
class Signature:
    """Who authored or committed a commit, and when, as the commit says: `date` is aware, in
    the commit's own time zone. Like any datetime's, its `==` compares instants, so the same
    moment in two zones is equal: `date.utcoffset()` tells them apart. It's None where the
    commit records no date, or one a datetime can't hold (a zone that isn't `±HHMM` of a
    real offset, a year past 9999), which git takes, and fsck only warns of.

    `raw_date` is the date as git's `--date=raw` prints it (`<seconds> <zone>`, e.g.
    "1700000000 +0100"), set by `rev_list`, so `commit_tree` can write a date `date` can't
    hold; None where git prints none (a date it can't read, e.g. one missing or with no
    zone), and for a Signature made otherwise. `==` leaves it out."""

    name: str
    email: str
    date: datetime | None
    raw_date: str | None = field(default=None, compare=False)


@dataclass(frozen=True)
class Commit:
    """A commit, as git reads it: its full id, its parents' (in order: the first is the one
    a merge was made on), its author and committer, its subject (git's: the first paragraph
    of its message, on one line), and its whole message, as written, if `rev_list` was asked
    for it (else None). `short_id`, if `rev_list` was asked for it (else None), is the id as
    git abbreviates it (`%h`): as long as `core.abbrev` says, or longer, to be unique in the
    repository, as git decides; for showing, not keeping. `==` leaves it out. Text is UTF-8,
    which git reencodes each message to; bytes that aren't are kept as surrogates (see
    `decode`)."""

    id: str
    parents: tuple[str, ...]
    author: Signature
    committer: Signature
    subject: str
    message: str | None = None
    short_id: str | None = field(default=None, compare=False)


type WalkRev = Rev | AllParents | SymmetricDifference
"""What a walk (`Revisions`) includes: a revision (`Rev`), every parent of one (`AllParents`)
or the commits on either side of two but not both (`SymmetricDifference`)."""


@dataclass(frozen=True, init=False)
class Revisions:
    """Which commits a revision walk lists, as `git rev-list` reads its arguments: those
    reachable from any of `include` and from none of `exclude` (each a revision, `Rev`, e.g.
    "main", `Ancestor("main", 2)`, or `AllParents(rev)`, its parents; an include can also be a
    `SymmetricDifference`; one or several). So `Revisions("topic", exclude="main")` is git's
    `main..topic`. With `no_walk`, only the commits `include` names, each once, and none of
    their ancestors (`--no-walk`). Without a walk, an exclude would drop only the commits it
    names, not their history, so it takes no `exclude` (nor `cherry_pick`, which needs one),
    nor a SymmetricDifference, which excludes (ValueError). Then, of those:

    - `merges`: True, only merges (`--merges`); False, none (`--no-merges`).
    - `first_parent`: follow only each merge's first parent (`--first-parent`).
    - `cherry_pick`: leave out each commit whose patch (as `git patch-id` sees it) a commit
      reachable from the exclude and not the include has: git's `--cherry-pick --right-only
      <exclude>...<include>`, which takes one `Rev` on each side (ValueError otherwise).
    - `since`: only commits committed at or after it (`--max-age`, which `--since` gives
      git: by the committer's date, not the author's). An aware datetime: a naive one raises
      ValueError, rather than be taken for local time. One before 1970 keeps every commit,
      as git's dates start then.
    - `author`: only commits whose author, as `Name <email>`, contains this text (a fixed
      string, not a pattern: `--fixed-strings --author`), as the commit records it: the
      mailmap, which `git log --author` reads by default, maps no one.
    - `paths`: only commits that change one of these (and history simplified as git's
      pathspec limiting does), each a path from the top of the worktree, as git reports one,
      taken as it is, even if it holds `*` or `:`. The top itself is `""` (all of it): a path
      with a `.` or `..` part matches nothing, as git reports none, so for top-level files
      pass `""`, not `"."` (as `PurePosixPath("b").parent` gives). With `no_walk`, git 2.55.0
      and 2.55.1 ignore them and list each commit given (git's bug, fixed in 2.56.0).

    Raises ValueError for a str that isn't only a name (see `Rev`), and for a path with a NUL,
    which git's command line, where each path goes as a pathspec, can't hold; TypeError for a
    path object (`TreePath`, `IndexPath`), which names no commit (see `commit_arg`).
    """

    include: tuple[WalkRev, ...]
    exclude: tuple[Rev | AllParents, ...]
    merges: bool | None
    first_parent: bool
    cherry_pick: bool
    since: datetime | None
    author: str | None
    paths: tuple[str, ...]
    no_walk: bool

    def __init__(
        self,
        include: WalkRev | Sequence[WalkRev],
        exclude: Rev | AllParents | Sequence[Rev | AllParents] = (),
        *,
        merges: bool | None = None,
        first_parent: bool = False,
        cherry_pick: bool = False,
        since: datetime | None = None,
        author: str | None = None,
        paths: Sequence[str] = (),
        no_walk: bool = False,
    ) -> None:
        include = many(include)
        exclude = many(exclude)
        for given in (*include, *exclude):
            walk_arg(given)  # raises for a str that isn't a name, or a path
        if cherry_pick and (len(include), len(exclude)) != (1, 1):
            raise ValueError("cherry_pick takes one include and one exclude")
        ranges = AllParents | SymmetricDifference
        if cherry_pick and (isinstance(include[0], ranges) or isinstance(exclude[0], ranges)):
            raise ValueError("cherry_pick takes a revision on each side, not a range")
        if no_walk and exclude:
            raise ValueError("no_walk lists the commits given, so it takes no exclude")
        if no_walk and any(isinstance(given, SymmetricDifference) for given in include):
            raise ValueError("no_walk lists the commits given, not a SymmetricDifference")
        if since is not None and since.utcoffset() is None:
            raise ValueError(f"since is naive, so its zone is unknown: {since!r}")
        check_sequence(paths, "Revisions' paths")
        for path in paths:
            if "\0" in path:
                raise ValueError(f"a path can't hold a NUL: {path!r}")
        values = {
            "include": include,
            "exclude": exclude,
            "merges": merges,
            "first_parent": first_parent,
            "cherry_pick": cherry_pick,
            "since": since,
            "author": author,
            "paths": tuple(paths),
            "no_walk": no_walk,
        }
        for name, value in values.items():
            object.__setattr__(self, name, value)


@overload
def rev_list(
    git: ReadOnlyGit,
    revisions: Revisions,
    *,
    count: Literal[True],
    max_count: int | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> int: ...
@overload
def rev_list(
    git: ReadOnlyGit,
    revisions: Revisions,
    *,
    count: Literal[False] = False,
    max_count: int | None = None,
    reverse: bool = False,
    topo_order: bool = False,
    messages: bool = False,
    short_ids: bool = False,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> list[Commit]: ...
@record_read("git")
def rev_list(
    git: ReadOnlyGit,
    revisions: Revisions,
    *,
    count: bool = False,
    max_count: int | None = None,
    reverse: bool = False,
    topo_order: bool = False,
    messages: bool = False,
    short_ids: bool = False,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> list[Commit] | int:
    """The commits `revisions` describes, newest first (by committer date, as git walks them),
    or, with `topo_order`, with no line of history's commits shown between another's, and
    never a parent before its children (`--topo-order`). `max_count` keeps the first so many
    (`max_count=1` asks whether there are any, stopping at the first); `reverse` then gives
    them oldest first, as git does (so with both, the newest `max_count`, oldest first).
    `messages` reads each commit's whole message too, and `short_ids` its abbreviated id
    (`Commit.short_id`). With `count`, how many there are (at most `max_count`), without
    listing them (`--count`), which takes none of the listing's options, `messages`,
    `short_ids`, `reverse` and `topo_order` (ValueError).

    One `git rev-list`, given the revisions on its stdin, so there can be as many as git
    takes. A `count` is in-process (see the client's `backend`) where libgit2 walks as git
    does (see `walk_in_process`): else one `git rev-list` (with Backend.LIBGIT2, NeedsGitError
    instead where libgit2 would answer otherwise, as for replace refs; a walk with no libgit2
    path is git's whatever the backend). Raises UnknownRevisionError for a revision git can't
    resolve."""
    check_on_branch(git, revisions, timeout=timeout)
    options = [f"--max-count={max_count}"] if max_count is not None else []
    options += walk_order(reverse=reverse, topo_order=topo_order)
    if count:
        listing = {
            "messages": messages,
            "short_ids": short_ids,
            "reverse": reverse,
            "topo_order": topo_order,
        }
        if given := [name for name, on in listing.items() if on]:
            raise ValueError(f"rev_list's count lists nothing, so takes no {', '.join(given)}")
        ids = walk_in_process(git, revisions, max_count=max_count)
        if ids is not GIT_NEEDED:
            return len(ids)
        return int(_rev_list(git, revisions, "--count", *options, timeout=timeout))
    # In the order they're read below.
    format = _FORMAT + ("%B%x00" if messages else "") + ("%h%x00" if short_ids else "")
    output = _rev_list(
        git,
        revisions,
        "--no-commit-header",
        "--encoding=UTF-8",
        "--date=raw",
        f"--format={format}",
        *options,
        timeout=timeout,
    )
    fields = decode(output).split("\0")
    per_commit = len(_FIELDS) + short_ids + messages
    found: list[Commit] = []
    for start in range(0, len(fields) - 1, per_commit):
        commit_id, parents, *signatures, subject = fields[start : start + len(_FIELDS)]
        extra = iter(fields[start + len(_FIELDS) : start + per_commit])
        found.append(
            Commit(
                commit_id.removeprefix("\n"),  # ending the commit before
                tuple(parents.split()),
                _signature(*signatures[:3]),
                _signature(*signatures[3:]),
                subject,
                message=next(extra) if messages else None,
                short_id=next(extra, None),
            )
        )
    return found


def walks_in_process(
    revisions: Revisions, *, max_count: int | None = None, topo_order: bool = False
) -> bool:
    """Whether libgit2 has a path for the walk (see native.walk): one include, a `Rev`
    (excludes of any kind), in git's default order (not `topo_order`), filtered by `merges`
    and `first_parent` alone, and `max_count` none or 0 or more. Whether libgit2 then answers
    is libgit2_read's to say (not for replace refs, or a name it reads otherwise)."""
    [include, *more] = revisions.include
    return not (
        more
        or isinstance(include, AllParents | SymmetricDifference)
        or revisions.cherry_pick
        or revisions.since is not None
        or revisions.author is not None
        or revisions.paths
        or revisions.no_walk
        or topo_order
        or (max_count is not None and max_count < 0)
    )


def walk_in_process(
    git: ReadOnlyGit,
    revisions: Revisions,
    *,
    max_count: int | None = None,
    reverse: bool = False,
    topo_order: bool = False,
) -> list[str] | GitNeeded:
    """The ids of the commits `git rev-list` lists for `revisions` (and `max_count`,
    `reverse`, `topo_order` as rev_list's), in its order, from libgit2's walk, in-process, or
    GIT_NEEDED where git is to walk: always for a walk with no libgit2 path (see
    walks_in_process), whatever the backend, and else as libgit2_read says (Backend.GIT;
    replace refs; a name libgit2 reads otherwise, or that names nothing or no commit, which
    git says)."""
    if not walks_in_process(revisions, max_count=max_count, topo_order=topo_order):
        return GIT_NEEDED
    [tip] = revisions.include
    assert not isinstance(tip, AllParents | SymmetricDifference)  # see walks_in_process
    include = revision_arg(tip)
    exclude = [revision_arg(rev) for rev in revisions.exclude if not isinstance(rev, AllParents)]
    parents = [revision_arg(rev.rev) for rev in revisions.exclude if isinstance(rev, AllParents)]
    found = libgit2_read(
        git,
        ("rev-list",),
        lambda: native.walk(
            git.directory,
            added_environment(git),
            include,
            exclude,
            exclude_parents=parents,
            first_parent=revisions.first_parent,
            merges=revisions.merges,
            max_count=max_count,
        ),
    )
    if found is GIT_NEEDED or not reverse:
        return found
    return found[::-1]  # as git's --reverse, after --max-count


def walk_order(*, reverse: bool, topo_order: bool) -> list[str]:
    """rev_list's (and a walk's diff_tree's) options for the order of the commits it lists."""
    return [switch for switch, on in (("--reverse", reverse), ("--topo-order", topo_order)) if on]


def _signature(name: str, email: str, date: str) -> Signature:
    """A Signature from git's fields, the date raw (see raw_datetime): "" where git prints
    none (a date it can't read), which is no raw date."""
    return Signature(name, email, raw_datetime(date), date or None)


def raw_datetime(date: str) -> datetime | None:
    """The datetime of a date as `--date=raw` prints it, seconds since the epoch and a zone,
    or None where it isn't one a datetime can hold."""
    found = _RAW_DATE.fullmatch(date)
    if found is None:
        return None
    seconds, sign, hours, minutes = found.groups()
    offset = timedelta(hours=int(hours), minutes=int(minutes)) * (-1 if sign == "-" else 1)
    try:
        # From the epoch, which, unlike fromtimestamp, takes a date before 1970 on Windows too.
        instant = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(seconds=int(seconds))
        return instant.astimezone(timezone(offset))
    except OverflowError:  # past the year 9999
        return None


def _rev_list(git: ReadOnlyGit, revisions: Revisions, *options: str, timeout: Timeout) -> bytes:
    """What `git rev-list` printed for `revisions`, with `options`."""
    return read_walk_output(git, revisions, "rev-list", *options, timeout=timeout)


def read_walk_output(
    git: ReadOnlyGit,
    revisions: Revisions,
    *args: Arg,
    env: Mapping[str, EnvValue] | None = None,
    timeout: Timeout,
) -> bytes:
    """Read one history walk, moving line-safe path filters to stdin when argv is large."""
    walk, input, walk_env = walk_arguments(revisions)
    environment = {**(walk_env or {}), **(env or {})} or None
    command = (*args, *walk)
    if not revisions.paths:
        return read_output(git, *command, input=input, env=environment, timeout=timeout)

    if read_arguments_fit(git, command, environment):
        try:
            return read_output(git, *command, input=input, env=environment, timeout=timeout)
        except ArgumentListTooLongError:
            # A launch failure makes no partial walk. Retry only if we can shrink it.
            if all("\n" in path or "\r" in path for path in revisions.paths):
                raise

    boundary = len(command) - len(revisions.paths)
    paths = walk[-len(revisions.paths) :]
    keep = tuple(path for path in paths if "\n" in path or "\r" in path)
    if len(keep) != len(paths):
        # Git's --stdin accepts positive pathspecs after a line containing --.
        # It reads the rest line by line, stripping a trailing CR before LF.
        input += b"--\n" + b"".join(
            encode(path) + b"\n" for path in paths if "\n" not in path and "\r" not in path
        )
        command = (*command[:boundary], *keep)
    return read_output(git, *command, input=input, env=environment, timeout=timeout)


def walk_arguments(
    revisions: Revisions,
) -> tuple[tuple[str, ...], bytes, dict[str, EnvValue] | None]:
    """The options, ending with `--` and the paths, the stdin and the environment with which
    a command that walks revisions as `git rev-list` does (rev-list, log) walks `revisions`."""
    options: tuple[str, ...] = ("--stdin",)
    include = [walk_arg(given) for given in revisions.include]
    exclude = [walk_arg(given) for given in revisions.exclude]
    if revisions.cherry_pick:
        lines = [f"{exclude[0]}...{include[0]}"]
        options += ("--cherry-pick", "--right-only")
    else:
        # Each a line of git's stdin: none starts with "-" or holds a line break.
        lines = [*include, *(f"^{name}" for name in exclude)]
    switches = {
        "--merges": revisions.merges is True,
        "--no-merges": revisions.merges is False,
        "--first-parent": revisions.first_parent,
        # After --stdin: git turns --no-walk off for an excluded revision read after it, so
        # before it, one would walk every include's history; after it, git cuts only that one
        # to its tip.
        "--no-walk": revisions.no_walk,
    }
    options += tuple(switch for switch, on in switches.items() if on)
    if revisions.since is not None:
        # git's whole seconds, rounded up: so none before `since` is kept. Not below 0, which
        # git would read as unsigned: no commit is dated before 1970, so 0 keeps them all.
        after = revisions.since - datetime(1970, 1, 1, tzinfo=UTC)
        seconds = max(0, after.days * 86400 + after.seconds + (after.microseconds > 0))
        options += (f"--max-age={seconds}",)
    if revisions.author is not None:
        options += ("--fixed-strings", f"--author={revisions.author}")
    # Paths after "--", each marked to be taken from the top and literally, with what would
    # otherwise take the marks as part of the name, or match other cases, turned off.
    paths = [f":(top,literal){path}" for path in revisions.paths]
    env: dict[str, EnvValue] | None = (
        {"GIT_LITERAL_PATHSPECS": "0", "GIT_ICASE_PATHSPECS": "0"} if paths else None
    )
    input = b"".join(encode(line) + b"\n" for line in lines)
    return (*options, "--", *paths), input, env


@dataclass(frozen=True)
class ReflogEntry:
    """An entry of a ref's reflog, as git reads it: `index`, its place in the reflog (0 the
    newest: the ref's `@{index}`); `id`, the commit the ref was moved to; `name` and `email`,
    who moved it (git's identity then); and `message`, why, as git wrote it (e.g. "commit:
    fix", "rebase (finish): refs/heads/a onto <id>"). Text is UTF-8, as git wrote it; bytes
    that aren't are kept as surrogates (see `decode`)."""

    index: int
    id: str
    name: str
    email: str
    message: str


def check_reflog_ref(name: str) -> None:
    """Raises ValueError unless `reflog` takes `name` (see reflog), before any git starts."""
    full = name == "HEAD" or name.startswith("refs/")
    if not full or any(part in name for part in ("~", "^", ":", "..", "@{", "\0")):
        raise ValueError(f"not a full ref name: {name!r}")


@record_read("git")
def reflog(
    git: ReadOnlyGit, *refs: str, timeout: Timeout = CLIENT_TIMEOUT
) -> dict[str, list[ReflogEntry]]:
    """Each ref's reflog, newest first, by the ref as given (each once, in the order given):
    [] for a ref with none. One `git log --walk-reflogs` for all of them (none for no refs),
    so git's rules apply: it shows only entries of commits it can read, and none past what
    `git reflog expire` removed.

    Each ref is a full ref name: "HEAD", or one starting with "refs/" (e.g. "refs/heads/main",
    "refs/remotes/origin/main", "refs/tags/v1", "refs/stash"), which git names each entry by.
    A shorter one (e.g. "origin/main"), git names by the ref it finds the reflog of, which
    can't be told from the name, so it raises ValueError. So does a name that holds what no
    ref's can and git reads as something else: "~", "^" or ":" (a revision that's no ref, e.g.
    "refs/heads/main~1", of which git prints nothing, as of a ref with no reflog), ".." (a
    range), "@{" (a reflog selector), or a NUL; and "". Raises UnknownRevisionError if a ref
    names nothing (failing them all)."""
    check_spread(refs, "reflog's refs")
    names = list(dict.fromkeys(refs))
    for name in names:
        check_reflog_ref(name)
    found: dict[str, list[ReflogEntry]] = {name: [] for name in names}
    if not names:
        return found
    args = (
        "log",
        "--walk-reflogs",
        "-z",
        "--no-show-signature",  # which log.showSignature would print among the entries
        f"--format={'%x00'.join(_REFLOG_FIELDS)}",
        "--end-of-options",
        *names,
        "--",
    )
    fields = decode(read_output(git, *args, timeout=timeout)).split("\0")
    per_entry = len(_REFLOG_FIELDS)
    if len(fields) % per_entry != 1 or fields[-1]:
        raise GitError(args, 0, f"log printed entries it doesn't document: {fields!r}")
    for start in range(0, len(fields) - 1, per_entry):
        selector, commit_id, name, email, message = fields[start : start + per_entry]
        parsed = _SELECTOR.fullmatch(selector)
        if parsed is None or parsed[1] not in found:
            raise GitError(args, 0, f"log printed a selector it wasn't asked for: {selector!r}")
        found[parsed[1]].append(ReflogEntry(int(parsed[2]), commit_id, name, email, message))
    return found


FORMAT_PATCH_DEFAULTS = (
    # false first: git reads "auto" as turning auto on, leaving a `true` read before it on.
    *("-c", "format.numbered=false", "-c", "format.numbered=auto"),
    *("-c", "format.subjectPrefix=PATCH"),
    *("-c", "format.coverLetter=false", "-c", "format.from=false", "-c", "format.attach="),
    *("-c", "format.thread=false", "-c", "format.signOff=false", "-c", "format.notes=false"),
    *("-c", "format.useAutoBase=false", "-c", "format.mboxrd=false", "-c", "format.noprefix=false"),
    *("-c", "format.forceInBodyFrom=false", "-c", "format.encodeEmailHeaders=true"),
)
"""Before `format-patch`: the value of each of git's `format.*` keys that changes the mailbox
it writes, git's default (`format.attach=` none), so the user's config doesn't reach
`format_patch`. With FORMAT_PATCH_OPTIONS for those that take a list or a file."""

FORMAT_PATCH_OPTIONS = (
    *("--no-signature", "--no-signature-file", "--no-add-header", "--no-to", "--no-cc"),
)
"""After `format-patch`: no signature (git's default is its version, which changes with git)
nor signature file, and no extra headers, To or Cc, whatever `format.signature`,
`format.signatureFile`, `format.headers`, `format.to` and `format.cc` say."""


@record_read("git")
def format_patch(
    git: ReadOnlyGit, revisions: Revisions, *, timeout: Timeout = CLIENT_TIMEOUT
) -> bytes:
    """The commits `revisions` walks, oldest first, as patches in one mailbox, as `git
    format-patch --stdout` writes them (for `am`), from one git: each with the commit's author,
    date and message, and its diff. A single revision walks its history as `git rev-list`
    does, from the root (`--root`), not since that commit as `git format-patch <commit>`
    alone would. Merges are left out, as git leaves them. The user's `format.*` config is
    left out too (`FORMAT_PATCH_DEFAULTS`, `FORMAT_PATCH_OPTIONS`): no cover letter,
    signature, extra headers or base, whatever it says. The patches themselves follow the
    user's diff config (`diff.context`, `diff.srcPrefix`, `core.abbrev`, ...), as `git
    format-patch` does: they still apply with `am`. Raises GitError if git fails."""
    check_on_branch(git, revisions, timeout=timeout)
    args = (*FORMAT_PATCH_DEFAULTS, "format-patch", *FORMAT_PATCH_OPTIONS, "--stdout", "--root")
    return read_walk_output(git, revisions, *args, timeout=timeout)
