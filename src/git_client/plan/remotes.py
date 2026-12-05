"""The nodes that read and fetch from remotes: `Fetch` (a round's fetches with one set of
options in one `fetch` of many remotes), `LsRemote` (`ls_remote`) and `Remote` (`remote`'s
names and URLs)."""

from collections.abc import Hashable, Iterable, Sequence
from typing import TYPE_CHECKING, Self, cast, override

from git_client.client import check_spread
from git_client.plan import cost as plan_cost
from git_client.plan.history import run_isolated
from git_client.plan.nodes import Effect, Node, described, lift, shown
from git_client.plan.resources import (
    CONFIG,
    OBJECTS,
    LocalRef,
    RefPattern,
    RemoteRepository,
    Resource,
)
from git_client.plan.would_be import UNKNOWN, RefValue, State, WouldBe
from git_client.remotes import (
    FetchRef,
    FetchRefspec,
    FetchStatus,
    RemoteRefs,
    RemoteUrls,
    fetch,
    ls_remote,
    remote,
)

if TYPE_CHECKING:
    from git_client.plan.running import Plan
    from git_client.porcelain import Stdout

_ANY_REF = RefPattern("refs/")


def _remote_reads(remote: str) -> list[Resource]:
    """What reading `remote` reads: its config (and HEAD, through includeIf "onbranch:"),
    what it has, and for `.`, this repository, every ref of this one."""
    found: list[Resource] = [CONFIG, LocalRef("HEAD"), RemoteRepository(remote)]
    if remote == ".":
        found.append(RefPattern(""))
    return found


def _destination(ref: str) -> Resource:
    """The local refs a refspec's destination `ref` may write: the ref, or under a pattern's
    literal start; any ref for one that isn't a full name (git expands it)."""
    if not ref.startswith("refs/"):
        return RefPattern("")
    if "*" in ref:
        return RefPattern(ref.split("*", 1)[0])
    return LocalRef(ref)


class _UnreportedError(Exception):
    """A dry run's fetch on a git that can't report what it would do (before 2.41)."""


