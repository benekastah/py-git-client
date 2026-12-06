"""Exercise the GitHub query plugin through the real Plan scheduler."""

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Self, cast, override

import pytest

from git_client import Git
from git_client.plan import (
    ErrorBoundary,
    ExecutionException,
    Map,
    Node,
    Plan,
    PlanError,
    Resource,
    lift,
)
from git_client.plan.github import (
    AddToStack,
    ClosePullRequest,
    CreatePullRequest,
    CreateStack,
    GitHubQueries,
    GitHubQueryError,
    PullRequest,
    PullRequestStack,
    RepositoryResource,
    StackLink,
    Unstack,
    UpdatePullRequest,
)
from tests.plan_helpers import Barrier

URL = "https://github.com/owner/repo/pull/1"


def decoded(answer: object) -> Mapping[str, object]:
    """A caller's own decode of its own selection: it reads what it asked for (see
    GitHubQueries.select), with none of this module's decoders."""
    assert isinstance(answer, Mapping)
    return cast("Mapping[str, object]", answer)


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
                    "id": f"PR_{value}",
                    "url": "https://github.com/owner/repo/pull/1",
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

    assert pr.get() == PullRequest(7, "OPEN", "topic", "main", False, None, "PR_7", URL)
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
        PullRequest(n, "OPEN", "topic", "main", False, None, f"PR_{n}", URL) for n in range(1, 6)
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


@dataclass
class Mutations:
    """A transport that answers reads and batched mutations, recording each request. A
    mutation's aliases are answered one entry each, as GitHub answers a document's."""

    calls: list[tuple[str, Mapping[str, object]]] = field(default_factory=list)
    number: int = 7
    refuse: str | None = None  # an alias GitHub answers with an error

    def __call__(self, query: str, variables: Mapping[str, object]) -> Mapping[str, object]:
        self.calls.append((query, variables))
        if query.startswith("mutation"):
            data: dict[str, object] = {}
            errors: list[object] = []
            for alias, name in re.findall(r"(m\d+): (\w+)\(input", query):
                if alias == self.refuse:
                    errors.append({"path": [alias], "message": "A pull request already exists"})
                    continue
                given = cast("Mapping[str, object]", variables[alias])
                identifier = str(given.get("pullRequestId", ""))
                # An update names its pull request by id; the fake's ids are PR_<number>.
                updated = int(identifier.removeprefix("PR_")) if identifier[3:].isdigit() else 0
                data[alias] = {
                    "pullRequest": {
                        "number": self.number if name == "createPullRequest" else updated,
                        "state": "OPEN",
                        "headRefName": given.get("headRefName", "topic"),
                        "baseRefName": given.get("baseRefName", "main"),
                        "isCrossRepository": False,
                        "author": {"login": "someone"},
                        "id": given.get("pullRequestId", "PR_id"),
                        "url": "https://github.com/owner/repo/pull/1",
                    }
                }
            return {"data": data, "errors": errors}
        repository: dict[str, object] = {}
        for alias in re.findall(r"(q\d+): pullRequest\(number", query):
            repository[alias] = {
                "number": variables[alias],
                "state": "OPEN",
                "headRefName": "topic",
                "baseRefName": "main",
                "isCrossRepository": False,
                "author": None,
                "id": f"PR_{variables[alias]}",
                "url": "https://github.com/owner/repo/pull/1",
            }
        for alias in re.findall(r"(q\d+): id", query):
            repository[alias] = "REPO_id"
        for alias in re.findall(r"(q\d+): defaultBranchRef", query):
            repository[alias] = {"name": "main"}
        for alias in re.findall(r"(q\d+): pullRequests\(", query):
            repository[alias] = {
                "nodes": [
                    {
                        "number": 42,
                        "state": "OPEN",
                        "isInMergeQueue": False,
                        "repository": {"nameWithOwner": "owner/repo"},
                        "isDraft": False,
                        "baseRefName": "main",
                        "reviewDecision": None,
                        "mergeStateStatus": "CLEAN",
                        "latestOpinionatedReviews": {
                            "nodes": [],
                            "pageInfo": {"hasNextPage": False},
                        },
                    }
                ],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            }
        return {"data": {"repository": repository}, "errors": []}


def test_a_create_sends_one_mutation_and_gives_back_the_pull_request(repo: Git) -> None:
    request = Mutations()
    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    made = plan.add(
        CreatePullRequest(
            github, github.repository_id(), base="main", head="topic", title="A change"
        )
    )

    plan.execute()

    assert made.get() == PullRequest(7, "OPEN", "topic", "main", False, "someone", "PR_id", URL)
    mutations = [query for query, _ in request.calls if query.startswith("mutation")]
    assert len(mutations) == 1
    _, variables = request.calls[-1]
    assert variables == {
        "m0": {
            "repositoryId": "REPO_id",
            "baseRefName": "main",
            "headRefName": "topic",
            "title": "A change",
            "draft": False,
        }
    }


