"""The plan: its nodes in program order, run in rounds."""

import graphlib
import itertools
import logging
import sys
import threading
import time
import warnings
from collections.abc import Callable, Generator, Hashable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import Thread
from typing import Self, cast, override

from git_client.batch import Ref, config_list, rev_parse
from git_client.branches import symbolic_ref
from git_client.client import Git, check_spread
from git_client.current import head_branch
from git_client.performance import measure_detail, record_plan_phase
from git_client.plan import cost as plan_cost
from git_client.plan.nodes import (
    Effect,
    ExecutionException,
    Map,
    Node,
    PlanError,
    PlanState,
    Value,
    resolved,
    set_outcome,
)
from git_client.plan.porcelain import Switch
from git_client.plan.refs import ForEachRef, RevParse, SymbolicRef
from git_client.plan.resources import CONFIG, Access
from git_client.plan.retrying import RetryPolicy, Wait
from git_client.plan.would_be import Branch, Detached, HeadState, State, WouldBe

_log = logging.getLogger(__name__)


# What stops a run from outside: Ctrl-C, and SIGTERM made an exception as Git's docstring
# says. A node running or settling then is interrupted: what it did is unknown.
_INTERRUPTS = (KeyboardInterrupt, SystemExit)

# Seconds between the plan's stops of its threads' gits, after an interrupt: as short as a
# group that starts another git (not checking Plan.aborting) gets to run it.
_STOP_STEP = 0.05

# Whether a git that reads the config fails while another git writes it: on Windows, where
# the writer's rename of config.lock over the config makes a read at that moment fail
# ("unable to access '.git/config': Permission denied"), as a rename over an open file can't
# be atomic there; elsewhere a rename is, and a read sees the old file or the new.
_WRITING_CONFIG_STOPS_READS = sys.platform == "win32"


class PlanCostWarning(RuntimeWarning):
    """A plan optimized to a higher cost than running its nodes in program order: a bug."""


@dataclass(frozen=True)
class CostReport:
    """What a plan weighs (see plan.cost): its nodes each alone in program order
    (`initial`), and as it ran them, or as it would where they haven't run (`optimized`);
    and the reads it made only to find out whether an optimization applied (`probes`),
    which may not pay off, and so are kept apart. `suspicious` flags a plan worth a human's
    look: a large one (a process start at least) with nodes that could share a group that
    starts a process, optimized to little less (more than 9/10ths). In nanoseconds (see
    plan.cost)."""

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


@dataclass(frozen=True)
class WithGit:
    """Assign a client to a group of nodes without adding a scheduling dependency."""

    git: Git
    nodes: tuple[Node[object] | WithGit, ...]

    def __init__(self, git: Git, nodes: Iterable[Node[object] | WithGit]) -> None:
        object.__setattr__(self, "git", git)
        object.__setattr__(self, "nodes", tuple(nodes))