class Fetch(Effect[tuple[FetchRef, ...] | None]):
    """Fetch from `remote` (a remote's name, a URL, a path, or a group), as `fetch` does: its
    configured refspecs, or each of `refspecs`; `prune`, `tags` and `write_fetch_head` as
    `fetch` takes them, but `write_fetch_head` False by default (below): a node that reads
    FETCH_HEAD needs a fetch with `write_fetch_head=True` before it.

    A round's fetches with no refspecs and the same options are one `fetch` of all their
    remotes (`--multiple`, which fetches them one after another, in the order given: program
    order), so they share it though each may change what the next does (the tags git follows
    from a remote are those whose objects are here once it has fetched): `batches_in_order`.
    A remote right after itself is fetched once (the second would bring nothing new); one
    again after another starts another `fetch`, after the first (see _runs), so a fetch of
    it follows the tags the other's fetch made reachable. Once a run fails, the runs after
    it don't start: their fetches are left (Plan.leave), as a halt would leave them.
    Fetches with other options never run in one round, nor pass each other. One alone: a
    fetch with refspecs (git takes refspecs for one remote only), one that writes FETCH_HEAD
    (fetched together, git leaves every remote's entries there, where one after another
    leave the last's), and one of a remote that may be a URL or a path (`.`, or holding `/`,
    `:` or `\\`), which `--multiple` refuses. Where the group's git fails (a rejected ref, a
    remote it can't reach, a name that's no remote or group), each member fetches again
    alone, in program order (see run_isolated: fetching again brings only what's left), so
    only the remote that fails fails, with its own error (a FetchRejectedError, with its own
    report), at the cost of a git each, only on failure.

    With `inherit_output`, git's output, and its input for prompts (a password), are the
    tool's as it fetches. Give `stdout` to route its standard output to that destination.
    As Node.inherit_output says, it runs in a git of its own, so what the terminal shows and
    the hooks git runs are its alone. A failure is a plain GitError, with git's message
    already shown. A dry run captures its output.

    Its result is None: git's report names the local refs it wrote, not the remote each came
    from (see docs/issues.md); a tool reads what a fetch left with the reads (RevParse,
    ForEachRef).

    A dry run (Plan.execute) runs it as `fetch(dry_run=True)` (`Node.dry_runs`), in the same
    groups, which writes no ref, runs no hook, and brings the objects: its result then is
    git's report of what it would do, each ref of its git's (`--multiple`'s: every remote of
    the group's run, as git names the local refs, not the remote each came from), and the
    plan shows it (`would update <ref> <old> -> <new>`, ...). The next run that isn't dry
    fetches for real (its result None), and runs again what needed the report. A read after
    it that may read what it writes answers as if it had run where the report says what it
    reads (see would_be), and stays unknown otherwise. On git before 2.41, which can't report it
    for a program, it would run, as a write with no dry run does.

    It reads the config (and HEAD), what the remote has (RemoteRepository, which a push to
    any remote writes), the refs it writes (git reads them, to tell a fast-forward), and, as
    it follows tags (`tags` not False), which objects the repository has. It writes any ref
    under refs/ (where its configured refspecs map the remote's, which the plan doesn't read,
    the tags it follows or prunes), each refspec's destination (any ref, for one that isn't
    a full name, which git expands), the objects it brings, and with `write_fetch_head`,
    FETCH_HEAD. It runs the reference-transaction hook, and commutes with other fetches
    (`commute_class`)."""

    runs_hooks = True
    commute_class = "fetch"
    batches_in_order = True
    dry_runs = True

    def __init__(
        self,
        remote: str | Node[str],
        refspecs: Iterable[FetchRefspec] = (),
        *,
        prune: bool = False,
        tags: bool | None = None,
        write_fetch_head: bool = False,
        inherit_output: bool = False,
        stdout: Stdout = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(after)
        if stdout is not None and not inherit_output:
            raise ValueError("stdout is where an inherited output goes: give inherit_output")
        self.inherit_output = inherit_output
        self.stdout = stdout
        self.remote = lift(remote)
        self.refspecs = tuple(refspecs)
        self.prune = prune
        self.tags = tags
        self.write_fetch_head = write_fetch_head

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.remote,)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        remote = self.remote.get()
        if self.refspecs or self.write_fetch_head or remote == "." or set(remote) & set("/:\\"):
            return id(self)
        return self.prune, self.tags

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        found = [*_remote_reads(self.remote.get()), _ANY_REF]
        found += (_destination(r.destination) for r in self.refspecs if r.destination)
        if self.tags is not False:
            found.append(OBJECTS)
        return found

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        found: list[Resource] = [_ANY_REF, OBJECTS]
        found += (_destination(r.destination) for r in self.refspecs if r.destination)
        if self.write_fetch_head:
            found.append(LocalRef("FETCH_HEAD"))
        return found

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        def check(node: Self) -> None:
            if not node.remote.get():
                raise ValueError("an empty remote: git would fetch the default remote")

        dry_run = plan.dry_run

        def run(group: Sequence[Self]) -> list[tuple[FetchRef, ...] | None]:
            first = group[0]
            result = fetch(
                plan.git,
                list(dict.fromkeys(node.remote.get() for node in group)),
                first.refspecs,
                prune=first.prune,
                tags=first.tags,
                write_fetch_head=first.write_fetch_head,
                dry_run=dry_run,
                inherit_output=first.inherit_output and not dry_run,
                stdout=None if dry_run else first.stdout,
            )
            if dry_run and result.refs is None:
                raise _UnreportedError
            return [result.refs if dry_run else None] * len(group)

        runs = _runs(nodes)
        for i, run_of in enumerate(runs):
            if i and plan.aborting:  # each starts git: give up once the plan says so
                return
            try:
                run_isolated(run_of, plan, check, run, split_launch=True)
            except _UnreportedError:
                for node in run_of:
                    if not node.done and node.error is None:
                        plan.skip(node)
            if any(node.error is not None for node in run_of):
                # The plan halts at the failure: the runs after it are left, as one at a
                # time, in program order, they wouldn't have run.
                for node in (node for later in runs[i + 1 :] for node in later):
                    plan.leave(node)
                return

    @override
    def would_be(self, plan: Plan, state: State) -> WouldBe | None:
        # Its dry run's report (its run's: every remote fetched with it, as git names the
        # local refs, not the remote each came from) names each local ref it would write,
        # the tags it follows and the refs it prunes too; it brought the objects already.
        # Not a remote's HEAD, which its dry run leaves as it is (see `fetch`), and which a
        # fetch may set (`remote.<name>.followRemoteHEAD`, git 2.48): any remote's, as a name
        # may be a group's, which `remote` lists among them; nor FETCH_HEAD, which it writes.
        if not self.done or self.error is not None:
            return None  # an old git's, which didn't report
        refs: dict[str, RefValue] = {}
        for ref in cast(tuple[FetchRef, ...], self._result):
            if ref.ref == "FETCH_HEAD":
                continue
            value = None if ref.status is FetchStatus.PRUNED else ref.new_oid
            # git's dry run reports a tag it follows twice; never, it seems, two ids.
            refs[ref.ref] = value if refs.get(ref.ref, value) == value else UNKNOWN
        names = remote(plan.git, fetch_urls=False, push_urls=False)
        besides: set[Resource] = {LocalRef(f"refs/remotes/{name}/HEAD") for name in names}
        if self.write_fetch_head:
            besides.add(LocalRef("FETCH_HEAD"))
        return WouldBe(refs, besides=frozenset(besides))

    @override
    @classmethod
    def group_cost(cls, nodes: Sequence[Node[object]], plan: Plan) -> float:
        # A git for each run of _runs with a remote (an empty one fails before git starts),
        # while the remotes are known (else one).
        fetches = cast(Sequence[Fetch], nodes)
        if all(node.remote.done for node in fetches):
            gits = sum(any(node.remote.get() for node in run) for run in _runs(fetches))
        else:
            gits = 1
        gits *= 2 if plan.dry_run else 1  # a dry run's `git remote` before each (see fetch)
        return gits * plan_cost.process_start() + plan_cost.node_base_cost * len(nodes)

    @override
    def describe(self) -> str:
        flags = [
            *(shown(refspec) for refspec in self.refspecs),
            *(["--prune"] if self.prune else []),
            *([] if self.tags is None else ["--tags" if self.tags else "--no-tags"]),
            *(["--write-fetch-head"] if self.write_fetch_head else []),
        ]
        return " ".join([super().describe(), *flags])

    @override
    @classmethod
    def describe_group(cls, nodes: Sequence[Self], plan: Plan) -> str:
        remotes = dict.fromkeys(shown(node.remote) for node in nodes)
        return " ".join(["git fetch --multiple", *remotes])

    @override
    def describe_dry_run(self) -> str:
        refs = cast(tuple[FetchRef, ...], self._result)
        return "would fetch nothing" if not refs else f"would {', '.join(map(_change, refs))}"

    @override
    def __repr__(self) -> str:
        return f"Fetch({self.remote!r})"