def test_an_update_retargets_and_rewrites_in_one_mutation(repo: Git) -> None:
    request = Mutations()
    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    pull_request = plan.add(github.pull_request(42))
    plan.add(UpdatePullRequest(github, pull_request, base="release", body="Why"))

    plan.execute()

    _, variables = request.calls[-1]
    assert variables == {"m0": {"pullRequestId": "PR_42", "baseRefName": "release", "body": "Why"}}


def test_two_mutations_share_one_request(repo: Git) -> None:
    """What git-stack does by hand: one document, an alias each. GraphQL runs a document's
    mutations one after another, so each is made as running it alone would make it."""
    request = Mutations()
    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    identifier = github.repository_id()
    made = [
        plan.add(CreatePullRequest(github, identifier, base="main", head=head, title=head))
        for head in ("one", "two")
    ]

    plan.execute()

    mutations = [query for query, _ in request.calls if query.startswith("mutation")]
    assert len(mutations) == 1
    assert "m0: createPullRequest" in mutations[0] and "m1: createPullRequest" in mutations[0]
    assert [node.get().head for node in made] == ["one", "two"]  # each its own alias's answer


def test_a_refused_alias_fails_its_node_and_leaves_the_others_done(repo: Git) -> None:
    """The cost of batching writes: the mutations before a failure have been made, so each
    node gets the answer of its own alias rather than the group failing whole."""
    request = Mutations(refuse="m1")
    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    identifier = github.repository_id()
    made = [
        plan.add(CreatePullRequest(github, identifier, base="main", head=head, title=head))
        for head in ("one", "two", "three")
    ]

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is made[1]
    assert "already exists" in str(raised.value.__cause__)
    assert [node.done for node in made] == [True, False, True]


def test_a_read_of_the_updated_pull_request_waits_but_another_doesnt(repo: Git) -> None:
    """What these nodes are for: a read of PR 42 after an update of it waits for the update,
    while a read of PR 43 runs before it, their resources being disjoint. It doesn't join the
    first request, though: the update names the pull request it writes from its input, so what
    it writes is unknown until that input has run, and until then nothing passes it."""
    request = Mutations()
    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    before = plan.add(github.pull_request(42))
    plan.add(UpdatePullRequest(github, before, body="Why"))
    after = plan.add(github.pull_request(42))
    other = plan.add(github.pull_request(43))

    plan.execute()

    kinds = ["mutation" if query.startswith("mutation") else "query" for query, _ in request.calls]
    assert kinds == ["query", "query", "mutation", "query"]  # 43 before the mutation, 42 after
    read = [pull.number for pull in (before.get(), after.get(), other.get()) if pull]
    assert read == [42, 42, 43]


@pytest.mark.parametrize("ordered", [True, False])
def test_a_create_waits_for_a_push_only_when_told_to(repo: Git, ordered: bool) -> None:
    """GitHub refuses a head it can't see, and no resource says a push publishes this branch,
    so the caller says so with `after`. The stand-in push declares a resource of its own, so
    without `after` nothing holds the creation back and it goes first."""
    request = Mutations()
    github = GitHubQueries(request, "owner", "repo")
    sent: list[int] = []

    class Push(Node[None]):
        """A push, as far as ordering goes: it writes a ref, which no GitHub read touches."""

        @override
        def writes(self, plan: Plan) -> Iterable[Resource]:
            return (RepositoryResource("github.com", "owner", "repo", "ref"),)

        @override
        def reads(self, plan: Plan) -> Iterable[Resource]:
            return ()

        @override
        @classmethod
        def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
            for node in nodes:
                sent.append(len([q for q, _ in request.calls if q.startswith("mutation")]))
                plan.set_result(node, None)

    pushed = Push()
    plan = Plan(repo)
    # The creation first in program order, so only `after` can hold it back: were the push
    # first, program order would order them and `after` would change nothing observable.
    plan.add(
        CreatePullRequest(
            github,
            github.repository_id(),
            base="main",
            head="topic",
            title="A change",
            after=(pushed,) if ordered else (),
        )
    )
    plan.add(pushed)

    plan.execute()

    # Ordered, the push runs before the mutation is sent; unordered, the creation goes first.
    assert sent == [0 if ordered else 1]


def test_an_update_holds_back_a_listing_but_not_another_pull_request(repo: Git) -> None:
    """Writing the one pull request orders a listing too, since a resource with no number is
    the collection and overlap takes a missing number on either side for every number. A read
    of another pull request by number isn't held back: nothing this writes can change it."""

    def order(read: Callable[[GitHubQueries], Node[object]]) -> list[str]:
        request = Mutations()
        github = GitHubQueries(request, "owner", "repo")
        plan = Plan(repo)
        pull_request = plan.add(github.pull_request(42))
        plan.add(UpdatePullRequest(github, pull_request, base="release"))
        plan.add(read(github))
        plan.execute()
        return ["mutation" if q.startswith("mutation") else "query" for q, _ in request.calls]

    assert order(lambda gh: gh.open_pull_requests_by_base("main"))[-1] == "query"
    assert order(lambda gh: gh.pull_request(43))[-1] == "mutation"


