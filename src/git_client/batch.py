"""Reads and writes that answer many questions, or make many changes, with one git process."""

import os
import re
import string
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Literal, overload

from git_client import native
from git_client.client import (
    CLIENT_TIMEOUT,
    DIR_QUESTIONS,
    GIT_NEEDED,
    EnvValue,
    Git,
    LinesUnfit,
    ReadOnlyGit,
    Timeout,
    added_environment,
    ask_where,
    ask_where_alone,
    asking,
    batch_line,
    check_sequence,
    check_spread,
    decode,
    encode,
    error_from,
    git_path_question,
    git_process,
    git_run_bytes,
    libgit2_read,
    location,
    object_header,
    read_output,
    read_process,
    read_where,
    recall_where,
    remember_where,
    rev_parse_lines,
    stdout_of,
    where_command,
    where_questions,
)
from git_client.current import check_on_branch
from git_client.diffs import (
    OWN_ATTRIBUTES_CONFIG,
    OWN_ATTRIBUTES_ENV,
    PATCH_CONFIG,
    Diff,
    diff_tree_lines,
    diff_tree_texts,
)
from git_client.errors import (
    CORRUPT_OBJECT,
    MISSING_OBJECT,
    CorruptObjectError,
    GitError,
    MissingObjectError,
    UnknownRevisionError,
    WrongTypeError,
)
from git_client.history import Revisions, read_walk_output, walk_in_process
from git_client.performance import record_read
from git_client.revisions import Peel, Rev, many, revision_arg

# What patch_id gives each `log -p` and `diff-tree -p`, against the user's config, which would
# drop patches (diff.relative, submodule.<name>.ignore, diff.submodule) or change them (color,
# textconv, diff.submodule, diff.renames, diff.interHunkContext, diff.algorithm), and so that
# diff-tree, which reads none of that config, gives what `log -p` gives by default. Each spec's
# context and prefixes come after.
_PATCH_SETTINGS = (
    "-p",
    "-M",
    "--inter-hunk-context=0",
    "--diff-algorithm=myers",
    "--no-color",
    "--no-relative",
    "--ignore-submodules=none",
    "--submodule=short",
    "--no-textconv",
    # Each binary file's whole ids, which patch-id reads for its change, not as many digits
    # as core.abbrev (or the repository's size) says.
    "--full-index",
)

# What `log -p` gets besides: no gpg run on each commit (log.showSignature), each commit's full
# id at the start of a line, where patch-id looks for it (log.abbrevCommit, format.pretty), a
# root commit's patch (log.showRoot), no merge's (which --first-parent would show against its
# first parent, as diff-tree doesn't), and the walk Revisions means, as rev-list walks it: not
# following a single path's renames (log.follow), and authors as the commits record them
# (log.mailmap).
_LOG_SETTINGS = (
    "--no-diff-merges",
    "--no-show-signature",
    "--no-abbrev-commit",
    "--pretty=medium",
    "--root",
    "--no-follow",
    "--no-use-mailmap",
)

# The highest exit status of `git merge-file` that counts conflicts (git holds the count to
# it); above it, git failed.
_MOST_CONFLICTS = 127

# The patch that patch_id puts after each command's output, to mark where it ends.
_END_MARKER_DIFF = "diff --git a/end b/end\n--- a/end\n+++ b/end\n@@ -0,0 +1 @@\n+end\n"


# Where each git reads the system-wide config, as it said once in this process (see
# _git_system_config), by its program and the PATH and GIT_EXEC_PATH it runs with (which can
# make a program name another git).
_system_configs: dict[tuple[str, str | None, str | None], str | None] = {}

# What git before 2.42 (which has no `git var GIT_CONFIG_SYSTEM`) says of a missing file.
_UNREADABLE_CONFIG = re.compile(r"^fatal: unable to read config file '(.*)': ", re.MULTILINE)


def _git_system_config(
    git: ReadOnlyGit, env: Mapping[str, EnvValue], timeout: Timeout = CLIENT_TIMEOUT
) -> str | None:
    """The file git reads the system-wide config from, asked of git once per process for each
    git (see _system_configs; `env` is what the client sets beyond os.environ): `git var
    GIT_CONFIG_SYSTEM`, or before git 2.42, where `git config --system --show-origin` says it
    is; None where git can't tell (an empty file, on old git)."""

    def variable(name: str) -> str | None:
        value = env.get(name, os.environ.get(name))
        return None if value is None else os.fsdecode(value)

    key = (git.program, variable("PATH"), variable("GIT_EXEC_PATH"))
    if key in _system_configs:
        return _system_configs[key]
    result = read_process(git, "var", "GIT_CONFIG_SYSTEM", capture_output=True, timeout=timeout)
    found: str | None = None
    if result.returncode == 0:
        found = os.fsdecode(result.stdout.rstrip(b"\n"))
    else:
        args = ("config", "--system", "--show-origin", "--list", "-z")
        result = read_process(git, *args, capture_output=True, timeout=timeout)
        if result.returncode == 0 and result.stdout.startswith(b"file:"):
            found = os.fsdecode(result.stdout[5:].split(b"\0", 1)[0])
        elif match := _UNREADABLE_CONFIG.search(decode(result.stderr)):
            found = match[1]
    _system_configs[key] = found
    return found


def _libgit2_config(
    git: ReadOnlyGit, timeout: Timeout = CLIENT_TIMEOUT
) -> list[tuple[bytes, bytes | None]]:
    """native.config_list's entries, but Unanswerable where libgit2 would read the system-wide
    config from another file than git does (e.g. a git installed under another prefix, as
    Homebrew's and Nix's are, which reads $(prefix)/etc/gitconfig, where libgit2 reads
    /etc/gitconfig), which takes a git process the first time in a process (see
    _git_system_config). Under GIT_CONFIG_NOSYSTEM or GIT_CONFIG_SYSTEM in the process's
    environment, both read alike, and one the client sets is git's to read (see
    native.open_repository): either way, git isn't asked."""
    env = added_environment(git)
    if not {"GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_SYSTEM"} & {*os.environ, *env}:
        named = _git_system_config(git, env, timeout)
        gits = named if named is not None and os.path.isfile(named) else None
        libgit2s = next(
            (path for path in native.system_config_files() if os.path.isfile(path)), None
        )
        if (gits, libgit2s) != (None, None) and (
            gits is None or libgit2s is None or not os.path.samefile(gits, libgit2s)
        ):
            raise native.Unanswerable(
                f"git reads the system-wide config from {gits or 'no file'}, libgit2 from"
                f" {libgit2s or 'none'}"
            )
    return native.config_list(git.directory, env)