class Plan:
    """Nodes to run with `git`, as if one at a time in program order (see `order`), in as
    few git processes as git's batch forms allow.

    With `optimize` (the default), a node runs earlier than program order says where that
    can't change a result: once its inputs are done, if no node before it that hasn't run
    may conflict with it (writes what it reads or writes, or reads what it writes). A node
    whose resources aren't known (it declares none, or its inputs haven't run) may conflict
    with anything; one that may add nodes (a Map: Node.adds) and hasn't run, with each node
    after it that what it may add could conflict with. Each round runs every node that may
    run, but for those that write, while a read may run: so reads run as early as they can,
    and then the writes that are left wait for nothing but each other, and share groups.
    Each group is one call of its class's `execute_group`, which runs the library's typed
    functions. A round's groups don't
    conflict, so where overlapping them saves more than threads cost (plan.cost), each group
    that starts a process (Node.starts_process) but the first runs in a thread of its own, at
    once, and the rest in the calling thread; else all run in the calling thread, one after
    another. Groups that write the config take turns, and on Windows every group of a round
    with one (see _runs). A node whose git takes the tool's terminal (Node.inherit_output) is
    a group of its own, and, except in a dry run (whose gits capture), its round starts no
    thread:
    each of its groups runs in the calling thread, one after another, so that git alone has
    the terminal, and Ctrl-C reaches it and the calling thread as from a shell.
    Either way the round ends with its groups, leaving no process running. Without
    `optimize`, nodes run one at a time, in program order. In both, a node may settle its
    outcome from what came before it without running (Node.settle), and say before
    anything runs that the plan is wrong (Node.check).

    With failures, batching changes which nodes fail: a group fails as a whole, where
    running its nodes one at a time would fail only some. So results equal program order's
    only for plans that succeed. A read that fails (a `pure` node: Node.pure) fails alone:
    the nodes that need its result are left, and the rest run as they would without it. A
    write that fails halts the plan (see execute): of the round's groups not started, only
    those with a node before it in program order run, so the outcome doesn't depend on
    which groups ran in threads, but for a group a thread had started already, or one that
    took the config lock before the failing group finished.

    Finding the order that runs the fewest git processes is a combinatorial optimization
    (NP-hard in general): the plan's rounds are a greedy heuristic, which gets the large
    wins (reads hoisted into one batch, writes of one batch key in one), not the minimum.
    Each round checks each node left against the ones left before it, up to the first
    conflict, so a round costs O(n²) for n nodes, and a plan O(n³) at worst over its rounds
    (a chain of nodes each conflicting only with the one before it): fine for the tens of
    nodes a tool's plan has (see docs/plan.md, Complexity).

    With `safe_hooks` (the default), hooks are taken to be well behaved: a node declares
    what git itself touches, and a hook its operation runs may change the worktree or index
    or fail it, but makes no surprise commit and touches no unrelated ref or config; a
    batched command runs each hook as the commands one by one would. A tool that wants hooks
    out of the way passes `no_verify` to the operations that take it. Without, every node
    whose operation can run a hook (Node.runs_hooks) is a barrier, conflicting with every
    node but those of its own commute class.

    Every git process starts through `git`, by the typed functions the nodes call, so its
    timeout, `stopping`, backend and `performance` recorder apply as to any call (a node class
    must keep to `git`, which is thread-safe, and its own nodes, as its group may run in a
    thread). On Ctrl-C (or SIGTERM turned into SystemExit, as Git says), which reach the
    calling thread alone, the typed function running there stops its git as it always does,
    and the plan stops the gits of the groups running in threads (`git.stop_running()`), then
    execute() raises it, the groups it was running (but a member they had given an outcome
    before), or the node it was settling, `interrupted` (see PlanState): a node whose git the
    plan stopped is interrupted, not failed. A git that takes the terminal runs in the calling
    thread, with no thread beside it, so its typed function stops it, and the plan stops
    nothing more. An execute_group that goes on after a GitError
    checks `aborting` before starting another git. A group running pure Python can't be
    stopped, so Ctrl-C waits for it; Ctrl-C again abandons it: what it gives from then on is
    dropped, and its nodes stay interrupted.

    `with Plan(git) as plan:` logs at debug level, as the block ends, the reads whose results
    nothing used (see __exit__).

    `str(plan)` is its schedule: what it would run, or what it ran (see __str__).

    A caller uses `add`, `sequence`, `execute`, `state`, `report`, `order`, `ops`,
    `initial_cost`, `optimized_cost` and `str()`. `set_result`, `fail`, `expand`, `leave`,
    `skip`, `copy_outcome`, `access`, `conflicts`, `ran_before`, `aborting`, `dry_run` and
    `kept` are for the library's node classes
    (node classes outside it aren't supported yet), and may change in any release.
    """

    def __init__(
        self,
        git: Git,
        *,
        optimize: bool = True,
        safe_hooks: bool = True,
        restore_checkout: bool = False,
    ) -> None:
        self._default_git = git
        self._root_clients: dict[Node[object], Git] = {}
        self._clients: dict[Node[object], Git] = {}
        self._enclosing_clients: dict[Node[object], Git] = {}
        self.optimize = optimize
        self.safe_hooks = safe_hooks
        self.restore_checkout = restore_checkout
        self._cost = 0.0
        self._done_before: set[Node[object]] = set()
        # Whose the plan's nodes are: itself, or the plan it stands in for (an error
        # boundary's body plan, made afresh for each of the boundary's runs: see _claim).
        self._owner: Plan = self
        # Whether a real run has happened: a caller's plan takes one (see execute). The
        # library's own plans run more than once, and say so with _reruns.
        self._has_run = False
        self._reruns = False
        self._interrupted: set[Node[object]] = set()  # by the last run's Ctrl-C
        # The nodes each thread is running, or settling, now (see _giving).
        self._threads = threading.local()
        self._lock = threading.Lock()  # for _Run's flags, and _aborted
        # Whether the round was interrupted: its groups not started stay so (see aborting).
        self._aborted = False
        # The program-order position of the round's first failed write so far, if any: a
        # group not started whose nodes all follow it doesn't start (see _run).
        self._halt: int | None = None
        self._probes = 0.0
        self._handled: dict[Node[object], Exception] = {}
        self._notified_failures: set[Node[object]] = set()
        self._fail_fast = False
        self._boundary_owner: _Wrapping | None = None
        self._boundary_inputs: set[Node[object]] = set()
        self._boundary_owners: dict[Node[object], _Wrapping | None] = {}
        self._failed = False  # since a retry runs again what failed, costs add up
        self._ops: list[Node[object]] = []
        self._access: dict[Node[object], Access | None] = {}
        self._key: dict[Node[object], Hashable] = {}
        # Nodes whose questions raised, or that settled as failed, in this run: a read fails
        # at once, a write once every node before it has finished (see _round).
        self._failing: dict[Node[object], Exception] = {}
        # Members a group left without an outcome on purpose, as a halt would (see leave).
        self._left: set[Node[object]] = set()
        self._order: list[Node[object]] = []
        self._position: dict[Node[object], int] = {}
        # The rounds the plan ran, in every run, as it ran them (see __str__), and where the
        # last run's start.
        self._ran: list[_Round] = []
        self._last_run = 0
        # Nodes added by the nodes that expanded in the round running (see expand), and each
        # node added by one that may add only reads, with that node (see _declared).
        self._expanded: list[Node[object]] = []
        self._reads_only: dict[Node[object], Node[object]] = {}
        # The nodes each node that expanded gave that were in the plan already (see
        # _node_lines).
        self._returned_placed: dict[Node[object], set[Node[object]]] = {}
        # Bumped as ops are added and as a run starts and ends: the prediction (_predict) is
        # kept for the plan as it was then.
        self._version = 0
        self._prediction: tuple[Hashable, list[_Round], _Simulation] | None = None
        # Whether the last run was a dry run, and of it: the nodes it didn't make that would
        # run (see execute), those it left unknown and why (after a node it didn't make, or
        # needing one: see _unknown), and the writes it didn't make (or made only as a dry
        # run) with what each declared, which a later node that may read them waits for for
        # ever (see _unknown). In any run, `_unknown` has the nodes left as they need a read
        # that failed (directly, or through another such node: `_needs_failed`, see _leave).
        self._dry = False
        self._would_run: set[Node[object]] = set()
        self._unknown: dict[Node[object], tuple[str, Node[object]]] = {}
        self._needs_failed: set[Node[object]] = set()
        self._unmade: dict[Node[object], Access | None] = {}
        # What dry runs answered since the last run that wasn't one: no barrier to the next
        # run (see ran_before), as nothing outside the plan writes in between.
        self._dry_answered: set[Node[object]] = set()
        self._dried = False  # whether a dry run ran: costs then add up across runs
        # Whether a dry run is running now (see dry_run); and the nodes a dry run ran as their
        # git's dry run (Node.dry_runs), which the next run that isn't dry runs for real.
        self._dry_running = False
        self._dry_made: set[Node[object]] = set()
        # In a dry run, what each write it doesn't make would do (see Node.would_be; asked as
        # it's first needed), HEAD as each client's is now (see _head_now), and the reads it
        # answers as if those writes had run, each with its twin and those writes (see
        # _as_if_answers); and the reads dry runs since the last real run answered so, with
        # those writes, which the next real run runs again (see _redo_dry_made).
        self._would_be: dict[Node[object], WouldBe | None] = {}
        self._heads: dict[Git, HeadState | None] = {}
        self._as_if: dict[Node[object], tuple[Node[object], list[Node[object]]]] = {}
        self._as_if_answered: dict[Node[object], list[Node[object]]] = {}

    def __enter__(self) -> Self:
        """The plan itself: `with Plan(git) as plan` logs, as the block ends, the reads
        nothing used (see __exit__)."""
        return self

    def __exit__(self, kind: type[BaseException] | None, *_: object) -> None:
        """Log at debug level (`git_client.plan.running`'s logger) the nodes that ran, read
        nothing but resources (they declared no writes), and whose results neither another
        node consumed (inputs) nor the caller read (get): pure waste, which the plan can't
        drop, since it can't know what the caller will read until the caller is done with
        it. Only nodes whose `logged_if_unused` says so (by default not the plan's own,
        Node.reported False), and not when the block raises, as the caller then had no
        chance to read the results."""
        if kind is not None:
            return
        order = self.order()
        consumed = {input for node in order for input in _read_by(node)}
        unused = [
            node
            for node in order
            if node.logged_if_unused
            and node.done
            and not node._read  # pyright: ignore[reportPrivateUsage]
            and node not in consumed
            and (access := self._access.get(node)) is not None
            and not access.writes
        ]
        if unused:
            _log.debug("plan reads neither consumed nor read: %r", unused)

    @property
    def aborting(self) -> bool:
        """Whether the round the plan runs, or ran last, was interrupted, or stopped by an
        error that isn't an Exception (a bug's). An execute_group that goes on after a git
        fails checks it before starting the next, and gives up once it says so, leaving the
        nodes it hasn't given an outcome interrupted.

        A thread whose group the plan abandoned (see Plan) is told so by this too, without
        asking `_abandoned`: only an interrupt abandons a group (see _run_round), which ends
        the run it was in, and only a round starting clears the flag, so from an abandoned
        group's stop there is no round of this plan left to clear it."""
        return self._aborted

    @property
    def dry_run(self) -> bool:
        """Whether the plan is running a dry run now (see execute): an execute_group of a
        class that `dry_runs` runs its git's dry run then."""
        return self._dry_running

    @property
    def _giving(self) -> set[Node[object]]:
        """The nodes the calling thread is running, or settling, now: those it may give an
        outcome (see set_result)."""
        giving: set[Node[object]] = getattr(self._threads, "giving", set())
        return giving

    @_giving.setter
    def _giving(self, nodes: set[Node[object]]) -> None:
        self._threads.giving = nodes

    @property
    def ops(self) -> tuple[Node[object], ...]:
        """The ops added, in order."""
        return tuple(self._ops)

    @property
    def git(self) -> Git:
        """The default client, or the current node's client while a node hook runs."""
        return getattr(self._threads, "git", self._default_git)

    def client_for(self, node: Node[object]) -> Git:
        """The scoped client bound to a node (including a dependency or probe)."""
        return self._clients.get(node, self._default_git)

    @contextmanager
    def _using_client(self, node: Node[object]) -> Generator[None]:
        previous = self.git
        self._threads.git = self.client_for(node)
        try:
            yield
        finally:
            self._threads.git = previous

    def add[N: Node[object] | WithGit](self, op: N) -> N:
        """Add a node or scoped group and return it, keeping its body in program order. Raises
        PlanError, having added and claimed nothing, if it takes a Git client a node of the
        plan already takes, or if it (or anything it reads, or an error boundary's body)
        belongs to another plan: see _claim."""
        roots = self._client_roots(op)
        self._refuse_other_clients(roots)
        self._claim_entering(node for node, _ in roots)
        self._place(op, roots)
        return op

    def _place(
        self, op: Node[object] | WithGit, roots: list[tuple[Node[object], Git]] | None = None
    ) -> None:
        """Put the op in program order, claiming nothing: claiming is `add`'s, so that a plan
        made only to order nodes it doesn't own (see _check_boundary_scopes) can leave them
        whosever they are. `roots` is `_client_roots(op)` where the caller has it already."""
        pending = roots if roots is not None else self._client_roots(op)
        if roots is None:  # else `add` checked them before it claimed anything
            self._refuse_other_clients(pending)
        if isinstance(op, WithGit):
            self._root_clients.update(pending)
            self._ops.extend(node for node, _ in pending)
        else:
            self._ops.append(op)
        self._version += 1

    def _client_roots(self, op: Node[object] | WithGit) -> list[tuple[Node[object], Git]]:
        """Each node the op puts in the plan and the client it would take: the plan's own for
        a node, a scope's for its roots (those of the scopes nested in it too)."""
        if isinstance(op, WithGit):
            return list(_scoped_roots(op))
        return [(op, self._default_git)]

    def _refuse_other_clients(self, roots: Sequence[tuple[Node[object], Git]]) -> None:
        """Raise unless each root takes the client it's given, every root checked (nested
        scopes' too) before the caller changes anything."""
        if len(roots) == 1 and roots[0][1] is self._default_git:  # a node's own add
            node = roots[0][0]
            if self._root_clients.get(node, self._default_git) is not self._default_git:
                raise PlanError("A node belongs to more than one Git client")
            return
        existing = dict.fromkeys(self._ops, self._default_git) | self._root_clients
        for node, git in roots:
            if existing.setdefault(node, git) is not git:
                raise PlanError("A node belongs to more than one Git client")

    @record_plan_phase("Plan.bind_clients")
    def _bind_clients(self) -> None:
        """Bind explicit roots first. Implicit dependencies and expansions inherit a client."""
        if not self._root_clients and not self._enclosing_clients:
            return
        roots = {node: self._root_clients.get(node, self._default_git) for node in self._ops}
        roots.update(self._enclosing_clients)
        clients: dict[Node[object], Git] = {}
        pending = [(node, roots[node]) for node in reversed(self._ops)]
        while pending:
            node, inherited = pending.pop()
            if isinstance(node, Value):
                continue
            git = roots.get(node, inherited)
            if node in clients:
                if clients[node] is not git:
                    raise PlanError("A dependency belongs to more than one Git client")
                continue
            if node.done and node in self._position and self.client_for(node) is not git:
                raise PlanError("A completed node cannot change Git clients")
            clients[node] = git
            pending.extend((child, git) for child in _placed_before(node))
        self._clients = clients

    def _body_plan(self, node: _Wrapping) -> Plan:
        """The plan that runs a wrapping node's body (an error boundary's, a retry's): made
        afresh for each of the node's runs, failing fast, and claiming as this plan does, so
        the body's nodes are the enclosing plan's rather than this throwaway's (see _claim) and
        a node left unfinished runs them again rather than refusing what the last body plan
        answered. A retry's own attempts share one of these, so each resumes the last."""
        body = Plan(self.git, optimize=self.optimize, safe_hooks=self.safe_hooks)
        body._fail_fast = True
        body._owner = self._owner
        for op in node.body:
            body.add(op)
        body._boundary_owner = node
        body._boundary_owners = self._boundary_owners
        body._boundary_inputs = self._boundary_inputs | set(self._order[: self._position[node]])
        body._enclosing_clients = {each: self.client_for(each) for each in body._boundary_inputs}
        return body

    def _execute_retry(self, retry: Retry) -> PlanState:
        """Run the retry's body, again while its failures are all errors it names, up to its
        attempts (see Retry). The body plan resumes, so an attempt runs what failed and what
        didn't run, never what succeeded. The last failure is raised, not contained; and where
        the policy's wait refuses to give a time, both it and the failure it was waiting to
        retry are raised together, as a boundary reports a callback's error beside its
        body's."""
        body = self._body_plan(retry)
        body._reruns = True  # this one alone runs again, up to the retry's attempts
        made = 0
        while True:
            made += 1
            try:
                body.execute()
            except ExecutionException as failure:
                retrying = retry._may_retry(failure.state)  # pyright: ignore[reportPrivateUsage]
                if made >= retry.attempts or _plan_misuse(failure) or not retrying:
                    raise
                # In this thread: a round's groups have finished, and a Ctrl-C here raises as
                # it would anywhere else in the run. A wait that refuses to give a time is
                # the caller's error, reported beside the failure it was waiting to retry
                # rather than in its place, as an error boundary's callback is.
                try:
                    seconds = retry.policy.seconds_before(made)
                except Exception as wait_error:  # noqa: BLE001 - the caller's wait, reported
                    raise ExceptionGroup(
                        "Retry body failed and its wait refused", [failure, wait_error]
                    ) from None
                if seconds > 0:
                    time.sleep(seconds)
            else:
                return body.state()

    def _execute_boundary(self, boundary: ErrorBoundary) -> PlanState:
        body = self._body_plan(boundary)
        try:
            body.execute()
        except ExecutionException as failure:
            if _plan_misuse(failure):
                raise
            handler = self._failure_handler(boundary)
            if handler is not None:
                self._notified_failures.add(boundary)
                try:
                    handler(failure)
                except Exception as callback_error:  # noqa: BLE001 - preserve both errors
                    raise ExceptionGroup(
                        "Error boundary body and callback failed", [failure, callback_error]
                    ) from None
            return failure.state
        return body.state()

    def sequence[N: Effect[object]](self, *ops: N) -> tuple[N, ...]:
        """Add `ops`, each to run after the one before it (added to its `after`, the node's
        own, so an order given after the plan was described changes what it predicts): never
        in the same group."""
        check_spread(ops, "Plan.sequence's ops")
        # Claimed before any `after` is: a node refused here would otherwise be left ordered
        # after this plan's node, which the plan it belongs to would then refuse for good.
        self._claim_entering(ops)
        for before, op in itertools.pairwise(ops):
            op.after.append(before)
        for op in ops:
            self.add(op)
        return ops

    @record_plan_phase("Plan.order")
    def order(self) -> list[Node[object]]:
        """Every node the ops reach, once each, in program order: the ops in the order they
        were added, each after the nodes it reads (`inputs`, in their order), then the nodes
        it added as it ran (`Node.added`: in its place, as its result is theirs), then its
        `probes`, that aren't before it already. Raises graphlib.CycleError if nodes read
        each other."""
        predicting: list[Node[object]] | None = getattr(self._threads, "order", None)
        if predicting is not None:  # what a prediction asks, unchanged while it runs
            return list(predicting)
        order: list[Node[object]] = []
        placed: set[Node[object]] = set()
        for op in self._ops:
            if op in placed:
                continue
            stack = [(op, _placed_before(op))]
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
                    stack.append((input, _placed_before(input)))
                    reading.add(input)
        return order

    @record_plan_phase("Plan.execute")
    def execute(self, *, dry_run: bool = False) -> None:
        """Run every node not done yet, in program order among themselves (see Plan). Raises
        graphlib.CycleError, running nothing, if nodes read each other; a cycle made while the
        plan runs (a Map's function ordering a node after one that reads it) raises it then,
        after what had run.

        With `dry_run`, it runs, in the same rounds and groups, only what changes nothing
        (Node.pure: the reads, Maps and the pushes' probes), and none of the user's hooks;
        each write it doesn't make, and each read that must be made for its own sake
        (`ConfigRead(pure=False)`), would run (PlanState.would_run). A read after a write it
        doesn't make that may change what it reads (they conflict), or that needs the result
        of a node it doesn't run, would answer for the repository as it was before the write,
        or can't run: it's left unknown, not run, never shown with a wrong answer; but where
        the writes say exactly what they'd do (Node.would_be), it answers as if they had run
        (Node.as_if, see _as_if_answers), and the next real run asks it again. A read
        nothing in the plan consumes still runs: the caller may `get()` it, to decide what to
        add. So once it has run, `str(plan)` shows the reads' answers and the writes with the
        values they'd be given, where their inputs are known (see __str__). The caller may
        add nodes and dry-run again, or run for real: the real run doesn't run again what a
        dry run answered, taking the repository to be as it was (no one writes it in between:
        a caller that waits, or lets the user change it, makes a fresh plan).

        A read that fails (a `pure` node: Node.pure, the reads, Maps and probes) fails
        alone: the nodes that need its result (as an input, `after` it, or through a Map:
        transitively) are left, not run (`not run, needs <the node>` in `str(plan)`), and
        every other node, reads and writes, runs as it would without it. So a write that
        program order would have reached only had the read not raised runs all the same:
        a read's failure is an answer (a ref that doesn't exist, say), not a reason to stop
        what doesn't depend on it. A write that fails (or a read that must run for its own
        sake, `ConfigRead(pure=False)`, or any node failing with a PlanError: a bug in the
        caller's plan, such as a Map that may add only reads adding a write) halts the
        plan: no later round starts, and of the round's groups not started, only those with
        a node before the round's first such failure in program order, as program order
        would run them (see _run). Either way,
        once the run ends, ExecutionException names the first failure in program order,
        whichever thread failed first, and says where the plan stands (`state`: what ran,
        failed and didn't run; see `state()`), so a caller that doesn't check still sees it.

        It runs for real once. A second run is refused with a PlanError, a dry run after a
        real one too: resuming is what assumed nobody else had written the repository
        meanwhile, and it ran what was left as if nothing had changed since. So a caller that
        wants a failure tried again says which errors with a `Retry`, whose body plan is the
        one thing that does resume; and one that wants to go on from where a run stopped reads
        `state()` and makes a fresh plan of fresh nodes for what is left. Dry runs don't count:
        a plan may be dry-run as often as the caller likes, with nodes added between, before
        its one real run. Its nodes are its own: it raises a PlanError, before anything runs, for
        one another plan has claimed, as it can't tell that plan's outcomes from its own (see
        _claim; `Value(node.get())` carries an answer from one plan to the next). A node that
        only reaches the plan as the run goes on (what a Map adds) is refused then: that Map
        fails, which halts the plan as a node's PlanError does.

        With `restore_checkout=True`, save this client's checkout at the start of the real
        execution and switch back once it ends, including on failure. A saved branch
        is checked out at its current tip. A saved detached HEAD is restored by commit ID.
        If execution and restoration both fail, report both in a BaseExceptionGroup.
        A run that failed is not resumed (a plan runs once), so a caller going on from what
        it left, with a fresh plan, reestablishes the checkout it wants first: restoration
        switched back to where the run started."""
        self._refuse_a_second_run()
        if dry_run or not self.restore_checkout:
            self._execute(dry_run=dry_run)
            return

        self._execute_with_checkout_restoration()

    def _execute_with_checkout_restoration(self) -> None:
        driver = Plan(self.git, safe_hooks=self.safe_hooks)
        driver._reruns = True  # it reads the checkout, then runs the body and the restoration
        # It runs this plan's work (as _CheckoutBody, whose body is this plan's ops), so its
        # nodes are this plan's: else claiming the body for the driver would refuse it.
        driver._owner = self._owner
        saved_branch = driver.add(SymbolicRef("HEAD"))
        saved_commit = driver.add(RevParse("HEAD"))
        driver.execute()
        branch, commit = saved_branch.get(), saved_commit.get()
        if branch is None and commit is None:
            raise PlanError("Cannot save checkout: HEAD resolves to no commit or branch")

        def restore(
            _finished: PlanState, current_branch: str | None, current_commit: str | None
        ) -> Node[str | None] | None:
            if branch is None:
                if current_branch is None and current_commit == commit:
                    return None
                return Switch(commit, detach=True)
            if current_branch == branch:
                return None

            def checked_switch(refs: dict[str, Ref]) -> Node[str | None]:
                if branch not in refs:
                    raise PlanError(f"Cannot restore checkout: {branch} no longer exists")
                return Switch(branch.removeprefix("refs/heads/"))

            return Map(checked_switch, ForEachRef(branch), adds_writes=True)

        boundary = driver.add(_CheckoutBody(self))
        driver.add(Map(restore, boundary, SymbolicRef("HEAD"), RevParse("HEAD"), adds_writes=True))
        try:
            driver.execute()
        except BaseException as error:
            restoration = error.__cause__ if isinstance(error, ExecutionException) else error
            if restoration is None:
                restoration = error
            if boundary.failure is not None:
                raise BaseExceptionGroup(
                    "Plan execution and checkout restoration both failed",
                    [boundary.failure, restoration],
                ) from None
            if restoration is error:
                raise
            raise restoration from None
        if boundary.failure is not None:
            raise boundary.failure

    def _refuse_a_second_run(self) -> None:
        """Refuse a plan that has run for real: it takes one (see execute). Asked by `execute`
        as well as `_execute`, so a plan with `restore_checkout` is refused before the driver
        reads the checkout it would restore, which starts git."""
        if self._has_run and not self._reruns:
            raise PlanError(
                "This plan has run: a plan runs once, so retry the work with a Retry node,"
                " or make a fresh plan of fresh nodes for what is left to do"
            )

    def _execute(self, *, dry_run: bool) -> None:
        self._refuse_a_second_run()
        order = self.order()
        # After order(), so a graph that reads itself (CycleError, running nothing) leaves the
        # plan's one run to spend once the caller has fixed it.
        self._has_run = self._has_run or not dry_run
        if not dry_run and self._redo_dry_made(order):
            order = self.order()
        self._claim(order)
        self._bind_clients()
        self._position = {node: index for index, node in enumerate(order)}
        self._order = order
        left = [node for node in order if not node.done and node not in self._handled]
        # What ran in earlier runs (not a Value, done from the start), probes too, but what a
        # dry run since the last real one answered: the state it read is the run's.
        self._interrupted.clear()
        self._notified_failures.clear()
        done = {
            node
            for node in order
            if node.done and not isinstance(node, Value) and node not in self._handled
        }
        self._done_before = done - self._dry_answered
        if not dry_run:
            self._dry_answered.clear()
        self._dry, self._dried = dry_run, self._dried or dry_run
        self._would_run.clear()
        self._unknown.clear()
        self._needs_failed.clear()
        self._unmade.clear()
        self._would_be.clear()
        self._heads.clear()
        self._as_if.clear()
        if dry_run:  # what an earlier dry run made as its git's dry run, it still didn't make
            self._unmade.update((node, self._access.get(node)) for node in self._dry_made)
        self._check_boundary_inputs(left)
        for node in left:
            set_outcome(node, done=False)
        for node in left:  # asked again, once their inputs are done: they may change
            self._access.pop(node, None)
            self._key.pop(node, None)
            self._failing.pop(node, None)
        if self._boundary_owner is None:
            self._boundary_owners.clear()
        self._check(left)
        groups_of: dict[Node[object], list[Node[object]]] = {}
        self._last_run = len(self._ran)
        self._expanded = []
        self._version += 1  # what ran before this run changed (ran_before)
        self._dry_running = dry_run
        try:
            self._complete(left)  # a retry's, whose added nodes ran
            while left:
                ran = _Round([], [])
                self._ran.append(ran)  # first: a Ctrl-C as a node settles leaves it recorded
                with measure_detail(self.git.performance, "plan", "Plan.round"):
                    groups = self._round(left, settled=ran.settled)
                if dry_run:  # what it doesn't make, it records as what would run
                    ran.skipped = [s for g in groups if (s := [n for n in g if self._skips(n)])]
                    groups = [r for g in groups if (r := [n for n in g if not self._skips(n)])]
                    for node in (node for group in ran.skipped for node in group):
                        self._would_run.add(node)
                        if isinstance(node, Effect):
                            self._unmade[node] = self._access.get(node)
                for group in groups:
                    groups_of.update((node, group) for node in group)
                with measure_detail(self.git.performance, "plan", "Plan.schedule"):
                    scheduled = self._runs(groups)
                ran.runs, ran.workers = scheduled.runs, scheduled.workers
                self._run(ran)
                if dry_run:
                    for node in (node for group in groups for node in group):
                        self._dry_answered.add(node)
                        if not node.pure and node.done:  # its git's dry run (Node.dry_runs)
                            self._dry_made.add(node)
                            self._unmade[node] = self._access.get(node)
                for node in left:
                    if node.error is not None:
                        self._handle_failure(node)
                expanded, self._expanded = self._expanded, []
                if expanded:
                    left = self._grow(left)
                # What joined the order as the round ran: a Map's function may put a node in
                # another's `after`, which no `add` sees (see _claim). At the end of the
                # round, so the last one's are caught too, and only the nodes that joined, so
                # a round pays for what arrived rather than for the whole plan.
                self._claim(node for node in self.order() if node not in self._position)
                self._complete(left)
                if any(self._halts(node) for node in left):
                    break  # a write's failure halts the plan; a read's fails it alone
                still = [
                    node
                    for node in left
                    if not node.done
                    and node.error is None
                    and node not in self._would_run
                    and node not in self._unknown
                ]
                # Each round finishes at least one node, or expands one: the first left (all
                # before it have finished), or the reads that run before it. So this is a
                # bug's, never a plan's.
                if len(still) == len(left) and not expanded:
                    raise PlanError(f"no node of {left!r} could run")
                left = still
        except _INTERRUPTS:
            self._failed = True  # a retry runs again what it stopped: costs add up
            # The node it was settling (_run marks a round's groups).
            self._interrupted.update(
                node for node in self._giving if not node.done and node.error is None
            )
            raise
        finally:
            self._giving = set()
            self._dry_running = False
            self._version += 1
            for ran in self._ran[self._last_run :]:  # what became of each, as it ran
                ran.outcomes = {node: self._outcome(node) for node in ran.nodes()}
        self._finish(groups_of)

    def _redo_dry_made(self, order: list[Node[object]]) -> bool:
        """Before a run that isn't dry: take back what dry runs ran as their git's dry run
        (Node.dry_runs), and the reads they answered as if writes had run (see
        _as_if_answers), and what needed their results (a Map that added nodes from them
        adds again), for the run to run them for real. Return whether the graph changed."""
        graph_changed = False
        redo = set(self._dry_made) | set(self._as_if_answered)
        for node in order:
            if node in redo or any(input in redo for input in node.inputs()):
                redo.add(node)
                set_outcome(node, done=False)
                if node.added is not None:
                    self._unexpand(node)
                    graph_changed = True
            elif any(added in redo for added in node.added or ()):
                redo.add(node)  # its result is theirs: it takes it again
                set_outcome(node, done=False)
        self._dry_answered -= redo
        self._dry_made.clear()
        self._as_if_answered.clear()
        return graph_changed

    def _unexpand(self, node: Node[object]) -> None:
        """Take back the nodes `node` added (see expand), for it to run again."""
        object.__setattr__(node, "_added", None)
        self._returned_placed.pop(node, None)
        for each in [each for each, adder in self._reads_only.items() if adder is node]:
            del self._reads_only[each]

    @record_plan_phase("Plan.grow")
    def _grow(self, left: list[Node[object]]) -> list[Node[object]]:
        """Place the nodes the round's nodes added (see expand), and those they read, in
        program order, and give back `left` with those not done among them: each asked
        whether the plan is wrong (Node.check), as nodes are before a run."""
        old = self._position
        self._order = self.order()
        self._bind_clients()
        self._position = {node: index for index, node in enumerate(self._order)}
        new = [node for node in self._order if node not in old]
        self._claim(new)
        self._check_boundary_inputs(new)
        for node in new:
            if node.done and not isinstance(node, Value):
                # Done in an earlier run of this plan (_claim refuses another plan's): it
                # isn't run again.
                self._done_before.add(node)
            elif not node.done:
                set_outcome(node, done=False)
        waiting = set(left).union(node for node in new if not node.done)
        left = [node for node in self._order if node in waiting]
        self._check([node for node in new if not node.done])
        return left

    def _complete(self, left: list[Node[object]]) -> None:
        """Give each node of `left` that expanded (see expand) its outcome, once the nodes it
        added have theirs: their results (a node's, or a list or tuple of theirs), or the
        error of the first that failed. One whose added node won't run (it needs a read that
        failed; or in a dry run, it's a write the run doesn't make, or a read it leaves
        unknown) is left: it needs that node. In program order, so a node added by another
        that expanded is given its outcome first."""
        for node in left:
            added = node.added
            if added is None or node.done or node.error is not None or self._unran(node):
                continue
            failed = next(
                (each for each in added if each.error is not None or each in self._handled),
                None,
            )
            unran = next((each for each in added if self._unran(each)), None)
            if failed is not None:
                if failed in self._handled:
                    self._leave(node, failed)
                else:
                    set_outcome(node, done=False, error=failed.error)
                    self._handle_failure(node)
            elif unran is not None:
                self._leave(node, unran)
            elif all(each.done for each in added):
                results = [each.get() for each in added]
                if node._added_one:  # pyright: ignore[reportPrivateUsage]
                    result: object = results[0]
                elif node._added_tuple:  # pyright: ignore[reportPrivateUsage]
                    result = tuple(results)
                else:
                    result = results
                set_outcome(node, done=True, result=result)

    def _failure_handler(self, node: Node[object]) -> Callable[[Exception], bool | None] | None:
        return node._failure_handler  # pyright: ignore[reportPrivateUsage]

    def _handle_failure(self, node: Node[object]) -> None:
        error = node.error
        handler = self._failure_handler(node)
        if (
            error is None
            or handler is None
            or node in self._notified_failures
            or _plan_misuse(error)
            or self._dry_running
        ):
            return
        self._notified_failures.add(node)
        try:
            if handler(error) is True:
                self._handled[node] = error
        except Exception as callback_error:  # noqa: BLE001 - report both failures
            set_outcome(
                node,
                done=False,
                error=ExceptionGroup(
                    "Node and its failure handler failed", [error, callback_error]
                ),
            )

    def _halts(self, node: Node[object]) -> bool:
        return (
            node.error is not None
            and node not in self._handled
            and (self._fail_fast or not _fails_alone(node, node.error))
        )

    def _finish(self, groups_of: dict[Node[object], list[Node[object]]]) -> None:
        """Check the run's costs, and raise for its first failure (see execute)."""
        state = self.state()
        self._failed = self._failed or bool(state.failed)
        # After a dry run, the next run runs what's left of the plan, costs adding up.
        adds_up = self._failed or self._dried
        if self.optimize and not adds_up and state.optimized_cost > state.initial_cost:
            # An optimization that costs more than none is the plan's bug, not the caller's.
            warnings.warn(
                f"the plan optimized to {state.optimized_cost}, more than its initial"
                f" {state.initial_cost}",
                PlanCostWarning,
                stacklevel=3,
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
        left = [
            node
            for node in order
            if not node.done and node.error is None and node not in self._handled
        ]
        return PlanState(
            ran=tuple(node for node in order if node.done and node not in self._handled),
            failed={
                node: node.error
                for node in order
                if node.error is not None and node not in self._handled
            },
            handled={node: self._handled[node] for node in order if node in self._handled},
            not_run=tuple(
                node
                for node in left
                if node not in self._interrupted and node not in self._would_run
            ),
            initial_cost=self.initial_cost,
            optimized_cost=self.optimized_cost,
            interrupted=tuple(node for node in left if node in self._interrupted),
            would_run=tuple(node for node in left if node in self._would_run),
        )

    def _round(
        self,
        left: list[Node[object]],
        sim: _Simulation | None = None,
        settled: list[Node[object]] | None = None,
    ) -> list[list[Node[object]]]:
        """The groups to run now, of the nodes `left` (in program order): see Plan. Settles
        a node that settle() gives an outcome. A write whose questions raise, or that
        settle() fails, waits, and nothing after it in program order is chosen, until every
        node before it has finished, as in program order; then it fails, and the plan halts.
        Such a read fails at once, alone (see execute). A node that needs a read that failed
        is left, at once (see _leave).

        With `sim`, the same choice for a run the plan predicts (see _predict), changing
        nothing: the nodes `sim` holds finished count as done, a node is asked nothing until
        its inputs have really run (till then it runs alone, and conflicts with every node),
        none settles (it runs where it would if it didn't), and none fails.

        `settled` gets the nodes given an outcome without running (settled, or failed as
        their questions raised), in order.

        In a dry run (see execute), a node it doesn't make is chosen as a node that runs,
        once its inputs are done or won't be (it settles nothing); one it would make, but
        that can't run as a real run would run it, is left unknown, at once (see _unknown)."""
        may_run: list[Node[object]] = []
        running: set[Node[object]] = set()  # may_run's
        before: list[Node[object]] = []  # the nodes left before this one

        def failing(node: Node[object]) -> bool:
            return sim is None and node in self._failing

        for node in left:
            has_handler = self._failure_handler(node) is not None
            if node.added is None and has_handler and before:
                break  # let earlier work finish before deciding whether to handle a failure
            if node.added is not None:
                continue  # expanded: it waits for what it added, reading and writing nothing
            failed = None if sim is not None else self._failed_input(node)
            if failed is not None:  # never runs, nor keeps another from running
                self._leave(node, failed)
                continue
            skips = sim is None and self._skips(node)
            if (
                sim is None
                and self._dry
                and not skips
                and not any(
                    (isinstance(earlier, Effect) or self._may_add(earlier))
                    and self._conflict(earlier, node, sim)
                    for earlier in before
                )
            ):
                # Wait for earlier conflicting writes and possible expansions before
                # deciding whether and how this read can run.
                why = self._unknowable(node)
                if why is not None:  # never runs, nor keeps another from running
                    if node.pure:
                        self._unknown[node] = why
                    else:  # a write with a dry run of its own, which can't be run: unmade
                        self._would_run.add(node)
                        self._unmade[node] = self._access.get(node)
                    continue
            if all(
                input.done
                or (sim is not None and input in sim.finished)
                or (skips and self._unran(input))
                for input in node.inputs()
            ):
                self._known(node, sim)  # asked now, as a node is once its inputs are done
                if not failing(node) and not any(
                    self._conflict(earlier, node, sim)
                    and not self._joins(earlier, node, running, sim)
                    for earlier in before
                ):
                    if sim is None and not skips and self._settle(node):
                        if settled is not None:
                            settled.append(node)
                        continue  # given its outcome: finished
                    if not failing(node):
                        may_run.append(node)
                        running.add(node)
                if failing(node):
                    alone = not self._fail_fast and _fails_alone(node, self._failing[node])
                    if alone or not before:  # a read, or all before it have finished
                        set_outcome(node, done=False, error=self._failing.pop(node))
                        if settled is not None:
                            settled.append(node)
                    if alone and not has_handler:
                        continue  # it fails alone: it keeps nothing after it from running
                    break  # a write's failure halts the plan: nothing after it is chosen
            before.append(node)
            if has_handler or self._bars(node, running, sim):
                break  # nothing after it may be chosen: asking them would change nothing
        if not self.optimize:
            may_run = may_run[:1]
        reads = [
            node
            for node in may_run
            if (known := self._known(node, sim)) and known[1] and not known[1].writes
        ]
        groups: dict[Hashable, list[Node[object]]] = {}
        # The nodes that may run don't conflict with each other, but for those that joined an
        # earlier one's group (_joins), which runs them in program order: only to let the
        # writes wait for later ones to share their groups do the reads go first, unless
        # nothing is later.
        for node in reads or may_run:
            known = self._known(node, sim)
            groups.setdefault(id(node) if known is None else known[0], []).append(node)
        return list(groups.values())

    def _bars(
        self, node: Node[object], running: set[Node[object]], sim: _Simulation | None
    ) -> bool:
        """Whether `node`, left before the nodes after it, keeps every one of them from this
        round: it declared nothing (or its inputs haven't run), so it conflicts with each
        (see _conflict), and none may join its group (_joins). Stopping there saves scanning
        the rest of the plan each round (a round would cost O(n) for one node, and a plan of
        chains, each node waiting on the one before it, O(n²)); a later node is asked once
        it's scanned, as its questions don't depend on when they're asked. A node that may add
        nodes (Node.adds) doesn't: a node after it that what it adds can't conflict with may
        still run (see _conflict)."""
        known = self._known(node, sim)
        if known is None:
            return True
        if self._may_add(node):
            return False
        joinable = type(node).batches_in_order and node in running
        return known[1] is None and not joinable

    def _joins(
        self,
        earlier: Node[object],
        node: Node[object],
        running: set[Node[object]],
        sim: _Simulation | None,
    ) -> bool:
        """Whether `node` may share the group of `earlier`, which may run this round, though
        they conflict: their class runs a group in program order (Node.batches_in_order), and
        they have one batch key."""
        if not (type(node).batches_in_order and type(earlier) is type(node) and earlier in running):
            return False
        mine, theirs = self._known(node, sim), self._known(earlier, sim)
        return mine is not None and theirs is not None and mine[0] == theirs[0]

    def _known(
        self, node: Node[object], sim: _Simulation | None
    ) -> tuple[Hashable, Access | None] | None:
        """The node's group key and what it declared it accesses (see `access`), asked once
        its inputs are done (see _ask); None till then, or if asking raised. With `sim`, once
        they're done or `sim` takes them to have finished, asked but kept only in `sim`,
        failing nothing, as a prediction changes nothing (see _peek)."""
        if sim is None:
            if all(input.done for input in _asked_after(node)):
                self._ask(node)
            elif self._skips(node) and all(i.done or self._unran(i) for i in node.inputs()):
                self._ask_unmade(node)
            return (self._key[node], self._access[node]) if node in self._key else None
        if not all(input.done or input in sim.finished for input in _asked_after(node)):
            return None
        if node not in sim.asked:
            sim.asked[node] = self._peek(node)
        return sim.asked[node]

    def _skips(self, node: Node[object]) -> bool:
        """Whether the run is a dry run that doesn't make the node (see execute): one that
        isn't pure, but for a class that `dry_runs`."""
        return self._dry and not node.pure and not type(node).dry_runs

    def _unran(self, node: Node[object]) -> bool:
        """Whether the run running, or the last, didn't run the node, nor will: in a dry run,
        a write it doesn't make, or a node it leaves unknown; in any run, a node left as it
        needs a read that failed."""
        return node in self._would_run or node in self._unknown

    def _failed_input(self, node: Node[object]) -> Node[object] | None:
        """The first input of the node that failed in this run, or that's left as it needs a
        read that failed (see _leave), if any: the node needs it, so it can't run. (One whose
        input is a write that failed is never asked: the plan halts first.)"""
        for input in node.inputs():
            if input.error is not None or input in self._handled or input in self._needs_failed:
                return input
        return None

    def _leave(self, node: Node[object], needs: Node[object]) -> None:
        """Leave the node, which can't run as it needs `needs` (see execute): not run, `needs`
        it in `str(plan)`. Where `needs` failed, or is left for a failure itself, the node is
        left for a failure too: a dry run doesn't take it for a node whose additions may
        change what follows it (see _unknowable), as a real run would leave it too, adding
        nothing."""
        self._unknown[node] = ("needs", needs)
        if needs.error is not None or needs in self._handled or needs in self._needs_failed:
            self._needs_failed.add(node)

    def _ask_unmade(self, node: Node[object]) -> None:
        """Ask a node the dry run doesn't make, some of whose inputs it doesn't run either,
        what the plan needs: as a real run asks it, where the inputs its questions read
        (an Effect's, but its `after`) are done; else it declares nothing, alone."""
        values = node._reads() if isinstance(node, Effect) else node.inputs()  # pyright: ignore[reportPrivateUsage]
        if all(input.done for input in values):
            self._ask(node)
        elif node not in self._key:
            self._key[node] = (type(node), id(node))
            self._access[node] = None

    def _unknowable(self, node: Node[object]) -> tuple[str, Node[object]] | None:
        """Why a dry run can't run the node, which it would (see execute), if it can't: it
        needs the result of a node the run doesn't run ("needs" it), or a write before it in
        program order that the run doesn't make may change what it reads (it's "after" it,
        as `conflicts` judges them, a node whose resources aren't known conflicting with
        every other), or so may what a node before it that may add nodes adds, which the run
        doesn't run, as its inputs aren't known (also "after" it: see _may_affect). Its
        answer would be the repository's before that write: so it's left unknown, unless it
        answers as if the writes had run (see _as_if_answers). None while its inputs haven't
        run, as what it reads isn't known yet."""
        for input in node.inputs():
            if self._unran(input):
                return "needs", input
        if not all(input.done for input in node.inputs()):
            return None
        known = self._known(node, None)
        access = None if known is None else known[1]
        position = self._position[node]
        blocking = [
            write
            for write, declared in self._unmade.items()
            if self._position[write] < position
            and (
                self.client_for(write) is not self.client_for(node)
                or declared is None
                or access is None
                or self._hooked(write, node)
                or declared.conflicts(access)
            )
        ]
        if blocking and not self._as_if_answers(node, access, blocking):
            return "after", min(blocking, key=self._position.__getitem__)
        for adder in self._unknown:  # what it may add would be such a write
            if adder in self._needs_failed:
                continue  # a real run leaves it too, as it needs a read that failed
            earlier = self._position[adder] < position
            if earlier and self._may_add(adder) and self._may_affect(adder, node, None):
                return "after", adder
        return None

    def _as_if_answers(
        self, node: Node[object], access: Access | None, blocking: list[Node[object]]
    ) -> bool:
        """Whether the dry run answers the read `node`, which declared `access`, as if the
        writes before it that it doesn't make, of which `blocking` may change what it reads,
        had run (see plan.would_be): by the twin it gives (Node.as_if), given the state they'd
        leave, which runs in its place (its group key the node's: see _run_group_now), where
        what that twin reads doesn't conflict with what the state can't say. Not where one
        of them can't say what it would do (Node.would_be), or `blocking` holds a write of
        another client or one whose hooks may do anything (without safe_hooks)."""
        if node in self._as_if:
            return True
        client = self.client_for(node)
        if not node.pure or isinstance(node, Effect) or access is None:
            return False
        if any(self.client_for(w) is not client or self._hooked(w, node) for w in blocking):
            return False
        state = self._state_before(node)
        if state is None:
            return False
        try:
            with self._using_client(node):
                twin = node.as_if(self, state)
            if twin is None:
                return False
            self._clients[twin] = client
            key, declared = self._declared(twin)
        # Whatever asking raises, the read is left unknown: a real run asks the read itself.
        except Exception:  # noqa: BLE001
            return False
        if declared is None or state.conflicts(
            declared.reads | declared.writes,
            handles_refs=type(twin).handles_refs,
            head_for_config_only=twin.reads_head_for_config_only(),
        ):
            return False
        self._as_if[node] = (twin, sorted(blocking, key=self._position.__getitem__))
        self._key[node] = key
        return True

    def _state_before(self, node: Node[object]) -> State | None:
        """What the writes before `node` a dry run doesn't make would leave (see
        plan.would_be), in program order. Where a write cannot predict what it does,
        its declared writes stay unknown. None where a write has no declaration or uses
        another client."""
        client = self.client_for(node)
        position = self._position[node]
        found: list[WouldBe] = []
        for write in sorted(self._unmade, key=self._position.__getitem__):
            if self._position[write] >= position:
                break
            declared = self._unmade[write]
            if self.client_for(write) is not client:
                return None  # another client's: it may write what this one reads (refs)
            would_be = self._would_be_of(write)
            if would_be is not None:
                found.append(would_be)
            elif declared is not None:
                found.append(WouldBe(besides=declared.writes))
            else:
                return None
        state = State(lambda: self._head_now(client), lambda: _config_follows_branch(client))
        for would_be in found:
            state.then(would_be)
        return state

    def _would_be_of(self, write: Node[object]) -> WouldBe | None:
        """What the write, which the dry run doesn't make, would do (Node.would_be, asked
        once its inputs are done, given what the writes before it would leave), kept for the
        run; None where it can't say."""
        if write not in self._would_be:
            self._would_be[write] = None  # asked once, as asking may ask this again
            declared = self._unmade.get(write)
            # Only a class that says: else asking would read HEAD for nothing.
            says = getattr(type(write), "would_be") is not vars(Node)["would_be"]  # noqa: B009
            # An Effect's `after` only orders it: what it would do reads its own inputs.
            values = write._reads() if isinstance(write, Effect) else write.inputs()  # pyright: ignore[reportPrivateUsage]
            if says and declared is not None and all(input.done for input in values):
                state = self._state_before(write)
                if state is not None:
                    try:
                        with self._using_client(write):
                            found = write.would_be(self, state)
                    # A read it makes failing: the write would fail too (see Node.would_be).
                    except Exception:  # noqa: BLE001
                        found = None
                    self._would_be[write] = found
        return self._would_be[write]

    def _head_now(self, git: Git) -> HeadState | None:
        """HEAD as `git`'s is now, read once a run (a dry run makes no write of it): on a
        branch, or detached at a commit; None where it points at a ref that's no branch."""
        if git not in self._heads:
            branch = head_branch(git)
            if branch is not None:
                self._heads[git] = Branch(branch)
            elif symbolic_ref(git, "HEAD") is None:
                self._heads[git] = Detached(rev_parse(git, "HEAD")[0])
            else:
                self._heads[git] = None
        return self._heads[git]

    def _peek(self, node: Node[object]) -> tuple[Hashable, Access | None] | None:
        """What _ask would keep of the node, without keeping it: None if the inputs it reads
        haven't run, or asking raised (which fails it only when the plan runs it). An
        Effect's `after` only orders it: its questions don't read them, so they needn't have
        run, as the plan asks it once they have."""
        effect = isinstance(node, Effect)
        reads = node._reads() if effect else _asked_after(node)  # pyright: ignore[reportPrivateUsage]
        if not all(input.done for input in reads):
            return None
        try:
            return self._declared(node)
        # Whatever it raises, it raises again when the plan runs it.
        except Exception:  # noqa: BLE001
            return None

    def _declared(self, node: Node[object]) -> tuple[Hashable, Access | None]:
        """The node's group key and what it declared it accesses (None: nothing), asked now.
        Raises what asking raises, and a PlanError for a node added by one that may add only
        reads (Node.adds) that may write: it declared nothing, or writes, or may add nodes
        that write, or, without safe_hooks, runs hooks."""
        # A node whose git takes the terminal is a group of its own (see Node.inherit_output).
        with self._using_client(node):
            batch = ("inherit_output", id(node)) if node.inherit_output else node.batch_key(self)
            key = (type(node), id(self.git), batch)
            reads, writes = node.reads(self), node.writes(self)
        access = (
            None if reads is None or writes is None else Access(frozenset(reads), frozenset(writes))
        )
        adder = self._reads_only.get(node)
        if adder is not None and not self._reads(node, access):
            raise PlanError(_writes_message(adder, node))
        return key, access

    def _reads(self, node: Node[object], access: Access | None) -> bool:
        """Whether the node, declaring `access`, only reads: what a node may add if it may
        add only reads (see _declared)."""
        hooked = not self.safe_hooks and type(node).runs_hooks
        return access is not None and not access.writes and node.adds != "nodes" and not hooked

    @record_plan_phase("Plan.predict")
    def _predict(self) -> tuple[list[_Round], _Simulation]:
        """The rounds the plan would run now (see Plan), each of its groups and which run in
        threads, as `_round` and `_runs` choose them when the plan runs, changing nothing:
        what's left (a retry's too: what failed or didn't run), each node of a group taken to
        succeed; and the simulation that chose them. Where a node's inputs haven't run, it
        runs alone, after every node before it (see _round's `sim`): an estimate that's exact
        for a plan whose inputs are known, but for a node that settles (as a repeated push
        does), which it shows as running.

        Kept while the plan stays as it was (its client, settings and ops, a run, and its
        nodes' inputs and outcomes, which the caller may change too: an `after`), as optimized_cost,
        report() and __str__ each ask for it, and order(), which it asks for again (a probe's
        cost), stays the same while it runs: so a plan of n nodes, each waiting for the one before it (n rounds), is
        predicted in O(n²) cheap steps, not O(n²) orders of the plan."""
        order = self.order()
        self._bind_clients()
        version = (
            self._version,
            (self.git, self.optimize, self.safe_hooks),
            tuple(order),
            # A node's inputs change as the caller orders it after another (Plan.sequence,
            # or its `after` directly); its outcome, as a run of this plan gives it one.
            tuple((tuple(n.inputs()), n.done, n.error, self._failure_handler(n)) for n in order),
        )
        if self._prediction is not None and self._prediction[0] == version:
            return self._prediction[1], self._prediction[2]
        sim = _Simulation()
        blocked = set(self._handled)
        left: list[Node[object]] = []
        for node in order:
            if node in blocked or (not node.done and any(dep in blocked for dep in _read_by(node))):
                blocked.add(node)
            elif not node.done:
                left.append(node)
        rounds: list[_Round] = []
        self._threads.order, self._threads.kept = order, {}
        try:
            left = _finish_expanded(left, sim)
            while left:
                groups = self._round(left, sim)
                if not groups:  # never: the first node left may run (see execute)
                    break
                scheduled = self._runs(groups)
                scheduled.probing = _probes(scheduled)
                rounds.append(scheduled)
                sim.finished.update(node for group in groups for node in group)
                left = _finish_expanded(left, sim)
        finally:
            self._threads.order = self._threads.kept = None
        self._prediction = (version, rounds, sim)
        return rounds, sim

    def kept[T](self, key: Hashable, compute: Callable[[], T]) -> T:
        """`compute()`, for a node class's question that reads the whole plan (e.g. its
        `order()`): kept by `key` while the plan predicts (_predict), when nothing it reads
        changes, so that a prediction of n rounds doesn't ask it n times; asked afresh
        otherwise."""
        kept: dict[Hashable, object] | None = getattr(self._threads, "kept", None)
        if kept is None:
            return compute()
        if key not in kept:
            kept[key] = compute()
        return cast(T, kept[key])

    def _settle(self, node: Node[object]) -> bool:
        """Ask settle() for the node's outcome: whether it gave one, and the node succeeded.
        One it fails is kept to fail when the plan reaches it (see _round)."""
        self._giving = {node}  # left on an interrupt, for execute to mark it
        with self._using_client(node):
            settled = node.settle(self, self._order[: self._position[node]])
        self._giving = set()
        settled = settled or node.done or node.error is not None  # an outcome is one
        if settled and not node.done and node.error is None:
            error = PlanError(f"{node!r} settled without an outcome")
            set_outcome(node, done=False, error=error)  # its class's bug
        if not settled:
            return False
        if node.error is not None:
            self._failing[node] = node.error
            set_outcome(node, done=False)  # it fails once every node before it has finished
            return False
        self._cost += plan_cost.node_base_cost
        return True

    @property
    def initial_cost(self) -> float:
        """What the plan's nodes weigh run each alone, in program order: no batching,
        hoisting or settling (see plan.cost)."""
        order = self.order()
        self._bind_clients()
        total = 0.0
        for node in order:
            if type(node).reported:
                with self._using_client(node):
                    total += node.weight(self)
        return total

    def _group_cost(self, group: list[Node[object]]) -> float:
        with self._using_client(group[0]):
            return type(group[0]).group_cost(group, self)

    def _starts_process(self, node: Node[object]) -> bool:
        with self._using_client(node):
            return type(node).starts_process(self)

    @property
    def optimized_cost(self) -> float:
        """What the groups the plan ran weighed (a node settled without running,
        node_base_cost), and what the nodes not run yet would, in the rounds and groups the
        plan would choose for them now (_predict, as it chooses them when it runs): an
        estimate before execute(), what ran after. A retry adds what it runs again. It
        changes nothing: a node whose questions raise is counted alone, and fails only when
        the plan runs."""
        left = 0.0
        for predicted in self._predict()[0]:
            for run in predicted.runs:
                group = [node for node in run.group if node.error is None and type(node).reported]
                left += self._group_cost(group) if group else 0
        return self._cost + left

    @record_plan_phase("Plan.report")
    def report(self) -> CostReport:
        """The plan's costs (see CostReport)."""
        return CostReport(self.initial_cost, self.optimized_cost, self._probes, self._batchable())

    def __str__(self) -> str:
        """The plan's schedule, indented two spaces a level under "Plan": before it has run,
        what it would run (`Plan (predicted)`: the rounds and groups it would choose now, by
        the code that chooses them as it runs, as `report` estimates them: see _predict);
        once it has, what it ran, each node with its outcome (`ok`, `failed: <error's
        class>`, `not run` or `interrupted`), then the nodes it hasn't run, in order (one
        left as it needs a read that failed: `not run, needs <the node>`). A
        group of nodes run as one is `Batch: <what it runs>` (e.g. `git push origin`, or
        `in-process`), its nodes beneath; a group of one is its node alone. The groups of a
        round run at once, in threads, are beneath `Parallel` (the calling thread runs its
        own share of them in turn). A node given its outcome without running (a repeated
        push, settled as the one before) says so; one predicted alone, as its inputs haven't
        run, says that; one whose git takes the terminal (Node.inherit_output) says `(output
        shown)` after it, but where a dry run ran it; and a prediction says where reads the
        plan makes only to find out whether it may run more at once (Node.probes, not shown)
        may let it. Each node is `str(node)` (Node.describe), a value that comes from another
        node's result that result once it has run, and till then a placeholder naming that
        node (`<RevParse HEAD>`). The plan's own reads (probes) aren't shown; a plan with
        nothing to run says so. After a dry run (`Plan (dry run)`: see execute), the writes
        it didn't make are where it chose them, each that `would run` (a batch of them as it
        would run), and the reads it left unknown come last, each `not run, after <the
        write>` it may read, or `not run, needs <the node>` whose result it needs; the writes
        an earlier dry run didn't make aren't shown. It runs nothing, and changes nothing."""
        if not self._ran:
            lines = ["Plan (predicted)"]
            predicted, sim = self._predict()
            for scheduled in predicted:
                lines += self._round_lines(scheduled, sim)
            if not predicted:
                lines.append("  (nothing to run)")
            if any(scheduled.probing for scheduled in predicted):
                lines.append("  (it may run more at once: what its probes read may let it)")
            return "\n".join(lines)
        lines = ["Plan (dry run)" if self._dry else "Plan"]
        for index, ran in enumerate(self._ran):
            lines += self._round_lines(ran, None, skipped=index >= self._last_run)
        recorded = {node for ran in self._ran[self._last_run :] for node in ran.nodes()}
        for node in self.order():
            if (
                type(node).reported
                and not node.done
                and node.error is None
                and node not in recorded
            ):
                lines += self._node_lines(node, 1, f": {self._outcome(node)}")
        return "\n".join(lines)

    def _round_lines(
        self, scheduled: _Round, sim: _Simulation | None, *, skipped: bool = False
    ) -> list[str]:
        """A round's lines in __str__: what it ran, with each node's outcome, and with
        `skipped`, what a dry run didn't make; or, with `sim`, what it would run."""

        def line(node: Node[object], depth: int, note: str = "") -> list[str]:
            if scheduled.outcomes is not None:
                note = f": {scheduled.outcomes[node]}{note}"
            elif sim is not None and sim.asked.get(node) is None:
                note = "  (alone: its inputs haven't run)"
            if sim is not None:
                note += self._adds_note(node)
            return self._node_lines(node, depth, note)

        found = [
            text
            for node in scheduled.settled
            if type(node).reported
            for text in line(node, 1, " (without running)")
        ]
        runs = [
            run
            for run in scheduled.runs
            if type(run.group[0]).reported and (sim is not None or run.started)
        ]
        # Each of its threads runs a group; the calling thread, its other groups in turn.
        workers = sum(run in scheduled.workers for run in runs)
        depth = 1
        if workers + any(run not in scheduled.workers for run in runs) > 1:
            found.append("  Parallel")
            depth = 2
        groups = [(run.group, depth) for run in runs]
        if skipped:  # after the groups that ran, as the run chose them
            groups += [(group, 1) for group in scheduled.skipped if type(group[0]).reported]
        for group, depth in groups:
            if len(group) == 1:
                found += line(group[0], depth)
                continue
            with self._using_client(group[0]):
                command = type(group[0]).describe_group(group, self)
            found.append(f"{'  ' * depth}Batch: {command}")
            found += [text for node in group for text in line(node, depth + 1)]
        return found

    def _node_lines(self, node: Node[object], depth: int, note: str) -> list[str]:
        """A node's line in __str__, `note` after it (after "(output shown)" for a node whose
        git takes the terminal), and if it expanded (see expand), how many nodes it added,
        each beneath it (where it ran is in its own round). A dry run that computes an
        expansion where its inputs are known would show it here."""
        indent = "  " * depth
        # Its git takes the terminal (Node.inherit_output), but as a dry run ran it.
        if node.inherit_output and node not in self._dry_made:
            note = f" (output shown){note}"
        if node.added is None:
            return [f"{indent}{node.describe()}{note}"]
        count = len(node.added)
        lines = [f"{indent}{node.describe()}: {count} node{'' if count == 1 else 's'}{note}"]
        # One that was in the plan already is shown where it runs, here as a placeholder.
        placed = self._returned_placed.get(node, set())
        return lines + [
            f"{indent}  {f'<{added.describe()}>' if added in placed else added.describe()}"
            for added in node.added
        ]

    def _adds_note(self, node: Node[object]) -> str:
        """What __str__ says after a node that may add nodes and hasn't run (see Node.adds):
        that what follows it may change, as it shows nothing it adds."""
        if not self._may_add(node):
            return ""
        return f"  (it may add {'reads' if node.adds == 'reads' else 'nodes'})"

    def _outcome(self, node: Node[object]) -> str:
        """What became of the node, as __str__ shows it."""
        if node.done:
            if isinstance(node, ErrorBoundary):
                result = resolved(node)
                if isinstance(result, PlanState) and result.failed:
                    return "contained failure"
            if node in self._as_if_answered:
                return f"ok{self._as_after(node)}"
            return node.describe_dry_run() if node in self._dry_made else "ok"
        if node.error is not None:
            status = "handled" if node in self._handled else "failed"
            return f"{status}: {type(node.error).__name__}{self._as_after(node)}"
        if node in self._would_run:
            return "would run"
        if node in self._unknown:
            why, other = self._unknown[node]
            # A Map left as it needs a failed read adds nothing this run: no note of it.
            note = "" if node in self._needs_failed else self._adds_note(node)
            return f"not run, {why} {other.describe()}{note}"
        return "interrupted" if node in self._interrupted else "not run"

    def _as_after(self, node: Node[object]) -> str:
        """What __str__ says after a read a dry run answered as if writes had run (see
        _as_if_answers): which."""
        writes = self._as_if_answered.get(node)
        if not writes:
            return ""
        return f" (as after {', '.join(write.describe() for write in writes)})"

    def _batchable(self) -> bool:
        """Whether two of the plan's nodes could share a group (one class and batch key)
        that starts a process."""
        keys = [
            self._key[node]
            for node in self.order()
            if type(node).reported and node in self._key and self._starts_process(node)
        ]
        return len(keys) > len(set(keys))

    def _ask(self, node: Node[object]) -> None:
        """Ask the node what the plan needs (once its inputs are done), unless asked already
        in this run. What it raises is its failure, kept until the plan reaches it (see
        _round): asking fails nothing."""
        if node in self._key or node in self._failing:
            return
        try:
            key, access = self._declared(node)
        # Whatever it raises is its failure.
        except Exception as error:  # noqa: BLE001
            self._failing[node] = error
            return
        self._key[node] = key
        self._access[node] = access

    def access(self, node: Node[object]) -> Access | None:
        """What a node declared it reads and writes, as it declared it when its inputs were
        done (in this run or an earlier one); None if it declared nothing, its inputs haven't
        run, or asking it raised (which fails it only when the plan reaches it)."""
        if all(input.done for input in _asked_after(node)):
            self._ask(node)
        return self._access.get(node)

    def _check_boundary_scopes(
        self,
        order: Sequence[Node[object]],
        owner: _Wrapping | None,
        shared_inputs: set[Node[object]],
        active: frozenset[_Wrapping] = frozenset(),
    ) -> None:
        """Claim body nodes before execution, including nodes added by expansion."""
        for node in order:
            if node in shared_inputs or isinstance(node, Value):
                continue
            if node in self._boundary_owners and self._boundary_owners[node] is not owner:
                raise PlanError("A body's nodes must be exclusive to it")
            self._boundary_owners[node] = owner
        before = set(shared_inputs)
        for node in order:
            if isinstance(node, _Wrapping) and node not in shared_inputs:
                if node in active:
                    raise PlanError("A body cannot contain the node it belongs to")
                child = Plan(self.git)
                for op in node.body:
                    # Placed, not added: it only orders the body to check it, and the nodes
                    # stay whosever they are (_CheckoutBody's body is another plan's ops).
                    child._place(op)
                body_order = child.order()
                if any(
                    member in before and not isinstance(member, Value) for member in child.ops
                ) or any(
                    member in order and member not in before and not isinstance(member, Value)
                    for member in body_order
                ):
                    raise PlanError("A body's nodes must be exclusive to it")
                self._check_boundary_scopes(body_order, node, before, active | {node})
            before.add(node)

    def _check_boundary_inputs(self, nodes: Iterable[Node[object]]) -> None:
        if any(node in self._boundary_inputs and not node.done for node in nodes):
            raise PlanError("A body's inputs must have completed before it runs")

    @record_plan_phase("Plan.check")
    def _check(self, left: list[Node[object]]) -> None:
        """Ask each node whose inputs are done whether the plan is wrong (Node.check),
        before anything runs."""
        if self._boundary_owner is not None or any(
            isinstance(node, _Wrapping) for node in self._order
        ):
            self._check_boundary_scopes(self._order, self._boundary_owner, self._boundary_inputs)
        for node in left:
            if all(input.done for input in _asked_after(node)):
                self._ask(node)
        for node in left:
            if node in self._key:
                with self._using_client(node):
                    node.check(self, self._order[: self._position[node]])

    def conflicts(self, first: Node[object], then: Node[object]) -> bool:
        """Whether the order of two nodes may matter: as they declared (see `access`), a
        node that declared nothing, or whose inputs haven't run, conflicting with every
        other. Without `safe_hooks`, so does a node that runs hooks (Node.runs_hooks), but
        with one of its own commute class, as declared."""
        return self._conflict(first, then, None)

    def _conflict(self, first: Node[object], then: Node[object], sim: _Simulation | None) -> bool:
        """`conflicts`, or, with `sim`, as a prediction knows them (see _round)."""
        if self.client_for(first) is not self.client_for(then):
            return True
        if self._may_add(first):
            return self._may_affect(first, then, sim)
        a, b = self._known(first, sim), self._known(then, sim)
        if a is None or b is None or a[1] is None or b[1] is None:
            return True
        return self._hooked(first, then) or a[1].conflicts(b[1])

    def _may_add(self, node: Node[object]) -> bool:
        """Whether the node may add nodes (Node.adds) and hasn't run: what it adds isn't
        known yet."""
        return node.adds is not None and node.added is None and not node.done

    def _may_affect(self, first: Node[object], then: Node[object], sim: _Simulation | None) -> bool:
        """Whether what `first`, which may add nodes and hasn't run, adds may conflict with
        `then`, after it: unless `then` writes nothing (if `first` may add only reads) or
        reads and writes nothing (if it may add any). Its own run is pure, so this is all
        that orders them; and what it adds takes its place, before `then`, which is judged
        against it once it's there."""
        if self.client_for(first) is not self.client_for(then):
            return True
        known = self._known(then, sim)
        if known is None or known[1] is None or self._hooked(first, then):
            return True
        access = known[1]
        return bool(access.writes) or (first.adds == "nodes" and bool(access.reads))

    def _hooked(self, first: Node[object], then: Node[object]) -> bool:
        """Whether, without safe_hooks, either runs hooks and they don't commute."""
        kinds = type(first), type(then)
        hooked = not self.safe_hooks and any(kind.runs_hooks for kind in kinds)
        commute = kinds[0].commute_class is not None and len({k.commute_class for k in kinds}) == 1
        return hooked and not commute

    @record_plan_phase("Plan.expand")
    def expand(self, node: Node[object], added: Node[object] | Sequence[Node[object]]) -> None:
        """Give the node (one that may add nodes: Node.adds), from its class's execute_group,
        the nodes `added` (a node, or a list or tuple of them) in place of a result: they're
        placed in its place in program order, before it (with the nodes they read that aren't
        before it already), and run as any others; once they're done, its result is theirs
        (that node's, or a list or tuple of theirs, in order), and once one fails, it fails
        with its error (see execute). A node in the plan already is used, not added again: one
        after the node moves before it. Raises PlanError, or does nothing, as set_result does;
        and, adding nothing, if one of them belongs to another plan (see _claim), if the nodes
        read the node, or if it may add only reads (Node.adds)
        and one it places that the plan has asked already may write (one it hasn't is asked
        as it's placed: see _declared)."""
        if node.adds is None:
            raise PlanError(f"{node!r} adds no nodes")
        one = isinstance(added, Node)
        nodes = (added,) if isinstance(added, Node) else tuple(added)
        with self._lock:
            if self._abandoned():
                return
            self._check_giving(node)
            # Entering: the node fails with the PlanError, as for any it adds wrongly.
            self._claim_entering(nodes)
            object.__setattr__(node, "_added", nodes)
            object.__setattr__(node, "_added_one", one)
            object.__setattr__(node, "_added_tuple", isinstance(added, tuple))
            try:
                self.order()
            except graphlib.CycleError as cycle:
                object.__setattr__(node, "_added", None)
                raise PlanError(f"{node!r} added a node that reads it") from cycle
            brought = _brought(node, self._position)
            if node.adds == "reads":  # what it places must only read (see _declared)
                for each in brought:
                    if each in self._key and not self._reads(each, self._access[each]):
                        object.__setattr__(node, "_added", None)
                        raise PlanError(_writes_message(node, each))
                self._reads_only.update((each, node) for each in brought)
            self._expanded.append(node)
            self._returned_placed[node] = {each for each in nodes if each in self._position}

    def set_result(self, node: Node[object], result: object) -> None:
        """Give the node its result (from its class's execute_group, or settle). Raises
        PlanError unless this plan is running the node (or settling it) now, and the node
        has no outcome yet. Does nothing in a group the plan abandoned (see Plan): the node
        stays interrupted."""
        self._give(node, done=True, result=result)

    def fail(self, node: Node[object], error: Exception) -> None:
        """Fail the node with `error` (from its class's execute_group, or settle). Raises
        PlanError, or does nothing, as set_result does."""
        self._give(node, done=False, error=error)

    def leave(self, node: Node[object]) -> None:
        """Leave the node, a member of the group running, without an outcome, as a halt
        would (from its class's execute_group, after another member failed: a batched write
        that stops at its first failure, in program order, as one at a time would). It hasn't
        run: PlanState lists it in `not_run`, and a retry runs it. Raises PlanError, or does
        nothing, as set_result does."""
        with self._lock:
            if self._abandoned():
                return
            self._check_giving(node)
            self._left.add(node)

    def skip(self, node: Node[object]) -> None:
        """Leave the node, a member of the group a dry run runs, without an outcome, as a
        write the dry run doesn't make (from its class's execute_group, where git can't say
        what it would do: see Node.dry_runs): it would run (PlanState.would_run). Raises
        PlanError outside a dry run, or as set_result does; does nothing as it does."""
        with self._lock:
            if self._abandoned():
                return
            if not self._dry_running:
                raise PlanError(f"{node!r} skipped outside a dry run")
            self._check_giving(node)
            self._would_run.add(node)
            self._unmade[node] = self._access.get(node)

    def copy_outcome(self, node: Node[object], other: Node[object]) -> None:
        """Give the node `other`'s outcome, its result or error (from settle). Raises
        PlanError, or does nothing, as set_result does. It doesn't count as reading `other`'s
        result (see __exit__)."""
        done = other.done and other.error is None
        result = other._result if done else None  # pyright: ignore[reportPrivateUsage]
        self._give(node, done=other.done, result=result, error=other.error)

    def _give(
        self,
        node: Node[object],
        *,
        done: bool,
        result: object = None,
        error: Exception | None = None,
    ) -> None:
        with self._lock:  # against the calling thread abandoning this one's group (_stop)
            if self._abandoned():
                return
            self._check_giving(node)
            set_outcome(node, done=done, result=result, error=error)

    def _abandoned(self) -> bool:
        """Whether the calling thread runs a group the plan abandoned (see _stop)."""
        run: _Run | None = getattr(self._threads, "run", None)
        return run is not None and run.abandoned

    def _check_giving(self, node: Node[object]) -> None:
        if node not in self._giving:
            raise PlanError(f"{node!r} isn't running in this plan")
        if node.done or node.error is not None:
            error = PlanError(f"{node!r} has its outcome already")
            set_outcome(node, done=False, error=error)  # its class's bug: it fails
            raise error

    def handled_failure(self, node: Node[object]) -> bool:
        """Whether this plan accepted the node's failure (see Node.on_failure)."""
        return node in self._handled

    def has_failure_handler(self, node: Node[object]) -> bool:
        """Whether a node may handle its failure before later work starts."""
        return self._failure_handler(node) is not None

    def ran_before(self, node: Node[object]) -> bool:
        """Whether the node (a probe too, not a Value) was done before this run, in a run of
        this plan (see _claim): what the caller did since, the plan can't see."""
        return node in self._done_before

    def _claim_entering(self, nodes: Iterable[Node[object]]) -> None:
        """Claim nodes arriving at the plan, looking no further under one it holds already:
        what was under that one was claimed with it, and anything the caller has hung under it
        since (an `after`) the run's own claim catches. Without this, adding a chain of nodes
        one at a time would walk the whole chain each time, which is quadratic in its length
        (see docs/plan.md, Complexity)."""
        self._claim(nodes, stopping_at_ours=True)

    def _claim(self, nodes: Iterable[Node[object]], *, stopping_at_ours: bool = False) -> None:
        """Make each node this plan's (`Node._plan`), and what it reads, and so on down, and
        refuse one that is another plan's: a node belongs to one plan.

        A plan resumes its own nodes within a run (and a Retry's body across its attempts),
        taking what they answered for the state of the repository, and nothing on a node says
        which plan answered it: so a node another plan
        answered would be a barrier this one never asks again (ran_before), giving that plan's
        answer as its own, and one another plan failed would simply be run a second time.
        Claiming a node as it enters, rather than refusing an outcome as a run starts, also
        catches the node given to two plans before either has run, which has no outcome yet
        to refuse. A Value runs in no plan, so it passes freely between them: it's how a
        caller gives one plan's answer to the next.

        What a node reads enters the plan with it, so `add` claims that too, and so on down
        (`_reached`). A run claims its whole order again, since an `after` may be added to a
        node that is in the plan already; each round claims what has since joined the order,
        as a Map's function may put a node in another's `after` while the plan runs, which no
        `add` sees; and `expand` claims what a node adds. It refuses before it claims
        anything, so a refusal leaves every node as it was."""
        taking: list[Node[object]] = []
        for node in _reached(nodes, stopping_at=self._owner if stopping_at_ours else None):
            if isinstance(node, Value):
                continue
            whose = node._plan  # pyright: ignore[reportPrivateUsage]
            if whose is not None and whose is not self._owner:
                raise PlanError(
                    f"{node!r} belongs to another plan: a plan takes fresh nodes"
                    " (Value(node.get()) carries an answer from one plan to the next)"
                )
            taking.append(node)
        for node in taking:
            node._plan = self._owner  # pyright: ignore[reportPrivateUsage]

    def _run(self, scheduled: _Round) -> None:
        """Run the round's groups, each by its class's execute_group: in the calling thread,
        one after another; or, where threads pay (see _workers), those that start a process
        each in a thread of its own, at once, and the rest in the calling thread, one after
        another. The groups are in program order of their first nodes. Once a write fails, a
        group that hasn't started runs only if a node of it comes before the round's first
        failed write in program order, as program order would have run it; the rest don't
        start (a read that fails fails alone: see execute). So groups that take turns, or
        run in the calling thread, leave what threads would, whichever of them runs first:
        only a group already running in a thread when the failure comes finishes, as does
        one that took the config lock before the failing group finished (which of a round's
        config writers takes it first is a race). Each group started weighs its cost, added
        in group order, so the plan's costs don't depend on which thread finished first.

        On an interrupt (KeyboardInterrupt or SystemExit, which reach the calling thread
        alone), no group starts that hasn't, the client's gits are stopped (stop_running) until
        the threads are done, and the nodes of the groups running then that it left with no
        outcome of their own are interrupted, not failed: what a git the plan stopped did is
        unknown."""
        runs, workers = scheduled.runs, scheduled.workers
        threads = [
            Thread(target=self._run_group, args=(run,), name="git_client.plan", daemon=True)
            for run in workers
        ]
        self._aborted = False
        self._halt = None
        try:
            for thread in threads:
                thread.start()
            for run in runs:
                if run not in workers:
                    self._run_group(run)
                    if run.raised is not None:
                        raise run.raised
            _join(threads)
        except _INTERRUPTS:
            unknown: list[Node[object]] | None = None
            try:
                with self._lock:
                    self._aborted = True
                    running = [run for run in runs if run.started and not run.finished]
                # Their nodes with no outcome yet: one they get from here on is the stop's.
                unknown = [node for run in running for node in _without_outcome(run.group)]
                self._stop(threads)
            finally:
                # Stopped, or interrupted again (Ctrl-C again): what the round's threads give
                # from here on is dropped (see _give). Those that finished give nothing more.
                with self._lock:
                    self._aborted = True
                    for run in runs:
                        run.abandoned = run.started
                if unknown is None:  # interrupted again before it could tell
                    unknown = [
                        n for run in runs if run.started for n in _without_outcome(run.group)
                    ]
                self._mark_interrupted(unknown)
            raise
        except BaseException:  # a bug's: the threads finish what they started, no more
            with self._lock:
                self._aborted = True
            _join(threads)
            raise
        finally:
            for run in runs:  # in group order
                if not run.started:
                    continue
                if type(run.group[0]).reported:
                    self._cost += run.cost
                else:  # a read to find out whether an optimization applies
                    self._probes += run.cost
        for run in workers:  # in group order: the first a thread raised
            if run.raised is not None:
                if isinstance(run.raised, _INTERRUPTS):
                    self._mark_interrupted(list(_without_outcome(run.group)))
                raise run.raised

    def _runs(self, groups: list[list[Node[object]]]) -> _Round:
        """The round's groups as runs, each with what it weighs, and those to run in threads
        (see _workers)."""
        # Whatever keys two groups write, the config is one file, and git before 2.56
        # (core.configLockTimeout) fails a write at once while another git has it locked: so
        # the groups that write it take turns, by the round's lock. And where a git can't read
        # the config while another replaces it (_WRITING_CONFIG_STOPS_READS), every group of a
        # round that writes it takes turns, as every git reads the config as it starts.
        config = threading.Lock()
        writes = [self._writes_config(group) for group in groups]
        every = _WRITING_CONFIG_STOPS_READS and any(writes)
        runs = [
            _Run(group, self._group_cost(group), config if every or w else None)
            for group, w in zip(groups, writes, strict=True)
        ]
        return _Round(runs, self._workers(runs))

    def _workers(self, runs: list[_Run]) -> list[_Run]:
        """The groups to run each in a thread of its own: those that start a process but the
        first, which the calling thread runs, if overlapping them saves more than starting
        their threads costs; else none. Run at once, the round weighs its longest part: the
        calling thread's groups, a thread's group, or the groups that take turns wherever
        they run (those that write the config; see _runs); so the saving is what all the
        groups weigh less that. None in a round with a group whose git takes the terminal
        (_shows_output): every group of it runs in the calling thread, one after another."""
        if any(self._shows_output(run.group) for run in runs):
            return []
        workers = [run for run in runs if self._starts_process(run.group[0])][1:]
        calling = sum(run.cost for run in runs if run not in workers)
        in_turn = sum(run.cost for run in runs if run.config is not None)
        longest = max([calling, in_turn, *(run.cost for run in workers)])
        saving = sum(run.cost for run in runs) - longest
        return workers if saving > plan_cost.thread_start() * len(workers) else []

    def _shows_output(self, group: list[Node[object]]) -> bool:
        """Whether the group's git takes the tool's terminal (Node.inherit_output): never in a
        dry run, whose gits capture their output."""
        return not self._dry_running and any(node.inherit_output for node in group)

    def _writes_config(self, group: list[Node[object]]) -> bool:
        """Whether a node of the group writes any of the config, or declared nothing."""
        for node in group:
            access = self.access(node)
            if access is None or any(write.overlaps(CONFIG) for write in access.writes):
                return True
        return False

    def _run_group(self, run: _Run) -> None:
        """Run the group by its class's execute_group, in this thread, unless the round was
        interrupted: an Exception fails its members left without an outcome, and so does
        giving them none; any other is kept in `run.raised`, for the calling thread to raise
        (see _run). A group that writes the config waits for its turn first (see _Run)."""
        if run.config is None:
            self._run_group_now(run)
            return
        acquired = False
        try:
            # In steps, so Ctrl-C reaches the calling thread on Windows (see _join); inside the
            # try, so one between taking the lock and running doesn't leave it held.
            while not acquired:
                acquired = run.config.acquire(timeout=_STOP_STEP)
            self._run_group_now(run)
        finally:
            if acquired:
                run.config.release()

    def _run_group_now(self, run: _Run) -> None:
        """_run_group's work, once the group's turn has come: none if the round was
        interrupted, or a write before all of the group's nodes has failed (see _run)."""
        with self._lock:
            if self._aborted:
                return
            if self._halt is not None and all(
                self._position[node] > self._halt for node in run.group
            ):
                return  # program order halts before it
            run.started = True
        group = run.group
        with self._lock:
            self._left.difference_update(group)
        # A read answered as if writes had run, its twin in its place (see _as_if_answers).
        twins = {self._as_if[n][0]: n for n in group if n in self._as_if and self._dry_running}
        members = [self._as_if[n][0] if n in self._as_if and twins else n for n in group]
        self._giving = set(members)
        self._threads.run = run
        failure: Exception | None = None
        try:
            with self._using_client(group[0]):
                type(members[0]).execute_group(members, self)
        # Whatever it raises is its members' failure.
        except Exception as error:  # noqa: BLE001
            failure = error
        except BaseException as raised:  # noqa: BLE001  # an interrupt, or a bug: not finished
            run.raised = raised
            return
        finally:
            self._giving = set()
            self._threads.run = None
        with self._lock:
            if run.abandoned:
                return
            for twin, node in twins.items():
                if twin in self._left:
                    self._left.add(node)
                elif twin.done or twin.error is not None:
                    self._as_if_answered[node] = self._as_if[node][1]
                    set_outcome(node, done=twin.done, result=resolved(twin), error=twin.error)
            for node in _without_outcome(group):
                if node in self._left or node in self._would_run:
                    continue  # left, as a halt would leave it, whatever failed (see leave)
                if node.added is not None:
                    continue  # it added nodes (expand): its result is theirs
                if failure is not None:
                    error = failure
                else:
                    error = PlanError(f"{node!r} was given no result")
                set_outcome(node, done=False, error=error)
            run.finished = True
            failed = [self._position[node] for node in group if self._halts(node)]
            if self._halt is not None:
                failed.append(self._halt)
            self._halt = min(failed, default=None)

    def _stop(self, threads: list[Thread]) -> None:
        """Stop the client's gits until the threads have finished: a group may start another
        git after its first is stopped, if it doesn't check `aborting`. A group running pure
        Python can't be stopped, so this waits for it, unless it's interrupted (Ctrl-C
        again), which abandons it (see _run)."""
        while any(thread.is_alive() for thread in threads):
            for git in {self._default_git, *self._clients.values()}:
                git.stop_running()
            _join(threads, timeout=_STOP_STEP)

    def _mark_interrupted(self, nodes: list[Node[object]]) -> None:
        """Mark the nodes still without a result interrupted, dropping any error they got
        since (see _run)."""
        for node in nodes:
            if not node.done:
                set_outcome(node, done=False)
                self._interrupted.add(node)


class _Wrapping(Effect[PlanState]):
    """A node holding a body of its own: nodes that a plan of this node's runs, and that the
    plan around it never places (`ErrorBoundary`, `Retry`). The body is this node's alone, so
    no node outside it may be in it (see Plan._check_boundary_scopes), and it may read nodes
    of the plan around it that are done already, given in `after`.

    The library's own base: neither of the two inherits the other (a boundary contains a
    failure, a retry runs the body again, and a caller wanting both says so), and nothing
    inherits from `Retry`."""

    def __init__(
        self,
        body: Iterable[Node[object] | WithGit],
        *,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(after)
        self.body = tuple(body)

    @override
    def enclosed(self) -> Iterable[Node[object]]:
        """The body: it enters the plan with this node, though only a plan of this node's
        ever runs it, so the plan claims it (see Plan._claim)."""
        return _root_nodes(self.body)

    def _described_body(self) -> str:
        return ", ".join(
            node.describe() if isinstance(node, Node) else "WithGit" for node in self.body
        )

    def _run_body(self, plan: Plan) -> PlanState:
        raise NotImplementedError  # pragma: no cover - each subclass runs its body its way

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            plan.set_result(node, node._run_body(plan))


class ErrorBoundary(_Wrapping):
    """Run a fail-fast body, containing ordinary failures within it.

    The body follows the enclosing plan's optimization setting. Its groups cannot
    share a round with work outside the boundary.

    The result describes the body's execution, including failures and skipped nodes.
    The enclosing plan continues after the boundary. The body may depend on completed
    inputs from the enclosing plan; give those in `after`. Access body results through
    the boundary's result or read completed nodes after execution.
    """

    @override
    def describe(self) -> str:
        return f"Error boundary [{self._described_body()}]"

    @override
    def _run_body(self, plan: Plan) -> PlanState:
        return plan._execute_boundary(self)  # pyright: ignore[reportPrivateUsage]


class Retry(_Wrapping):
    """Run the body again where it fails with an error the caller says may be retried.

    `Retry(body, on=ConfigLockedError)` runs `body` as a plan of its own; if it fails and
    every failure is one of `on`, it runs it again, up to `attempts` runs in all (2 by
    default, so one retry), waiting `wait(attempts so far)` seconds in between if `wait` is
    given (`linear_backoff`, `exponential_backoff`, or a callable of the caller's). The body
    plan resumes, so a retry runs the nodes that failed and those that didn't run, never what
    succeeded.

    `Retry(body, policy=...)` takes the three as one `RetryPolicy` instead, which a tool
    settles once and shares across its plans. The library ships no policy and no node declares
    one: see `git_client.plan.retrying` for why lock contention, the obvious candidate, is
    answered below a plan rather than by retrying a node.

    Either `on` or a `policy` is required, and there are no retries without a
    `Retry`: the library judges nothing
    about which errors are safe to run again, since only the caller knows what its nodes
    leave behind when they fail (the maintainer, 2026-12-05). Naming an error says that a
    node of this body failing with it changed nothing a second run would repeat. A
    `GitTimeoutError` from a `Commit` is not such an error: the commit may have landed. A node
    interrupt (Ctrl-C) ends the body's run as the `KeyboardInterrupt` or `SystemExit` itself,
    which this node doesn't catch, so nothing is retried then; nor is a `PlanError`, which says
    the plan itself is wrong rather than that git refused.

    It doesn't contain the failure it gives up on: once the attempts are spent, the body's
    `ExecutionException` fails this node, halting the plan around it as a write's failure
    does. `ErrorBoundary([Retry(body, on=...)])` both retries and contains.
    """

    def __init__(
        self,
        body: Iterable[Node[object] | WithGit],
        *,
        on: type[Exception] | tuple[type[Exception], ...] | None = None,
        attempts: int | None = None,
        wait: Wait | None = None,
        policy: RetryPolicy | None = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(body, after=after)
        if policy is not None:
            if on is not None:
                raise ValueError("Retry takes the errors to retry `on`, or a `policy`, not both")
            if attempts is not None or wait is not None:
                raise ValueError("a policy carries its own attempts and wait")
            self.policy = policy
        elif on is not None:
            # A RetryPolicy takes one error class or a tuple, and refuses none, attempts under
            # 1 and a wait that isn't callable, so both forms are checked in the one place.
            self.policy = (
                RetryPolicy(on, wait=wait) if attempts is None else RetryPolicy(on, attempts, wait)
            )
        else:
            raise ValueError("Retry takes the errors to retry `on`, or a `policy`")

    @property
    def on(self) -> tuple[type[Exception], ...]:
        """The errors this may retry (its policy's, always a tuple)."""
        return self.policy.errors

    @property
    def attempts(self) -> int:
        """How many runs of the body in all (its policy's)."""
        return self.policy.attempts

    @override
    def describe(self) -> str:
        named = "/".join(error.__name__ for error in self.on)
        return f"Retry [{self._described_body()}] on {named}"

    def _may_retry(self, state: PlanState) -> bool:
        """Whether to run the body again, given where its run stands: only if every failure
        is an error `on` names. Every one, since a plan resumes all of what it hasn't done
        rather than a chosen failure, so one error the caller didn't name would be run again
        with the rest. An interrupt doesn't reach here at all: it leaves the body's run as the
        KeyboardInterrupt or SystemExit itself, which _execute_retry doesn't catch."""
        return all(isinstance(error, self.policy.errors) for error in state.failed.values())

    @override
    def _run_body(self, plan: Plan) -> PlanState:
        return plan._execute_retry(self)  # pyright: ignore[reportPrivateUsage]


class _CheckoutBody(ErrorBoundary):
    """Contain the original execution so restoration nodes get their turn."""

    def __init__(self, body: Plan) -> None:
        super().__init__(body.ops)
        self._body = body
        self.failure: BaseException | None = None

    @override
    def _run_body(self, plan: Plan) -> PlanState:
        try:
            self._body._execute(dry_run=False)  # pyright: ignore[reportPrivateUsage]
        except BaseException as error:  # noqa: BLE001 - restore even on interruption
            self.failure = error
            if isinstance(error, ExecutionException):
                return error.state
            return PlanState(ran=(), failed={}, not_run=())
        return self._body.state()


@dataclass(eq=False)
class _Run:
    """A group of a round, what it weighs, and how far it got (see Plan._run)."""

    group: list[Node[object]]
    cost: float
    # The round's lock the groups that take turns take it by (those that write the config,
    # and on Windows every group of a round with one: see Plan._runs), or None.
    config: threading.Lock | None = None
    started: bool = False
    finished: bool = False  # it gave every member an outcome
    raised: BaseException | None = field(default=None, repr=False)  # not an Exception
    abandoned: bool = False  # by the calling thread, after an interrupt (see Plan._run)


@dataclass(eq=False)
class _Round:
    """A round's groups, as runs, and those it runs each in a thread of its own (see
    Plan._run): what it ran, or would (see Plan._predict)."""

    runs: list[_Run]
    workers: list[_Run]
    # The nodes given an outcome without running, as it chose its groups (see Plan._round).
    settled: list[Node[object]] = field(default_factory=list[Node[object]])
    # What became of each of its nodes (see Plan._outcome), once the run that ran it ended.
    outcomes: dict[Node[object], str] | None = None
    # Predicted: whether it runs probes that read (see _probes).
    probing: bool = False
    # In a dry run: the groups it chose that the run didn't make (see Plan.execute).
    skipped: list[list[Node[object]]] = field(default_factory=list[list[Node[object]]])

    def nodes(self) -> list[Node[object]]:
        """The nodes it gave an outcome without running, then those of its groups that
        started, then those a dry run didn't make."""
        started = (node for run in self.runs if run.started for node in run.group)
        return [*self.settled, *started, *(node for group in self.skipped for node in group)]


@dataclass(eq=False)
class _Simulation:
    """A run the plan predicts (see Plan._predict): the nodes it takes to have finished, and
    what it asked of each (see Plan._known)."""

    finished: set[Node[object]] = field(default_factory=set[Node[object]])
    asked: dict[Node[object], tuple[Hashable, Access | None] | None] = field(
        default_factory=dict[Node[object], tuple[Hashable, Access | None] | None]
    )


def _finish_expanded(left: list[Node[object]], sim: _Simulation) -> list[Node[object]]:
    """The nodes of `left` that `sim` hasn't finished, once it has finished each that
    expanded (Plan.expand) whose added nodes are done or finished: it runs no group of its
    own (see Plan._complete). In program order, so one added by another is finished first."""
    for node in left:
        if node.added is not None and all(each.done or each in sim.finished for each in node.added):
            sim.finished.add(node)
    return [node for node in left if node not in sim.finished]


def _probes(scheduled: _Round) -> bool:
    """Whether the round runs probes (Node.probes: a class that isn't `reported`) that read
    something (weigh more than their nodes' base)."""
    return any(
        not type(run.group[0]).reported and run.cost > plan_cost.node_base_cost * len(run.group)
        for run in scheduled.runs
    )


def _plan_misuse(error: BaseException) -> bool:
    """Whether a direct or scoped failure indicates an invalid Plan."""
    if isinstance(error, ExecutionException):
        return any(_plan_misuse(failure) for failure in error.failures.values())
    if isinstance(error, BaseExceptionGroup):
        group = cast(BaseExceptionGroup[BaseException], error)
        return any(_plan_misuse(failure) for failure in group.exceptions)
    return isinstance(error, PlanError)


def _fails_alone(node: Node[object], error: Exception) -> bool:
    """Whether the node, failing with `error`, fails alone (see Plan.execute): a read
    (Node.pure), unless the error is a PlanError, the caller's plan's bug (a Map that may
    add only reads adding a write, a cycle), which halts the plan as a write's failure
    does."""
    return node.pure and not isinstance(error, PlanError)


def _without_outcome(group: list[Node[object]]) -> list[Node[object]]:
    return [node for node in group if not node.done and node.error is None]


def _config_follows_branch(git: Git) -> bool:
    """Whether git's config, as `config_list` reads it, may depend on HEAD's branch: it has
    an `includeIf "onbranch:..."` (any case: a superset of what git takes as one)."""
    return any(key.lower().startswith("includeif.onbranch:") for key in config_list(git))


def _join(threads: list[Thread], timeout: float | None = None) -> None:
    """Wait for the threads (at most about `timeout` seconds in all), in steps short enough
    for Ctrl-C to reach the calling thread on Windows, where waiting on a lock doesn't let it
    in."""
    waited = 0.0
    for thread in threads:
        while thread.is_alive() and (timeout is None or waited < timeout):
            thread.join(_STOP_STEP)
            waited += _STOP_STEP


def _scoped_roots(scope: WithGit) -> Iterator[tuple[Node[object], Git]]:
    """Flatten explicit roots while preserving their scopes and program order."""
    for node in scope.nodes:
        if isinstance(node, WithGit):
            yield from _scoped_roots(node)
        else:
            yield node, scope.git


def _placed_before(node: Node[object]) -> Iterator[Node[object]]:
    """The nodes program order places before `node`: its inputs, the nodes it added, then its
    probes."""
    return itertools.chain(_read_by(node), node.probes())


def _reached(
    nodes: Iterable[Node[object]], *, stopping_at: Plan | None = None
) -> Iterator[Node[object]]:
    """`nodes`, and every node they reach, once each, in no particular order: what enters a
    plan with them (Plan._claim). Each node says what that is, rather than this knowing one
    class from another: what program order places before it (`_placed_before`), and what it
    holds that takes no place there (`Node.enclosed`: an error boundary's body). It takes a
    graph that reads itself, which `Plan.order` is the one to refuse (graphlib.CycleError).

    With `stopping_at`, it yields a node that plan holds already but doesn't look under it:
    what was there was reached when that node was, so an `add` needn't walk it again (see
    Plan._claim_entering)."""
    seen: set[Node[object]] = set()
    pending = list(nodes)
    while pending:
        node = pending.pop()
        if node in seen:
            continue
        seen.add(node)
        yield node
        whose = node._plan  # pyright: ignore[reportPrivateUsage]
        if stopping_at is not None and whose is stopping_at:
            continue
        pending.extend(_placed_before(node))
        pending.extend(node.enclosed())


def _root_nodes(ops: Iterable[Node[object] | WithGit]) -> Iterator[Node[object]]:
    """The nodes the ops put in a plan: each node itself, and each scope's roots (those of
    the scopes nested in it too)."""
    for op in ops:
        if isinstance(op, WithGit):
            yield from (node for node, _ in _scoped_roots(op))
        else:
            yield op


def _asked_after(node: Node[object]) -> Iterable[Node[object]]:
    """The nodes that must be done before the plan asks `node` what it accesses: the inputs
    its questions read (Node.asked_after); none for a Map that may add nodes, whose questions
    don't read them, so that it's known at once to read and write nothing, and its inputs'
    readers judged against what it may add (see Plan._may_affect), not barred."""
    return () if isinstance(node, Map) and node.adds is not None else node.asked_after()


def _read_by(node: Node[object]) -> Iterator[Node[object]]:
    """The nodes whose results `node` reads: its inputs, then the nodes it added, if it
    expanded (see Plan.expand)."""
    return itertools.chain(node.inputs(), node.added or ())


def _writes_message(adder: Node[object], node: Node[object]) -> str:
    """The error of a node `adder`, which may add only reads, placed though it may write."""
    return (
        f"{adder!r} added {node!r}, which may write: one that may add a write takes"
        " adds_writes=True"
    )


def _brought(node: Node[object], old: dict[Node[object], int]) -> list[Node[object]]:
    """The nodes not done that the nodes `node` added (`old`: program order before it added
    them) place before it: those, and what they read, that weren't before it, new to the plan
    or after it (moving before it)."""
    # `old` is the order as the round began. So where two nodes expand in one round, and the
    # later gives a node the earlier placed (new to the plan, or moved from after both), it
    # counts as the later one's though the earlier placed it first: if the later may add only
    # reads, a write there fails with a PlanError it needn't, but nothing runs out of order.
    limit = old[node]
    brought: list[Node[object]] = []
    seen: set[Node[object]] = set()
    stack = list(node.added or ())
    while stack:
        each = stack.pop()
        if each in seen or each.done or old.get(each, limit) < limit:
            continue
        seen.add(each)
        brought.append(each)
        stack.extend(_placed_before(each))
    return brought
