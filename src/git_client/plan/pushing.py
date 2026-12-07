"""The node that pushes a ref (a branch, any revision to any ref, or a delete), many to one
remote in one push, and its probe of the remotes' tracking refs."""

from collections.abc import Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Self, cast, override

from git_client.batch import config_list
from git_client.client import OBJECT_ID, Backend
from git_client.errors import PushRejectedError
from git_client.plan import cost as plan_cost
from git_client.plan.arguments import run_argument_batches
from git_client.plan.config import CONFIG_FILES
from git_client.plan.nodes import (
    Effect,
    Node,
    PlanError,
    Value,
    lift,
    resolved,
    says_something,
    shown,
)
from git_client.plan.refs import ref_reads, rev_reads
from git_client.plan.resources import (
    CONFIG,
    CONFIG_BESIDES_BRANCHES,
    Access,
    BranchConfig,
    LocalRef,
    Refspecs,
    RemoteRef,
    Resource,
    TrackingRef,
)
from git_client.pushing import PushDestination, PushResult, PushUpdate, push
from git_client.revisions import CurrentBranch, Rev, revision_arg

if TYPE_CHECKING:
    from git_client.plan.running import Plan


class ConflictingPushes(PlanError):
    """Two pushes of one ref of one remote that differ (in their source, force or lease, or
    `atomic`, `set_upstream` or `no_verify`), with nothing between them that could change what
    they push: which to make is the plan's author's to say. `first` and `second` are the
    pushes, in program order."""

    def __init__(self, first: Push, second: Push) -> None:
        super().__init__(f"{first!r} and {second!r} push one ref otherwise")
        self.first = first
        self.second = second


@dataclass(frozen=True)
class PushReport:
    """Where a Push left its ref (`pushed`), and what git reported of it: `destinations`,
    each push URL git began a report for, as
    `PushResult.destinations` has it but with this push's ref alone (none where git didn't
    report it), so which URLs took it, and which didn't; and `result`, the whole report of
    the git push it ran in, every push of its group at every URL (a repeat's, the push it
    repeats: see Push), also where git rejected another of them (`returncode` not 0)."""

    destinations: tuple[PushDestination, ...]
    result: PushResult

    @property
    def pushed(self) -> str | None:
        """The remote's ref this push left holding what it sent, as git named it, or None
        where the push deleted it: the state it reached, as `PushResult.pushed` and `deleted`
        give it (and None too where no destination said, which a Push that answers at all has
        been reported by: see Push). Two pushes of one ref say the same thing, so the node
        that runs and the one whose push it was give one answer (see docs/plan.md)."""
        ours = {ref.target for destination in self.destinations for ref in destination.refs}
        for target in self.result.pushed:
            if target in ours:
                return target
        return None