def test_a_dry_run_sends_no_mutation_and_says_it_would_run(repo: Git) -> None:
    request = Mutations()
    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    made = plan.add(
        CreatePullRequest(
            github, github.repository_id(), base="main", head="topic", title="A change"
        )
    )

    plan.execute(dry_run=True)

    assert not [query for query, _ in request.calls if query.startswith("mutation")]
    assert made in plan.state().would_run


def test_a_mutations_graphql_error_fails_its_node(repo: Git) -> None:
    def request(query: str, variables: Mapping[str, object]) -> Mapping[str, object]:
        if query.startswith("mutation"):
            return {"errors": [{"message": "A pull request already exists"}]}
        return {"data": {"repository": {"q0": "REPO_id"}}, "errors": []}

    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    made = plan.add(
        CreatePullRequest(
            github, github.repository_id(), base="main", head="topic", title="A change"
        )
    )

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is made
    assert "already exists" in str(raised.value.__cause__)


def updating(github: GitHubQueries, pull_request: Node[PullRequest | None]) -> Node[PullRequest]:
    """An update of the pull request, for the test below's two write classes."""
    return UpdatePullRequest(github, pull_request, body="Why")


@pytest.mark.parametrize(
    ("write", "said"), [(updating, "update"), (ClosePullRequest, "close")], ids=["update", "close"]
)
def test_a_write_of_a_pull_request_github_doesnt_have_says_so(
    repo: Git,
    write: Callable[[GitHubQueries, Node[PullRequest | None]], Node[PullRequest]],
    said: str,
) -> None:
    """The read answers None for a pull request GitHub doesn't have, which is each write
    node's own failure to report: without it, `writes` would raise an AttributeError naming
    nothing."""

    def request(query: str, variables: Mapping[str, object]) -> Mapping[str, object]:
        return {"data": {"repository": {"q0": None}}, "errors": []}

    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    pull_request = plan.add(github.pull_request(404))
    written = plan.add(write(github, pull_request))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is written
    assert f"no such pull request to {said}" in str(raised.value.__cause__)


def test_an_update_that_changes_nothing_is_refused() -> None:
    github = GitHubQueries(Mutations(), "owner", "repo")
    with pytest.raises(ValueError, match="base, a title or a body"):
        UpdatePullRequest(github, github.pull_request(1))


def test_a_failed_chunk_leaves_the_mutations_after_it_unsent(repo: Git) -> None:
    """A write that fails halts the plan, so the chunks a group splits into stop there: the
    pull requests after the failure aren't opened, as a WriteConfig group's changes aren't
    made. Without this, a refusal in chunk one would still open every pull request in two."""
    request = Mutations(refuse="m1")
    github = GitHubQueries(request, "owner", "repo", max_selections=2)
    plan = Plan(repo)
    identifier = github.repository_id()
    made = [
        plan.add(CreatePullRequest(github, identifier, base="main", head=f"b{n}", title=f"b{n}"))
        for n in range(5)
    ]

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is made[1]
    # One chunk sent, of two mutations: the first done, the second refused, the rest unsent.
    assert len([query for query, _ in request.calls if query.startswith("mutation")]) == 1
    assert [node.done for node in made] == [True, False, False, False, False]
    assert raised.value.state.not_run == tuple(made[2:])


def test_an_error_naming_no_alias_keeps_what_github_did_answer(repo: Git) -> None:
    """Throwing the answers away would lose the number and id of a pull request just opened,
    which is how a second one for the same branch happens. So the aliases GitHub answered
    stand, and only those it left unanswered fail."""

    def request(query: str, variables: Mapping[str, object]) -> Mapping[str, object]:
        if not query.startswith("mutation"):
            return {"data": {"repository": {"q0": "REPO_id"}}, "errors": []}
        return {
            "data": {
                "m0": {
                    "pullRequest": {
                        "number": 7,
                        "state": "OPEN",
                        "headRefName": "one",
                        "baseRefName": "main",
                        "isCrossRepository": False,
                        "author": None,
                        "id": "PR_7",
                        "url": "https://github.com/owner/repo/pull/1",
                    }
                }
            },
            "errors": [{"message": "Something went wrong"}],  # no path: not one alias's
        }

    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    identifier = github.repository_id()
    first, second = (
        plan.add(CreatePullRequest(github, identifier, base="main", head=head, title=head))
        for head in ("one", "two")
    )

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert first.get().number == 7  # answered, so its pull request isn't lost
    assert raised.value.node is second
    assert "Something went wrong" in str(second.error)


