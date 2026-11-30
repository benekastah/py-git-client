import threading
from collections.abc import Callable, Sequence

import pytest

from git_client import Git
from git_client.plan import Node, Plan
from tests.plan_helpers import (
    COST_PROFILES,
    Barrier,
    Put,
    Stamp,
    Take,
    run_random_plan,
    use_profile,
)

SEEDS = range(300)


def test_reordering_gives_what_program_order_gives(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    groups: list[int] = []  # the thread each ran in
    for cls in (Put, Take, Stamp, Barrier):
        run = cls.execute_group

        def counting(
            nodes: Sequence[Node[int]], plan: Plan, run: Callable[..., None] = run
        ) -> None:
            groups.append(threading.get_ident())
            run(nodes, plan)

        monkeypatch.setattr(cls, "execute_group", counting)
    fewer = halted = threaded = 0
    for seed in SEEDS:
        groups.clear()
        in_order = run_random_plan(seed, repo, reorder=False)
        in_order_groups = len(groups)
        groups.clear()
        reordered = run_random_plan(seed, repo, reorder=True)

        assert reordered == in_order, seed
        threaded += any(ident != threading.get_ident() for ident in groups)
        fewer += len(groups) < in_order_groups
        halted += any(outcome.startswith("failed") for outcome in in_order[0])
    assert fewer  # reordering merged groups in some
    assert halted  # and a failure halted some
    assert threaded  # and ran groups in threads in some


@pytest.mark.parametrize("profile", COST_PROFILES)
def test_reordering_costs_no_more_than_program_order(
    repo: Git, monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    use_profile(monkeypatch, profile)
    for seed in SEEDS:
        run_random_plan(seed, repo, reorder=True)  # it checks optimized <= initial
