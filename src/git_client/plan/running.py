"""The plan: its nodes in program order, run in rounds."""

import graphlib
import itertools
import logging
import warnings
from collections.abc import Generator, Hashable, Mapping
from dataclasses import dataclass, replace

from git_client.client import Arg, Git, Started, stop_together
from git_client.plan import cost as plan_cost
from git_client.plan.config import ConfigValue, TrackingRefs
from git_client.plan.nodes import (
    Effect,
    ExecutionException,
    Node,
    PlanError,
    PlanState,
    set_outcome,
)
from git_client.plan.resources import (
    CONFIG,
    Access,
    LocalRef,
    TrackingRef,
    overlap,
    tracking_prefixes,
)

_log = logging.getLogger(__name__)


class PlanCostWarning(RuntimeWarning):
    """A plan optimized to a higher cost than running its nodes in program order: a bug."""


@dataclass(frozen=True)
class CostReport:
    """What a plan weighs (see plan.cost): its nodes each alone in program order
    (`initial`), and as it ran them, or as it would where they haven't run (`optimized`);
    and the reads it made only to find out whether an optimization applied (`probes`: the
    remotes' tracking refs), which may not pay off, and so are kept apart. `suspicious`
    flags a plan worth a human's look: a large one (a process start at least) with nodes
    that could share a group, optimized to little less (more than 9/10ths). In
    nanoseconds (see plan.cost)."""

    initial: float
    optimized: float
    probes: float
    batchable: bool

    @property
    def ratio(self) -> float:
        """optimized / initial (1 for a plan that weighs nothing)."""
        return self.optimized / self.initial if self.initial else 1.0

    @property
    def saved(self) -> float:
        """initial - optimized."""
        return self.initial - self.optimized

    @property
    def suspicious(self) -> bool:
        """See the class."""
        large = self.initial >= plan_cost.process_start()
        return self.batchable and large and self.ratio > 0.9


