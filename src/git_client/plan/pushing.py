"""The node that pushes a branch, many to one remote in one push."""

# The plan and its nodes share their outcomes (_done, _error, _set...), private to the package.
# pyright: reportPrivateUsage=false

from collections.abc import Generator, Hashable, Iterable, Sequence
from typing import TYPE_CHECKING, Self, cast, override

from git_client.errors import GitError, PushRejectedError, error_for
from git_client.plan.nodes import Effect, Node, PlanError, lift
from git_client.plan.resources import (
    CONFIG,
    LocalRef,
    RemoteRef,
    Resource,
    TrackingRef,
    overlap,
)
from git_client.pushing import (
    PushRef,
    PushResult,
    PushStatus,
    PushUpdate,
    push_arguments,
    push_result,
)

if TYPE_CHECKING:
    from git_client.plan.running import Plan

# The statuses of a ref a push did, or found done.
_PUSHED = {
    PushStatus.FAST_FORWARD,
    PushStatus.FORCED,
    PushStatus.CREATED,
    PushStatus.DELETED,
    PushStatus.UP_TO_DATE,
}


class ConflictingPushes(PlanError):
    """Two pushes of one ref of one remote that differ (source, force, lease or atomic),
    with nothing between them that could change what they push: which to make is the
    plan's author's to say. `first` and `second` are the pushes, in program order."""

    def __init__(self, first: Push, second: Push) -> None:
        super().__init__(f"{first!r} and {second!r} push one ref otherwise")
        self.first = first
        self.second = second