class Push(Effect[PushReport]):
    """Make `update` at `remote` (a name or URL), as `push` makes a PushUpdate: point its `target`
    at its `source` (any revision, an id too), or delete it (`source` None), forced or leased as
    it says. A str is a branch, pushed to the same branch of the remote (`refs/heads/<branch>`
    both), and `CurrentBranch()` the branch checked out where it's given (see plan.head),
    forced if `force` says so, or only if the remote's branch is at `lease`; a PushUpdate
    carries its own, and `force` True or a `lease` given with one, or a target that isn't a
    full ref name (`refs/...`, which git would guess from the source), raises ValueError (once
    known, where a node gives it). Its result is a PushReport: what git reported of the
    update's target at each of the remote's push URLs, and the whole push's report.

    `set_upstream` sets the upstream of the local branch it pushes (to a branch: see `push`),
    and `no_verify` skips the pre-push hook. Its output is captured, but with `inherit_output`:
    git's stderr and input are then the tool's as it pushes, as `push` gives them (its
    progress, the remote's messages, the pre-push hook's stderr, and a prompt, a hook's on the
    terminal too), its stdout still captured for the report (so the terminal shows no ref
    lines: see `push`); and it runs as Node.inherit_output says: a git push of its own, never
    one with other pushes, so what the terminal shows, and the pre-push hook's run (with its
    ref alone on its stdin), are its alone, as pushing it alone would give them.

    The pushes to one remote that run at once, with the same `atomic`, `set_upstream` and
    `no_verify` (which git applies to every ref of a push), are one `push` with an update each,
    whose pre-push hook runs once for them all: atomic, all or nothing (which pushes run at once
    is the plan's choice, so an atomic push is outside its sequential semantics); else each
    branch succeeds or fails alone: one git rejected (`PushRejectedError`, from the report on
    it) fails, with that error, and so does one a destination didn't finish reporting, or didn't
    report pushed; the others are done. Any other failure of git's (e.g. a remote it can't
    reach, or the pre-push hook refusing) fails the whole invocation. A non-atomic group
    that exceeds the launch budget runs in smaller groups. Each invocation runs its
    hooks and reports its own results.

    It reads the config but the branches' sections (which a push of refspecs to a remote it's
    given doesn't read), HEAD, and what its source names (as `rev_reads` says, but a full ref
    name, which is that ref: see docs/plan.md, Assumptions); and writes the remote's target and
    its remote-tracking ref (which a delete deletes), or with remote "." the local ref, and
    with `set_upstream` the source's branch's section of the config (`upstream_writes`). Pushes don't conflict with each other
    (see TrackingRef), but for two of one ref of any remotes. Two of one ref of one remote with
    nothing between them that may change what they push are one: the second is settled with the
    first's outcome if they're alike, and fails with ConflictingPushes if they differ (raised
    before anything runs where `check` can tell).

    It declares what git itself reads and writes for it, not what it may run or push besides:
    the pre-push hook (any program), and the tags `push.followTags` and the submodules
    `push.recurseSubmodules` push. A plan assumes those touch nothing its other nodes read or
    write.
    """

    # pre-push, and reference-transaction as it updates the remote-tracking ref.
    runs_hooks = True
    commute_class = "push"
    irreversible = True

    def __init__(
        self,
        remote: str | Node[str],
        update: str | CurrentBranch | PushUpdate | Node[str] | Node[PushUpdate],
        *,
        force: bool | Node[bool] = False,
        lease: str | None | Node[str | None] = None,
        atomic: bool = False,
        set_upstream: bool = False,
        no_verify: bool = False,
        inherit_output: bool = False,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(after)
        self.inherit_output = inherit_output
        if isinstance(update, PushUpdate):
            _check_update(update, force, lease)
        self.remote = lift(remote)
        # CurrentBranch() is read where it's given (see plan.head), as the branch's bare name.
        self.update = cast("Node[str | PushUpdate]", lift(update, short_branch=True))
        self.force = lift(force)
        self.lease = lift(lease)
        self.atomic = atomic
        self.set_upstream = set_upstream
        self.no_verify = no_verify
        self.refspecs = RemoteRefspecs()

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.remote, self.update, self.force, self.lease)

    @override
    def probes(self) -> Iterable[Node[object]]:
        return (self.refspecs,)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return self.process_key()

    def process_key(self) -> tuple[str, bool, bool, bool]:
        """What one git push takes for every update: the remote and the switches."""
        return self.remote.get(), self.atomic, self.set_upstream, self.no_verify

    @override
    def reads(self, plan: Plan) -> Iterable[Resource] | None:
        # The remote's config (and HEAD: config depends on its branch, through includeIf
        # "onbranch:"), and what the source names.
        found: set[Resource] = {CONFIG_BESIDES_BRANCHES, LocalRef("HEAD")}
        if (source := self._update().source) is not None:
            if (named := _source_reads(source)) is None:
                return None
            found |= named
        return found

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        # A probe of an earlier run read the config before what the caller did since.
        source = None if plan.ran_before(self.refspecs) else self.refspecs
        update = self._update()
        found = {
            RemoteRef(self.remote.get(), update.target),
            TrackingRef(self.remote.get(), update.target, source),
        }
        if self.set_upstream:
            found |= upstream_writes(update)
        if self.remote.get() == ".":  # this repository: the target is a local ref
            found |= ref_reads(update.target)
        return found

    @override
    def check(self, plan: Plan, before: Sequence[Node[object]]) -> None:
        found = self._repeats(plan, before, preflight=True)
        if found is not None and found._parameters() != self._parameters():
            raise ConflictingPushes(found, self)

    @override
    def settle(self, plan: Plan, before: Sequence[Node[object]]) -> bool:
        found = self._repeats(plan, before)
        if found is None:
            return False
        if found._parameters() != self._parameters():
            plan.fail(self, ConflictingPushes(found, self))
        else:
            plan.copy_outcome(self, found)
        return True

    def _repeats(
        self, plan: Plan, before: Sequence[Node[object]], *, preflight: bool = False
    ) -> Push | None:
        """The nearest earlier Push of this ref of this remote in this run, if nothing
        between them may have changed what they push, where, or what git leaves in this
        push's remote-tracking ref (it sets it even when the remote is up to date): no node
        that may conflict with this one (one that writes what its source names, the remote's
        ref, a ref the tracking ref may be, or config such as the remote's URL, or whose
        resources aren't known), nor one done before this run. It judges as if no remote's
        tracking refs were known, so its answer doesn't depend on whether the plan read them;
        and leaves out another push's tracking-ref write: a refspec maps a remote's ref to a
        tracking ref by name, so one it shares with this push's is of a push of the same ref,
        whose write of the remote's ref still counts."""
        here = (self.remote.get(), self._update().target)
        for earlier in reversed(before):
            if not isinstance(earlier, Value) and plan.client_for(earlier) is not plan.git:
                return None
            if plan.ran_before(earlier):
                # What the caller did since, the plan can't see: so a retried push isn't
                # settled from an earlier run's, but runs again (up to date, if nothing moved).
                return None
            if (
                isinstance(earlier, Push)
                and plan.access(earlier) is not None
                and (earlier.remote.get(), earlier._update().target) == here
            ):
                # Preflight must wait for the outcome of a push that could handle a
                # failure. Once accepted, its error cannot settle a replacement push.
                if plan.handled_failure(earlier) or (
                    preflight and not earlier.done and plan.has_failure_handler(earlier)
                ):
                    return None
                return earlier
            if self._may_change(plan, earlier):
                return None
        return None

    def _may_change(self, plan: Plan, earlier: Node[object]) -> bool:
        """Whether `earlier` may change what this push does: Plan.conflicts, as if no
        remote's tracking refs were known, and without another push's tracking-ref write."""
        mine, theirs = plan.access(self), plan.access(earlier)
        if mine is None or theirs is None:
            return True
        if earlier.adds is not None and earlier.added is None and not earlier.done:
            return True  # a Map that hasn't run: what it adds may (see Node.adds)
        if not plan.safe_hooks and type(earlier).commute_class != Push.commute_class:
            return True  # its hooks, or this push's, may change anything
        mine = _as_unknown_tracking(mine, drop=False)
        theirs = _as_unknown_tracking(theirs, drop=isinstance(earlier, Push))
        return mine.conflicts(theirs)

    def _parameters(self) -> tuple[object, ...]:
        """What the push makes: its remote, switches and update."""
        return *self.process_key(), self._update()

    def _update(self) -> PushUpdate:
        """The update, once the inputs are known: a branch's as a PushUpdate."""
        update, force, lease = self.update.get(), self.force.get(), self.lease.get()
        if isinstance(update, PushUpdate):
            _check_update(update, force, lease)
            return update
        ref = f"refs/heads/{update}"
        return PushUpdate(ref, ref, force=force, lease=lease)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        if nodes[0].atomic:
            cls._push_group(nodes, plan)
        else:
            run_argument_batches(nodes, plan, lambda group: cls._push_group(group, plan))

    @classmethod
    def _push_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        updates = dict.fromkeys(node._update() for node in nodes)
        try:
            remote, atomic, set_upstream, no_verify = nodes[0].process_key()
            result = push(
                plan.git,
                remote,
                updates,
                atomic=atomic,
                set_upstream=set_upstream,
                no_verify=no_verify,
                inherit_output=nodes[0].inherit_output,
            )
        except PushRejectedError as rejected:
            result = rejected.result
            for node in nodes:
                target = node._update().target
                if pushed(result, target):
                    plan.set_result(node, _report(result, target))
                else:
                    plan.fail(node, rejected)
            return
        for node in nodes:
            plan.set_result(node, _report(result, node._update().target))

    @override
    def describe(self) -> str:
        update = resolved(self.update)
        if isinstance(update, PushUpdate):
            source = "" if update.source is None else revision_arg(update.source)
            found = ["Push", f"{source}:{update.target}", "to", shown(self.remote)]
            if update.force:
                found.append("--force")
            if update.lease is not None:
                found.append(f"--force-with-lease={update.lease}")
        else:
            found = ["Push", shown(self.update), "to", shown(self.remote)]
            if says_something(self.force):
                found.append("--force" if self.force.done else f"--force={shown(self.force)}")
            if says_something(self.lease):
                found.append(f"--force-with-lease={shown(self.lease)}")
        return " ".join([*found, *_switches(self)])

    @override
    @classmethod
    def describe_group(cls, nodes: Sequence[Self], plan: Plan) -> str:
        return " ".join(["git push", shown(nodes[0].remote), *_switches(nodes[0])])

    @override
    def __repr__(self) -> str:
        return f"Push({self.remote!r}, {self.update!r})"


