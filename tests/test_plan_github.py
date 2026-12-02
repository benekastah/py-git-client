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


def test_connection_pages_share_a_batch_and_keep_independent_cursors(repo: Git) -> None:
    calls: list[Mapping[str, object]] = []

    def request(query: str, variables: Mapping[str, object]) -> Mapping[str, object]:
        calls.append(variables)
        assert "headRefName: $q0" in query
        assert "orderBy: {field: CREATED_AT, direction: DESC}" in query
        assert "baseRefName: $q1" in query
        assert "associatedPullRequests(" in query
        assert "q3: id" in query
        landing = {
            "number": 7,
            "state": "MERGED",
            "isDraft": False,
            "isCrossRepository": False,
            "headRefOid": "head-oid",
            "baseRefName": "main",
            "mergeCommit": {"oid": "merge-oid"},
        }
        protection = {
            "number": 8,
            "state": "OPEN",
            "isInMergeQueue": True,
            "isDraft": False,
            "baseRefName": "main",
            "reviewDecision": "APPROVED",
            "mergeStateStatus": "CLEAN",
            "latestOpinionatedReviews": {
                "nodes": [{"state": "APPROVED"}],
                "pageInfo": {"hasNextPage": True},
            },
            "repository": {"nameWithOwner": "owner/repo"},
        }
        return {
            "data": {
                "repository": {
                    "q0": {
                        "nodes": [landing],
                        "pageInfo": {"hasNextPage": True, "endCursor": "next"},
                    },
                    "q1": {
                        "nodes": [protection],
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    },
                    "q2": None,
                    "q3": "repository-id",
                }
            }
        }

    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    head = plan.add(github.pull_requests_by_head("topic", states=("MERGED",), after="head-page"))
    base = plan.add(github.open_pull_requests_by_base("main", after="base-page"))
    ref = plan.add(github.open_pull_requests_for_ref("refs/heads/topic", after="ref-page"))
    repository = plan.add(github.repository_id())

    plan.execute()

    assert calls == [
        {
            "owner": "owner",
            "name": "repo",
            "q0": "topic",
            "q0_after": "head-page",
            "q0_states": ("MERGED",),
            "q1": "main",
            "q1_after": "base-page",
            "q2": "refs/heads/topic",
            "q2_after": "ref-page",
        }
    ]
    assert head.get().has_next_page and head.get().end_cursor == "next"
    assert head.get().nodes[0].merge_commit_oid == "merge-oid"
    assert not base.get().has_next_page
    assert base.get().nodes[0].in_merge_queue
    review = base.get().nodes[0].review
    assert review is not None and review.states == ("APPROVED",) and review.has_next_page
    assert ref.get() is None
    assert repository.get() == "repository-id"


def test_ref_connection_error_is_distinct_from_an_absent_ref(repo: Git) -> None:
    def request(query: str, variables: Mapping[str, object]) -> Mapping[str, object]:
        assert "latestOpinionatedReviews" not in query
        return {
            "data": {"repository": {"q0": None, "q1": None}},
            "errors": [
                {"path": ["repository", "q1", "associatedPullRequests"], "message": "denied"}
            ],
        }

    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    absent = plan.add(github.open_pull_requests_for_ref("refs/heads/absent", include_reviews=False))
    denied = plan.add(github.open_pull_requests_for_ref("refs/heads/denied", include_reviews=False))

    with pytest.raises(ExecutionException):
        plan.execute()

    assert absent.get() is None
    assert str(denied.error) == "denied"


def test_alias_error_survives_null_repository_data(repo: Git) -> None:
    def request(query: str, variables: Mapping[str, object]) -> Mapping[str, object]:
        return {
            "data": {"repository": None},
            "errors": [{"path": ["repository", "q0", "nodes", 0], "message": "denied"}],
        }

    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    denied = plan.add(github.open_pull_requests_by_base("main"))
    other = plan.add(github.repository_id())

    with pytest.raises(ExecutionException):
        plan.execute()

    assert str(denied.error) == "denied"
    assert other.error is not None
    assert str(other.error) != "denied"
