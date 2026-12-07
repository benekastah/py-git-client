"""One git push of many refs, and what it did at each destination."""

import enum
import re
import subprocess
from collections.abc import Iterable
from dataclasses import KW_ONLY, dataclass

from git_client.client import CLIENT_TIMEOUT, Git, Timeout, decode, error_from, git_process
from git_client.current import check_on_branch
from git_client.errors import PushRejectedError
from git_client.revisions import Rev, revision_arg


@dataclass(frozen=True)
class PushUpdate:
    """A ref for `push` to change at the remote: point `target` there at `source` (a `Rev`,
    e.g. a local ref or object id, read by git as a refspec's source), or delete it if
    `source` is None.

    `force` lets git make a change that isn't a fast-forward. `lease`, if given, has git make
    it only if the remote's `target` is at that object now (`""`: only if it doesn't exist),
    and then even if it isn't a fast-forward: git's `--force-with-lease=<target>:<lease>`.

    Raises ValueError for a `source` that git would read otherwise in the refspec `push`
    builds: a str that isn't only a name (see `Rev`), or one starting with `+` (it would
    force; `refs/heads/+x` names such a branch); and for a `target` that's empty (git would
    push to the source's own name) or holds a `:` (which would end it).
    """

    target: str
    source: Rev | None
    _: KW_ONLY
    force: bool = False
    lease: str | None = None

    def __post_init__(self) -> None:
        if not self.target or ":" in self.target:
            raise ValueError(f"target {self.target!r} isn't a ref git's refspec reads as one")
        if self.source == "":
            raise ValueError("an empty source would delete the target: give None to delete")
        if self.source is not None and revision_arg(self.source).startswith("+"):
            raise ValueError(f"source {self.source!r} would force: give force=True to force")


class PushStatus(enum.StrEnum):
    """A ref's outcome: Git's porcelain flag, except UNKNOWN.

    Git prints UNKNOWN as `!` too, for a ref it didn't say was rejected (e.g. one the
    remote failed to report).
    """

    FAST_FORWARD = " "
    FORCED = "+"
    CREATED = "*"
    DELETED = "-"
    REJECTED = "!"
    UP_TO_DATE = "="
    UNKNOWN = "unknown"


# The statuses of a ref a push left at the remote holding what it sent (see PushResult.pushed).
_AT_REMOTE = frozenset(
    {PushStatus.FAST_FORWARD, PushStatus.FORCED, PushStatus.CREATED, PushStatus.UP_TO_DATE}
)


@dataclass(frozen=True)
class PushRef:
    """One ref Git reported for a destination.

    `source` is `""` for every deletion, even one Git prints as `(delete)`. `summary` is
    Git's, with any parenthesized reason (e.g. `[rejected] (stale info)`). `old_oid` and
    `new_oid` are set only for FAST_FORWARD and FORCED, when Git prints both; otherwise
    they're None.
    """

    source: str
    target: str
    status: PushStatus
    summary: str
    old_oid: str | None
    new_oid: str | None


@dataclass(frozen=True)
class PushDestination:
    """A destination Git reported, with the URL as displayed by Git.

    `done` is whether Git ended its report with `Done`, which it leaves out when the push to
    that destination failed outright (e.g. an unpacker error): its refs are then the rows Git
    printed before it went on, which may not be all of them.
    """

    url: str
    refs: tuple[PushRef, ...]
    done: bool


