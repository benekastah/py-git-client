"""A plan's nodes: what every node has, plain values, derived ones, and effects."""

import os
from collections.abc import Callable, Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PurePath
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Self, cast, get_args, overload, override

from git_client.client import check_spread
from git_client.performance import measure_detail
from git_client.plan import cost as plan_cost
from git_client.plan.resources import Resource
from git_client.revisions import AllParents, Rev, SymmetricDifference, revision_arg, walk_arg

if TYPE_CHECKING:
    from git_client.plan.running import Plan
    from git_client.plan.would_be import State, WouldBe


class PlanError(Exception):
    """What a plan raises for itself, rather than git."""


class NotExecuted(PlanError):
    """`get()` on a node that has no result: it hasn't run, or it failed (chained from its
    error)."""


@dataclass(frozen=True)
class PlanState:
    """Where a plan's run stands, for a tool to tell its user what to do (and for a tool's
    tests to build, with an ExecutionException, giving the three fields first): the nodes that
    ran (`ran`, whose results are readable), those that failed (`failed`, with each one's
    error), those that didn't run (`not_run`: after a write that failed, or needing a read
    that failed), and those a Ctrl-C (or SystemExit) stopped as
    they ran or settled (`interrupted`: what they did is unknown; a push may have updated the remote, or some
    of its branches), and, after a dry run (see Plan.execute), the writes it didn't make
    (`would_run`: in `not_run` otherwise), each in program order (but Values); `irreversible`
    are the nodes that ran, or may have, that can't be undone (e.g. a push); `initial_cost`
    and `optimized_cost` are the plan's (see Plan.report). A retry runs the interrupted nodes
    again, as it does the ones that failed, and a run after a dry run those that would run.
    `handled` records errors accepted by a failure callback. Those nodes are neither
    retried nor counted as successful results."""

    ran: tuple[Node[object], ...]
    failed: Mapping[Node[object], Exception]
    not_run: tuple[Node[object], ...]
    initial_cost: float = 0.0
    optimized_cost: float = 0.0
    interrupted: tuple[Node[object], ...] = ()
    would_run: tuple[Node[object], ...] = ()
    handled: Mapping[Node[object], Exception] = field(
        default_factory=dict["Node[object]", Exception]
    )

    @property
    def irreversible(self) -> tuple[Node[object], ...]:
        """The nodes that ran, or were interrupted as they ran, that can't be undone
        (Node.irreversible)."""
        return tuple(node for node in self.ran + self.interrupted if node.irreversible)


class ExecutionException(PlanError):
    """A node failed (see Plan.execute: a read alone, a write halting the plan), raised as
    the run ends: `node` is the first that failed in program order, and `group` the nodes it
    ran with; the exception is chained from its error. `state` says what ran, failed and didn't run (`failures` is its `failed`). A
    node's `batch_key`, `reads` or `writes` that raises fails that node, once every node
    before it in program order has finished; what its `check` or `settle` raises propagates
    out of `Plan.execute` as it is.

    A tool's tests can build one as a plan raises it, for its code that handles one:
    `ExecutionException(node, [node], PlanState(ran=(), failed={node: error}, not_run=()))`,
    for any node (e.g. `RevParse("main")`, which needn't have run): chained from
    `state.failed[node]` already (`__cause__`), as `raise ... from` would; KeyError if `node`
    isn't in `state.failed`."""

    def __init__(self, node: Node[object], group: Sequence[Node[object]], state: PlanState) -> None:
        super().__init__(f"{node!r} failed: {state.failed[node]}")
        self.node = node
        self.group = tuple(group)
        self.state = state
        self.__cause__ = state.failed[node]

    @property
    def failures(self) -> Mapping[Node[object], Exception]:
        """Each node that failed, and its error."""
        return self.state.failed


# What a node holds that is its outcome rather than an argument. Named rather than taken to be
# every underscored attribute, since two classes keep an argument under one (`Map._inputs`,
# `CompareReplayedTrees._count`): a field left out of this list goes into the key, so nodes
# differ and simply don't group, which is the safe way to be wrong. `after` is an argument, so
# it isn't here: only an Effect takes one, and Effect keys itself, but were a read ever to take
# one, a list won't hash and the node would group with nothing rather than with a node ordered
# after something else.
_NOT_AN_ARGUMENT = frozenset(
    {
        "_done",
        "_error",
        "_result",
        "_failure_handler",
        "_read",
        "_plan",  # whose plan it is, not what it asks for (Plan._claim)
    }
)