def _change(ref: FetchRef) -> str:
    """What a dry run's fetch said it would do to a ref, its ids short (7 digits, for people:
    the plan reads none of them)."""
    old, new = (oid[:7] if oid else "none" for oid in (ref.old_oid, ref.new_oid))
    match ref.status:
        case FetchStatus.NEW:
            return f"create {ref.ref} {new}"
        case FetchStatus.PRUNED:
            return f"prune {ref.ref} {old}"
        case FetchStatus.FORCED:
            return f"force {ref.ref} {old} -> {new}"
        case _:
            return f"update {ref.ref} {old} -> {new}"


def _runs[F: Fetch](fetches: Sequence[F]) -> list[list[F]]:
    """`fetches` (a group's), in order, as runs a git each fetches as fetching one at a time
    would: a remote fetched again right after itself in the same run (fetched once, as the
    second would bring nothing new), and one fetched again after another starting a run of
    its own, as that other may have brought what changes what it fetches (the tags it
    follows). git's `--multiple` fetches a remote named twice twice, but the library doesn't
    rely on that of every git it supports. A fetch of an empty remote, which fails before
    git starts, splits nothing."""
    found: list[list[F]] = [[]]
    for node in fetches:
        remote = node.remote.get()
        here = [r for other in found[-1] if (r := other.remote.get())]
        if remote and here and here[-1] != remote and remote in here:
            found.append([])
        found[-1].append(node)
    return found


