"""The nodes that read and fetch from remotes: `Fetch` (a round's fetches with one set of
options in one `fetch` of many remotes), and its probe of the remotes' refspecs; `LsRemote`
(`ls_remote`) and `Remote` (`remote`'s names and URLs)."""

from collections.abc import Hashable, Iterable, Sequence
from typing import TYPE_CHECKING, Self, cast, override

from git_client.plan import cost as plan_cost
from git_client.plan.history import run_isolated
from git_client.plan.nodes import Effect, Node, lift
from git_client.plan.pushing import RemoteRefspecs
from git_client.plan.resources import (
    ADDED_OBJECTS,
    CONFIG,
    Added,
    FetchedRefs,
    LocalRef,
    RefPattern,
    RemoteRepository,
    Resource,
)
from git_client.remotes import FetchRefspec, RemoteRefs, RemoteUrls, fetch, ls_remote, remote

if TYPE_CHECKING:
    from git_client.plan.running import Plan

_TAGS = RefPattern("refs/tags/")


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


class Fetch(Effect[None]):
    """Fetch from `remote` (a remote's name, a URL, a path, or a group), as `fetch` does: its
    configured refspecs, or each of `refspecs`; `prune`, `tags` and `write_fetch_head` as
    `fetch` takes them, but `write_fetch_head` False by default (below).

    A round's fetches with no refspecs and the same options are one `fetch` of all their
    remotes (`--multiple`, which fetches them one after another, in program order); a fetch
    with refspecs is one of its own (git takes refspecs for one remote only). Where the
    group's git fails (a rejected ref, a remote it can't reach), each member fetches again
    alone (see run_isolated: fetching again only brings what's left), so only the remote that
    fails fails, with its own error (a FetchRejectedError, with its own report), at the cost
    of a git each, only on failure. Its result is None: git's report names the local refs it
    wrote, not the remote they came from, so a batched fetch's can't be told apart without
    porting git's refspec matching (the tags it follows least of all); a tool reads what a
    fetch left with the reads (RevParse, ForEachRef).

    It reads the config (and HEAD), what the remote has (RemoteRepository, which a push to
    any remote writes), and the refs it writes; it writes the refs its configured refspecs map
    the remote's to (FetchedRefs: known once its probe, FetchRefspecs, has read every remote's
    refspecs, so fetches of two remotes known apart may share a git), each refspec's
    destination, the objects it brings (ADDED_OBJECTS: additions commute), the tags it follows
    or fetches (an Added of refs/tags/, unless `tags` is False; with `prune` and `tags` True
    it prunes tags too, so it writes them outright), and with `write_fetch_head`, FETCH_HEAD.
    So by default a plan's fetch leaves FETCH_HEAD as it was: fetched together, git would
    leave every remote's entries there, where one after another leave the last's; fetches
    that write it run one at a time.

    The plan assumes two remotes it fetches from have no tag of one name at different objects,
    and that `fetch.pruneTags` and `remote.<name>.pruneTags` are off: either makes the tags a
    fetch leaves depend on which fetch runs first, which the plan doesn't model. It runs the
    reference-transaction hook, and commutes with other fetches (`commute_class`)."""

    runs_hooks = True
    commute_class = "fetch"

    def __init__(
        self,
        remote: str | Node[str],
        refspecs: Iterable[FetchRefspec] = (),
        *,
        prune: bool = False,
        tags: bool | None = None,
        write_fetch_head: bool = False,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(after)
        self.remote = lift(remote)
        self.refspecs = tuple(refspecs)
        self.prune = prune
        self.tags = tags
        self.write_fetch_head = write_fetch_head
        self.probe = FetchRefspecs()

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.remote,)

    @override
    def probes(self) -> Iterable[Node[object]]:
        return (self.probe,)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        if self.refspecs:
            return id(self)
        return self.prune, self.tags, self.write_fetch_head

    def _fetched(self, plan: Plan) -> FetchedRefs:
        # A probe of an earlier run read the config before what the caller did since.
        source = None if plan.ran_before(self.probe) else self.probe
        return FetchedRefs(self.remote.get(), source)

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        # The refs it writes too: git reads them, to tell a fast-forward and to report.
        destinations = [_destination(r.destination) for r in self.refspecs if r.destination]
        return [*_remote_reads(self.remote.get()), self._fetched(plan), *destinations]

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        found: list[Resource] = [self._fetched(plan), ADDED_OBJECTS]
        found += (_destination(r.destination) for r in self.refspecs if r.destination)
        if self.prune and self.tags is True:
            found.append(_TAGS)
        elif self.tags is not False:
            found.append(Added(_TAGS))
        if self.write_fetch_head:
            found.append(LocalRef("FETCH_HEAD"))
        return found

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        def check(node: Self) -> None:
            if not node.remote.get():
                raise ValueError("an empty remote: git would fetch the default remote")

        def run(group: Sequence[Self]) -> list[None]:
            first = group[0]
            fetch(
                plan.git,
                list(dict.fromkeys(node.remote.get() for node in group)),
                first.refspecs,
                prune=first.prune,
                tags=first.tags,
                write_fetch_head=first.write_fetch_head,
            )
            return [None] * len(group)

        run_isolated(nodes, plan, check, run)

    @override
    def __repr__(self) -> str:
        return f"Fetch({self.remote!r})"


class FetchRefspecs(RemoteRefspecs):
    """A Fetch's probe (see Node.probes): every configured remote's fetch refspecs, read as
    a Push's probe reads them (RemoteRefspecs), as where a fetch from each writes
    (FetchedRefs), so fetches from two remotes may share a git. The probes of a round are one
    read, and that only where it may pay: where the fetches left would run in more gits not
    known apart (each alone, as each may write any ref) than known apart (one for each set of
    options, but one more for each fetch of a remote that one with those options fetches
    already), by more than the read weighs. Else, or if the read fails, its result is None."""

    # With Plan(safe_hooks=False), it commutes with fetches as they do among themselves.
    commute_class = Fetch.commute_class

    @override
    @classmethod
    def _pays(cls, plan: Plan) -> bool:
        if not plan.reorder:
            return False  # one node at a time: nothing runs together
        left = [
            node
            for node in plan.order()
            if isinstance(node, Fetch)
            and not node.probe.done
            and not node.done
            and node.error is None
            and node.remote.done
        ]
        groups: dict[Hashable, list[str]] = {}
        for node in left:
            # Fetches with refspecs, or that write FETCH_HEAD, run each alone anyway.
            alone = node.refspecs or node.write_fetch_head
            groups.setdefault(id(node) if alone else node.batch_key(plan), []).append(
                node.remote.get()
            )
        known = sum(max(fetched.count(r) for r in fetched) for fetched in groups.values())
        return (len(left) - known) * plan_cost.process_start() > cls._read_cost(plan)

    @override
    def __repr__(self) -> str:
        return "FetchRefspecs()"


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

    @override
    def __repr__(self) -> str:
        return f"Remote({', '.join(repr(name) for name in self.names)})"