def fields_key(node: Node[object]) -> Hashable:
    """`node`'s arguments, for `Node.batch_key`: each field but its outcome and `after`, with
    a lifted argument unwrapped to the value it holds, since `lift` wraps a plain argument in
    a `Value` and every node compares by identity (`eq=False`), so two nodes given the same
    argument would never match. A field that won't hash (a dict, a list) gives `id(node)`
    instead, so the node groups with nothing, as it did before this was its key."""
    parts: list[tuple[str, object]] = []
    for name, held in sorted(vars(node).items()):
        if name in _NOT_AN_ARGUMENT:
            continue
        # A lifted plain argument is this node's own; a real input node stays itself, so two
        # nodes reading what different nodes produce don't match (their results may differ).
        value: object = cast("Value[object]", held).value if type(held) is Value else held
        try:
            hash(value)
        except TypeError:
            return id(node)
        parts.append((name, value))
    return tuple(parts)


class Node[T]:
    """One value or operation of a plan, giving a `T` once it has run.

    A subclass says which nodes it reads (`inputs`), which resources it reads and writes
    (`reads`, `writes`), which nodes may run together (`batch_key`, and the class: nodes of
    different classes never share a group), and how a group runs (`execute_group`, which
    calls the library's typed functions). Nodes compare by identity, frozen ones too.

    `str(node)` is the node in a few words, in git's terms (`describe`), as a plan's
    description shows it (see `Plan.__str__`).

    Not for subclassing outside the library yet: a caller makes the library's nodes, and
    reads `get()`, `done`, `error` and `irreversible`. The rest (the hooks above, `check`,
    `settle`, `probes`, `enclosed`, `describe`, `describe_group`, the cost and hook class attributes,
    `adds`, `added`, `logged_if_unused`) is the library's own, and may change in any release.
    """

    _failure_handler: Callable[[Exception], bool | None] | None = None

    def on_failure(self, handler: Callable[[Exception], bool | None]) -> Self:
        """Attach a callback to this node and return it.

        Return True to handle a failure and continue independent work. The callback
        runs in the calling thread during real execution and should leave Git alone.
        ErrorBoundary contains body failures and uses the callback for notification.
        """
        object.__setattr__(self, "_failure_handler", handler)
        return self

    reported: ClassVar[bool] = True
    """Whether PlanState lists the node (not a Value, done from the start)."""

    pure: bool = True
    """Whether a dry run runs the node (see Plan.execute): it changes nothing, and is wanted
    for its result alone. An Effect isn't; nor would a read that had to be made for its own
    sake, which a dry run wouldn't make either. The class says it, not an instance: one node
    can't be both, so such a read would be a class whose `pure` is False. A pure node that
    fails fails alone, leaving what needs its result (but with a PlanError, a bug in the
    caller's plan); one that isn't halts the plan."""

    dry_runs: ClassVar[bool] = False
    """Whether a dry run runs a group of the class, though it isn't pure, as its git's own
    dry run (its execute_group asks `Plan.dry_run`), which changes nothing and runs no hook,
    and whose result is what it would do (Fetch's `fetch --dry-run`): where git can't say,
    its execute_group gives the node no outcome (`Plan.skip`), and it would run, as an Effect
    with no dry run of its own does. A read after it that may read what it writes, or a node
    needing it after `skip`, is left unknown, as after any write a dry run doesn't make (but
    as `would_be` says: see `as_if`); one
    needing its result runs, and runs again in the next run that isn't dry, where the node
    runs for real."""

    irreversible: bool = False
    """Whether the node's operation can't be undone (e.g. a push): see PlanState. A class says
    it of its nodes, or a node of itself (e.g. a `reset --hard`'s, not another reset's)."""

    inherit_output: bool = False
    """Whether the node's git takes the tool's terminal (its typed function's
    `inherit_output`): git's output, and its input for prompts, are the tool's as it runs. Such
    a node is a group of its own, and runs in the calling thread, in a round that runs no other
    group at the same time (see Plan, and docs/plan.md, Live output); but in a dry run, whose
    gits capture their output."""

    runs_hooks: ClassVar[bool] = False
    """Whether any hook can run as part of the node's operation (see githooks): with
    `Plan(safe_hooks=False)`, such a node conflicts with every node, but those of its own
    `commute_class`."""

    commute_class: ClassVar[str | None] = None
    """Nodes that run hooks but still commute among themselves with
    `Plan(safe_hooks=False)` (pushes: a batched push runs its pre-push hook once, which is
    accepted), as their declared resources say."""

    batches_in_order: ClassVar[bool] = False
    """Whether a group of the class runs its members in program order, so that two of one
    batch key whose order matters (they conflict) may still share a group: a node joins the
    group of an earlier one that may run in its round, though they conflict (else it waits
    for it, as for any conflict). Its execute_group must then give the result running them
    one at a time in program order would (Fetch's `--multiple`)."""

    git_command: ClassVar[str | None] = None
    """The git command a group of the class runs, as `describe_group` names it (e.g.
    "rev-parse"), where it starts one: None for none to name."""

    adds: Literal["reads", "nodes"] | None = None
    """Whether running the node may add nodes to the plan (`Plan.expand`: a Map's), and which:
    None, none; "reads", only nodes that write nothing (else they fail); "nodes", any. Until
    it has run, what it adds isn't known, so it conflicts with every node after it in program
    order that the nodes it may add could conflict with: with "reads", every node that writes
    (or declares nothing); with "nodes", every node that reads or writes anything."""

    _done: bool = False
    _error: Exception | None = None
    _result: object = None
    _read: bool = False  # whether get() has given the result (see Plan.__exit__)
    # The plan the node belongs to, None until it enters one: a node is one plan's, so it
    # can't carry what one plan did into another (Plan._claim, which sets it). Not frozen
    # as a field is: only Value is a frozen dataclass, and it belongs to no plan.
    _plan: Plan | None = None
    # What the node added as it ran (Plan.expand), its result theirs (a node's, or a sequence
    # of theirs: `_added_one` says which), or None if it added none.
    _added: tuple[Node[object], ...] | None = None
    _added_one: bool = False
    _added_tuple: bool = False

    @property
    def added(self) -> tuple[Node[object], ...] | None:
        """The nodes the node added to its plan as it ran (see `adds`), in order, or None if
        it hasn't (yet)."""
        return self._added

    @property
    def logged_if_unused(self) -> bool:
        """Whether `with Plan(...)` logs the node, as its block ends, if it's a read (it
        declared no writes) whose result nothing used (see Plan.__exit__): by default, if
        it's `reported` (not a node of the plan's own). A node kept whether or not anything
        uses its result (e.g. a read kept for what it does) overrides it to say False."""
        return type(self).reported

    def inputs(self) -> Iterable[Node[object]]:
        """The nodes this one reads, which run before it."""
        return ()

    def asked_after(self) -> Iterable[Node[object]]:
        """The inputs the node's questions (`batch_key`, `reads`, `writes`, `check`) read,
        which must be done before the plan asks them: every input by default. A class whose
        questions read only some (ApplyPatches': its tree, not its patches) names those, so
        that the plan knows what it accesses while the rest run, and it bars nothing after it
        (a node whose questions can't be asked yet conflicts with every node). It still runs
        only once every input is done."""
        return self.inputs()

    def probes(self) -> Iterable[Node[object]]:
        """Reads the node doesn't wait for, made only to find out whether an optimization
        applies (e.g. a push's of its remote's tracking refs, which may let pushes to two
        remotes run together): placed just before it in program order (after its inputs), so
        they read what it would, but not among its inputs, so that it's asked, and judged
        against the nodes around it, without them. A class that has them declares what they
        refine lazily (e.g. a resource that reads a probe's result once it's done in this run:
        see `Plan.ran_before`), as what it declares is asked once. Not `reported`, so their
        costs are `probes`. None by default."""
        return ()

    def enclosed(self) -> Iterable[Node[object]]:
        """The nodes the node holds that enter a plan with it but take no place in its program
        order (an error boundary's body, which a plan of the boundary's own runs): none by
        default. A class that holds nodes anywhere but `inputs`, `added` and `probes` says so
        here, so that a plan claims them with it (Plan._claim) rather than letting them pass
        for nobody's; nothing else reads it, so this doesn't order them or make them run."""
        return ()

    def batch_key(self, plan: Plan) -> Hashable:
        """Nodes of this class with equal keys run as one group. Asked only once the inputs
        are done.

        By default, the node's own fields, so two nodes a caller made separately and gave the
        same arguments are one read: a caller needn't share a node object to be answered once
        (what git-stack's Evidence did). A read class whose git answers several *different*
        arguments in one command (`rev_parse`'s names) overrides this with a coarser key of
        its own; `Effect` overrides it back to one git each, since two writes are two writes
        (but see PROJECT_AGENTS.md, "Two nodes asking for the same thing may be done once").

        Equal nodes group only where nothing between them conflicts: a group never spans a
        round, and `Plan._round` admits a node only if it conflicts with no earlier node left
        to run, so a write of what they read puts the later read in a later round."""
        del plan
        return fields_key(self)

    def reads(self, plan: Plan) -> Iterable[Resource] | None:
        """What the node reads, asked once its inputs are done, so the plan knows which nodes
        it may run it before (see Plan). None, the default: undeclared, as if it read and
        wrote everything, so nothing moves past it."""
        del plan
        return None

    def writes(self, plan: Plan) -> Iterable[Resource] | None:
        """What the node writes, as `reads`."""
        del plan
        return None

    def check(self, plan: Plan, before: Sequence[Node[object]]) -> None:
        """Raise (a PlanError, say), before anything runs, if the plan is wrong as written,
        given the nodes before this one in program order (`before`; see `Plan.access`).
        Asked of a node whose inputs are done then. What it raises propagates out of
        `Plan.execute` as it is. Nothing, by default."""
        del plan, before

    def settle(self, plan: Plan, before: Sequence[Node[object]]) -> bool:
        """Give the node its outcome without running it (`plan.set_result`, `fail` or
        `copy_outcome`), if the nodes before it in program order (`before`, which have all
        run or won't: see `Plan.access`) tell it, and say whether it did (a node that says so
        but has no outcome fails, with a PlanError; one given an outcome is settled, whatever
        it says). Asked once the node may run, in both
        modes, so what it gives is part of the class's meaning. What it raises propagates out
        of `Plan.execute` as it is. False, by default."""
        del plan, before
        return False

    @classmethod
    def starts_process(cls, plan: Plan) -> bool:
        """Whether running a group of the class starts a git process, for the plan's costs
        (see plan.cost), and so whether it may run in a thread (see Plan): True by default.
        A read libgit2 answers in-process (under the client's Backend.SMART or LIBGIT2)
        starts none."""
        del plan
        return True

    @classmethod
    def disk_reads(cls, nodes: Sequence[Node[object]], plan: Plan) -> int:
        """How many small disk reads running `nodes` (of this class) as one group makes
        in-process (libgit2's, where the client's backend lets it answer), for the plan's
        costs: 0 by default."""
        del nodes, plan
        return 0

    def weight(self, plan: Plan) -> float:
        """What running the node alone weighs, in nanoseconds (see plan.cost): its disk I/O
        and process start, if any, plus the base every node weighs."""
        return self.group_cost([self], plan)

    @classmethod
    def group_cost(cls, nodes: Sequence[Node[object]], plan: Plan) -> float:
        """What running `nodes` as one group weighs: one process start, if they start one,
        their in-process disk reads, and each one's base."""
        start = plan_cost.process_start() if cls.starts_process(plan) else 0
        io = plan_cost.disk_io() * cls.disk_reads(nodes, plan)
        return start + io + plan_cost.node_base_cost * len(nodes)

    # Its nodes are Any so that a subclass can take Sequence[Self]: basedpyright refuses a
    # Self parameter's override.
    @classmethod
    def execute_group(cls, nodes: Sequence[Any], plan: Plan) -> None:
        """Run the group (nodes of this class), through the library's typed functions with
        `plan.git`, and give each member its result (`plan.set_result`) or its own error
        (`plan.fail`). An exception it raises fails every member left without either. It may
        run in a thread (see Plan), alongside groups that don't conflict with it. It stops at
        its first GitError, or, if it goes on to start another git, checks `plan.aborting`
        before each and gives up once it says so (see Plan)."""
        raise NotImplementedError

    def would_be(self, plan: Plan, state: State) -> WouldBe | None:
        """In a dry run that doesn't make the node (a write), or makes it only as its git's
        dry run (`dry_runs`), what it would do, exactly, to refs and HEAD, and what else it
        would write (see plan.would_be), asked once its inputs are done, given `state`, what
        the writes before it the dry run doesn't make would leave (against which it may
        resolve a revision, `State.resolve`, a read with `plan.git`). It takes the write to
        succeed: where it would fail, a real run halts there, and nothing after it runs. None,
        the default: it can't say, and a read after it that it may change stays unknown."""
        del plan, state
        return None

    def reads_head_for_config_only(self) -> bool:
        """Whether the node reads HEAD (LocalRef("HEAD")) only through git's config (its
        `includeIf "onbranch:"`), not for what HEAD names: a read of history by names that
        don't name HEAD (see plan.would_be). False by default."""
        return False

    handles_refs: ClassVar[bool] = False
    """Whether a node `as_if` gives (of the class) puts the refs and HEAD the writes before it
    would leave in its answer itself (`ReadHead`'s): else it reads none of
    them (see plan.would_be)."""

    def as_if(self, plan: Plan, state: State) -> Node[T] | None:
        """In a dry run, a node (a twin) that answers as this read would once the writes
        before it the dry run doesn't make had run, as `state` says they'd leave the
        repository: asked once its inputs are done, where those writes would change what it
        reads. It reads by the ids they'd leave in place of names (`would_be.by_ids`), or puts
        their refs in its answer (`handles_refs`), or reads as the read does, where the writes
        change nothing it reads (`ForEachRef`). The plan runs it in the read's place,
        where what it reads doesn't conflict with what `state` can't say (see plan.would_be),
        and runs the read itself in the next run that isn't dry. None, the default: it stays
        unknown."""
        del plan, state
        return None

    def describe(self) -> str:
        """The node in a few words, in git's terms, for a plan's description (see
        `Plan.__str__`): by default, its class's name and its arguments that say something
        (not None, False or empty), each as `shown` writes it: an argument that's another
        node's result is that result once the node has run, and till then a placeholder
        naming that node."""
        return described(type(self).__name__, *self._arguments())

    def _arguments(self) -> Iterable[object]:
        """What `describe` shows by default: the nodes it reads."""
        return self.inputs()

    @classmethod
    def describe_group(cls, nodes: Sequence[Any], plan: Plan) -> str:
        """What a group of the class (`nodes`, more than one) runs as one, for a plan's
        description (see `Plan.__str__`): "in-process" where it starts no git
        (starts_process), else its `git_command`, as "git <command>"."""
        del nodes
        if not cls.starts_process(plan):
            return "in-process"
        return "git" if cls.git_command is None else f"git {cls.git_command}"

    def describe_dry_run(self) -> str:
        """What a dry run said the node would do, given its result (see `dry_runs`), as the
        plan's description shows it after the node: "ok" by default."""
        return "ok"

    @override
    def __str__(self) -> str:
        return self.describe()

    def get(self) -> T:
        """The result. Raises NotExecuted if there's none (see NotExecuted)."""
        if self._error is not None:
            raise NotExecuted(f"{self!r} failed") from self._error
        if not self._done:
            raise NotExecuted(f"{self!r} hasn't run")
        object.__setattr__(self, "_read", True)  # as set_outcome does
        return cast(T, self._result)

    @property
    def done(self) -> bool:
        """Whether the node has its result (see get)."""
        return self._done

    @property
    def error(self) -> Exception | None:
        """Why the node failed, if it did (and hasn't run again since)."""
        return self._error


