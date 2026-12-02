"""Exercise the GitHub query plugin through the real Plan scheduler."""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Self, override

import pytest

from git_client import Git
from git_client.plan import ErrorBoundary, ExecutionException, Node, Plan, Resource
from git_client.plan.github import GitHubQueries, PullRequest, RepositoryResource


@dataclass
class Transport:
    calls: list[tuple[str, Mapping[str, object]]] = field(default_factory=list)

    def __call__(self, query: str, variables: Mapping[str, object]) -> Mapping[str, object]:
        self.calls.append((query, variables))
        repository: dict[str, object] = {}
        errors: list[object] = []
        for alias, value in variables.items():
            if alias in {"owner", "name"}:
                continue
            if value == 404:
                repository[alias] = None
                errors.append({"path": ["repository", alias], "message": "No access"})
            else:
                repository[alias] = {
                    "number": value,
                    "state": "OPEN",
                    "headRefName": "topic",
                    "baseRefName": "main",
                    "isCrossRepository": False,
                    "author": None,
                }
        for alias in re.findall(r"(q\d+): defaultBranchRef", query):
            repository[alias] = {"name": "main"}
        return {"data": {"repository": repository}, "errors": errors}


@pytest.mark.parametrize("optimize", [True, False])
def test_unlike_git_stack_reads_share_a_request(repo: Git, optimize: bool) -> None:
    request = Transport()
    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo, optimize=optimize)
    pr = plan.add(github.pull_request(7))
    branch = plan.add(github.default_branch())

    plan.execute()

    assert pr.get() == PullRequest(7, "OPEN", "topic", "main", False, None)
    assert branch.get() == "main"
    assert len(request.calls) == (1 if optimize else 2)
    query, variables = request.calls[0]
    assert "q0: pullRequest(number: $q0)" in query
    assert variables == {"owner": "owner", "name": "repo", "q0": 7}


def test_alias_failure_preserves_successful_lookup(repo: Git) -> None:
    github = GitHubQueries(Transport(), "owner", "repo")
    plan = Plan(repo)
    missing = plan.add(github.pull_request(404))
    default = plan.add(github.default_branch())

    with pytest.raises(ExecutionException):
        plan.execute()

    assert isinstance(missing.error, Exception)
    assert str(missing.error) == "No access"
    assert default.get() == "main"


def test_queries_split_by_client_and_error_boundary(repo: Git) -> None:
    first, second = Transport(), Transport()
    github = GitHubQueries(first, "owner", "repo")
    other = GitHubQueries(second, "owner", "repo")
    plan = Plan(repo)
    plan.add(github.pull_request(1))
    plan.add(other.default_branch())
    plan.add(ErrorBoundary([github.pull_request(2), github.default_branch()]))
    plan.add(github.pull_request(3))

    plan.execute()

    assert len(first.calls) == 3
    assert len(second.calls) == 1
    assert "q1: defaultBranchRef" in first.calls[1][0]


def test_a_large_group_splits_without_losing_results(repo: Git) -> None:
    request = Transport()
    github = GitHubQueries(request, "owner", "repo", max_selections=2)
    plan = Plan(repo)
    nodes = [plan.add(github.pull_request(n)) for n in range(1, 6)]

    plan.execute()

    assert [len(variables) - 2 for _, variables in request.calls] == [2, 2, 1]
    assert [node.get() for node in nodes] == [
        PullRequest(n, "OPEN", "topic", "main", False, None) for n in range(1, 6)
    ]


def test_a_read_hoists_only_past_disjoint_writes(repo: Git) -> None:
    request = Transport()
    github = GitHubQueries(request, "owner", "repo")
    commits: list[int] = []

    class ChangePullRequest(Node[None]):
        pure = False

        @override
        def reads(self, plan: Plan) -> Iterable[Resource]:
            return ()

        @override
        def writes(self, plan: Plan) -> Iterable[Resource]:
            # Another credential would still write the same repository.
            return (RepositoryResource("github.com", "OWNER", "repo", "pullRequest", 42),)

        @override
        @classmethod
        def starts_process(cls, plan: Plan) -> bool:
            return False

        @override
        @classmethod
        def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
            commits.append(len(request.calls))
            plan.set_result(nodes[0], None)

    plan = Plan(repo)
    plan.add(ChangePullRequest())
    same = plan.add(github.pull_request(42))
    disjoint = plan.add(github.pull_request(43))

    plan.execute()

    assert commits == [1]
    assert [variables["q0"] for _, variables in request.calls] == [43, 42]
    assert same.done and disjoint.done


@pytest.mark.parametrize("number", [0, -1, 2**31, True])
def test_invalid_pull_request_number_leaves_other_queries_usable(repo: Git, number: int) -> None:
    request = Transport()
    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    bad = plan.add(github.pull_request(number))
    good = plan.add(github.default_branch())

    with pytest.raises(ExecutionException):
        plan.execute()

    assert isinstance(bad.error, ValueError)
    assert good.get() == "main"
    assert len(request.calls) == 1
    assert request.calls[0][1] == {"owner": "owner", "name": "repo"}
