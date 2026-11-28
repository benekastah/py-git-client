import pytest

from git_client import (
    Git,
)
from git_client.plan import (
    Plan,
    Push,
)
from tests.plan_helpers import (
    COST_PROFILES,
    COST_REDUCTIONS,
    COST_REDUCTIONS_BY_PROFILE,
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


def test_a_plan_that_could_batch_but_didnt_is_flagged(remotes: Git) -> None:
    batched, in_order = Plan(remotes), Plan(remotes, reorder=False)
    for plan in (batched, in_order):
        for branch in "ab":
            plan.add(Push("origin", branch))
        plan.execute()

    assert not batched.report().suspicious
    assert in_order.report().suspicious  # 2 processes, which one could have been