def _switches(node: Push) -> list[str]:
    """The node's switches that say something, as git's options."""
    switches = {
        "--atomic": node.atomic,
        "--set-upstream": node.set_upstream,
        "--no-verify": node.no_verify,
    }
    return [switch for switch, on in switches.items() if on]


def upstream_writes(update: PushUpdate) -> frozenset[Resource]:
    """The config `--set-upstream` may write for `update`: the section of the local branch its
    source names, which git sets where it pushed a branch to a branch (`set_upstreams` in
    git's transport.c). git follows a symbolic ref (HEAD) to its branch, so a source that
    may be one writes CONFIG (any branch's); a short name may be the branch of that name, or
    after `heads/`, the branch it names (`refs/heads/<name>`, as gitrevisions finds it); an
    id, another full ref name, or a delete, none. Any other revision (e.g. `c~1`, `@{u}`)
    writes CONFIG, a bound: git doesn't take one for a branch, but the plan doesn't follow
    how it reads one."""
    source = update.source
    if source is None or not update.target.startswith("refs/heads/"):
        return frozenset()
    if not isinstance(source, str) or source == "HEAD" or source.endswith("/HEAD"):
        return frozenset({CONFIG})
    if OBJECT_ID.fullmatch(source) or (
        source.startswith("refs/") and not source.startswith("refs/heads/")
    ):
        return frozenset()
    if source.startswith("refs/heads/"):
        return frozenset({BranchConfig(source.removeprefix("refs/heads/"))})
    names = {source, source.removeprefix("heads/")}
    return frozenset(BranchConfig(name) for name in names)