def set_outcome(
    node: Node[object], *, done: bool, result: object = None, error: Exception | None = None
) -> None:
    """Set the node's outcome: Plan.set_result, fail and copy_outcome, and a Value's."""
    # It takes any result: a T parameter would keep T from being covariant. object's own
    # setattr, as a frozen dataclass refuses its fields'.
    object.__setattr__(node, "_done", done)
    object.__setattr__(node, "_result", result)
    object.__setattr__(node, "_error", error)


@dataclass(frozen=True, eq=False)
class Value[T](Node[T]):
    """A value known already: done from the start."""

    reported = False
    value: T

    def __post_init__(self) -> None:
        set_outcome(self, done=True, result=self.value)

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def starts_process(cls, plan: Plan) -> bool:
        return False


_REVISIONS = get_args(Rev.__value__)


def resolved(value: object) -> object:
    """`value`, or, for a node that has its result (a Value, or a node that has run), that
    result: not counted as read (see Plan.__exit__)."""
    if isinstance(value, Node):
        node = cast(Node[object], value)
        return node._result if node.done else node  # pyright: ignore[reportPrivateUsage]
    return value


def shown(value: object, text: Callable[[Any], str] | None = None) -> str:
    """An argument of a node as its `describe` shows it: a node's result once it has one (a
    Value's, from the start), and till then a placeholder naming that node (`<RevParse
    HEAD>`); else `text` of it, if given, or a revision as git's syntax and anything else as
    text."""
    value = resolved(value)
    if isinstance(value, Node):
        return f"<{cast(Node[object], value).describe()}>"
    if text is not None:
        return text(value)
    match value:
        case str():
            return value
        case bytes():
            return value.decode(errors="replace")
        case PurePath():  # with "/" on every system, so a description reads the same
            return value.as_posix()
        case os.PathLike():
            return os.fsdecode(cast(os.PathLike[str], value))
        case tuple() | list():
            return " ".join(shown(item) for item in cast(Iterable[object], value))
        case AllParents() | SymmetricDifference():
            return walk_arg(value)
        case _ if isinstance(value, _REVISIONS):
            try:
                return revision_arg(cast(Rev, value))
            except ValueError:  # a str in it that's more than a name: as it is, then
                return str(value)
        case _:
            return str(value)