def test_an_error_for_an_alias_of_another_request_fails_only_the_unanswered(repo: Git) -> None:
    """A path naming an alias this request doesn't have is no alias's, so it reads as the
    whole request's, like an error with no path at all."""

    def request(query: str, variables: Mapping[str, object]) -> Mapping[str, object]:
        if not query.startswith("mutation"):
            return {"data": {"repository": {"q0": "REPO_id"}}, "errors": []}
        return {"data": None, "errors": [{"path": ["m9"], "message": "Not your alias"}]}

    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    made = plan.add(
        CreatePullRequest(
            github, github.repository_id(), base="main", head="topic", title="A change"
        )
    )

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is made
    assert "Not your alias" in str(made.error)


def test_a_write_ordered_after_other_work_isnt_a_barrier(repo: Git) -> None:
    """A node's resource questions read its inputs, not its `after` too (`asked_after`), so a
    creation told to wait for a push still says what it writes before the push has run, and a
    read it can't affect isn't held back. Without that, `after=` would make it a barrier.

    Its own inputs must be known for that to show: a creation whose repository id is still to
    be read can't say what it writes either way, which is why this one is given it."""
    request = Mutations()
    github = GitHubQueries(request, "owner", "repo")
    sent: list[int] = []

    class Push(Node[None]):
        """A push, as far as ordering goes: it writes a ref, which no GitHub read touches."""

        @override
        def writes(self, plan: Plan) -> Iterable[Resource]:
            return (RepositoryResource("github.com", "owner", "repo", "ref"),)

        @override
        def reads(self, plan: Plan) -> Iterable[Resource]:
            return ()

        @override
        @classmethod
        def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
            for node in nodes:
                sent.append(len([q for q, _ in request.calls if not q.startswith("mutation")]))
                plan.set_result(node, None)

    pushed = Push()
    plan = Plan(repo)
    plan.add(
        CreatePullRequest(
            github,
            lift("REPO_id"),  # known already, so only `after` can hold the question back
            base="main",
            head="topic",
            title="A change",
            after=(pushed,),
        )
    )
    branch = plan.add(github.default_branch())  # a read the creation can't affect
    plan.add(pushed)

    plan.execute()

    assert branch.get() == "main"
    # The read ran before the push, in the first round: it wasn't held behind the creation.
    assert sent == [1]


@pytest.mark.parametrize(
    "answer",
    [
        "oops",
        [{"path": ["m1"]}],
        [[]],
        # Well formed, and naming the alias GitHub answered in full: only keeping an answered
        # alias over its own error leaves that node done.
        [{"path": ["m0", "author"], "message": "Could not resolve the author"}],
    ],
    ids=["a string", "no message", "no object", "an answered alias's"],
)
def test_a_malformed_errors_value_fails_only_the_nodes_left_unanswered(
    repo: Git, answer: object
) -> None:
    """GitHub's `errors` is a list of objects with a message. Anything else names no alias, so
    it reads as the whole request's — and still only fails the aliases GitHub left unanswered,
    since the mutations it did answer were made."""

    def request(query: str, variables: Mapping[str, object]) -> Mapping[str, object]:
        if not query.startswith("mutation"):
            return {"data": {"repository": {"q0": "REPO_id"}}, "errors": []}
        return {
            "data": {
                "m0": {
                    "pullRequest": {
                        "number": 7,
                        "state": "OPEN",
                        "headRefName": "one",
                        "baseRefName": "main",
                        "isCrossRepository": False,
                        "author": None,
                        "id": "PR_7",
                        "url": "https://github.com/owner/repo/pull/1",
                    }
                }
            },
            "errors": answer,
        }

    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    identifier = github.repository_id()
    first, second = (
        plan.add(CreatePullRequest(github, identifier, base="main", head=head, title=head))
        for head in ("one", "two")
    )

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert first.get().number == 7  # answered, so its pull request isn't thrown away
    assert raised.value.node is second
    assert isinstance(second.error, GitHubQueryError)
    assert second.error is not first.error


def test_an_error_for_an_alias_github_answered_in_full_is_not_its_failure(repo: Git) -> None:
    """An error naming an alias is only that node's failure where GitHub gave the alias no
    pull request: one answered in full was made, and failing it would have a caller's retry
    open a second pull request for the same branch."""

    def request(query: str, variables: Mapping[str, object]) -> Mapping[str, object]:
        if not query.startswith("mutation"):
            return {"data": {"repository": {"q0": "REPO_id"}}, "errors": []}
        return {
            "data": {
                "m0": {
                    "pullRequest": {
                        "number": 7,
                        "state": "OPEN",
                        "headRefName": "topic",
                        "baseRefName": "main",
                        "isCrossRepository": False,
                        "author": None,
                        "id": "PR_7",
                        "url": "https://github.com/owner/repo/pull/1",
                    }
                }
            },
            "errors": [{"path": ["m0", "author"], "message": "Could not resolve the author"}],
        }

    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    made = plan.add(
        CreatePullRequest(
            github, github.repository_id(), base="main", head="topic", title="A change"
        )
    )

    plan.execute()

    assert made.get().number == 7


