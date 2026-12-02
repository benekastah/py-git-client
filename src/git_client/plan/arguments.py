"""Split oversized Git invocations at Plan node boundaries."""

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from git_client.client import limit_batch_arguments
from git_client.errors import ArgumentListTooLongError, GitError

if TYPE_CHECKING:
    from git_client.plan.nodes import Node
    from git_client.plan.running import Plan


def run_argument_batches[N: Node[object]](
    nodes: Sequence[N], plan: Plan, run: Callable[[Sequence[N]], None]
) -> None:
    """Try one batch, bisecting on a size failure before the command launches.

    Use only where a size failure leaves the group safe to run again. Each node stays
    whole and a singleton is tried with the OS's real limit. Groups run in program
    order. Once a chunk's write fails, leave the remaining chunks for a retry.
    """
    pending = [nodes]
    while pending and not plan.aborting:
        group = pending.pop()
        try:
            with limit_batch_arguments(len(group) > 1):
                run(group)
        except ArgumentListTooLongError as error:
            if len(group) > 1:
                middle = len(group) // 2
                pending.extend((group[middle:], group[:middle]))
                continue
            plan.fail(group[0], error)
        except GitError as error:
            if not pending:
                raise
            for node in group:
                if not node.done and node.error is None:
                    plan.fail(node, error)
        if any(not node.pure and node.error is not None for node in group):
            for remaining in pending:
                for node in remaining:
                    plan.leave(node)
            return
