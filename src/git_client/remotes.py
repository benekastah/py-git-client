"""What a repository's remotes have, and fetches from them."""

import enum
import re
import subprocess
from collections.abc import Iterable, Sequence
from dataclasses import KW_ONLY, dataclass, field

from git_client.client import (
    CLIENT_TIMEOUT,
    OBJECT_ID,
    Arg,
    Git,
    ReadOnlyGit,
    Timeout,
    check_sequence,
    decode,
    error_from,
    git_process,
    read_output,
    read_process,
    stdout_of,
)
from git_client.errors import FetchRejectedError, GitError
from git_client.performance import record_read
from git_client.porcelain import Stdout

# fetch's machine-readable output (git 2.41). A variable, so a test can have git refuse it,
# as an older git does.
_PORCELAIN = "--porcelain"

# What starts a line of fetch --porcelain's: a flag, then two ids (which may be malformed).
_PORCELAIN_LINE = re.compile(r". [0-9a-f]+ [0-9a-f]+(?: |$)")

# git's exit status for a usage error: an option it doesn't know.
_USAGE = 129


@dataclass(frozen=True)
class FetchRefspec:
    """What `fetch` fetches: the remote's `source` (a ref, a pattern with `*`, or an object
    id), into the local ref `destination`, or, if None, only into FETCH_HEAD. Git makes only
    fast-forwards of `destination` (and its updates of tags) unless `force`.

    Raises ValueError for what git would read otherwise in the refspec `fetch` builds: a
    `source` that's empty, starts with `+` (it would force) or `^` (a negative refspec), or
    holds a `:` (it would be read as the destination), or a `destination` of `""` or holding
    a `:`.
    """

    source: str
    destination: str | None = None
    _: KW_ONLY
    force: bool = False

    def __post_init__(self) -> None:
        if not self.source:
            raise ValueError("a refspec with an empty source fetches nothing")
        if self.source.startswith("+"):
            raise ValueError(f"source {self.source!r} would force: give force=True to force")
        if self.source.startswith("^"):
            raise ValueError(f"source {self.source!r} would be a negative refspec")
        if ":" in self.source:
            raise ValueError(f"source {self.source!r} holds ':', which ends a source")
        if self.destination == "":
            raise ValueError("an empty destination: give None to fetch only into FETCH_HEAD")
        if self.destination is not None and ":" in self.destination:
            raise ValueError(f"destination {self.destination!r} holds ':', which no ref does")


class FetchStatus(enum.StrEnum):
    """What fetch did to a ref: git's porcelain flag. git prints UP_TO_DATE only with
    `--verbose`, which `fetch` doesn't pass: a ref already up to date isn't in its `refs`."""

    FAST_FORWARD = " "
    FORCED = "+"
    PRUNED = "-"
    TAG_UPDATE = "t"
    NEW = "*"
    REJECTED = "!"
    UP_TO_DATE = "="


@dataclass(frozen=True)
class FetchRef:
    """A local ref fetch reported: `ref` (`FETCH_HEAD` for what it wrote only there), what it
    did, and the ref's object before and after, None for none (a new ref's before, a pruned
    one's after). A rejected ref's `new_oid` is the object git didn't write."""

    ref: str
    status: FetchStatus
    old_oid: str | None
    new_oid: str | None


@dataclass(frozen=True)
class FetchResult:
    """What one fetch did: its exit status, captured output, and each ref git reported (each
    it changed or rejected: not one already up to date), or None on git older than 2.41, which
    can't report them for a program. With `inherit_output`, its output and refs are None: git
    printed them for the user."""

    returncode: int
    stdout: str | None
    stderr: str | None
    refs: tuple[FetchRef, ...] | None