def test_an_update_describes_a_pull_request_github_hasnt_got(repo: Git) -> None:
    """A description is wanted while reporting the failure of a write whose pull request the
    read answered None for, so describing it says so rather than raising in its turn."""

    def request(query: str, variables: Mapping[str, object]) -> Mapping[str, object]:
        return {"data": {"repository": {"q0": None}}, "errors": []}

    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    pull_request = plan.add(github.pull_request(404))
    update = plan.add(UpdatePullRequest(github, pull_request, body="Why"))

    with pytest.raises(ExecutionException):
        plan.execute()

    assert "update pull request #? (body)" in update.describe()
    assert "#?" in str(plan)


@dataclass
class Rest:
    """A REST transport: records each call, and answers from `answers` by method and path."""

    answers: dict[tuple[str, str], tuple[int, object]] = field(default_factory=dict)
    calls: list[tuple[str, str, Mapping[str, object] | None]] = field(default_factory=list)

    def __call__(
        self, method: str, path: str, body: Mapping[str, object] | None
    ) -> tuple[int, object]:
        self.calls.append((method, path, body))
        # A GET of the stacks answers a list of them; the writes answer the stack.
        default: tuple[int, object] = (200, []) if method == "GET" else (200, {"number": 9})
        return self.answers.get((method, path), default)


def test_a_repository_with_no_stacked_pull_requests_says_so_as_a_value(repo: Git) -> None:
    """What git-stack asked for: every push that makes pull requests tries to link them once,
    and most repositories answer 404. That is a fact about the repository, not a failure, so
    it comes back as a value and the plan goes on."""
    rest = Rest({("POST", "repos/owner/repo/stacks"): (404, {"message": "Not Found"})})
    github = GitHubQueries(Mutations(), "owner", "repo", rest=rest)
    plan = Plan(repo)
    linked = plan.add(CreateStack(github, [7, 8]))
    after = plan.add(Barrier())

    plan.execute()

    assert linked.get() == StackLink(None)
    assert not linked.get().linked
    assert after.done  # the plan went on
    assert rest.calls == [("POST", "repos/owner/repo/stacks", {"pull_requests": [7, 8]})]


def test_a_stack_made_comes_back_with_its_number(repo: Git) -> None:
    rest = Rest({("POST", "repos/owner/repo/stacks"): (201, {"number": 42})})
    github = GitHubQueries(Mutations(), "owner", "repo", rest=rest)
    plan = Plan(repo)
    linked = plan.add(CreateStack(github, [7, 8]))

    plan.execute()

    assert linked.get() == StackLink(42)
    assert linked.get().linked


@pytest.mark.parametrize("status", [404, 403, 422])
def test_an_add_or_an_unstack_that_fails_carries_githubs_message(repo: Git, status: int) -> None:
    """git-stack's other requirement: unlike making a stack, these fail, 404 included — the
    stack was there to act on, so GitHub saying otherwise is news — and the message is kept."""

    def adding(gh: GitHubQueries) -> Node[None]:
        return AddToStack(gh, 42, [7])

    def unstacking(gh: GitHubQueries) -> Node[None]:
        return Unstack(gh, 42)

    for node, path in (
        (adding, "repos/owner/repo/stacks/42/add"),
        (unstacking, "repos/owner/repo/stacks/42/unstack"),
    ):
        rest = Rest({("POST", path): (status, {"message": "Nope, says GitHub"})})
        github = GitHubQueries(Mutations(), "owner", "repo", rest=rest)
        plan = Plan(repo)
        failed = plan.add(node(github))

        with pytest.raises(ExecutionException) as raised:
            plan.execute()

        assert raised.value.node is failed
        assert f"HTTP {status}" in str(failed.error)
        assert "Nope, says GitHub" in str(failed.error)


def test_the_stack_of_a_pull_request_is_read_in_one_call(repo: Git) -> None:
    rest = Rest(
        {
            ("GET", "repos/owner/repo/stacks?pull_request=7"): (
                200,
                [{"number": 42, "pull_requests": [{"number": 7}, {"number": 8}]}],
            )
        }
    )
    github = GitHubQueries(Mutations(), "owner", "repo", rest=rest)
    plan = Plan(repo)
    found = plan.add(github.pull_request_stack(7))

    plan.execute()

    assert found.get() == PullRequestStack(42, (7, 8))