class LsRemote(Node[RemoteRefs]):
    """The refs `remote` (a remote's name, a URL or a path) has, as `ls_remote` lists them
    (`git ls-remote`): those matching `patterns`, branches alone with `heads`, symbolic refs'
    targets with `symrefs`. A git each remote, as git asks one remote a process; a round's of
    one remote and the same arguments share it (one question, one answer). It reads the
    config (and HEAD) and what the remote has (RemoteRepository), so it waits for an earlier
    push to any remote (a name and a URL may be one repository), but not for a fetch, which
    changes nothing at the remote."""

    def __init__(
        self,
        remote: str | Node[str],
        patterns: Iterable[str] = (),
        *,
        heads: bool = False,
        symrefs: bool = False,
    ) -> None:
        self.remote = lift(remote)
        self.patterns = tuple(patterns)
        self.heads = heads
        self.symrefs = symrefs

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.remote,)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return self.remote.get(), self.patterns, self.heads, self.symrefs

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return _remote_reads(self.remote.get())

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        first = nodes[0]
        found = ls_remote(
            plan.git,
            first.remote.get(),
            first.patterns,
            heads=first.heads,
            symrefs=first.symrefs,
        )
        for node in nodes:
            plan.set_result(node, RemoteRefs(dict(found.refs), dict(found.symrefs)))

    @override
    def describe(self) -> str:
        return described("LsRemote", self.remote, self.patterns)

    @override
    @classmethod
    def describe_group(cls, nodes: Sequence[Self], plan: Plan) -> str:
        return f"git ls-remote {shown(nodes[0].remote)}"

    @override
    def __repr__(self) -> str:
        return f"LsRemote({self.remote!r})"


class Remote(Node[dict[str, RemoteUrls]]):
    """The URLs of each remote of `names`, by name, as `remote` reads them (each of
    `fetch_urls` and `push_urls` asked); with no names, of every remote `git remote` lists
    (with neither kind of URL, every remote's name alone). A round's Remotes with names and
    the same kinds of URL are one `remote` of all their names, asked once each (a git for
    each name and kind of URL, as git asks one remote at a time), each node given its own;
    those with no names and the same kinds share one. Where git fails for one name (no such
    remote), each member asks again alone, so only the one that named it fails. It reads the
    config (and HEAD, through includeIf "onbranch:").

    Raises ValueError for names with neither kind of URL to ask."""

    def __init__(
        self, *names: str | Node[str], fetch_urls: bool = True, push_urls: bool = True
    ) -> None:
        check_spread(names, "plan.Remote's names")
        if names and not (fetch_urls or push_urls):
            raise ValueError("Remote was given names, but no URLs to ask of them")
        self.names = tuple(lift(name) for name in names)
        self.fetch_urls = fetch_urls
        self.push_urls = push_urls

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return self.names

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return bool(self.names), self.fetch_urls, self.push_urls

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return CONFIG, LocalRef("HEAD")

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def group_cost(cls, nodes: Sequence[Node[object]], plan: Plan) -> float:
        # A git for each name and kind of URL, each name asked once (while they're known),
        # and with no names, one to list them (and the URLs of an unknown number, unweighed).
        asked: set[object] = set()
        processes = 0
        for node in cast(Sequence[Remote], nodes):
            kinds = node.fetch_urls + node.push_urls
            if not node.names:
                processes = max(processes, 1)
            for name in node.names:
                if not name.done:
                    processes += kinds
                elif name.get() not in asked:
                    asked.add(name.get())
                    processes += kinds
        return processes * plan_cost.process_start() + plan_cost.node_base_cost * len(nodes)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        def check(node: Self) -> None:
            del node  # remote checks nothing of its names before git starts

        def run(group: Sequence[Self]) -> list[dict[str, RemoteUrls]]:
            first = group[0]
            names = [name.get() for node in group for name in node.names]
            found = remote(
                plan.git,
                list(dict.fromkeys(names)) if first.names else None,
                fetch_urls=first.fetch_urls,
                push_urls=first.push_urls,
            )
            if not first.names:
                return [dict(found) for _ in group]
            return [
                {n: found[n] for n in dict.fromkeys(x.get() for x in node.names)} for node in group
            ]

        run_isolated(nodes, plan, check, run)

    git_command = "remote"

    @override
    def __repr__(self) -> str:
        return f"Remote({', '.join(repr(name) for name in self.names)})"