@dataclass(frozen=True)
class PushResult:
    """What one push did: the state it reached (`pushed` and `deleted`), its exit status,
    captured output and each destination's report.

    `destinations` holds each destination Git began a report for, in order, finished or not
    (see `PushDestination.done`). `stderr` is None with `inherit_output`: git printed it for
    the user.
    """

    returncode: int
    stdout: str
    stderr: str | None
    destinations: tuple[PushDestination, ...]

    @property
    def pushed(self) -> tuple[str, ...]:
        """The remote's refs this push left holding what it sent, as git named them, in the
        order of the first destination's report.

        This is the state the push reached rather than its account of the delta: a ref the
        remote already had is here (`UP_TO_DATE`) as much as one the push created or forced,
        since both leave the ref at what was sent, so two pushes of one ref say the same
        thing where the second's status alone would say the first had done the work. It names
        the refs git pushed besides the updates' (`push.followTags`) too, those being as much
        the state reached, and names them as git does, which is the only way they are named
        in full: a target is a refspec's, and git reads `topic` as `refs/heads/topic` by
        rules of its own.

        A ref is here only where every destination git began a report for finished it
        (`PushDestination.done`) and reported the ref so, since a destination that didn't say
        leaves the ref's state there unknown: a push rejected at one of a remote's URLs and
        made at another is the report's to read (`destinations`), destination by destination,
        not the state's. A push that returned reached every destination (see `push`), so the
        two agree there.
        """
        return self._agreed(_AT_REMOTE)

    @property
    def deleted(self) -> tuple[str, ...]:
        """The remote's refs this push removed, as git named them, by the rule `pushed`
        goes by."""
        return self._agreed(frozenset({PushStatus.DELETED}))

    def _agreed(self, statuses: frozenset[PushStatus], /) -> tuple[str, ...]:
        """The refs every destination reported with one of `statuses`, in the first's order,
        or none where a destination didn't finish its report (see `pushed`)."""
        if not self.destinations or not all(d.done for d in self.destinations):
            return ()
        elsewhere = [
            {ref.target for ref in destination.refs if ref.status in statuses}
            for destination in self.destinations[1:]
        ]
        return tuple(
            dict.fromkeys(
                ref.target
                for ref in self.destinations[0].refs
                if ref.status in statuses and all(ref.target in targets for targets in elsewhere)
            )
        )


_OID = r"(?:[0-9a-f]{40}|[0-9a-f]{64})"
_RANGE = re.compile(rf"({_OID})\.{{2,3}}({_OID})(?: \(forced update\))?$")


def _parse_ref(line: str) -> PushRef | None:
    columns = line.split("\t", 2)
    if len(columns) != 3:
        return None
    flag, refspec, summary = columns
    source, separator, target = refspec.rpartition(":")
    if not separator or not target:
        return None
    if source == "(delete)":
        # Git names a deletion it rejects itself "(delete)" and reports others with an empty
        # source. A local ref named (delete) prints as refs/heads/(delete), so a bare
        # "(delete)" means a deletion.
        source = ""
    try:
        status = PushStatus(flag)
    except ValueError:
        return None
    if status is PushStatus.REJECTED and not summary.startswith(
        ("[rejected]", "[remote rejected]")
    ):
        status = PushStatus.UNKNOWN
    tips = (
        _RANGE.fullmatch(summary)
        if status in (PushStatus.FORCED, PushStatus.FAST_FORWARD)
        else None
    )
    return PushRef(
        source, target, status, summary, tips[1] if tips else None, tips[2] if tips else None
    )


def _destinations(stdout: str) -> tuple[PushDestination, ...]:
    reported: list[PushDestination] = []
    url: str | None = None
    refs: list[PushRef] = []

    def end_report(done: bool) -> None:
        if url and refs:
            reported.append(PushDestination(url, tuple(refs), done))

    for line in stdout.removesuffix("\n").split("\n"):
        if line.startswith("To "):
            end_report(done=False)  # Git began the next report without finishing this one.
            url = line.removeprefix("To ")
            refs = []
        elif line == "Done":
            end_report(done=True)
            url = None
        elif url is not None and not line.startswith("branch "):
            ref = _parse_ref(line)
            if ref is None:
                url = None
            else:
                refs.append(ref)
    end_report(done=False)
    return tuple(reported)


