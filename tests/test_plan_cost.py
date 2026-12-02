import pytest

from git_client import Git
from git_client.plan import Plan, Value
from tests.plan_helpers import (
    COST_PROFILES,
    COST_REDUCTIONS,
    COST_REDUCTIONS_BY_PROFILE,
    Peek,
    Put,
    Take,
    assert_cost_reduced,
    cost_scenario,
    known_inputs_plan,
    use_profile,
)


@pytest.mark.parametrize("profile", COST_PROFILES)
@pytest.mark.parametrize(
    "scenario",
    [
        pytest.param(name, marks=pytest.mark.needs_git(2, 39, reason="for merge-tree --stdin"))
        if name == "merge trees in one git"
        else name
        for name in COST_REDUCTIONS
    ],
)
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
    batched, in_order = Plan(repo), Plan(repo, optimize=False)
    for plan in (batched, in_order):
        for cell in "ab":
            plan.add(Take(cells, cell))
        plan.execute()

    assert not batched.report().suspicious
    assert in_order.report().suspicious  # 2 processes, which one could have been


def test_in_process_reads_that_could_batch_but_didnt_arent_flagged(repo: Git) -> None:
    # They start no process: nothing much to save.
    cells: dict[str, int] = {}
    plan = Plan(repo, optimize=False)
    for cell in "ab":
        plan.add(Peek(cells, cell))
    plan.add(Put(cells, Value("x"), Value(1)))

    plan.execute()

    assert not plan.report().suspicious


@pytest.mark.parametrize("optimize", [True, False])
@pytest.mark.parametrize("seed", range(20))
def test_the_estimate_is_what_runs_where_the_inputs_are_known(
    repo: Git, seed: int, optimize: bool
) -> None:
    # The estimate is the plan's own choice of rounds and groups, made ahead: where every
    # node's inputs are known up front, and none settles, it's what the plan then runs.
    plan = known_inputs_plan(seed, repo, optimize)
    estimate = plan.report().optimized

    plan.execute()

    assert estimate == plan.optimized_cost, seed