@pytest.mark.parametrize(
    ("status", "answer"), [(404, {"message": "Not Found"}), (200, [])], ids=["404", "an empty list"]
)
def test_a_pull_request_in_no_stack_reads_as_none(repo: Git, status: int, answer: object) -> None:
    rest = Rest({("GET", "repos/owner/repo/stacks?pull_request=7"): (status, answer)})
    github = GitHubQueries(Mutations(), "owner", "repo", rest=rest)
    plan = Plan(repo)
    found = plan.add(github.pull_request_stack(7))

    plan.execute()

    assert found.get() is None


def test_a_stack_write_orders_against_a_stack_read(repo: Git) -> None:
    """What these being nodes buys: git-stack's unstack runs between other writes, and a read
    of any pull request's stack waits for a write of any stack."""
    rest = Rest()
    github = GitHubQueries(Mutations(), "owner", "repo", rest=rest)
    plan = Plan(repo)
    plan.add(Unstack(github, 42))
    plan.add(github.pull_request_stack(7))

    plan.execute()

    assert [method for method, _, _ in rest.calls] == ["POST", "GET"]  # the read waited


def test_a_dry_run_makes_no_stack_and_says_it_would(repo: Git) -> None:
    rest = Rest()
    github = GitHubQueries(Mutations(), "owner", "repo", rest=rest)
    plan = Plan(repo)
    linked = plan.add(CreateStack(github, [7]))

    plan.execute(dry_run=True)

    assert rest.calls == []
    assert linked in plan.state().would_run


def test_a_repository_given_no_rest_transport_says_so(repo: Git) -> None:
    """The GraphQL transport can't make these calls, so a repository configured with only
    that one says what is missing rather than failing obscurely."""
    github = GitHubQueries(Mutations(), "owner", "repo")
    plan = Plan(repo)
    plan.add(CreateStack(github, [7]))
    made = plan.add(Barrier())

    # From `check`, so it's said before anything runs rather than after earlier writes.
    with pytest.raises(PlanError, match="no REST transport"):
        plan.execute()

    assert not made.done


def test_making_a_stack_of_nothing_is_refused() -> None:
    github = GitHubQueries(Mutations(), "owner", "repo", rest=Rest())
    with pytest.raises(ValueError, match="pull requests to link"):
        CreateStack(github, [])
    with pytest.raises(ValueError, match="pull requests to add"):
        AddToStack(github, 42, [])
    with pytest.raises(TypeError, match="pull_requests"):
        CreateStack(github, (n for n in (7, 8)))  # pyright: ignore[reportArgumentType]


def test_a_stack_write_told_to_wait_isnt_a_barrier(repo: Git) -> None:
    """These are always given an `after` — a stack is made of pull requests that must exist,
    and taken apart before their bases move — so a write that became a barrier whenever one
    was given would cost a round trip in every real use (`asked_after`)."""
    rest = Rest()
    transport = Mutations()
    github = GitHubQueries(transport, "owner", "repo", rest=rest)
    plan = Plan(repo)
    first = plan.add(github.pull_request(1))
    plan.add(Unstack(github, 42, after=(first,)))
    # A read the unstack can't affect: it writes the stacks and the pull requests, not this.
    plan.add(github.default_branch())

    plan.execute()

    # One GraphQL request for both reads: the unstack said what it writes before `first` ran.
    assert len([q for q, _ in transport.calls if not q.startswith("mutation")]) == 1


def test_a_stack_write_orders_against_the_pull_requests_it_links(repo: Git) -> None:
    """Nothing says GitHub leaves a stacked pull request's base alone, and a tool unstacks
    before it retargets, so a write declares the pull requests it touches as well as the
    stacks: a read of one it links waits for it."""
    rest = Rest()
    transport = Mutations()
    github = GitHubQueries(transport, "owner", "repo", rest=rest)
    order: list[str] = []

    class Noting(Rest):
        def __call__(
            self, method: str, path: str, body: Mapping[str, object] | None
        ) -> tuple[int, object]:
            order.append("stack")
            return super().__call__(method, path, body)

    github = GitHubQueries(transport, "owner", "repo", rest=Noting())
    plan = Plan(repo)
    plan.add(CreateStack(github, [7, 8]))
    read = plan.add(github.pull_request(7))  # one it links: it waits
    plan.execute()
    order.append("read" if read.done else "?")

    assert order == ["stack", "read"]


def test_a_rest_transport_that_raises_fails_its_node(repo: Git) -> None:
    def refusing(method: str, path: str, body: Mapping[str, object] | None) -> tuple[int, object]:
        raise OSError("the network went away")

    github = GitHubQueries(Mutations(), "owner", "repo", rest=refusing)
    plan = Plan(repo)
    linked = plan.add(CreateStack(github, [7]))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is linked
    assert isinstance(linked.error, OSError)


