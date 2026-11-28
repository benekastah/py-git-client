from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from git_client import (
    Git,
)
from git_client.plan import (
    Node,
    Plan,
    Push,
)
from git_client.testing import RepoTemplates
from tests.conftest import make_repo, with_remotes
from tests.plan_helpers import (
    COST_PROFILES,
    Put,
    Stamp,
    Take,
    kind_of,
    never_checks,
    never_settles,
    run_random_git_plan,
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


def test_reordering_gives_what_program_order_gives_with_git(
    repo_templates: RepoTemplates, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def make(directory: Path) -> None:
        make_repo(directory)
        with_remotes(Git(directory / "repo"))
        Git(directory / "repo").run("branch", "c", "HEAD~1")

    def copy(name: str) -> Git:
        return Git(repo_templates.copy("plan-remotes-c", tmp_path / name) / "repo")

    repo_templates.build("plan-remotes-c", make)
    pristine = Path(copy("untouched").directory).parent
    untouched = [Git(pristine / f"{name}.git").run("for-each-ref") for name in ("origin", "mirror")]
    seen = {"compared": 0, "a repeat": 0}
    for seed in range(14):
        reordered = run_random_git_plan(seed, copy(f"{seed}-reordered"), reorder=True)
        with monkeypatch.context() as unsettled:  # program order, as git answers each push
            unsettled.setattr(Push, "settle", never_settles)
            unsettled.setattr(Push, "check", never_checks)
            raw = run_random_git_plan(seed, copy(f"{seed}-raw"), reorder=False)

        if reordered[0][0] == "ConflictingPushes":  # raised before anything ran
            assert reordered[2] == untouched, seed
        if any(reordered[0]) or any(raw[0]):
            continue  # a failure: a batched group fails whole, by design (see Plan)
        # A repeated push reports the first's report: but the remotes end as git leaves
        # them, and every other node's outcome is git's.
        assert reordered[2] == raw[2], seed
        for node, got, expected in zip(reordered[3], reordered[1], raw[1], strict=True):
            if isinstance(node, Push):
                assert kind_of(got) == kind_of(expected), seed
            else:
                assert got == expected, seed
        seen["compared"] += 1
        seen["a repeat"] += reordered[1] != raw[1]
    assert seen["compared"] >= 6 and all(seen.values()), seen