@record_read("git")
def config_list(
    git: ReadOnlyGit, *, timeout: Timeout = CLIENT_TIMEOUT
) -> dict[str, list[str | None]]:
    """Every config entry git sees for the repository (system, global, local, worktree and
    included files), from one `git config --list -z`, with each key's values in the order git
    reads them. A key with no value at all (`[core]` then `bare`, which git reads as true) has
    None, unlike one set to nothing (`bare =`, which git reads as false), which has "".

    The keys are exactly what git prints: section and name in lower case, the subsection as
    written. So a lookup uses that form: `config_list(git).get("init.defaultbranch")`, not
    `"init.defaultBranch"`, which finds nothing, with no error; `branch.Topic.pushremote`
    keeps `Topic`. `config_get` finds keys in any case git takes (`"init.defaultBranch"`).

    In-process (see the client's `backend`): libgit2 reads the same files in the same order;
    one process where the config includes others (include.path, includeIf: libgit2 doesn't
    take every condition git does), sets extensions.worktreeConfig, or can't be read (git
    says what's wrong), or in a repository libgit2 reads unlike git."""
    entries: dict[str, list[str | None]] = {}
    found = libgit2_read(git, ("config", "--list"), lambda: _libgit2_config(git, timeout))
    if found is not GIT_NEEDED:
        for key, value in found:
            entries.setdefault(decode(key), []).append(None if value is None else decode(value))
        return entries
    for entry in decode(read_output(git, "config", "--list", "-z", timeout=timeout)).split("\0"):
        if entry:
            # A key, then its value after a newline; a key with no value has no newline.
            key, newline, value = entry.partition("\n")
            entries.setdefault(key, []).append(value if newline else None)
    return entries


type ConfigType = Literal[
    "bool", "int", "bool-or-int", "bool-or-str", "path", "expiry-date", "color"
]
"""How `config_get` has git read values: as `git config --type` names its types."""

type ConfigValue = str | bool | int | Path

# What a POSIX extended regular expression, as git reads `--get-regexp`'s, takes as special.
_ERE_SPECIAL = re.compile(r"[.\[\\()*+?{|^$]")


_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def config_key(key: str) -> str:
    """`key` as git prints it (`config_list`'s keys): section and name in lower case, the
    subsection (between the first and last ".") as written, as git's documented rule for a
    key's case says (git-config, "Syntax"), so a lookup finds what `git config --get <key>`
    finds. git lowercases ASCII letters only, so this does too (str.lower would make a Kelvin
    sign "k"). A key that isn't one (e.g. "nodot", which git refuses) is left a string no key
    git prints is, so it finds nothing."""
    section, dot, rest = key.partition(".")
    subsection, last, name = rest.rpartition(".")
    if not dot:
        return key.translate(_ASCII_LOWER)
    return f"{section.translate(_ASCII_LOWER)}.{subsection}{last}{name.translate(_ASCII_LOWER)}"