def _source_reads(source: Rev) -> frozenset[Resource] | None:
    """What a push of `source` reads: what `rev_reads` says, but for a full ref name
    ("refs/heads/a"), that ref alone. git matches a refspec's source among the local refs
    (`match_explicit_lhs` in remote.c), where `refs/<name>` ("refs/refs/heads/a") is a strong
    match too: git refuses the push if both exist, and pushes that one if only it does. A
    plan assumes no tool makes such a ref (see docs/plan.md, Assumptions): declared, a
    branch's push would conflict with every other push's unknown tracking ref."""
    if isinstance(source, str) and source.startswith("refs/"):
        return ref_reads(source)
    return rev_reads(source)


def _check_update(update: PushUpdate, force: object, lease: object) -> None:
    """Raise ValueError for a PushUpdate whose target isn't a full ref name (git would guess
    its full name from the source's, `guess_ref` in remote.c, which the plan can't declare:
    "x" may be refs/heads/x), or given with `force` True or a `lease` (a node's value, once it
    has one: till then, nothing), as it carries its own."""
    if not update.target.startswith("refs/"):
        raise ValueError(f"a plan's push names its target in full (refs/...): {update.target!r}")
    force, lease = resolved(force), resolved(lease)
    if (force is not False and not isinstance(force, Node)) or (
        lease is not None and not isinstance(lease, Node)
    ):
        raise ValueError("a PushUpdate carries its own force and lease: give them there")


def _report(result: PushResult, target: str) -> PushReport:
    """What git reported of `target` at each destination, and the whole report."""
    return PushReport(
        tuple(
            replace(d, refs=tuple(ref for ref in d.refs if ref.target == target))
            for d in result.destinations
        ),
        result,
    )


def pushed(result: PushResult, target: str) -> bool:
    """Whether the push left `target` as a node of it asked: at the remote holding what it
    sent, or gone where the node deletes it. That is the state the push reached, which every
    destination it reported has to agree on (`PushResult.pushed` and `deleted`)."""
    return target in result.pushed or target in result.deleted


def _as_unknown_tracking(access: Access, *, drop: bool) -> Access:
    """`access` with the TrackingRefs it writes as if their prefixes weren't known, or
    without them if `drop`."""
    writes = (
        r if not isinstance(r, TrackingRef) else None if drop else replace(r, source=None)
        for r in access.writes
    )
    return Access(access.reads, frozenset(r for r in writes if r is not None))