def fetch(
    git: Git,
    remotes: Sequence[str],
    refspecs: Iterable[FetchRefspec] = (),
    *,
    prune: bool = False,
    tags: bool | None = None,
    write_fetch_head: bool = True,
    dry_run: bool = False,
    inherit_output: bool = False,
    stdout: Stdout = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> FetchResult:
    """Fetch from each of `remotes` with one `git fetch`: from one remote (a remote's name, a
    URL or a path, `.` for this repository), each refspec, or, given none, the remote's
    configured ones; from several, or a group (`remotes.<group>`), each one's configured
    refspecs, one after another (`--multiple`, which git takes only remote names and groups
    for; with `inherit_output`, as many at once as `fetch.parallel` says). A group with
    refspecs makes git exit 128: the library can't tell a group from a remote.

    Returns its output and each ref it reported, of a fetch that succeeded (`returncode` 0).
    If git rejected a ref (e.g. one that isn't a fast-forward, without `force`), it raises
    FetchRejectedError, whose `result` is that report, the refs git updated included. A fetch
    that failed otherwise raises the GitError git's message names (e.g. RemoteError for a
    remote it can't reach), the remotes before it, and after it, fetched where git went on
    (one of several that can't be fetched). From a remote's name, git also updates the
    remote-tracking refs its config maps what's fetched to (e.g. refs/remotes/origin/a for its
    a), and reports them too. `refs` holds every remote's, together: git's report names the
    local ref each went to, not the remote it came from.

    Raises TypeError for a str as `remotes` (give `[remote]`), and ValueError for no remote,
    an empty one (git would fetch the default remote), or refspecs with several (git takes
    refspecs for one remote only).

    `prune` deletes remote-tracking refs the remote no longer has (`--prune`). `tags` True
    fetches every tag too (`--tags`), False none (`--no-tags`), and None as the remote's
    config says (by default, the tags that point into what was fetched).
    `write_fetch_head=False` leaves FETCH_HEAD as it was (`--no-write-fetch-head`), and a
    refspec with no destination then only fetches its objects.

    With `dry_run`, git reports what it would do (`--dry-run`) and changes no ref, nor
    FETCH_HEAD, but it fetches the objects it would (unreferenced, till gc prunes them), so
    the ids it reports can be read. It starts no maintenance (`--no-auto-maintenance`: git
    would run `git maintenance run --auto` after it, whose gc may repack, pack refs and
    prune). It runs no hook, as a dry run implies no_verify: git runs
    the reference-transaction hook even then (for a transaction with nothing in it), so it
    runs with `core.hooksPath` naming an empty directory. And it makes git leave every
    remote's HEAD as it is (`remote.<name>.followRemoteHEAD=never`, which git from 2.48 would
    otherwise create, even in a dry run): for each remote `git remote` lists, which takes a
    process more, as a name given may be a group (`remotes.<group>`) of others. A rejected
    ref is one git would reject, raising FetchRejectedError as a fetch would. A `FakeGit`
    test then responds to `["remote"]`, and to the fetch by its first argument,
    `--config-env=core.hooksPath=GIT_CLIENT_NO_HOOKS`.

    It fetches no submodules, whatever `fetch.recurseSubmodules` or `submodule.recurse` say,
    where `git fetch` by default fetches the commits a fetched superproject commit needs: git
    takes no `--recurse-submodules` with `--porcelain`. A tool that wants them fetches them
    itself (e.g. `git submodule update`, or a fetch in each submodule).

    It runs `git fetch --porcelain --jobs=1 [options] -- <remote> <refspecs>`, or with
    `--multiple` and `<remotes>` (`--jobs=1`: git prints the porcelain lines of child fetches
    run in parallel on stderr), so a `FakeGit` test responds to `["fetch",
    "--porcelain"]` with porcelain output. Its output is captured, so nothing shows while git
    fetches; with `--porcelain` git prints no summary (`From ...`, `[new branch]`), and older
    git's goes to `stderr`. `--porcelain` is git 2.41's: an older git refuses it, and fetch
    runs again without it (but with `--no-recurse-submodules`, so it fetches the same), with
    `refs` None. Raises GitError for a porcelain line git doesn't document, and skips lines of
    other shapes (git prints some messages to stdout); launch errors and timeouts are raised as
    usual.

    With `inherit_output`, git's input and output are the tool's (its stdout going to `stdout`
    if given), as `git_passthrough` gives them, so the user sees its progress and summary, and
    can answer a prompt (e.g. for a password): it runs once, without `--porcelain` (whose
    refusal by an older git would reach the user), so its `stdout`, `stderr` and `refs` are
    None, and a failure, a rejection too, raises a plain GitError (its `stderr` ""), as
    there's no message to read its kind from. Without it, giving `stdout` raises
    ValueError. A `FakeGit` test then responds to `["fetch", "--no-recurse-submodules"]`."""
    if isinstance(remotes, str):  # a Sequence[str] too, but of one-letter names
        raise TypeError(f"remotes is a sequence of remotes, not one: [{remotes!r}]")
    check_sequence(remotes, "fetch's remotes")
    if not remotes:
        raise ValueError("fetch was given no remote")
    if "" in remotes:
        raise ValueError("an empty remote: git would fetch the default remote")
    if stdout is not None and not inherit_output:
        raise ValueError("stdout is where an inherited output goes: give inherit_output")
    specs = [
        f"{'+' if r.force else ''}{r.source}{'' if r.destination is None else ':'}"
        f"{r.destination or ''}"
        for r in refspecs
    ]
    if specs and len(remotes) > 1:
        raise ValueError("refspecs are for one remote only: git fetches several by their config")
    switches = {
        "--multiple": len(remotes) > 1,
        "--prune": prune,
        "--tags": tags is True,
        "--no-tags": tags is False,
        "--no-write-fetch-head": not write_fetch_head,
        "--dry-run": dry_run,
        # git (2.29+) would start `git maintenance run --auto` after it, which may gc.
        "--no-auto-maintenance": dry_run,
    }
    options = [switch for switch, on in switches.items() if on]
    if not dry_run:
        return _fetch(git, options, remotes, specs, inherit_output, stdout, timeout)
    import tempfile  # here: importing it costs milliseconds every tool would pay at start

    names = remote(git, fetch_urls=False, push_urls=False, timeout=timeout)
    with tempfile.TemporaryDirectory(prefix="git-client-no-hooks-") as no_hooks:
        # In the environment, not `-c`, which a key holding "=" (a remote's name may) splits
        # wrong: git splits --config-env at its last "=", which ends the variable's name.
        env = {_NO_HOOKS: no_hooks, _NEVER: "never"}
        config = [f"--config-env=core.hooksPath={_NO_HOOKS}"]
        config += (f"--config-env=remote.{name}.followRemoteHEAD={_NEVER}" for name in names)
        return _fetch(git, options, remotes, specs, inherit_output, stdout, timeout, config, env)


# The variables a dry run's fetch reads its config from (see fetch).
_NO_HOOKS = "GIT_CLIENT_NO_HOOKS"
_NEVER = "GIT_CLIENT_NEVER"


def _fetch(
    git: Git,
    options: Sequence[str],
    remotes: Sequence[str],
    specs: Sequence[str],
    inherit_output: bool,
    stdout: Stdout,
    timeout: Timeout,
    config: Sequence[str] = (),
    env: dict[str, str] | None = None,
) -> FetchResult:
    """fetch's git, with `config` (git's options before the command) and `env`."""
    # As --porcelain does: so whatever the git, fetch fetches no submodules.
    plain: tuple[Arg, ...] = (
        *config,
        "fetch",
        "--no-recurse-submodules",
        *options,
        "--",
        *remotes,
        *specs,
    )
    if inherit_output:
        inherited = git_process(git, *plain, stdout=stdout, env=env, timeout=timeout)
        if inherited.returncode != 0:
            # Its stderr was the user's: there's none to read the error's kind from.
            failed = subprocess.CompletedProcess(inherited.args, inherited.returncode, b"", b"")
            raise error_from(plain, failed)
        return FetchResult(inherited.returncode, None, None, None)
    # One child fetch at a time: in parallel (fetch.parallel), git prints theirs on stderr.
    args: tuple[Arg, ...] = (
        *config,
        "fetch",
        _PORCELAIN,
        "--jobs=1",
        *options,
        "--",
        *remotes,
        *specs,
    )
    result = git_process(git, *args, capture_output=True, env=env, timeout=timeout)
    reported: tuple[FetchRef, ...] | None
    if result.returncode == _USAGE:
        args = plain
        result = git_process(git, *args, capture_output=True, env=env, timeout=timeout)
        reported = None
    else:
        reported = _fetched(args, result)
    output, said = decode(result.stdout), decode(result.stderr)
    fetched = FetchResult(result.returncode, output, said, reported)
    if any(ref.status is FetchStatus.REJECTED for ref in reported or ()):
        raise FetchRejectedError(args, result.returncode, said, output, result=fetched)
    if result.returncode != 0:
        raise error_from(args, result)
    return fetched


def _fetched(
    args: Sequence[Arg], result: subprocess.CompletedProcess[bytes]
) -> tuple[FetchRef, ...]:
    """The refs in `fetch --porcelain`'s output: a line for each, `<flag> <old id> <new id>
    <ref>`, an id of zeros for none. Other lines are skipped: git prints some messages to
    stdout among them, even with --porcelain (from 2.48, followRemoteHEAD's warning that the
    remote's HEAD isn't what `<remote>/HEAD` says)."""
    fetched: list[FetchRef] = []
    for line in _lines(decode(result.stdout)):
        if not _PORCELAIN_LINE.match(line):
            continue
        flag, rest = line[0], line[2:]
        fields = rest.split(" ")
        if (
            flag not in FetchStatus
            or len(fields) != 3
            or not all(OBJECT_ID.fullmatch(oid) for oid in fields[:2])
        ):
            error = GitError(args, result.returncode, decode(result.stderr), decode(result.stdout))
            error.add_note("fetch printed what it can't read")
            raise error
        old, new, ref = fields
        fetched.append(FetchRef(ref, FetchStatus(flag), _object(old), _object(new)))
    return tuple(fetched)


def _object(object_id: str) -> str | None:
    """An object id fetch printed, or None for its zeros, which mean none."""
    return None if object_id.strip("0") == "" else object_id


@dataclass(frozen=True)
class RemoteRefs:
    """What `ls_remote` found, as `git ls-remote` lists it: `refs`, each ref's object id, by
    its full name (`HEAD` too, and an annotated tag's object as `refs/tags/<tag>^{}` beside
    the tag's own); `symrefs`, each symbolic ref's target, by name (asked for only)."""

    refs: dict[str, str]
    symrefs: dict[str, str] = field(default_factory=dict[str, str])


def ls_remote(
    git: ReadOnlyGit,
    remote: str,
    patterns: Iterable[str] = (),
    *,
    heads: bool = False,
    symrefs: bool = False,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> RemoteRefs:
    """The refs `remote` (a remote's name, a URL or a path) has, from one `git ls-remote`, which
    asks the remote, not the remote-tracking refs: each one, or those that match one of
    `patterns` (as ls-remote matches them: a pattern matches a ref whose name ends with it, at
    a `/`, so `main` matches refs/heads/main and refs/remotes/origin/main), only branches
    with `heads`, and each symbolic ref's target with `symrefs` (e.g. what HEAD points at).
    A remote each: git asks one per process. Config for this alone (e.g. a URL rewrite) goes
    in a client's `config`.

    Raises GitError if git fails (e.g. no such remote, or one it can't reach), or for output
    git doesn't document. A `FakeGit` test responds to `["ls-remote"]`."""
    switches = {"--heads": heads, "--symref": symrefs}
    args = ("ls-remote", *(switch for switch, on in switches.items() if on), "--", remote)
    args += tuple(patterns)
    output = decode(read_output(git, *args, timeout=timeout))
    found = RemoteRefs({})
    for line in _lines(output):
        value, tab, name = line.partition("\t")
        symref = value.startswith("ref: ")
        target = value.removeprefix("ref: ")
        if not tab or not name or not (target if symref else OBJECT_ID.fullmatch(value)):
            error = GitError(args, 0, "", output)
            error.add_note("ls-remote printed what it can't read")
            raise error
        (found.symrefs if symref else found.refs)[name] = target
    return found


@dataclass(frozen=True)
class RemoteUrls:
    """The URLs git fetches a remote from (`fetch`) and pushes it to (`push`: its pushurls,
    else its URLs), each as git rewrites it (url.<base>.insteadOf, and for a push URL that
    isn't a pushurl, url.<base>.pushInsteadOf first), in the order its config gives them;
    () for those `remote` wasn't asked for (git gives at least one for a remote: with no URL,
    its name)."""

    fetch: tuple[str, ...]
    push: tuple[str, ...]


# What `git remote get-url` says of a remote the repository's own config doesn't name.
_NO_SUCH_REMOTE = re.compile(r"^error: No such remote '", re.MULTILINE)


@record_read("git")
def remote(
    git: ReadOnlyGit,
    names: Sequence[str] | None = None,
    *,
    fetch_urls: bool = True,
    push_urls: bool = True,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> dict[str, RemoteUrls]:
    """The URLs of each remote of `names`, by name, in order ({} for none, with no process);
    with `names` None, of every remote `git remote` lists, in its order. The fetch URLs
    unless not `fetch_urls`, from `git remote get-url --all`, and the push URLs unless not
    `push_urls`, from `git remote get-url --push --all`: a process for each remote and kind
    of URL, as git asks one remote at a time (`git remote -v` lists them all in one, but only
    each remote's first fetch URL), and with `names` None, one `git remote` before them. So
    with `names` None and neither kind, it's every remote's name from that one process. git
    prints a URL a line, as it is, so one with a newline in it reads as two. A remote with no
    URL has its name, as git takes it for one (a path).

    Raises GitError if git fails, e.g. for a remote named that the repository's own config
    doesn't name: get-url ignores one set only in the global or system config, or by the
    client's `config` (or the environment's), so with `names` None and URLs to ask, such a
    remote, which `git remote` lists, is left out. Raises TypeError for a str as `names`, and
    ValueError for names with neither kind of URL to ask. A `FakeGit` test
    responds to `["remote"]` (for the names) and `["remote", "get-url"]`."""
    if isinstance(names, str):  # a Sequence[str] too, but of one-letter names
        raise TypeError(f"names is a sequence of remotes, not one: [{names!r}]")
    if names is not None and not (fetch_urls or push_urls):
        raise ValueError("remotes was given names, but no URLs to ask of them")
    listed = names is None
    if names is None:
        names = _lines(decode(read_output(git, "remote", timeout=timeout)))
    kinds = [push for push, asked in ((False, fetch_urls), (True, push_urls)) if asked]
    found: dict[str, RemoteUrls] = {}
    for name in dict.fromkeys(names):
        urls: dict[bool, tuple[str, ...]] = {False: (), True: ()}
        for push in kinds:
            args = ("remote", "get-url", "--all", *(["--push"] if push else []), "--", name)
            result = read_process(git, *args, capture_output=True, timeout=timeout)
            if listed and result.returncode != 0 and _NO_SUCH_REMOTE.search(decode(result.stderr)):
                break
            urls[push] = tuple(_lines(decode(stdout_of(args, result))))
        else:
            found[name] = RemoteUrls(urls[False], urls[True])
    return found


def _lines(output: str) -> list[str]:
    """The lines git printed, each ended by a newline. Not splitlines(), which also ends one at
    characters a ref name or URL can hold (e.g. U+2028, U+0085)."""
    return output.removesuffix("\n").split("\n") if output else []


def remote_add(git: Git, name: str, url: str, *, timeout: Timeout = CLIENT_TIMEOUT) -> None:
    """Add the remote `name`, fetching from `url` with git's default refspec, with one `git
    remote add`; nothing is fetched. A relative path is stored as given, and git reads it from
    the top of the worktree (not the client's directory, where that's below it).
    Raises GitError if git refuses: e.g. a remote of that name that exists, or a name git
    doesn't take."""
    args = ("remote", "add", "--", name, url)
    stdout_of(args, git_process(git, *args, capture_output=True, timeout=timeout))


def remote_set_head(
    git: Git,
    remote: str,
    head: str | None,
    *,
    auto: bool = False,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None:
    """Point `refs/remotes/<remote>/HEAD` at the remote-tracking branch of `head` (its name at
    the remote, e.g. "main", whose tracking branch must exist), or, given None, delete it
    (`--delete`), with one `git remote set-head`; nothing is fetched or asked of the remote.
    With `auto` (and None), point it where the remote's HEAD points, which git asks the
    remote (`--auto`: over the network, for a remote that's a URL). Raises ValueError for a
    `head` with `auto`, and GitError if git refuses: e.g. no such remote, or no such tracking
    branch."""
    if auto and head is not None:
        raise ValueError("remote_set_head takes a head, or auto, not both")
    if auto:
        args = ("remote", "set-head", "--auto", "--", remote)
    elif head is None:
        args = ("remote", "set-head", "--delete", "--", remote)
    else:
        args = ("remote", "set-head", "--", remote, head)
    stdout_of(args, git_process(git, *args, capture_output=True, timeout=timeout))