def test_a_stack_given_as_a_node_is_read_for_the_path(repo: Git) -> None:
    """The stack may be another node's answer — a `pull_request_stack` read's — so the path
    takes it once that has run."""
    rest = Rest(
        {
            ("GET", "repos/owner/repo/stacks?pull_request=7"): (
                200,
                [{"number": 42, "pull_requests": [{"number": 7}]}],
            )
        }
    )
    github = GitHubQueries(Mutations(), "owner", "repo", rest=rest)
    plan = Plan(repo)
    found = plan.add(github.pull_request_stack(7))

    def numbered(stack: PullRequestStack | None) -> int:
        return 0 if stack is None else stack.number

    plan.add(Unstack(github, Map(numbered, found)))

    plan.execute()

    assert ("POST", "repos/owner/repo/stacks/42/unstack", None) in rest.calls


def test_adding_an_iterator_of_pull_requests_is_refused() -> None:
    github = GitHubQueries(Mutations(), "owner", "repo", rest=Rest())
    with pytest.raises(TypeError, match="pull_requests"):
        AddToStack(github, 42, (n for n in (7, 8)))  # pyright: ignore[reportArgumentType]


def test_an_alias_answered_null_takes_the_error_that_explains_it(repo: Git) -> None:
    """GraphQL nulls a field whose resolver failed, so an alias answered null is one GitHub
    didn't answer: what explains it is the error GitHub reported, not this library failing to
    read an object out of the null (git-stack found this)."""

    def request(query: str, variables: Mapping[str, object]) -> Mapping[str, object]:
        if not query.startswith("mutation"):
            return {"data": {"repository": {"q0": "REPO_id"}}, "errors": []}
        return {
            "data": {"m0": None},  # nulled, with the reason reported for the request
            "errors": [{"message": "Resource not accessible by integration"}],
        }

    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    made = plan.add(
        CreatePullRequest(
            github, github.repository_id(), base="main", head="topic", title="A change"
        )
    )

    with pytest.raises(ExecutionException):
        plan.execute()

    assert "Resource not accessible" in str(made.error)
    assert "GraphQL response object" not in str(made.error)


@pytest.mark.parametrize("told", [True, False])
def test_a_created_pull_request_carries_its_url_and_can_let_maintainers_push(
    repo: Git, told: bool
) -> None:
    """Both git-stack's asks of the creation: it reports the url, and GitHub takes
    `maintainerCanModify` as the caller says, False included (see the test below for the
    caller who says nothing)."""
    request = Mutations()
    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    made = plan.add(
        CreatePullRequest(
            github,
            github.repository_id(),
            base="main",
            head="topic",
            title="A change",
            maintainer_can_modify=told,
        )
    )

    plan.execute()

    assert made.get().url == URL
    _, variables = request.calls[-1]
    assert cast("Mapping[str, object]", variables["m0"])["maintainerCanModify"] is told


def test_a_creation_told_nothing_about_maintainers_says_nothing(repo: Git) -> None:
    """GitHub's own default stands where the caller names none, so the input omits it."""
    request = Mutations()
    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    plan.add(
        CreatePullRequest(
            github, github.repository_id(), base="main", head="topic", title="A change"
        )
    )

    plan.execute()

    _, variables = request.calls[-1]
    assert "maintainerCanModify" not in cast("Mapping[str, object]", variables["m0"])


def test_closing_a_pull_request_is_one_mutation_naming_it_by_id(repo: Git) -> None:
    """git-stack closes orphaned drafts under --force, which wants to be in the plan with the
    rest of its writes."""
    request = Mutations()
    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    pull_request = plan.add(github.pull_request(42))
    closed = plan.add(ClosePullRequest(github, pull_request))

    plan.execute()

    assert closed.get().number == 42
    _, variables = request.calls[-1]
    assert variables == {"m0": {"pullRequestId": "PR_42"}}
    assert "closePullRequest" in request.calls[-1][0]


def test_two_closes_share_one_request(repo: Git) -> None:
    request = Mutations()
    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    for number in (42, 43):
        plan.add(ClosePullRequest(github, github.pull_request(number)))

    plan.execute()

    mutations = [query for query, _ in request.calls if query.startswith("mutation")]
    assert len(mutations) == 1
    assert "m0: closePullRequest" in mutations[0] and "m1: closePullRequest" in mutations[0]


def test_a_callers_own_selection_shares_the_rounds_request(repo: Git) -> None:
    """git-stack reads about ten things GitHubQueries doesn't decode. A selection of its own
    is read in the same request as the rest of the round's reads, which is the point."""
    seen: list[str] = []

    def request(query: str, variables: Mapping[str, object]) -> Mapping[str, object]:
        seen.append(query)
        return {
            "data": {
                "repository": {
                    "q0": {"isDraft": True, "reviewDecision": "APPROVED"},
                    "q1": {"name": "main"},
                }
            },
            "errors": [],
        }

    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    own = plan.add(github.select("isDraft reviewDecision", decoded, number=7))
    branch = plan.add(github.default_branch())

    plan.execute()

    assert len(seen) == 1  # one request for both
    assert "q0: pullRequest(number: $q0) { isDraft reviewDecision }" in seen[0]
    assert own.get() == {"isDraft": True, "reviewDecision": "APPROVED"}
    assert branch.get() == "main"


