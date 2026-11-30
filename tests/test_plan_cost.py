import random

import pytest

from git_client import Git
from git_client.plan import Node, Plan, Value
from tests.plan_helpers import (
    COST_PROFILES,
    COST_REDUCTIONS,
    COST_REDUCTIONS_BY_PROFILE,
    Barrier,
    Peek,
    Put,
    Take,
    assert_cost_reduced,
    cost_scenario,
    use_profile,
)


@pytest.mark.parametrize("profile", COST_PROFILES)
@pytest.mark.parametrize("scenario", COST_REDUCTIONS)
def test_the_optimizer_keeps_its_cost_reductions(
    remotes: Git, monkeypatch: pytest.MonkeyPatch, scenario: str, profile: str
) -> None:
    use_profile(monkeypatch, profile)
    plan = cost_scenario(scenario, remotes)
    estimate = plan.report()

    plan.execute()

    at_least = COST_REDUCTIONS_BY_PROFILE.get((scenario, profile), COST_REDUCTIONS[scenario])
    assert_cost_reduced(plan, at_least)
    assert estimate.initial == plan.initial_cost
    assert estimate.optimized >= plan.optimized_cost  # known keys only, before running


def test_a_plan_that_could_batch_but_didnt_is_flagged(repo: Git) -> None:
    cells: dict[str, int] = {}
    batched, in_order = Plan(repo), Plan(repo, reorder=False)
    for plan in (batched, in_order):
        for cell in "ab":
            plan.add(Take(cells, cell))
        plan.execute()

    assert not batched.report().suspicious
    assert in_order.report().suspicious  # 2 processes, which one could have been


def test_in_process_reads_that_could_batch_but_didnt_arent_flagged(repo: Git) -> None:
    # They start no process: nothing much to save.
    cells: dict[str, int] = {}
    plan = Plan(repo, reorder=False)
    for cell in "ab":
        plan.add(Peek(cells, cell))
    plan.add(Put(cells, Value("x"), Value(1)))

    plan.execute()

    assert not plan.report().suspicious


@pytest.mark.parametrize("reorder", [True, False])
@pytest.mark.parametrize("seed", range(20))
def test_the_estimate_is_what_runs_where_the_inputs_are_known(
    repo: Git, seed: int, reorder: bool
) -> None:
    # The estimate is the plan's own choice of rounds and groups, made ahead: where every
    # node's inputs are known up front, and none settles, it's what the plan then runs.
    rng = random.Random(seed)
    cells: dict[str, int] = {}
    nodes: list[Node[object]] = []
    plan = Plan(repo, reorder=reorder)
    for _ in range(12):
        after = [node for node in nodes if rng.random() < 0.2]
        kind, name = rng.random(), rng.choice("xy")
        node: Node[object]
        if kind < 0.35:
            node = Put(cells, Value(name), Value(rng.randrange(10)), after)
        elif kind < 0.7:
            node = Take(cells, name, after)
        elif kind < 0.85:
            node = Peek(cells, name, after)
        else:
            node = Barrier(cells, after)
        nodes.append(plan.add(node))
    estimate = plan.report().optimized

    plan.execute()

    assert estimate == plan.optimized_cost, seed