class Plan:
    """Nodes to run with `git`, as if one at a time in program order (see `order`), in as
    few processes as git's batch forms allow. `atomic_pushes` is what a Push's
    `atomic=None` means.

    With `reorder` (the default), a node runs earlier than program order says where that
    can't change a result: once its inputs are done, if no node before it that hasn't run
    may conflict with it (writes what it reads or writes, or reads what it writes). A node
    whose resources aren't known (it declares none, or its inputs haven't run) may conflict
    with anything. Each round runs every node that may run, but for those that write, while
    a read may run: so reads run as early as they can, and then the writes that are left
    wait for nothing but each other, and share groups. A round's nodes don't conflict, so
    its groups run at once: the plan starts every group's git process, then waits for each
    in turn, in the calling thread (work in-process just runs). Without `reorder`, nodes
    run one at a time, in program order. In both, a node may settle its outcome from what
    came before it without running (Node.settle: a repeated Push), and say before anything
    runs that the plan is wrong (Node.check: ConflictingPushes).

    With failures, batching changes which nodes fail: a group fails as a whole (a batched
    push git refuses whole, a typed config read with one value git can't type), where
    running its nodes one at a time would fail only some. So results equal program
    order's only for plans that succeed. The first failure halts the plan (see execute).

    Finding the order that runs the fewest git processes is a combinatorial optimization
    (NP-hard in general): the plan's rounds are a greedy heuristic, which gets the large
    wins (reads hoisted into one batch, a remote's pushes in one), not the minimum. Each
    round checks each node left against the ones left before it, up to the first conflict,
    so a round costs O(n²) for n nodes, and a plan O(n³) at worst over its rounds (a chain
    of nodes each conflicting only with the one before it): fine for the tens of nodes a
    tool's plan has; past about 80 nodes in that shape, the checks may cost more than the
    processes (see docs/plan.md, Complexity).

    With `safe_hooks` (the default), hooks are taken to be well behaved: a node declares
    what git itself touches, and a hook its operation runs may change the worktree or index
    or fail it (a formatter in pre-commit, tests in pre-push), but makes no surprise commit
    and touches no unrelated ref or config; a batched command runs each hook as the commands
    one by one would. A tool that wants hooks out of the way passes `no_verify` to the
    operations that take it. Without, every node whose operation can run a hook
    (Node.runs_hooks) is a barrier, conflicting with every node but those of its own
    commute class: pushes still batch and commute among themselves.

    Every process starts through `git` (its `popen`, see Started), so its timeout,
    `stopping` and process groups apply as to any of its commands; its `performance`
    recorder times them. On Ctrl-C, execute() stops every git process the round started,
    together (as an interrupted command is stopped: see ReadOnlyGit), then raises
    KeyboardInterrupt. Processes that run at once (pushes to two remotes, say) may each ask
    for credentials on the terminal, their prompts mixed: give a tool's plan a credential
    helper, or GIT_TERMINAL_PROMPT=0 in the client's `env`.
    """

    def __init__(
        self,
        git: Git,
        *,
        atomic_pushes: bool = False,
        reorder: bool = True,
        safe_hooks: bool = True,
    ) -> None:
        self.git = git
        self.atomic_pushes = atomic_pushes
        self.reorder = reorder
        self.safe_hooks = safe_hooks
        self._tracking: dict[str, frozenset[str]] | None = None
        self._probing = True
        self._wants_tracking = False
        self._cost = 0.0
        self._done_before: set[Node[object]] = set()
        self._interrupted: set[Node[object]] = set()  # by the last run's Ctrl-C
        self._giving: set[Node[object]] = set()  # the nodes it's running, or settling, now
        self._probes = 0.0
        self._failed = False  # since a retry runs again what failed, costs add up
        self._started: list[Started] = []
        self._ops: list[Node[object]] = []
        self._access: dict[Node[object], Access | None] = {}
        self._key: dict[Node[object], Hashable] = {}
        self._order: list[Node[object]] = []
        self._position: dict[Node[object], int] = {}

    @property
    def ops(self) -> tuple[Node[object], ...]:
        """The ops added, in order."""
        return tuple(self._ops)

    def add[N: Node[object]](self, op: N) -> N:
        """Add `op` (and so what it reads) to the plan, after what's there, and give it
        back."""
        self._ops.append(op)
        return op

    def sequence[N: Effect[object]](self, *ops: N) -> tuple[N, ...]:
        """Add `ops`, each to run after the one before it (added to its `after`, so to the
        node's own: in any other plan it's in too): never in the same group, nor at the same
        time."""
        for before, op in itertools.pairwise(ops):
            op.after.append(before)
        for op in ops:
            self.add(op)
        return ops

    def order(self) -> list[Node[object]]:
        """Every node the ops reach, once each, in program order: the ops in the order they
        were added, each after the nodes it reads (`inputs`, in their order) that aren't
        before it already. Raises graphlib.CycleError if nodes read each other."""
        order: list[Node[object]] = []
        placed: set[Node[object]] = set()
        for op in self._ops:
            if op in placed:
                continue
            stack = [(op, iter(op.inputs()))]
            reading = {op}  # the nodes on the stack
            while stack:
                node, inputs = stack[-1]
                input = next((input for input in inputs if input not in placed), None)
                if input is None:
                    stack.pop()
                    reading.discard(node)
                    placed.add(node)
                    order.append(node)
                elif input in reading:
                    raise graphlib.CycleError("nodes read each other", [*reading, input])
                else:
                    stack.append((input, iter(input.inputs())))
                    reading.add(input)
        return order

    def execute(self) -> None:
        """Run every node not done yet, in program order among themselves (see Plan). Raises
        graphlib.CycleError, running nothing, if nodes read each other.

        The first failure halts the plan: the processes the round started before it are
        collected, nothing more starts (not even the round's later groups), and
        ExecutionException says where the plan stands (`state`: what ran, failed and didn't
        run; see `state()`).

        Run again, it resumes: it runs what failed and what didn't run, and nodes added
        since; what succeeded isn't repeated, and a failed group only its members its run
        didn't report done (a push's branches git pushed are done). That isn't program
        order: what's left runs after everything the earlier run did, so a push that failed
        before a later change of its remote's URL, which succeeded, goes to the new URL. It
        assumes nobody else writes meanwhile (the caller holds a lock). A node done earlier
        still counts where it is in program order for what it wrote (see `access`)."""
        order = self.order()
        self._position = {node: index for index, node in enumerate(order)}
        self._order = order
        left = [node for node in order if not node.done]
        # What ran in earlier runs (not a Value, done from the start).
        self._interrupted.clear()
        self._done_before = {node for node in order if node.done and type(node).reported}
        for node in left:
            set_outcome(node, done=False)
        for node in left:  # asked again, once their inputs are done: they may change
            self._access.pop(node, None)
            self._key.pop(node, None)
        self._check(left)
        groups_of: dict[Node[object], list[Node[object]]] = {}
        self._tracking = None
        self._probing = True  # until a read of the remotes' refspecs fails
        while left:
            groups = self._round(left)
            for group in groups:
                groups_of.update((node, group) for node in group)
            before = self._tracking
            self._run(groups)
            if any(self.conflicts_with_config(node) for group in groups for node in group):
                self._tracking = None  # config may have changed: read again if it matters
            if any(type(group[0]) is TrackingRefs and group[0].error for group in groups):
                self._probing = False  # it failed: the pushes stay apart, as if unknown
            learned = self._tracking is not None and before is None
            if self._tracking != before:
                for node in left:  # to declare what they write as it's known now
                    self._access.pop(node, None)
                    self._key.pop(node, None)
            if any(node.error is not None for node in left):
                break  # the first failure halts the plan
            still = [node for node in left if not node.done and node.error is None]
            # Each round finishes at least one node: the first left (all before it have
            # finished), or the reads that run before it; or it reads the remotes' tracking
            # refs, once. So this is a bug's, never a plan's.
            probed = any(type(group[0]) is TrackingRefs for group in groups)
            if len(still) == len(left) and not (learned or probed):
                raise PlanError(f"no node of {left!r} could run")
            left = still
        state = self.state()
        self._failed = self._failed or bool(state.failed)
        if self.reorder and not self._failed and state.optimized_cost > state.initial_cost:
            # An optimization that costs more than none is the plan's bug, not the caller's.
            warnings.warn(
                f"the plan optimized to {state.optimized_cost}, more than its initial"
                f" {state.initial_cost}",
                PlanCostWarning,
                stacklevel=2,
            )
        report = self.report()
        if report.suspicious:
            _log.debug("plan cost barely reduced: %s", report)
        if state.failed:
            first = next(iter(state.failed))
            group = groups_of.get(first, [first])
            raise ExecutionException(first, group, state) from state.failed[first]

    def state(self) -> PlanState:
        """Where the plan stands: what ran, failed and didn't run (see PlanState)."""
        order = [node for node in self.order() if type(node).reported]
        left = [node for node in order if not node.done and node.error is None]
        return PlanState(
            ran=tuple(node for node in order if node.done),
            failed={node: node.error for node in order if node.error is not None},
            not_run=tuple(node for node in left if node not in self._interrupted),
            initial_cost=self.initial_cost,
            optimized_cost=self.optimized_cost,
            interrupted=tuple(node for node in left if node in self._interrupted),
        )

    def _round(self, left: list[Node[object]]) -> list[list[Node[object]]]:
        """The groups to run now, of the nodes `left` (in program order): see Plan. Settles
        a node that settle() gives an outcome. A node whose questions raise fails, as may one
        settle() fails: nothing after it in program order is chosen, and the plan halts after
        running what's before it."""
        may_run: list[Node[object]] = []
        before: list[Node[object]] = []  # the nodes left before this one
        self._wants_tracking = False
        for node in left:
            if all(input.done for input in node.inputs()):
                if not self._ask(node):
                    break  # it failed: the first failure halts the plan
                if not any(self._conflict(earlier, node) for earlier in before):
                    self._giving = {node}
                    try:
                        settled = node.settle(self, self._order[: self._position[node]])
                    finally:
                        self._giving = set()
                    if settled:
                        if node.error is not None:
                            break  # settled as failed: likewise
                        self._cost += plan_cost.node_base_cost
                        continue  # given its outcome: finished
                    may_run.append(node)
            before.append(node)
        if not self.reorder:
            may_run = may_run[:1]
        reads = [node for node in may_run if (access := self._access[node]) and not access.writes]
        groups: dict[Hashable, list[Node[object]]] = {}
        for node in reads or may_run:
            groups.setdefault(self._key[node], []).append(node)
        if self._wants_tracking and self.reorder and self._probing and self._tracking_pays(left):
            # Their remotes' tracking refs may decide whether pushes run together: read
            # first, with this round's reads (a ConfigValue's read tells it, or the plan's).
            groups = {key: group for key, group in groups.items() if group[0] in reads}
            if not any(type(group[0]) is ConfigValue for group in groups.values()):
                groups[TrackingRefs] = [TrackingRefs()]
        return list(groups.values())

    def _tracking_pays(self, left: list[Node[object]]) -> bool:
        """Whether reading the remotes' fetch refspecs pays for itself: whether the groups
        of the nodes left that write TrackingRefs not known yet would weigh more in program
        order (a group each run of one batch key) than known apart (a group each key), by
        more than the read. It counts process starts, which dwarf the rest."""
        keys = [
            self._key[node]
            for node in left
            if node in self._key
            and (access := self._access.get(node)) is not None
            and any(isinstance(r, TrackingRef) and r.unknown for r in access.writes)
        ]
        runs = sum(1 for i, key in enumerate(keys) if i == 0 or key != keys[i - 1])
        saving = (runs - len(set(keys))) * plan_cost.process_start()
        return saving > TrackingRefs().weight()

    @property
    def initial_cost(self) -> float:
        """What the plan's nodes weigh run each alone, in program order: no batching,
        hoisting or settling (see plan.cost)."""
        return sum(node.weight() for node in self.order() if type(node).reported)

    @property
    def optimized_cost(self) -> float:
        """What the groups the plan ran weighed (a node settled without running,
        node_base_cost), and what the nodes not run yet would, grouped where their batch
        keys are known now (else each alone): an estimate before execute(), what ran after.
        A retry adds what it runs again. It changes nothing: a node whose batch_key raises
        is counted alone, and fails only when the plan runs."""
        groups: dict[Hashable, list[Node[object]]] = {}
        for node in self.order():
            if not node.done and node.error is None and type(node).reported:
                groups.setdefault(self._peek_key(node), []).append(node)
        return self._cost + sum(type(group[0]).group_cost(group) for group in groups.values())

    def report(self) -> CostReport:
        """The plan's costs (see CostReport)."""
        return CostReport(self.initial_cost, self.optimized_cost, self._probes, self._batchable())

    def _batchable(self) -> bool:
        """Whether two of the plan's nodes could share a group (one class and batch key)."""
        keys = [
            self._key[node]
            for node in self.order()
            if type(node).reported and node in self._key and type(node).starts_process
        ]
        return len(keys) > len(set(keys))

    def _peek_key(self, node: Node[object]) -> Hashable:
        """The node's group key if it's known now (its inputs done, and its batch_key doesn't
        raise), else one of its own; asking, but keeping and failing nothing."""
        if node in self._key:
            return self._key[node]
        if all(input.done for input in node.inputs()):
            try:
                return (type(node), node.batch_key(self))
            # Whatever it raises, it raises again when the plan runs it.
            except Exception:  # noqa: BLE001, S110
                pass
        return id(node)

    def _ask(self, node: Node[object]) -> bool:
        """Ask the node what the plan needs (once its inputs are done), or fail it with what
        it raises: whether it can run."""
        if node in self._key:
            return True
        try:
            key = (type(node), node.batch_key(self))
            reads, writes = node.reads(self), node.writes(self)
        # Whatever it raises is its failure.
        except Exception as error:  # noqa: BLE001
            set_outcome(node, done=False, error=error)
            return False
        self._key[node] = key
        self._access[node] = (
            None if reads is None or writes is None else Access(frozenset(reads), frozenset(writes))
        )
        return True

    def access(self, node: Node[object]) -> Access | None:
        """What a node declared it reads and writes, as it declared it when its inputs were
        done (in this run or an earlier one); None if it declared nothing, or its inputs
        haven't run. A node done in an earlier run is in program order where it is: what
        it wrote may matter to a node after it (see Push's repeat rule)."""
        if node not in self._access and all(input.done for input in node.inputs()):
            self._ask(node)
        return self._access.get(node)

    def _check(self, left: list[Node[object]]) -> None:
        """Ask each node whose inputs are done whether the plan is wrong (Node.check),
        before anything runs."""
        for node in left:
            if all(input.done for input in node.inputs()):
                self._ask(node)
        for node in left:
            if node in self._key:
                node.check(self, self._order[: self._position[node]])

    def conflicts(self, first: Node[object], then: Node[object], *, tracking: bool = True) -> bool:
        """Whether the order of two nodes may matter: as they declared (see `access`), a
        node that declared nothing, or whose inputs haven't run, conflicting with every
        other. Without `safe_hooks`, so does a node that runs hooks (Node.runs_hooks), but
        with one of its own commute class (pushes), as declared. Without `tracking`, as if
        no TrackingRef's prefixes were known (so the answer doesn't depend on whether the
        plan read them), and leaving out those `first` writes if it's of `then`'s class (see
        Push._repeats)."""
        a, b = self.access(first), self.access(then)
        if a is None or b is None:
            return True
        if not tracking:
            a = _as_unknown_tracking(a, drop=type(first) is type(then))
            b = _as_unknown_tracking(b, drop=False)
        kinds = type(first), type(then)
        hooked = not self.safe_hooks and any(kind.runs_hooks for kind in kinds)
        commute = kinds[0].commute_class is not None and len({k.commute_class for k in kinds}) == 1
        return (hooked and not commute) or a.conflicts(b)

    def _conflict(self, earlier: Node[object], node: Node[object]) -> bool:
        conflicts = self.conflicts(earlier, node)
        if conflicts and self._tracking is None and self._unknown_tracking(earlier, node):
            self._wants_tracking = True  # it may be what keeps them apart
        return conflicts

    def _unknown_tracking(self, first: Node[object], then: Node[object]) -> bool:
        """Whether the two conflict only as one writes a TrackingRef whose prefixes aren't
        known, and the other writes one of another remote's, or reads a ref it may be."""
        a, b = self.access(first), self.access(then)
        if a is None or b is None or self.conflicts(first, then, tracking=False):
            return False
        return any(
            isinstance(tracking, TrackingRef)
            and tracking.unknown
            and isinstance(other, TrackingRef | LocalRef)
            and tracking.overlaps(other)
            for mine, theirs in ((a, b), (b, a))
            for tracking in mine.writes
            for other in theirs.reads | theirs.writes
        )

    def set_result(self, node: Node[object], result: object) -> None:
        """Give the node its result (from its class's execute_group, or settle). Raises
        PlanError unless this plan is running the node (or settling it) now, and the node
        has no outcome yet."""
        self._check_giving(node)
        set_outcome(node, done=True, result=result)

    def fail(self, node: Node[object], error: Exception) -> None:
        """Fail the node with `error` (from its class's execute_group, or settle). Raises
        PlanError as set_result does."""
        self._check_giving(node)
        set_outcome(node, done=False, error=error)

    def copy_outcome(self, node: Node[object], other: Node[object]) -> None:
        """Give the node `other`'s outcome, its result or error (from settle). Raises
        PlanError as set_result does."""
        self._check_giving(node)
        result = other.get() if other.done and other.error is None else None
        set_outcome(node, done=other.done, result=result, error=other.error)

    def _check_giving(self, node: Node[object]) -> None:
        if node not in self._giving:
            raise PlanError(f"{node!r} isn't running in this plan")
        if node.done or node.error is not None:
            error = PlanError(f"{node!r} has its outcome already")
            set_outcome(node, done=False, error=error)  # its class's bug: it fails
            raise error

    def ran_before(self, node: Node[object]) -> bool:
        """Whether the node was done before this run (or this run hasn't started): what the
        caller did since, the plan can't see."""
        return node in self._done_before

    def conflicts_with_config(self, node: Node[object]) -> bool:
        """Whether the node may have written config (declared, or declaring nothing)."""
        access = self.access(node)
        return access is None or overlap(access.writes, (CONFIG,))

    def tracking_prefixes(self, remote: str, node: Node[object]) -> frozenset[str] | None:
        """Where `node`'s push to `remote` updates remote-tracking refs (see TrackingRef),
        once the plan has read the remotes' fetch refspecs, since the last config write, if
        no node before it that hasn't run may write config (and so change them), and if
        `remote` is a configured remote's name; else None (a URL's are never known: git
        matches it to remotes' URLs after rewriting them, url.<base>.insteadOf)."""
        if self._tracking is None:
            return None
        before = self._order[: self._position.get(node, 0)]
        if any(not other.done and self._may_write_config(other) for other in before):
            return None
        return self._tracking.get(remote)

    def _may_write_config(self, node: Node[object]) -> bool:
        """Whether the node may write config: so declared, declaring nothing, or not asked
        yet (its inputs haven't run)."""
        access = self._access.get(node)
        return access is None or overlap(access.writes, (CONFIG,))

    def learn_config(self, entries: Mapping[str, list[str | None]]) -> None:
        """Take what the plan wants to know from config's entries (`git config --list`),
        just read by a node, so it needn't read them itself (the remotes' tracking refs)."""
        self._tracking = tracking_prefixes(entries)

    def start(self, *args: Arg) -> Started:
        """Start git with `args` for a node's execute_group, to collect later (Started),
        through the plan's client: on Ctrl-C, the plan stops every process it started this
        way, together."""
        started = Started(self.git, *args, together=True, alongside=self._started)
        self._started.append(started)
        return started

    def _run(self, groups: list[list[Node[object]]]) -> None:
        """Run the groups: start each one's processes, then collect each (see
        Node.execute_group). On an interrupt, stop every process started."""
        for group in groups:
            weight = type(group[0]).group_cost(group)
            if type(group[0]).reported:
                self._cost += weight
            else:  # a read to find out whether an optimization applies
                self._probes += weight
        running: list[tuple[list[Node[object]], Generator[None]]] = []
        started: list[list[Node[object]]] = []  # the groups run, or started
        self._started = []
        try:
            for group in groups:
                if any(node.error is not None for node in (n for g in started for n in g)):
                    break  # the first failure halts the plan: nothing more starts
                started.append(group)
                self._giving.update(group)
                try:
                    steps = type(group[0]).execute_group(group, self)
                    if steps is not None:
                        running.append((group, steps))
                        next(steps, None)
                # Whatever it raises is its members' failure.
                except Exception as error:  # noqa: BLE001
                    _fail_group(group, error)
            for group, steps in running:
                try:
                    for _ in steps:
                        pass
                except Exception as error:  # noqa: BLE001
                    _fail_group(group, error)
        except BaseException:
            self._interrupted.update(node for group in started for node in group)
            try:
                stop_together([process.stopping for process in self._started])
            finally:
                for _, steps in running:
                    steps.close()  # which stops any process left
            raise
        finally:
            self._giving = set()
        for group in started:
            for node in group:
                if not node.done and node.error is None:
                    set_outcome(node, done=False, error=PlanError(f"{node!r} was given no result"))


def _fail_group(group: list[Node[object]], error: Exception) -> None:
    """Fail the group's members left without a result with `error`."""
    for node in group:
        if not node.done:
            set_outcome(node, done=False, error=error)


def _as_unknown_tracking(access: Access, *, drop: bool) -> Access:
    """`access` with the TrackingRefs it writes as if their prefixes weren't known, or
    without them if `drop`."""
    writes = (
        r if not isinstance(r, TrackingRef) else None if drop else replace(r, prefixes=None)
        for r in access.writes
    )
    return Access(access.reads, frozenset(r for r in writes if r is not None))