@overload
def config_get(
    git: ReadOnlyGit, *keys: str, type: None = None, timeout: Timeout = CLIENT_TIMEOUT
) -> dict[str, str | None]: ...
@overload
def config_get(
    git: ReadOnlyGit, *keys: str, type: Literal["bool"], timeout: Timeout = CLIENT_TIMEOUT
) -> dict[str, bool | None]: ...
@overload
def config_get(
    git: ReadOnlyGit,
    *keys: str,
    type: Literal["int", "expiry-date"],
    timeout: Timeout = CLIENT_TIMEOUT,
) -> dict[str, int | None]: ...
@overload
def config_get(
    git: ReadOnlyGit, *keys: str, type: Literal["bool-or-int"], timeout: Timeout = CLIENT_TIMEOUT
) -> dict[str, bool | int | None]: ...
@overload
def config_get(
    git: ReadOnlyGit, *keys: str, type: Literal["bool-or-str"], timeout: Timeout = CLIENT_TIMEOUT
) -> dict[str, bool | str | None]: ...
@overload
def config_get(
    git: ReadOnlyGit, *keys: str, type: Literal["color"], timeout: Timeout = CLIENT_TIMEOUT
) -> dict[str, str | None]: ...
@overload
def config_get(
    git: ReadOnlyGit, *keys: str, type: Literal["path"], timeout: Timeout = CLIENT_TIMEOUT
) -> dict[str, Path | None]: ...
@overload
def config_get(
    git: ReadOnlyGit, *keys: str, type: ConfigType | None, timeout: Timeout = CLIENT_TIMEOUT
) -> Mapping[str, ConfigValue | None]: ...
@record_read("git")
def config_get(
    git: ReadOnlyGit,
    *keys: str,
    type: ConfigType | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> dict[str, ConfigValue | None]:
    """Each key's value, as `git config --get` gives it (the last one, from every config file
    git reads), read by git as `type`, or None for a key that isn't set; from one `git config
    --get-regexp`. As git reads them: "bool" a bool (a key with no value is True); "int" an int
    ("1k" is 1024); "bool-or-int" and "bool-or-str" a bool where git reads one, else an int or
    the value; "path" a Path with `~` expanded; "expiry-date" seconds since the epoch ("never"
    is 0); "color" the terminal's escape sequence. With no type, the value as it is ("" for a
    key with no value).

    git reads one type per process, so values of several types take a call (a process) each.
    A value git can't read as `type` raises GitError, for every key of the call.

    Each key is found as `git config --get` finds it (see `config_key`): section and name in
    any case, the subsection as written. So "stack.perfLogMaxBytes" finds what
    `config_list` gives as "stack.perflogmaxbytes", and "branch.Topic.remote" doesn't find
    "branch.topic.remote". The result is keyed by each key as given, so keys differing only in
    case each have the value. A key that isn't one (e.g. "nosection") finds nothing (None),
    with no error.

    With no type, in-process where `config_list` is; with one (git's own reading of values),
    the one process: Backend.LIBGIT2 raises NeedsGitError for it."""
    check_spread(keys, "config_get's keys")
    if not keys:
        return {}
    # Each key as git prints it, which is what both answers below are keyed by.
    names = {key: config_key(key) for key in keys}
    wanted = list(dict.fromkeys(names.values()))

    def libgit2() -> dict[str, ConfigValue | None]:
        if type is not None:
            raise native.Unanswerable(f"git reads values as {type} its own way")
        values: dict[str, ConfigValue | None] = dict.fromkeys(wanted)
        for key, value in _libgit2_config(git, timeout):
            if (name := decode(key)) in values:
                values[name] = "" if value is None else decode(value)
        return values

    known = libgit2_read(git, ("config", "--get-regexp"), libgit2)
    if known is GIT_NEEDED:
        known = _git_config_get(git, wanted, type, timeout)
    return {key: known[name] for key, name in names.items()}


def _git_config_get(
    git: ReadOnlyGit, keys: Sequence[str], type: ConfigType | None, timeout: Timeout
) -> dict[str, ConfigValue | None]:
    """`config_get`'s values from one `git config --get-regexp`, of `keys` as git prints them
    (`config_key`'s). "" is no key git prints, and an empty alternative in the pattern is an
    error to some systems' regex libraries (macOS': git fails "invalid key pattern"), so it's
    left out: it finds nothing, as git would find nothing for it, and alone it runs no git."""
    found: dict[str, ConfigValue | None] = dict.fromkeys(keys)
    asked = [key for key in keys if key]
    if not asked:
        return found
    # git lowercases the pattern up to its first "." and after its last, to find a key given
    # in any case: `.{0}`, matching nothing, takes those, so every key is matched as it is.
    escaped = (_ERE_SPECIAL.sub(r"\\\g<0>", key) for key in asked)
    pattern = "^.{0}(" + "|".join(escaped) + ").{0}$"
    args = ("config", "-z", *([f"--type={type}"] if type else []), "--get-regexp", pattern)
    result = read_process(git, *args, capture_output=True, timeout=timeout)
    if result.returncode == 1 and not result.stdout and not result.stderr:
        return found  # git found none of them
    for entry in decode(stdout_of(args, result)).split("\0"):
        if entry:
            # A key, then its value after a newline; a key with no value has no newline.
            key, _, value = entry.partition("\n")
            found[key] = _typed(value, type)
    return found


def _typed(value: str, type: ConfigType | None) -> ConfigValue:
    """A value as `git config --type=<type>` printed it."""
    match type:
        case "bool":
            return value == "true"
        case "int" | "expiry-date":
            return int(value)
        case "bool-or-int" | "bool-or-str" if value in ("true", "false"):
            return value == "true"
        case "bool-or-int":
            return int(value)
        case "path":
            return Path(value)
        case _:
            return value


@record_read("git")
def config_get_colorbool(
    git: ReadOnlyGit, key: str, *, stdout_is_tty: bool, timeout: Timeout = CLIENT_TIMEOUT
) -> bool:
    """Whether to color output as git decides for a color setting (e.g. "color.stack"), from
    `git config --get-colorbool`: by its value, or color.ui's where it isn't set; for "auto"
    (the default), only where `stdout_is_tty` (or the environment's GIT_PAGER_IN_USE says git's
    pager is running) and its TERM is set and isn't "dumb". Raises GitError for a value git
    can't read.

    Unlike `config_get` (and `git config --get`), git matches this key in lower case only: the
    key is given to git as it is, and "color.myStack" finds nothing (so the default) where
    "color.mystack" finds the setting."""
    tty = "true" if stdout_is_tty else "false"
    args = ("config", "--get-colorbool", "--end-of-options", key, tty)
    output = read_output(git, *args, timeout=timeout)
    return decode(output).strip() == "true"


@dataclass(frozen=True)
class Track:
    """How a branch stands against the ref it tracks (its upstream, or where it pushes), as
    git says it (`%(upstream:track)`, `%(push:track)`): how many commits it has that the ref
    hasn't (`ahead`) and the ref has that it hasn't (`behind`), or that the ref doesn't exist
    (`gone`)."""

    ahead: int = 0
    behind: int = 0
    gone: bool = False


# A key `for_each_ref` sorts by, as `git for-each-ref --sort` takes it: "-" sorts it in reverse.
type SortKey = Literal[
    "refname",
    "-refname",
    "version:refname",
    "-version:refname",
    "committerdate",
    "-committerdate",
    "creatordate",
    "-creatordate",
]


@dataclass(frozen=True)
class Ref:
    """A ref, from `for_each_ref`: its full name, the object it points to, the full name of its
    upstream (or ""), the full name of the ref it's a symbolic ref to (or ""), and whether
    HEAD is on it.

    The rest are None unless `for_each_ref` was asked for them. With `remotes`: the remote its
    upstream is on ("." for a local branch, "" with no upstream) and the upstream's name
    there; the full name of the remote-tracking ref git would push it to (`%(push)`, ""
    where git would push it nowhere it tracks); and its configured push remote
    (`%(push:remotename)`: its pushRemote, remote.pushDefault or remote; "" if none is set,
    even where `push` names one, as with push.default=current and no remote set). With
    `track` and `push_track`: how it stands against its upstream, or what it pushes to (None
    where it has none). With `dates`: its commit's committer date (None for a ref to another
    object, e.g. an annotated tag). With `ahead_behind`: how many commits it has that the base
    hasn't and the base has that it hasn't (None for a ref to no commit, e.g. a tree). With
    `short_names`: its name and its upstream's ("" with no upstream configured, or one git
    can't map to a remote-tracking ref; a gone one is still named) as git shortens them for
    showing
    (`%(refname:short)`, `%(upstream:short)`: "main", "origin/main", or "heads/v1" where a tag
    is named v1 too, as git's rules for what a short name names decide)."""

    name: str
    object: str
    upstream: str
    symref: str
    head: bool
    upstream_remote: str | None = None
    upstream_remote_ref: str | None = None
    push: str | None = None
    push_remote: str | None = None
    track: Track | None = None
    push_track: Track | None = None
    committer_date: datetime | None = None
    ahead_behind: tuple[int, int] | None = None
    short_name: str | None = None
    upstream_short_name: str | None = None


# What git before 2.41 says of %(ahead-behind:...), which it doesn't know.
_NO_AHEAD_BEHIND = re.compile(r"^fatal: unknown field name: ahead-behind:", re.MULTILINE)
# What git 2.41 and newer say of an %(ahead-behind:<base>) whose base names nothing.
_NO_BASE = re.compile(r"^fatal: failed to find '.*'$", re.MULTILINE)


@record_read("git")
def for_each_ref(
    git: ReadOnlyGit,
    *patterns: str,
    contains: Rev | Sequence[Rev] | None = None,
    no_contains: Rev | Sequence[Rev] | None = None,
    merged: Rev | Sequence[Rev] | None = None,
    no_merged: Rev | Sequence[Rev] | None = None,
    points_at: Rev | Sequence[Rev] | None = None,
    sort: Sequence[SortKey] = (),
    count: int | None = None,
    remotes: bool = False,
    track: bool = False,
    push_track: bool = False,
    dates: bool = False,
    ahead_behind: Rev | None = None,
    short_names: bool = False,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> dict[str, Ref]:
    """The refs matching patterns (as `git for-each-ref` takes them, e.g. "refs/heads/"; all
    refs if none), by full name, in git's order, from one `git for-each-ref`.

    Only those whose commit contains `contains` (or doesn't contain `no_contains`), whose
    commit `merged` contains (or `no_merged` doesn't), or that point at `points_at` (each a
    `Rev`, one or several), as git's options of those names filter them, given once for each
    revision: a ref is kept if it matches any of `contains`', `merged`'s or `points_at`'s, and
    only if it matches none of `no_contains`' or `no_merged`'s. So an empty `contains`,
    `merged` or `points_at` would keep no ref at all, where git, given none of the option,
    keeps every one: it raises ValueError (as `count=0` does), rather than answer the
    opposite of what it was asked; an empty `no_contains` or `no_merged` keeps every ref,
    which is what excluding none of them means. `sort` orders them by each key in
    turn, the first deciding (git's `--sort`, whose last decides; a sequence, as it's read in
    reverse: TypeError otherwise, see `check_sequence`), and `count` keeps the first
    so many (at least 1: ValueError otherwise, as git would take 0 for all).

    `remotes`, `track`, `push_track`, `dates`, `short_names` and `ahead_behind` (a base: a
    commit, or a name for one) fill in the `Ref` attributes they name (see Ref). With git
    before 2.41, which can't count against a base, `ahead_behind` runs one `git rev-list` per
    ref (and one `git rev-parse` for the base), so that every count is against the same commit.
    Raises ValueError for a base with ")", which a format can't hold, TypeError for a
    `TreePath` or `IndexPath` base, which names no commit, UnknownRevisionError for a base
    that names nothing, and GitError if git fails otherwise.

    Give git full ref names or object ids rather than short names, which can be ambiguous
    (e.g. a tag named like a branch)."""
    check_spread(patterns, "for_each_ref's patterns")
    # Read in reverse below, which an iterator can't be.
    check_sequence(sort, "for_each_ref's sort")
    check_on_branch(git, contains, no_contains, merged, no_merged, points_at, ahead_behind)
    if count is not None and count < 1:
        raise ValueError(f"refs can't keep fewer than 1 ref: count={count}")
    if ahead_behind is not None:
        Peel(ahead_behind, "commit")  # raises TypeError for a path, which names no commit
    base = None if ahead_behind is None else revision_arg(ahead_behind)
    if base is not None and ")" in base:
        raise ValueError(f"refs can't count against a base with ')': {base!r}")
    options: list[str] = []
    for name, given, keeps in (
        ("contains", contains, True),
        ("no_contains", no_contains, False),
        ("merged", merged, True),
        ("no_merged", no_merged, False),
        ("points_at", points_at, True),
    ):
        if given is None:
            continue
        revisions = many(given)
        if not revisions and keeps:
            # git, given none of the option, keeps every ref: the opposite of what matching
            # one of no revisions means. An empty negative filter excludes none, as it means.
            raise ValueError(f"{name} keeps the refs matching one of them, so it takes at least 1")
        options += [f"--{name.replace('_', '-')}={revision_arg(value)}" for value in revisions]
    # git's last key decides.
    options += [f"--sort={key}" for key in reversed(sort)]
    options += [] if count is None else [f"--count={count}"]
    # The typed attributes asked for, each with its field, in the order they're read.
    typed: list[tuple[str, str]] = []
    if remotes:
        typed += [
            ("upstream_remote", "upstream:remotename"),
            ("upstream_remote_ref", "upstream:remoteref"),
            ("push_remote", "push:remotename"),
        ]
    typed += [("push", "push")] if remotes or push_track else []
    typed += [("track", "upstream:track,nobracket")] if track else []
    typed += [("push_track", "push:track,nobracket")] if push_track else []
    typed += [("committer_date", "committerdate:iso-strict")] if dates else []
    if short_names:
        typed += [("short_name", "refname:short"), ("upstream_short_name", "upstream:short")]
    # Last, as git before 2.41 can't read it: then it's popped, and counted otherwise.
    typed += [("ahead_behind", f"ahead-behind:{base}")] if base is not None else []

    def listing(typed: list[tuple[str, str]]) -> str:
        atoms = ["refname", "objectname", "upstream", "symref", "HEAD"]
        atoms += [atom for _, atom in typed]
        spec = "%00".join(f"%({atom})" for atom in atoms)
        command = ["for-each-ref", f"--format={spec}", *options, "--end-of-options"]
        return decode(read_output(git, *command, *patterns, timeout=timeout))

    try:
        listed, counted_alone = listing(typed), False
    except GitError as error:
        if ahead_behind is not None and _NO_BASE.search(error.stderr):
            # As the fallback's rev-parse says it, so both say it the same way.
            raise UnknownRevisionError(error.command, error.returncode, error.stderr) from None
        if ahead_behind is None or not _NO_AHEAD_BEHIND.search(error.stderr):
            raise
        typed.pop()  # ahead_behind, counted below
        listed, counted_alone = listing(typed), True
    found: dict[str, Ref] = {}
    # Only at "\n", as git ends each: a ref name can hold what splitlines and strip take as
    # line endings or space (e.g. U+2028).
    for line in listed.split("\n"):
        if not line:
            continue
        name, object_id, upstream, symref, head, *values = line.split("\0")
        said = dict(zip((key for key, _ in typed), values, strict=True))
        date = said.get("committer_date")
        found[name] = Ref(
            name,
            object_id,
            upstream,
            symref,
            head == "*",
            upstream_remote=said.get("upstream_remote"),
            upstream_remote_ref=said.get("upstream_remote_ref"),
            push=said.get("push"),
            push_remote=said.get("push_remote"),
            track=_track(said["track"], upstream) if track else None,
            push_track=_track(said["push_track"], said["push"]) if push_track else None,
            committer_date=datetime.fromisoformat(date) if date else None,
            ahead_behind=_counts(said.get("ahead_behind", "")),
            short_name=said.get("short_name"),
            upstream_short_name=said.get("upstream_short_name"),
        )
    if counted_alone and ahead_behind is not None:
        alone = _ahead_behind_alone(git, ahead_behind, found.values(), timeout)
        found = {name: replace(ref, ahead_behind=alone[name]) for name, ref in found.items()}
    return found


# What git's %(upstream:track,nobracket) says of a ref that's ahead, behind or both.
_TRACK = re.compile(r"(?:ahead (?P<ahead>\d+))?(?:, )?(?:behind (?P<behind>\d+))?")


def _track(said: str, tracked: str) -> Track | None:
    """A Track from what git said of how a ref stands against the ref it tracks
    (%(upstream:track,nobracket) or %(push:track,nobracket)), named `tracked` ("" if none):
    nothing when they're the same, "gone" when `tracked` doesn't exist."""
    if not tracked:
        return None
    if said == "gone":
        return Track(gone=True)
    found = _TRACK.fullmatch(said)
    if found is None:
        raise ValueError(f"git said a ref's tracking is {said!r}")
    return Track(int(found["ahead"] or 0), int(found["behind"] or 0))


def _counts(said: str) -> tuple[int, int] | None:
    """Two counts from what git said, "<ahead> <behind>"; None if it said nothing."""
    if not said:
        return None
    ahead, behind = said.split()
    return int(ahead), int(behind)


def _ahead_behind_alone(
    git: ReadOnlyGit, base: Rev, found: Iterable[Ref], timeout: Timeout = CLIENT_TIMEOUT
) -> dict[str, tuple[int, int] | None]:
    """What %(ahead-behind:<base>) says of each ref, for a git before 2.41, which can't say
    it: one `git rev-list --left-right --count` per ref against the commit base names (from
    one `git rev-parse`), and None for a ref to no commit. Raises TypeError for a path
    (`TreePath`, `IndexPath`), which names no commit."""
    peeled = revision_arg(Peel(base, "commit"))
    asked = ("rev-parse", "--verify", "--end-of-options", peeled)
    commit = decode(read_output(git, *asked, timeout=timeout)).strip()
    counts: dict[str, tuple[int, int] | None] = {}
    for ref in found:
        args = ("rev-list", "--left-right", "--count", "--end-of-options")
        theirs = revision_arg(Peel(ref.object, "commit"))
        try:
            said = read_output(git, *args, f"{theirs}...{commit}", timeout=timeout)
            counts[ref.name] = _counts(decode(said))
        except WrongTypeError:  # e.g. a tag of a tree
            counts[ref.name] = None
    return counts


# What resolve sends cat-file before the names, as CatFile does its first request: one git
# answers rather than exits on, so having answered it, git can only exit on a name.
_PROBE_LINE = b"0" * 40 + b"\n"


@overload
def rev_parse(
    git: ReadOnlyGit, *names: Rev, timeout: Timeout = CLIENT_TIMEOUT
) -> list[str | None]: ...
@overload
def rev_parse(
    git: ReadOnlyGit,
    *names: Rev,
    symbolic_full_name: Literal[True],
    timeout: Timeout = CLIENT_TIMEOUT,
) -> list[str | None]: ...
@overload
def rev_parse(
    git: ReadOnlyGit, *, git_path: Sequence[str], timeout: Timeout = CLIENT_TIMEOUT
) -> list[Path]: ...
@overload
def rev_parse(git: ReadOnlyGit, *, git_dir: Literal[True]) -> Path: ...
@overload
def rev_parse(git: ReadOnlyGit, *, git_common_dir: Literal[True]) -> Path: ...
@overload
def rev_parse(git: ReadOnlyGit, *, show_toplevel: Literal[True]) -> Path | None: ...
@record_read("git")
def rev_parse(
    git: ReadOnlyGit,
    *names: Rev,
    symbolic_full_name: bool = False,
    git_path: Sequence[str] | None = None,
    git_dir: bool = False,
    git_common_dir: bool = False,
    show_toplevel: bool = False,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> list[str | None] | list[Path] | Path | None:
    """`git rev-parse`, in one mode per call (ValueError for none or several, or for names
    with a mode that takes none). Each name is a `Rev`: a str that isn't only a name raises
    ValueError, starting no git, so git's syntax (e.g. what a user typed) is read with
    `parse_revision` first:

    - names alone: the id of the object each names, in order, or None for one that names
      nothing: as `git rev-parse --verify` finds it, but only if the repository has that
      object (not for a full id it lacks, nor for a submodule's commit), as `CatFile.resolve`
      finds it. Raises CorruptObjectError if an object git reads for one is damaged,
      MissingObjectError if it's in a partial clone that couldn't fetch it (from a Git: a
      ReadOnlyGit's gives None), and GitError for another failure (e.g.
      NotARepositoryError). In-process (see the client's `backend`), for the revision syntax
      libgit2 reads as git does (names of refs and ids, `@{u}`, `@{<n>}` of HEAD, `^`, `~`,
      `^{<type>}`, `<rev>:<path>`: see native._REVISION, and the lowercase file in the git
      directory it accepts reading unlike git); for a name in any other (e.g. FETCH_HEAD,
      an ambiguous short id, `@{push}`, `@{-1}`, a date, `:/text`), a name
      libgit2 finds nothing for where git may (`@{u}` of a branch with no upstream, `@{<n>}`
      past the reflog's start), or a repository libgit2 reads unlike git (e.g. with replace
      refs, a partial clone, SHA-256), or none, Backend.SMART asks git for all the call's
      names (and Backend.LIBGIT2 raises NeedsGitError): one `git cat-file --batch-check`, and one
      more for the names after each that git exits on rather than say it names nothing (e.g. `@{u}`
      of a branch with no upstream). A FakeGit test responds to `["cat-file", "--batch-check"]` with
      an answer for a name of all zeros (`<zeros> missing`), which it sends first, then a line for
      each name.
    - `symbolic_full_name`: each name's full ref name, as `git rev-parse --symbolic-full-name`
      gives it ("refs/heads/main" for "main", or for HEAD on main; "HEAD" for a detached
      HEAD), or None where git gives none: a name that isn't a ref (e.g. an id, `HEAD~1`),
      names nothing (e.g. HEAD on a branch with no commits yet), or is ambiguous (e.g. HEAD
      where there's a branch named HEAD). In-process for names of refs (HEAD included); for
      others (e.g. `main@{u}`), an ambiguous one, or a repository libgit2 reads unlike git,
      one `git rev-parse --verify` per name, as it takes one.
    - `git_path`: where git keeps each of those names (paths in a git directory, e.g. "HEAD",
      "refs/heads", "hooks", "rebase-merge"), as absolute paths, in order, from one `git
      rev-parse --git-path`. Each is where git itself would look: in a linked worktree, its
      own git directory for what's the worktree's (HEAD, index, rebase-merge) and the common
      one for the rest (refs, objects, config); and where config or the environment move it
      (e.g. core.hooksPath, GIT_OBJECT_DIRECTORY). Raises ValueError for a name with a line
      ending, whose path couldn't be told from the next one's, and GitError if git fails (e.g.
      NotARepositoryError). Always git, whatever the backend: pygit2 gives no path in a git
      directory, and where git keeps each is git's own rule. With a cache, names are kept for
      the current location, but for "hooks" and paths below it, which core.hooksPath can move.
      A path with a newline in it is asked of git in a process of its own. `timeout` is each
      git process's.
    - `git_dir`: the client's own git directory, as `git rev-parse --path-format=absolute
      --git-dir` prints it: a checkout's (from any directory in it), a git directory itself,
      or, for a linked worktree, its own (its HEAD, index and rebase state), not the main
      repository's (see `git_common_dir`). Raises GitError if git fails (e.g.
      NotARepositoryError for a directory in no repository). In-process; in a repository
      libgit2 reads unlike git, asked of git with `git_common_dir`, and with a cache, with
      other uncached metadata, in one process.
    - `git_common_dir`: the directory with the repository's refs, objects and config, as `git
      rev-parse --path-format=absolute --git-common-dir` prints it: `git_dir`'s, but for a
      linked worktree, whose common directory is the main repository's. As `git_dir` for the
      rest, but a repository with linked worktrees is git's (pygit2 gives no common
      directory).
    - `show_toplevel`: the top of the client's worktree, as `git rev-parse --show-toplevel`
      prints it: an absolute path, with symlinks resolved, also where the directory is outside
      the worktree git knows (e.g. GIT_WORK_TREE names it); None where git knows none (a bare
      repository, or a git directory). Raises GitError if git fails otherwise (e.g.
      NotARepositoryError). In-process, but from in a git directory, where a worktree's own
      config sets core.worktree (see native.show_toplevel), or in a repository libgit2 reads
      unlike git: then one process of its own, as git fails `--show-toplevel` where it
      knows no worktree, which would fail the other questions asked with it (see `cdup()`);
      with a cache, kept for the client's location.
    """
    check_spread(names, "rev_parse's names")
    # Each as git's syntax, which raises for a str that isn't a name, before any git starts.
    rev_names, names = names, tuple(revision_arg(name) for name in names)
    modes = [
        name
        for name, given in (
            ("symbolic_full_name", symbolic_full_name),
            ("git_path", git_path is not None),
            ("git_dir", git_dir),
            ("git_common_dir", git_common_dir),
            ("show_toplevel", show_toplevel),
        )
        if given
    ]
    if len(modes) > 1:
        raise ValueError(f"rev_parse takes one mode at a time, not {' and '.join(modes)}")
    if names and modes and modes[0] != "symbolic_full_name":
        raise ValueError(f"rev_parse takes no names with {modes[0]}")
    if git_path is not None:
        return _git_paths(git, git_path, timeout)
    check_on_branch(git, *rev_names, timeout=timeout)

    def where() -> tuple[str, dict[str, EnvValue]]:
        return git.directory, added_environment(git)

    # What a cache holds wins, as the cache promises (see GitCache).
    if (git_dir or git_common_dir) and recall_where(git, location(git), *DIR_QUESTIONS):
        return _git_dirs(git)[0 if git_dir else 1]
    if show_toplevel and recall_where(git, location(git), "--show-toplevel"):
        return _toplevel(git)
    if git_dir:
        found = libgit2_read(git, _DIRS, lambda: native.git_dir(*where()))
        return _git_dirs(git)[0] if found is GIT_NEEDED else found
    if git_common_dir:
        found = libgit2_read(git, _DIRS, lambda: native.git_common_dir(*where()))
        return _git_dirs(git)[1] if found is GIT_NEEDED else found
    if show_toplevel:
        top = libgit2_read(git, _TOPLEVEL, lambda: native.show_toplevel(*where()))
        return _toplevel(git) if top is GIT_NEEDED else top
    if symbolic_full_name:
        refs = libgit2_read(git, _SYMBOLIC, lambda: native.symbolic_full_names(*where(), names))
        if refs is GIT_NEEDED:
            return [_symbolic_full_name(git, name, timeout) for name in names]
        return refs
    ids = libgit2_read(git, _CHECK, lambda: native.rev_parse_names(*where(), names))
    return resolve_with_git(git, names, timeout) if ids is GIT_NEEDED else ids


# The commands rev_parse's modes run, for NotStartedError where libgit2 answers.
_DIRS = ("rev-parse", "--git-dir", "--git-common-dir")
_TOPLEVEL = ("rev-parse", "--show-toplevel")
_SYMBOLIC = ("rev-parse", "--symbolic-full-name")
_CHECK = ("cat-file", "--batch-check")


def resolve_with_git(git: ReadOnlyGit, names: Sequence[str], timeout: Timeout) -> list[str | None]:
    """rev_parse's names alone (each as git's syntax, `revision_arg`'s), asked of git whatever
    the client's backend: for a write's read of what only git reads (`pull`'s FETCH_HEAD),
    which is part of the write's own work."""
    found: list[str | None] = [None] * len(names)
    args = ("cat-file", "--batch-check")
    asked: list[tuple[int, bytes]] = []  # the names cat-file is to answer, by index
    for index, name in enumerate(names):
        if (line := batch_line(name)) is None:  # revision_arg refuses what isn't a line
            continue
        asked.append((index, line))
    while asked:
        lines = _PROBE_LINE + b"".join(line for _, line in asked)
        result = read_process(git, *args, capture_output=True, input=lines, timeout=timeout)
        answered, *replies = result.stdout.split(b"\n")
        if answered != _PROBE_LINE[:-1] + b" missing":
            if not answered and result.returncode != 0:
                # It exited as it started, as it does when it can't read the repository.
                raise error_from(args, result)
            # Not git's answer (e.g. a FakeGit's, made before resolve sent the names).
            raise GitError(
                args,
                result.returncode,
                f"cat-file answered {decode(answered)!r} for the name of all zeros sent first,"
                " not that it's missing",
            )
        replies = replies[:-1]  # each ends with a newline
        if len(replies) > len(asked):
            raise GitError(
                args,
                result.returncode,
                f"cat-file printed {len(replies)} answers for"
                f" {len(asked)} name{'s' * (len(asked) != 1)}",
            )
        headers = [object_header(reply) for reply in replies]
        for (index, _), header in zip(asked, headers, strict=False):
            found[index] = None if header is None else header[0]
        # Unless an object git read for a name it answered or exited on was damaged.
        if None in headers or len(replies) < len(asked):
            if CORRUPT_OBJECT.search(stderr := decode(result.stderr)):
                raise CorruptObjectError(args, result.returncode, stderr)
            if MISSING_OBJECT.search(stderr):
                raise MissingObjectError(args, result.returncode, stderr)
        # If it exited, it was on the name after its last answer, which names nothing.
        asked = asked[len(replies) + 1 :]
    return found


def check_git_path(name: str) -> None:
    """Raise ValueError for a name rev_parse's git_path refuses, before any git starts: one
    with a line ending, whose path couldn't be told from the next one's."""
    if any(c in name for c in "\n\r"):
        raise ValueError(f"rev_parse can't take a git_path with a line ending: {name!r}")


def _git_paths(git: ReadOnlyGit, names: Sequence[str], timeout: Timeout) -> list[Path]:
    """rev_parse's git_path."""
    check_sequence(names, "rev_parse's git_path")
    if not names:
        return []
    for name in names:
        check_git_path(name)
    where = location(git)
    found: dict[str, bytes] = {}
    for name in dict.fromkeys(names):
        question = git_path_question(name)
        known = None if moved_by_config(name) else recall_where(git, where, question)
        if known is not None:
            found[name] = known[question]
    new = [name for name in dict.fromkeys(names) if name not in found]
    if new:
        asked = asking(git)
        questions = where_questions(git, where)
        args = [arg for name in new for arg in ("--git-path", name)]
        output = read_output(git, *where_command(questions), *args, timeout=timeout)
        try:
            answers, lines = read_where(questions, rev_parse_lines(output), len(new))
        except LinesUnfit:  # a path with a newline: each in a process of its own
            answers = ask_where_alone(git, questions, timeout=timeout)
            lines = [_git_path_alone(git, name, timeout) for name in new]
        found.update(zip(new, lines, strict=True))
        answers.update((git_path_question(name), found[name]) for name in new)
        remember_where(git, where, answers, asked)
    return [Path(os.fsdecode(found[name])) for name in names]


# What git before 2.41 says, exiting 128, where `@{upstream}` or `@{push}` names nothing
# (remote.c's branch_get_upstream and branch_get_push), though asked with --verify --quiet:
# since its "object-name: fix quiet @{u} parsing", it exits 1, as for any name that names
# nothing.
_NO_UPSTREAM_OR_PUSH = re.compile(
    r"^fatal: (?:HEAD does not point to a branch|no such branch: '.*'"
    r"|no upstream configured for branch '.*'"
    r"|upstream branch '.*' not stored as a remote-tracking branch"
    r"|push has no destination \(push\.default is 'nothing'\)"
    r"|push destination '.*' on remote '.*' has no local tracking branch"
    r"|push refspecs for '.*' do not include '.*'"
    r"|cannot resolve 'simple' push to a single destination)$",
    re.MULTILINE,
)


def _symbolic_full_name(git: ReadOnlyGit, name: str, timeout: Timeout) -> str | None:
    """rev_parse's symbolic_full_name for one name, from a `git rev-parse --verify` of its own
    (it takes one). A name with a line ending, or one git would take for an option (no ref's
    name starts with "-"), names nothing."""
    if batch_line(name) is None or name.startswith("-"):
        return None
    args = ("rev-parse", "--verify", "--quiet", "--symbolic-full-name", name)
    result = read_process(git, *args, capture_output=True, timeout=timeout)
    if result.returncode == 1:  # it names nothing, whatever git warned of
        return None
    if result.returncode == 128 and _NO_UPSTREAM_OR_PUSH.search(decode(result.stderr)):
        return None
    lines = rev_parse_lines(stdout_of(args, result))
    # No line where git can't say which ref it is (ambiguous), or it's no ref.
    return os.fsdecode(lines[0]) if lines else None


# What `rev-parse --show-toplevel` says where git knows no worktree (a bare repository, or a
# git directory).
_NO_WORK_TREE = re.compile(r"^fatal: this operation must be run in a work tree$", re.MULTILINE)


def _toplevel(git: ReadOnlyGit) -> Path | None:
    """rev_parse's show_toplevel."""
    where = location(git)
    if (known := recall_where(git, where, "--show-toplevel")) is not None:
        found = known["--show-toplevel"]
    else:
        asked = asking(git)
        args = ("rev-parse", "--show-toplevel")
        result = read_process(git, *args, capture_output=True)
        if result.returncode != 0 and _NO_WORK_TREE.search(decode(result.stderr)):
            found = b""
        else:
            found = stdout_of(args, result).removesuffix(b"\n")
        remember_where(git, where, {"--show-toplevel": found}, asked)
    return Path(os.fsdecode(found)) if found else None


def _git_dirs(git: ReadOnlyGit) -> tuple[Path, Path]:
    """The client's own and common git directories (see rev_parse's git_dir)."""
    found = ask_where(git, location(git), DIR_QUESTIONS, CLIENT_TIMEOUT)
    own, common = (Path(os.fsdecode(found[question])) for question in DIR_QUESTIONS)
    return own, common


def _git_path_alone(git: ReadOnlyGit, name: str, timeout: Timeout) -> bytes:
    """Where git keeps `name`, from a `rev-parse` of its own: its whole output but the newline
    that ends it, for a path with a newline in it."""
    output = read_output(
        git, "rev-parse", "--path-format=absolute", "--git-path", name, timeout=timeout
    )
    return output.removesuffix(b"\n")


def moved_by_config(name: str) -> bool:
    """Whether config (core.hooksPath) can move where git keeps `name`: the hooks, as git's
    path.c (adjust_git_path) moves them, and nothing else by config."""
    return name == "hooks" or name.startswith("hooks/")


@dataclass(frozen=True)
class CommitPatches:
    """The patch of each commit `revisions` walks, newest first, as `git log -p` prints them
    (none for a merge, as git shows none by default, even with `first_parent`; a root commit's
    against nothing).

    - `reverse`: each patch undone (`-R`), which has the id of a commit reverting it.
    - `full_diff`: with `revisions.paths`, each commit's whole patch, not only those paths'
      (`--full-diff`).
    - `context`: lines of context around each change (`-U`), which are part of the id: with
      0, a revert made after another commit changed the lines around has the id of the
      reversed patch all the same. Raises ValueError below 0.
    """

    revisions: Revisions
    reverse: bool = False
    full_diff: bool = False
    context: int = 3

    def __post_init__(self) -> None:
        _check_context(self.context)


@dataclass(frozen=True)
class DiffPatch:
    """The patch of a diff (see `Diff`: a commit, against its parent, or a pair, (old, new),
    of commits or trees, or a `MergeBase`), as `git diff-tree -p` prints it (none for a
    merge, or a diff that changes nothing). `reverse` and `context` are CommitPatches'; a
    pair's reverse is the pair swapped. Raises ValueError below 0."""

    diff: Diff
    reverse: bool = False
    context: int = 3

    def __post_init__(self) -> None:
        _check_context(self.context)


def _check_context(context: int) -> None:
    """Raises ValueError for a count of context lines git can't take."""
    if context < 0:
        raise ValueError(f"context is a count of lines, not {context}")


def _diff_settings(reverse: bool, context: int) -> tuple[str, ...]:
    """What each patch_id command gets for a spec's `reverse` and `context`. With -R, git
    swaps the prefixes too: given swapped, a reversed patch names its files as a revert's
    does, so the two have the same id."""
    prefixes = ("b/", "a/") if reverse else ("a/", "b/")
    return (
        *_PATCH_SETTINGS,
        f"-U{context}",
        f"--src-prefix={prefixes[0]}",
        f"--dst-prefix={prefixes[1]}",
        *(["-R"] if reverse else []),
    )


def _walks_full_patches(spec: CommitPatches) -> bool:
    """Whether Git can select commits by path and their whole patches can be read separately."""
    walk = spec.revisions
    return (
        spec.full_diff
        and bool(walk.paths)
        and walk.merges is False
        and not walk.cherry_pick
        and not walk.no_walk
    )


def shared_patch_walks(specs: Sequence[CommitPatches | DiffPatch]) -> set[CommitPatches]:
    """The full-diff specs to split into selection and patch generation in a batch."""
    groups: dict[tuple[bool, int], list[CommitPatches]] = {}
    for spec in specs:
        if isinstance(spec, CommitPatches) and _walks_full_patches(spec):
            groups.setdefault((spec.reverse, spec.context), []).append(spec)
    # Split the walks only where they can share the work of generating a whole patch.
    return {spec for group in groups.values() if len(group) > 1 for spec in group}


def _patch_log(
    git: ReadOnlyGit, spec: CommitPatches, timeout: Timeout, *, ids_only: bool = False
) -> bytes:
    options = (
        (*_LOG_SETTINGS, "--no-patch", "--format=%H", "--no-decorate", "--no-notes")
        if ids_only
        else (*_diff_settings(spec.reverse, spec.context), *_LOG_SETTINGS)
    )
    args = (*PATCH_CONFIG, *OWN_ATTRIBUTES_CONFIG, "log", *options)
    if spec.full_diff:
        args = (*args, "--full-diff")
    return read_walk_output(git, spec.revisions, *args, env=OWN_ATTRIBUTES_ENV, timeout=timeout)


@dataclass(frozen=True)
class _PatchDiff:
    line: bytes  # a commit id or two tree ids, as diff-tree --stdin reads them
    reverse: bool
    context: int


def _patch_sources(
    git: ReadOnlyGit, specs: Sequence[CommitPatches | DiffPatch], timeout: Timeout
) -> list[list[_PatchDiff] | bytes]:
    """Each spec's ordered diff requests, or a complete log when it needs git log -p."""
    given = [spec.diff for spec in specs if isinstance(spec, DiffPatch)]
    resolved = iter(diff_tree_lines(git, given, timeout) if given else ())
    sources: list[list[_PatchDiff] | bytes] = []
    shared = shared_patch_walks(specs)
    selected: dict[Revisions, list[bytes]] = {}
    for spec in specs:
        if isinstance(spec, DiffPatch):
            commits = [next(resolved)]
        elif spec in shared:
            walk = spec.revisions
            if walk not in selected:
                selected[walk] = _patch_log(git, spec, timeout, ids_only=True).splitlines()
            commits = selected[walk]
        elif (walked := walk_in_process(git, spec.revisions)) is not GIT_NEEDED:
            commits = [encode(commit) for commit in walked]
        else:
            sources.append(_patch_log(git, spec, timeout))
            continue
        sources.append([_PatchDiff(line, spec.reverse, spec.context) for line in commits])
    return sources


@record_read("git")
def patch_id(
    git: ReadOnlyGit,
    specs: Sequence[CommitPatches | DiffPatch],
    *,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> list[list[tuple[str, str]]]:
    """For each of `specs`, the (patch id, commit) of each of its patches, in order, as `git
    patch-id --stable` gives them: a CommitPatches' commits, a commit's DiffPatch the commit,
    and a pair's all zeros.

    Whatever the user's diff and log config says, patches include submodule changes (each as
    the commit it moves from and to), with git's usual a/ and b/ prefixes, renames (`-M`), the
    context asked for (and none more between hunks), the myers algorithm and no textconv.
    The ids match `git log -p | git patch-id --stable` with git's default config. A walk is
    as `rev_list` walks the Revisions, checking no signatures. The repository's attributes
    still apply (the worktree's `.gitattributes`, uncommitted edits too, not the diffed
    commits', and `info/attributes`),
    but not the user's (`core.attributesFile`) or the system's: a file marked `binary` or
    `-diff` there, or with a `diff.<driver>.binary` driver, is hashed by its blobs' ids.

    One `git diff-tree -p --stdin` per `reverse` and `context` for the DiffPatches (a CatFile
    resolves their names) and the commits selected by libgit2 walks or by Git walks with
    paths, `full_diff=True` and `merges=False` (see `shared_patch_walks`). For multiple
    such specs with the same patch settings, Git selects commits without printing patches,
    once per distinct walk. Other Git walks use `git log -p`. Each distinct diff-tree
    request is generated and hashed once, then placed back in each spec's order. One
    `git patch-id` hashes the whole batch.
    Each command has `timeout`; the object format is read by `git.object_id_length()`.
    A supported libgit2 walk that needs Git (e.g. through replace refs) raises NeedsGitError
    under Backend.LIBGIT2. Raises UnknownRevisionError for a revision that names nothing.
    """
    check_sequence(specs, "patch_id's specs")
    if not specs:
        return []
    check_on_branch(git, specs)
    length = git.object_id_length()
    sources = _patch_sources(git, specs, timeout)
    logs = [source for source in sources if isinstance(source, bytes)]
    distinct = dict.fromkeys(
        diff for source in sources if isinstance(source, list) for diff in source
    )
    # The diff section and each log have end markers with synthetic commit ids. Label the
    # diffs above that range so the same commit at different settings has a separate answer.
    labels = {diff: f"{i:0{length}x}" for i, diff in enumerate(distinct, len(logs) + 2)}
    sections: list[Iterable[bytes]] = [(log,) for log in logs]
    if labels:
        sections.insert(0, _diff_patches(git, labels, timeout))
    answers = iter(_read_patch_ids(git, sections, length, timeout))
    hashed = next(answers) if labels else []
    ids = {label: patch for patch, label in hashed}
    if len(ids) != len(hashed) or ids.keys() - labels.values():
        raise GitError(("patch-id", "--stable"), 0, "printed unexpected diff labels")
    zeros = "0" * length
    return [
        next(answers)
        if isinstance(source, bytes)
        else [
            (ids[label], zeros if b" " in diff.line else decode(diff.line))
            for diff in source
            if (label := labels[diff]) in ids
        ]
        for source in sources
    ]


def _read_patch_ids(
    git: ReadOnlyGit, sections: list[Iterable[bytes]], length: int, timeout: Timeout
) -> list[list[tuple[str, str]]]:
    """Hash patch streams together, using one synthetic commit to end each stream."""
    pieces: list[bytes] = []
    for i, section in enumerate(sections, 1):
        pieces.extend(section)
        pieces.append(f"commit {i:0{length}x}\n\n{_END_MARKER_DIFF}".encode())
    args = ("patch-id", "--stable")
    output = decode(read_output(git, *args, input=b"".join(pieces), timeout=timeout))
    results: list[list[tuple[str, str]]] = [[]]
    for line in output.splitlines():
        fields = line.split()
        if len(fields) != 2:
            raise GitError(args, 0, f"printed what it doesn't document: {line!r}")
        patch_id, commit = fields
        if commit == f"{len(results):0{length}x}":
            results.append([])
        else:
            results[-1].append((patch_id, commit))
    if len(results) != len(sections) + 1:
        raise GitError(args, 0, f"printed {len(results) - 1} end markers for {len(sections)}")
    return results[:-1]


def _diff_patches(
    git: ReadOnlyGit, labels: dict[_PatchDiff, str], timeout: Timeout
) -> Iterator[bytes]:
    """Each distinct diff's patch, prefixed by its label for Git's patch-id output."""
    groups: dict[tuple[bool, int], list[_PatchDiff]] = {}
    for diff in labels:
        groups.setdefault((diff.reverse, diff.context), []).append(diff)
    for (reverse, context), group in groups.items():
        settings = _diff_settings(reverse, context)
        texts = diff_tree_texts(git, [diff.line for diff in group], settings, timeout)
        for diff, patch in zip(group, texts, strict=True):
            if patch:
                yield f"commit {labels[diff]}\n".encode()
                yield patch


def merge_file(
    git: Git,
    *,
    ours: bytes,
    base: bytes,
    theirs: bytes,
    labels: tuple[str, str, str] = ("ours", "base", "theirs"),
    style: Literal["merge", "diff3", "zdiff3"] | None = None,
    favor: Literal["ours", "theirs", "union"] | None = None,
    marker_size: int | None = None,
) -> tuple[bytes, int]:
    """Merge the changes from base to ours and from base to theirs, as `git merge-file`
    does, and return the result and how many conflicts it has (at most 127, as git counts
    them), each between conflict markers that name it by `labels` (ours, base, theirs).

    `style` says how a conflict looks: "merge" (both sides), "diff3" (the base's lines too)
    or "zdiff3" (diff3, with the lines both sides change alike moved out of the conflict);
    None, as the repository's merge.conflictStyle says (outside one, git's default, "merge").
    `favor` resolves each conflict, so that none is left: with ours, theirs, or both
    ("union", ours first). `marker_size` is how many characters a marker has (git's default:
    7); ValueError below 1, which git would take for the default.

    The three contents are keyword-only, as orders differ (git's is ours, base, theirs), and
    a swap would merge silently wrong. Nothing is written to the repository: the three are put
    in temporary files for git, which merge-file needs, one merge per process, as git takes
    one. Raises GitError if git can't merge them (e.g. binary content). It takes a Git, as a
    ReadOnlyGit doesn't run merge-file."""
    if marker_size is not None and marker_size < 1:
        raise ValueError(f"merge_file can't mark conflicts with fewer than 1: {marker_size=}")
    # --no-diff3 for "merge", whatever merge.conflictStyle says.
    styles = {"merge": "--no-diff3", "diff3": "--diff3", "zdiff3": "--zdiff3"}
    options = [styles[style]] if style is not None else []
    options += [f"--{favor}"] if favor is not None else []
    options += [f"--marker-size={marker_size}"] if marker_size is not None else []
    import tempfile  # here: at the top, it slows every tool's start

    with tempfile.TemporaryDirectory() as scratch:
        paths: list[bytes] = []
        for name, content in (("ours", ours), ("base", base), ("theirs", theirs)):
            paths.append(os.fsencode(os.path.join(scratch, name)))
            with open(paths[-1], "wb") as f:
                f.write(content)
        args = ["merge-file", "--stdout", *options]
        args += [arg for label in labels for arg in ("-L", label)]
        result = git_process(git, *args, *paths, capture_output=True)
    if not 0 <= result.returncode <= _MOST_CONFLICTS:
        raise error_from(args, result)
    return result.stdout, result.returncode


@dataclass(frozen=True)
class RefUpdate:
    """A change to a ref, for `update_ref`: point `ref` at `new` (a `Rev`), or delete it if
    `new` is None; and if `old` is given, only if the ref points there now (all zeros: only if
    it doesn't exist yet)."""

    ref: str
    new: Rev | None
    old: Rev | None = None


def update_ref(git: Git, updates: Iterable[RefUpdate], message: str | None = None) -> None:
    """Make every update in one transaction (`git update-ref --stdin`): all of them, or, if
    any can't be made (e.g. a ref isn't at its `old`), none. `message` goes in the reflogs.
    Raises GitError if they weren't made, and ValueError, starting no git, for a field git
    would read otherwise: an empty ref, or one holding a NUL, which ends a field in git's -z
    input (as for `new` and `old`, which `revision_arg` checks)."""
    updates = list(updates)  # read once, here: checked, then given to git
    check_on_branch(git, updates)
    commands: list[bytes] = []
    for update in updates:
        if not update.ref or "\0" in update.ref:
            raise ValueError(f"not a ref update git reads as it is: {update!r}")
        old = b"" if update.old is None else encode(revision_arg(update.old))
        if update.new is None:
            commands.append(b"delete " + encode(update.ref) + b"\0" + old + b"\0")
        else:
            new = encode(revision_arg(update.new))
            commands.append(b"update " + encode(update.ref) + b"\0" + new + b"\0" + old + b"\0")
    if commands:
        git_run_bytes(
            git,
            "update-ref",
            # No -m for "": git refuses an empty message, and the reflog's is empty without one.
            *(["-m", message] if message else []),
            "--stdin",
            "-z",
            input=b"".join(commands),
        )