class Push(Effect[tuple[PushRef, ...]]):
    """Push the branch `branch` to the same branch of `remote` (a name or URL), forced if
    `force` says so, or only if the remote's branch is at `lease` (see PushUpdate). Its
    result is what git reported for the branch: a PushRef for each of the remote's push URLs.

    The pushes to one remote that run at once, with the same `atomic` (None: the plan's
    `atomic_pushes`), are one `push` with an update each: atomic, all or nothing (which
    pushes run at once is the plan's choice, so an atomic push is outside its sequential
    semantics); else each branch succeeds or fails alone. Pushes don't conflict with each
    other (see TrackingRef), but for two of one ref of one remote, which git can't make in
    one push (see Plan for which of those run). A branch fails if git rejected it
    (PushRejectedError), if a destination's report of it isn't done, or if git didn't
    report it, or failed with nothing rejected (as git's message says).

    It declares what git itself reads and writes for it, not what it may run or push
    besides: the pre-push hook (any program), and the tags `push.followTags` and the
    submodules `push.recurseSubmodules` push. A plan assumes those touch nothing its other
    nodes read or write.
    """

    def __init__(
        self,
        remote: str | Node[str],
        branch: str | Node[str],
        *,
        force: bool | Node[bool] = False,
        lease: str | None | Node[str | None] = None,
        atomic: bool | None = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        self.remote = lift(remote)
        self.branch = lift(branch)
        self.force = lift(force)
        self.lease = lift(lease)
        self.atomic = atomic
        self.after = list(after)

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.remote, self.branch, self.force, self.lease)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return self.remote.get(), self._atomic(plan)

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        # The remote's config (and HEAD: config depends on its branch, through includeIf
        # "onbranch:"), and the local branch.
        return CONFIG, LocalRef("HEAD"), LocalRef(self._ref())

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        remote = self.remote.get()
        return RemoteRef(remote, self._ref()), TrackingRef(remote, self._ref())

    @override
    def check(self, plan: Plan, before: Sequence[Node[object]]) -> None:
        found = self._repeats(plan, before)
        if found is not None and found[0]._parameters(plan) != self._parameters(plan):
            raise ConflictingPushes(found[0], self)

    @override
    def settle(self, plan: Plan, before: Sequence[Node[object]]) -> bool:
        found = self._repeats(plan, before)
        if found is None:
            return False
        if found[0]._parameters(plan) != self._parameters(plan):
            self._fail(ConflictingPushes(found[0], self))
        else:
            self._copy_outcome(found[0])
        return True

    def _repeats(self, plan: Plan, before: Sequence[Node[object]]) -> tuple[Push] | None:
        """The nearest earlier Push of this ref of this remote, if nothing between them may
        have changed what they push, or where: no node that writes anything a push reads or
        writes (the branch, the remote's ref, config such as the remote's URL), nor one
        whose resources aren't known."""
        access = plan.access(self)
        assert access is not None  # a Push declares its resources
        pushed = access.reads | access.writes
        here = (self.remote.get(), self._ref())
        for earlier in reversed(before):
            between = plan.access(earlier)
            if (
                isinstance(earlier, Push)
                and between is not None
                and (earlier.remote.get(), earlier._ref()) == here
            ):
                return (earlier,)
            if between is None or overlap(between.writes, pushed):
                return None
        return None

    def _parameters(self, plan: Plan) -> tuple[object, ...]:
        """What the push makes: its remote, ref, force, lease and atomic."""
        return (
            self.remote.get(),
            self._ref(),
            self.force.get(),
            self.lease.get(),
            self._atomic(plan),
        )

    def _atomic(self, plan: Plan) -> bool:
        return plan.atomic_pushes if self.atomic is None else self.atomic

    def _ref(self) -> str:
        return f"refs/heads/{self.branch.get()}"

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> Generator[None]:
        remote, atomic = cast(tuple[str, bool], nodes[0].batch_key(plan))
        with plan.start(*push_arguments(remote, cls._updates(nodes), atomic=atomic)) as started:
            yield
            result = push_result(started.result())
        unreported = cls._outcomes(nodes, remote, result)
        if not atomic and len(nodes) > 1:
            # The push failed whole for these (a branch git can't push, a pre-push hook that
            # refuses one): each alone, as program order pushes them, so the others don't
            # fail with it. It costs a process each, only then.
            for node in unreported:
                with plan.start(*push_arguments(remote, cls._updates([node]))) as alone:
                    cls._outcomes([node], remote, push_result(alone.result()))

    @staticmethod
    def _updates(nodes: Sequence[Push]) -> list[PushUpdate]:
        return list(
            dict.fromkeys(
                PushUpdate(node._ref(), node._ref(), force=node.force.get(), lease=node.lease.get())
                for node in nodes
            )
        )

    @staticmethod
    def _outcomes(nodes: Sequence[Push], remote: str, result: PushResult) -> list[Push]:
        """Give each node its outcome from `result`; the nodes that failed though git
        rejected nothing of theirs."""
        # What a GitError shows as the command: push() doesn't say its own.
        command = ["push", remote, *dict.fromkeys(node._ref() for node in nodes)]
        unreported: list[Push] = []
        for node in nodes:
            error = push_failure(result, node._ref(), command)
            if error is None:
                refs = (ref for d in result.destinations for ref in d.refs)
                node._set(tuple(ref for ref in refs if ref.target == node._ref()))
            else:
                node._fail(error(command, result.returncode, result.stderr, result.stdout))
                if error is not PushRejectedError:
                    unreported.append(node)
        return unreported

    @override
    def __repr__(self) -> str:
        return f"Push({self.remote!r}, {self.branch!r})"


def push_failure(result: PushResult, target: str, command: list[str]) -> type[GitError] | None:
    """The error for `target` in `result`, or None if it's pushed: PushRejectedError if git
    rejected it; else the error git's message says, unless every destination finished its
    report (see PushDestination.done) and pushed it, and git succeeded or rejected another
    ref (if not, a destination git didn't report failed: see push)."""
    reported = [ref for destination in result.destinations for ref in destination.refs]
    if any(ref.target == target and ref.status is PushStatus.REJECTED for ref in reported):
        return PushRejectedError
    every_destination = result.destinations and all(
        destination.done
        and any(ref.target == target and ref.status in _PUSHED for ref in destination.refs)
        for destination in result.destinations
    )
    explained = result.returncode == 0 or any(ref.status not in _PUSHED for ref in reported)
    if every_destination and explained:
        return None
    return error_for(result.stderr, result.stdout, command=command)
