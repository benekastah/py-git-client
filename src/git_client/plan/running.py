"""The plan: its nodes in program order, run in rounds."""

# The plan and its nodes share their outcomes (_done, _error, _set...), private to the package.
# pyright: reportPrivateUsage=false

import graphlib
import itertools
from collections.abc import Generator, Hashable

from git_client.client import Arg, Git, Started, stop_together
from git_client.plan.nodes import Effect, ExecutionException, Node, PlanError, PlanState
from git_client.plan.resources import Access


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
    round checks each node left against every one left before it, so a round costs O(n²)
    for n nodes, and a plan O(n³) at worst over its rounds: fine for the hundreds of nodes
    a tool's plan has, not for millions.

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

        The first failure halts the plan: the processes the round started together are
        collected, nothing more starts, and ExecutionException says where the plan stands
        (`state`: what ran, failed and didn't run; see `state()`).

        Run again, it resumes: it runs what failed (each failed group again, whole) and what
        didn't run, and nodes added since; what succeeded isn't repeated. That isn't program
        order: what's left runs after everything the earlier run did, so a push that failed
        before a later change of its remote's URL, which succeeded, goes to the new URL. A
        group that partly applied before it failed runs again whole: a push of a branch
        already up to date is harmless, but a ref update that checks the old value fails, as
        the ref has changed. A node done earlier still counts where it is in program order
        for what it wrote (see `access`)."""
        order = self.order()
        self._position = {node: index for index, node in enumerate(order)}
        self._order = order
        left = [node for node in order if not node._done]
        for node in left:
            object.__setattr__(node, "_error", None)
        for node in left:  # asked again, once their inputs are done: they may change
            self._access.pop(node, None)
            self._key.pop(node, None)
        self._check(left)
        groups_of: dict[Node[object], list[Node[object]]] = {}
        while left:
            groups = self._round(left)
            for group in groups:
                groups_of.update((node, group) for node in group)
            self._run(groups)
            if any(node._error is not None for node in left):
                break  # the first failure halts the plan
            still = [node for node in left if not node._done and node._error is None]
            # Each round finishes at least one node: the first left (all before it have
            # finished), or the reads that run before it. So this is a bug's, never a plan's.
            if len(still) == len(left):
                raise PlanError(f"no node of {left!r} could run")
            left = still
        state = self.state()
        if state.failed:
            first = next(iter(state.failed))
            group = groups_of.get(first, [first])
            raise ExecutionException(first, group, state) from state.failed[first]

    def state(self) -> PlanState:
        """Where the plan stands: what ran, failed and didn't run (see PlanState)."""
        order = [node for node in self.order() if type(node).reported]
        return PlanState(
            ran=tuple(node for node in order if node._done),
            failed={node: node._error for node in order if node._error is not None},
            not_run=tuple(node for node in order if not node._done and node._error is None),
        )

    def _round(self, left: list[Node[object]]) -> list[list[Node[object]]]:
        """The groups to run now, of the nodes `left` (in program order): see Plan. Skips
        a node whose input failed, and fails one whose questions raise."""
        may_run: list[Node[object]] = []
        before: list[Node[object]] = []  # the nodes left before this one
        for node in left:
            if all(input._done for input in node.inputs()):
                if not self._ask(node):
                    continue
                if not any(self._conflict(earlier, node) for earlier in before):
                    if node.settle(self, self._order[: self._position[node]]):
                        continue  # given its outcome: finished
                    may_run.append(node)
            before.append(node)
        if not self.reorder:
            may_run = may_run[:1]
        reads = [node for node in may_run if (access := self._access[node]) and not access.writes]
        groups: dict[Hashable, list[Node[object]]] = {}
        for node in reads or may_run:
            groups.setdefault(self._key[node], []).append(node)
        return list(groups.values())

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
            node._fail(error)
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
        if node not in self._access and all(input._done for input in node.inputs()):
            self._ask(node)
        return self._access.get(node)

    def _check(self, left: list[Node[object]]) -> None:
        """Ask each node whose inputs are done whether the plan is wrong (Node.check),
        before anything runs."""
        for node in left:
            if all(input._done for input in node.inputs()):
                self._ask(node)
        for node in left:
            if node in self._key:
                node.check(self, self._order[: self._position[node]])

    def conflicts(self, first: Node[object], then: Node[object]) -> bool:
        """Whether the order of two nodes may matter: as they declared (see `access`), a
        node that declared nothing, or whose inputs haven't run, conflicting with every
        other. Without `safe_hooks`, so does a node that runs hooks (Node.runs_hooks), but
        with one of its own commute class (pushes), as declared."""
        a, b = self.access(first), self.access(then)
        if a is None or b is None:
            return True
        kinds = type(first), type(then)
        hooked = not self.safe_hooks and any(kind.runs_hooks for kind in kinds)
        commute = kinds[0].commute_class is not None and len({k.commute_class for k in kinds}) == 1
        return (hooked and not commute) or a.conflicts(b)

    def _conflict(self, earlier: Node[object], node: Node[object]) -> bool:
        return self.conflicts(earlier, node)

    def start(self, *args: Arg) -> Started:
        """Start git with `args` for a node's execute_group, to collect later (Started),
        through the plan's client: on Ctrl-C, the plan stops every process it started this
        way, together."""
        started = Started(self.git, *args, together=True)
        self._started.append(started)
        return started

    def _run(self, groups: list[list[Node[object]]]) -> None:
        """Run the groups: start each one's processes, then collect each (see
        Node.execute_group). On an interrupt, stop every process started."""
        running: list[tuple[list[Node[object]], Generator[None]]] = []
        self._started = []
        try:
            for group in groups:
                try:
                    steps = type(group[0]).execute_group(group, self)
                    if steps is not None:
                        running.append((group, steps))
                        next(steps, None)
                # Whatever it raises is its members' failure.
                except Exception as error:  # noqa: BLE001
                    _fail(group, error)
            for group, steps in running:
                try:
                    for _ in steps:
                        pass
                except Exception as error:  # noqa: BLE001
                    _fail(group, error)
        except BaseException:
            try:
                stop_together([process.stopping for process in self._started])
            finally:
                for _, steps in running:
                    steps.close()  # which stops any process left
            raise
        for group in groups:
            for node in group:
                if not node._done and node._error is None:
                    node._fail(PlanError(f"{node!r} was given no result"))


def _fail(group: list[Node[object]], error: Exception) -> None:
    """Fail the group's members left without a result with `error`."""
    for node in group:
        if not node._done:
            node._fail(error)