class RemoteRefspecs(Node[Refspecs]):
    """A Push's probe (see Node.probes): every configured remote's fetch refspecs, read with
    `config_list` (in-process under the client's Backend.SMART, one git under Backend.GIT),
    as where a push to each updates remote-tracking refs (tracking_prefixes), so pushes to
    two remotes may run together. The probes of a round are one read, and that only where it
    may pay: where the pushes left, in program order, would run in more groups than they
    have remotes, by more than the read weighs (see plan.cost), and the plan reorders. Else,
    or if the read fails (the push says why, as it reads the config too), its result is None:
    the pushes' tracking refs stay unknown, which costs only order."""

    reported = False
    # With Plan(safe_hooks=False), it commutes with pushes as they do among themselves: a
    # pre-push hook that changes a remote's refspecs isn't modelled, as a batched push's
    # hooks aren't.
    commute_class = Push.commute_class

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        # The remotes' sections (a push's set_upstream writes a branch's, which doesn't make
        # it wait); config depends on HEAD's branch, through includeIf "onbranch:".
        return CONFIG_BESIDES_BRANCHES, LocalRef("HEAD")

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return None

    @override
    @classmethod
    def starts_process(cls, plan: Plan) -> bool:
        return plan.git.backend is Backend.GIT

    @override
    @classmethod
    def group_cost(cls, nodes: Sequence[Node[object]], plan: Plan) -> float:
        read = cls._read_cost(plan) if cls._pays(plan) else 0
        return read + plan_cost.node_base_cost * len(nodes)

    @classmethod
    def _read_cost(cls, plan: Plan) -> float:
        if cls.starts_process(plan):
            return plan_cost.process_start()
        return plan_cost.disk_io() * CONFIG_FILES

    @classmethod
    def _pays(cls, plan: Plan) -> bool:
        """Whether reading the refspecs may save more than it weighs: whether the pushes
        left whose probes haven't run, grouped by batch key, would run in more groups in
        program order (one each run of a key) than known apart (one each key), by more
        process starts than the read weighs. A heuristic: it counts every such push, a push
        by URL too (whose tracking refs stay unknown), and no node between them."""
        if not plan.optimize:
            return False  # one node at a time: nothing runs together
        return plan.kept((RemoteRefspecs, "pays", id(plan.git)), lambda: cls._pays_now(plan))

    @classmethod
    def _pays_now(cls, plan: Plan) -> bool:
        """_pays, asked now (it reads every node of the plan)."""
        keys = [
            # One whose git takes the terminal is a group of its own (Node.inherit_output).
            id(node) if node.inherit_output else node.process_key()
            for node in plan.order()
            if isinstance(node, Push)
            and plan.client_for(node) is plan.git
            and not node.refspecs.done
            and not node.done
            and node.error is None
            and node.remote.done
        ]
        runs = sum(1 for i, key in enumerate(keys) if i == 0 or key != keys[i - 1])
        return (runs - len(set(keys))) * plan_cost.process_start() > cls._read_cost(plan)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        found: Refspecs = None
        if cls._pays(plan):
            try:
                found = tracking_prefixes(config_list(plan.git))
            # An optional read: whatever it raises, the push it's for reads the config too.
            except Exception:  # noqa: BLE001
                found = None
        for node in nodes:
            plan.set_result(node, found)

    @override
    def __repr__(self) -> str:
        return "RemoteRefspecs()"


def tracking_prefixes(entries: Mapping[str, list[str | None]]) -> dict[str, frozenset[str]]:
    """Where a push to each configured remote, by its name, updates remote-tracking refs
    (TrackingRef's prefixes), from config_list's entries: the literal start (before any `*`)
    of each of its fetch refspecs' destinations (remote.<name>.fetch, all of them), but
    negative ones (`^`), which fetch nothing. A bound for the plan's ordering, not git's
    refspec matching. A push by a URL isn't here: git updates the tracking refs of the
    remotes whose URL it matches after rewriting both (insteadOf), which the plan doesn't
    reimplement."""
    found: dict[str, set[str]] = {}
    for key, values in entries.items():
        section, _, rest = key.partition(".")
        name, _, variable = rest.rpartition(".")
        if section != "remote" or not name:
            continue
        prefixes = found.setdefault(name, set())
        if variable != "fetch":
            continue
        for value in values:
            source, colon, destination = (value or "").removeprefix("+").partition(":")
            if colon and destination and not source.startswith("^"):
                prefixes.add(destination.split("*", 1)[0])
    return {name: frozenset(prefixes) for name, prefixes in found.items()}