def described(name: str, *arguments: object) -> str:
    """`name`, then each argument that says something (not None, False or empty), as
    `shown` writes it: a node's default `describe`."""
    shown_ = [shown(argument) for argument in arguments if says_something(argument)]
    return " ".join([name, *(text for text in shown_ if text)])


def says_something(argument: object) -> bool:
    """Whether a node's argument says something in its description: not None, False or
    empty (a node's result, not known yet, may)."""
    argument = resolved(argument)
    if argument is None or argument is False:
        return False
    return argument not in ("", b"") and not (isinstance(argument, tuple | list) and not argument)


def lift[T](value: T | Node[T], *, short_branch: bool = False) -> Node[T]:
    """`value` if it's a node already; a ReadHead of it if it holds a `CurrentBranch()` or a
    `Head()` (at any depth), which reads HEAD where it's given (see plan.head for
    `short_branch`); else a Value of it."""
    if isinstance(value, Node):
        return cast(Node[T], value)
    from git_client.plan.head import ReadHead, reads_head  # it imports this module

    if reads_head(value):
        return ReadHead(cast(T, value), short_branch=short_branch)
    return Value(value)


class Map[T](Node[T]):
    """`fn` of the values of `inputs`, computed in-process once they're done: a derived value
    (e.g. a branch name built from others), never one of git's decisions (config syntax,
    ref names, ...), which git makes. It's never batched, and an exception `fn` raises fails
    it like any other failure. `fn`'s parameters aren't typed against `inputs`: Python can't
    map each input's type to `Node[...]`. `fn` must be pure: it reads and writes nothing but
    its arguments and result, as Map declares.

    **It may add nodes**: what `fn` returns is the Map's result, but for a node, or a list or
    tuple of nodes, which the plan adds in the Map's place in program order (`Plan.expand`):
    the Map's result is then that node's result, or a list (or tuple) of theirs, in order, once
    they're done. So a Map is a condition (a node, or none: `[]`), or a loop (a Map that
    returns a Map, till it returns something else). The nodes run as any others (batched with
    their round's nodes of their class, reordered, in threads); one already in the plan isn't
    added twice; one failing fails the Map, with its error. Typed by overloads: `fn` returning
    `Node[T]` makes a `Map[T]`, `Node[T] | None` a `Map[T | None]`, a tuple of `Node[T]` a
    `Map[tuple[T, ...]]` and another sequence of them a `Map[list[T]]`; a function that returns
    a node at times and another value at others (but None) is typed as if it returned the
    value. An empty list or tuple is the Map's result as it is, as is a list or tuple of
    nodes and other values.

    Until it has run, what it will add isn't known, so no node after it in program order
    that may conflict with what it adds runs before it (see `Node.adds`): by default it may
    add only nodes that write nothing (reads), so reads still run before it, and a node it
    adds that writes (or declares nothing, or is a Map with `adds_writes`) fails, before it
    runs, with a PlanError. With `adds_writes=True`, it may add any node, and only nodes
    that read and write nothing (other Maps, Values) run before it."""

    @overload
    def __init__[U](
        self: Map[tuple[U, ...]],
        fn: Callable[..., tuple[Node[U], ...]],
        *inputs: Node[object],
        adds_writes: bool = False,
    ) -> None: ...
    @overload
    def __init__[U](
        self: Map[list[U]],
        fn: Callable[..., Sequence[Node[U]]],
        *inputs: Node[object],
        adds_writes: bool = False,
    ) -> None: ...
    @overload
    def __init__[U](
        self: Map[U],
        fn: Callable[..., Node[U]],
        *inputs: Node[object],
        adds_writes: bool = False,
    ) -> None: ...
    @overload
    def __init__[U](
        self: Map[U | None],
        fn: Callable[..., Node[U] | None],
        *inputs: Node[object],
        adds_writes: bool = False,
    ) -> None: ...
    @overload
    def __init__(
        self, fn: Callable[..., T], *inputs: Node[object], adds_writes: bool = False
    ) -> None: ...
    def __init__(
        self, fn: Callable[..., object], *inputs: Node[object], adds_writes: bool = False
    ) -> None:
        check_spread(inputs, "Map's inputs")
        self.fn = fn
        self._inputs = inputs
        self.adds = "nodes" if adds_writes else "reads"

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        """One of its own. Two Maps given the same `fn` and inputs would compute once, which
        is right for a pure `fn`, but a Map may add nodes, and those would be added once:
        left alone until that's wanted deliberately."""
        del plan
        return id(self)

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return self._inputs

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def starts_process(cls, plan: Plan) -> bool:
        return False

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            with measure_detail(plan.git.performance, "callback", "Map.callback"):
                result = node.fn(*(input.get() for input in node._inputs))
            if isinstance(result, Node) or _all_nodes(result):
                plan.expand(node, cast(Node[object] | Sequence[Node[object]], result))
            else:
                plan.set_result(node, result)

    @override
    def describe(self) -> str:
        name = getattr(self.fn, "__qualname__", None) or repr(self.fn)
        return f"Map {name}({', '.join(shown(input) for input in self._inputs)})"

    @override
    def __repr__(self) -> str:
        return f"Map({self.fn!r})"


def _all_nodes(result: object) -> bool:
    """Whether a Map's `fn` gave nodes for the plan to add: a list or tuple of nodes alone
    (not an empty one, which is the same value either way)."""
    if not isinstance(result, list | tuple) or not result:
        return False
    return all(isinstance(item, Node) for item in cast(Sequence[object], result))


class Effect[T](Node[T]):
    """A node that changes something, which can be ordered after other nodes with `after`,
    on top of what it reads (see Plan.sequence). A subclass's constructor calls
    `super().__init__(after)`."""

    pure = False

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        """One git each, whatever its arguments: two writes are two writes. A class whose
        duplicate leaves the state both asked for may say otherwise (PROJECT_AGENTS.md, "Two
        nodes asking for the same thing may be done once"), as `Push` does by merging a
        remote's updates into one git push."""
        del plan
        return id(self)

    def __init__(self, after: Iterable[Node[object]] = ()) -> None:
        self.after = list(after)

    def _reads(self) -> Iterable[Node[object]]:
        return ()

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (*self._reads(), *self.after)

    @override
    def _arguments(self) -> Iterable[object]:
        return self._reads()  # its `after` only orders it