def test_a_root_selection_sits_beside_the_repository(repo: Git) -> None:
    """Not everything git-stack reads is under a repository: a search of the viewer's open
    pull requests is a field of the query itself."""
    seen: list[str] = []

    def request(query: str, variables: Mapping[str, object]) -> Mapping[str, object]:
        seen.append(query)
        return {"data": {"q0": {"issueCount": 2}}, "errors": []}

    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    found = plan.add(
        github.select(
            'search(query: "is:pr author:@me", type: ISSUE) { issueCount }', decoded, root=True
        )
    )

    plan.execute()

    assert "repository(" not in seen[0]  # nothing asked of the repository this round
    assert found.get() == {"issueCount": 2}


def test_a_root_selections_error_is_reported_on_its_own_node(repo: Git) -> None:
    """A root selection's error path names its alias straight away, where a repository
    field's names the repository first."""

    def request(query: str, variables: Mapping[str, object]) -> Mapping[str, object]:
        return {"data": {"q0": None}, "errors": [{"path": ["q0"], "message": "Search refused"}]}

    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    found = plan.add(
        github.select('search(query: "x", type: ISSUE) { issueCount }', decoded, root=True)
    )

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is found
    assert "Search refused" in str(found.error)


def test_a_selection_is_the_querys_own_or_a_pull_requests() -> None:
    github = GitHubQueries(Mutations(), "owner", "repo")
    with pytest.raises(ValueError, match="not both"):
        github.select("x", decoded, number=7, root=True)


PULL_REQUEST = {
    "number": 42,
    "state": "OPEN",
    "headRefName": "topic",
    "baseRefName": "main",
    "isCrossRepository": False,
    "author": None,
    "id": "PR_42",
    "url": URL,
}


def test_a_selection_waits_for_a_write_of_what_it_may_ask_for(repo: Git) -> None:
    """A selection is GraphQL text the library doesn't read, so it may ask for anything in the
    repository: it can't hoist past a write of this plan's, which would answer it from before
    the write (see RepositoryResource, whose field a selection leaves out)."""
    state = "OPEN"

    def request(query: str, variables: Mapping[str, object]) -> Mapping[str, object]:
        nonlocal state
        if query.startswith("mutation"):
            state = "CLOSED"
            return {"data": {"m0": {"pullRequest": {**PULL_REQUEST, "state": state}}}}
        # The caller's selection asks for `state` alone; this module's read asks for the lot.
        selects = re.findall(r"(q\d+): pullRequest\(number: \$\w+\) \{ state \}", query)
        repository: dict[str, object] = {}
        for alias in re.findall(r"(q\d+): pullRequest\(number", query):
            whole = {**PULL_REQUEST, "state": state}
            repository[alias] = {"state": state} if alias in selects else whole
        return {"data": {"repository": repository}, "errors": []}

    github = GitHubQueries(request, "owner", "repo")
    plan = Plan(repo)
    pull_request = plan.add(github.pull_request(42))
    closed = plan.add(ClosePullRequest(github, pull_request))
    # Nothing but program order and the resources it declares puts this after the close.
    found = plan.add(github.select("state", decoded, number=42))

    plan.execute()

    assert closed.get().state == "CLOSED"
    assert found.get() == {"state": "CLOSED"}


def test_a_root_selection_alone_declares_no_variable_it_doesnt_use(repo: Git) -> None:
    """GraphQL refuses a document declaring a variable it never names, and a round of root
    selections alone asks the repository nothing, so $owner and $name would go unused."""
    seen: list[tuple[str, Mapping[str, object]]] = []

    def request(query: str, variables: Mapping[str, object]) -> Mapping[str, object]:
        seen.append((query, variables))
        return {"data": {"q0": {"issueCount": 2}, "repository": {"q1": {"name": "main"}}}}

    github = GitHubQueries(request, "owner", "repo")
    search = 'search(query: "is:pr author:@me", type: ISSUE) { issueCount }'
    alone = Plan(repo)
    alone.add(github.select(search, decoded, root=True))

    alone.execute()

    assert seen[-1][0].startswith("query {")
    assert seen[-1][1] == {}

    # Asking the repository something in the same round is what declares them.
    both = Plan(repo)
    both.add(github.select(search, decoded, root=True))
    both.add(github.default_branch())

    both.execute()

    assert seen[-1][0].startswith("query($owner: String!, $name: String!) {")
    assert seen[-1][1] == {"owner": "owner", "name": "repo"}
