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
    dry_run_random_plan,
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
        in_order = run_random_plan(seed, repo, optimize=False)
        in_order_groups = len(groups)
        groups.clear()
        reordered = run_random_plan(seed, repo, optimize=True)

        assert reordered == in_order, seed
        threaded += any(ident != threading.get_ident() for ident in groups)
        fewer += len(groups) < in_order_groups
        halted += any(outcome.startswith("failed") for outcome in in_order[0])
    assert fewer  # reordering merged groups in some
    assert halted  # and a failure halted some
    assert threaded  # and ran groups in threads in some


def test_maps_that_add_nodes_give_what_program_order_gives(repo: Git) -> None:
    for seed in SEEDS:
        in_order = run_random_plan(seed, repo, optimize=False, expanding=True)
        reordered = run_random_plan(seed, repo, optimize=True, expanding=True)

        assert reordered == in_order, seed


@pytest.mark.parametrize("expanding", [False, True])
def test_a_dry_run_then_a_run_gives_what_a_run_gives(repo: Git, expanding: bool) -> None:
    # A dry run makes no write, and its reads answer as the real run's would, which then
    # runs only the rest.
    compared = 0
    for seed in SEEDS:
        dried = dry_run_random_plan(seed, repo, expanding=expanding)
        if dried is None:
            continue
        plain = run_random_plan(seed, repo, optimize=True, expanding=expanding)
        assert (dried[1], dried[3]) == (plain[1], plain[3]), seed  # the cells
        for ran, expected in ((dried[0], plain[0]), (dried[2], plain[2])):
            # But a read the run didn't reach, as a failure halted it first, which the dry
            # run ran, unaffected by the writes it didn't make.
            assert all(
                a == b or (b == "not run" and not a.startswith(("failed", "not run")))
                for a, b in zip(ran, expected, strict=True)
            ), seed
        compared += 1
    assert compared > len(SEEDS) // 2


@pytest.mark.parametrize("profile", COST_PROFILES)
def test_reordering_costs_no_more_than_program_order(
    repo: Git, monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    use_profile(monkeypatch, profile)
    for seed in SEEDS:
        run_random_plan(seed, repo, optimize=True)  # it checks optimized <= initial
