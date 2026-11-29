from collections.abc import Callable, Sequence

import pytest

from git_client import Git
from git_client.plan import Node, Plan
from tests.plan_helpers import (
    COST_PROFILES,
    Put,
    Stamp,
    Take,
    run_random_plan,
    use_profile,
)


@pytest.mark.parametrize("profile", COST_PROFILES)
def test_reordering_gives_what_program_order_gives(
    repo: Git, monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    use_profile(monkeypatch, profile)  # for its check that optimized <= initial
    groups: list[str] = []
    for cls in (Put, Take, Stamp):
        run = cls.execute_group

        def counting(
            nodes: Sequence[Node[int]], plan: Plan, run: Callable[..., None] = run
        ) -> None:
            groups.append("")
            run(nodes, plan)

        monkeypatch.setattr(cls, "execute_group", counting)
    fewer = 0
    for seed in range(300):
        groups.clear()
        in_order = run_random_plan(seed, repo, reorder=False)
        in_order_groups = len(groups)
        groups.clear()
        reordered = run_random_plan(seed, repo, reorder=True)

        assert reordered == in_order, seed
        fewer += len(groups) < in_order_groups
    assert fewer  # reordering merged groups in some