def push(
    git: Git,
    remote: str,
    updates: Iterable[PushUpdate],
    *,
    atomic: bool = False,
    dry_run: bool = False,
    set_upstream: bool = False,
    no_verify: bool = False,
    inherit_output: bool = False,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> PushResult:
    """Make every update at `remote` (a remote's name or a URL) with one git push, and return
    each destination's report. If git rejected any update (a `REJECTED` ref: e.g. not a
    fast-forward, a lease that didn't hold, or one the remote refused), it raises
    PushRejectedError, whose `result` is that report, the updates git made included. A push
    that failed otherwise raises the GitError git's message names (e.g. RemoteError for a
    destination it can't reach; a plain GitError where the pre-push hook refused one), the
    destinations before it, or after it where git went on, pushed. So a report returned is of
    a push that succeeded everywhere (`returncode` 0).

    With `dry_run`, git reports what it would do and changes nothing (`--dry-run`).
    Without `atomic`, git makes the updates it can and rejects the others; with it, each
    destination gets all of them or none. `set_upstream` sets the upstream of each local
    branch pushed (as `--set-upstream`); `no_verify` skips the pre-push hook. A remote with
    several push URLs is pushed to at each, in turn. Git's push config still applies (e.g.
    `push.followTags`, whose tags it reports too).

    It runs `git -c core.abbrev=no push --porcelain [options] -- <remote> <refspecs>`, so a
    `FakeGit` test responds to `["-c", "core.abbrev=no", "push", "--porcelain"]` with
    porcelain output. Raises ValueError without an update (git would push what its config
    says to); launch errors and timeouts are raised as usual.

    A reported ref update or rejection is from Git's machine-readable output.
    Fast-forwards and forced updates report the full old and new OIDs when Git
    supplies them. Other statuses may omit one or both OIDs. An unacknowledged
    update has UNKNOWN status. A destination whose push failed outright (e.g. an
    unpacker error) has `done` False, its refs rejected, and Git goes on to the next push
    URL. One whose push failed before Git reported any ref (e.g. the pre-push hook refused
    it) is left out, and Git goes on too, then fails. One Git can't reach (e.g. not a
    repository) stops the push: the push URLs after it aren't tried.

    With `inherit_output`, git's input and stderr are the tool's, as `git_passthrough` gives
    them, so the user sees its progress, its hints and the remote's messages, and can answer a
    prompt (e.g. for a password); `stderr` is then None, PushRejectedError's `result.stderr`
    too (and a GitError's "", so its kind is a plain GitError, or PushRejectedError from the
    report). Its stdout is still captured, for the report: there is no `stdout` to send it
    elsewhere, as the porcelain writes have. So git's ref lines are `--porcelain`'s (in
    `stdout`, e.g. "!\tmain:refs/heads/main\t[rejected] (stale info)"), and the terminal shows
    none: not git's own "! [rejected] main -> main (stale info)", only stderr's (e.g. "error:
    failed to push some refs", hints). A tool that shows each ref's outcome prints it from the
    report (`destinations`). A pre-push hook's stdout is git's, so what it prints is in
    `stdout` too (before the report), for the tool to print once git is done: unlike
    `git_passthrough`, it doesn't show as the hook runs (the hook's stderr does).
    """
    updates = list(updates)
    if not updates:
        raise ValueError("push was given no updates")
    check_on_branch(git, updates, timeout=timeout)
    sources = ["" if u.source is None else revision_arg(u.source) for u in updates]
    switches = {
        "--atomic": atomic,
        "--dry-run": dry_run,
        "--set-upstream": set_upstream,
        "--no-verify": no_verify,
    }
    args = (
        "-c",
        "core.abbrev=no",
        "push",
        "--porcelain",
        *(switch for switch, on in switches.items() if on),
        *(f"--force-with-lease={u.target}:{u.lease}" for u in updates if u.lease is not None),
        "--",
        remote,
        *(
            f"{'+' if u.force else ''}{source}:{u.target}"
            for u, source in zip(updates, sources, strict=True)
        ),
    )
    if inherit_output:
        result = git_process(git, *args, stdout=subprocess.PIPE, timeout=timeout)
        stderr = None
    else:
        result = git_process(git, *args, capture_output=True, timeout=timeout)
        stderr = decode(result.stderr)
    stdout = decode(result.stdout)
    reported = PushResult(result.returncode, stdout, stderr, _destinations(stdout))
    if any(ref.status is PushStatus.REJECTED for d in reported.destinations for ref in d.refs):
        raise PushRejectedError(args, result.returncode, stderr or "", stdout, result=reported)
    if result.returncode != 0:
        # An inherited stderr was the user's: there's none to read the error's kind from.
        raise error_from(
            args,
            subprocess.CompletedProcess(
                result.args, result.returncode, result.stdout, result.stderr or b""
            ),
        )
    return reported
