"""Batch the repository and pull-request reads used by git-stack through an injected transport."""

from collections.abc import Callable, Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import batched
from typing import Literal, cast, override

from git_client.plan import Node, Plan, Resource, lift

type GraphQLRequest = Callable[[str, Mapping[str, object]], Mapping[str, object]]


class GitHubQueryError(RuntimeError):
    """An unsuccessful GraphQL selection or a malformed response."""


@dataclass(frozen=True)
class PullRequest:
    """The fields git-stack uses when looking up a pull request by number."""

    number: int
    state: str
    head: str
    base: str
    fork: bool
    author: str | None


@dataclass(frozen=True)
class RepositoryResource(Resource):
    """A field or object in a GitHub repository.

    Set `number` for a specific pull request and omit it for the PR collection.
    The host identifies the service independently of the credentials used to reach it.
    """

    host: str
    owner: str
    repository: str
    field: str
    number: int | None = None

    @override
    def overlaps(self, other: Resource) -> bool:
        return (
            isinstance(other, RepositoryResource)
            and self.host.casefold() == other.host.casefold()
            and self.owner.casefold() == other.owner.casefold()
            and self.repository.casefold() == other.repository.casefold()
            and self.field == other.field
            and (self.number is None or other.number is None or self.number == other.number)
        )


type PullRequestState = Literal["OPEN", "CLOSED", "MERGED"]


@dataclass(frozen=True)
class PullRequestPage[T]:
    """One connection page. Callers decide whether and when to fetch the next one."""

    nodes: tuple[T, ...]
    has_next_page: bool
    end_cursor: str | None


@dataclass(frozen=True)
class LandingPullRequest:
    """Pull-request history fields for determining how a change landed."""

    number: int
    state: str
    draft: bool
    cross_repository: bool
    head_oid: str
    base: str
    merge_commit_oid: str | None


@dataclass(frozen=True)
class PullRequestReview:
    """The first page of latest opinionated review states and the mergeability fields."""

    draft: bool
    base: str
    decision: str | None
    merge_state_status: str
    states: tuple[str, ...]
    has_next_page: bool


@dataclass(frozen=True)
class ProtectedPullRequest:
    """Fields for checking whether an open pull request may be affected by a ref change."""

    number: int
    state: str
    in_merge_queue: bool
    repository: str
    review: PullRequestReview | None


_LANDING = "number state isDraft isCrossRepository headRefOid baseRefName mergeCommit { oid }"
_QUEUE = "number state isInMergeQueue repository { nameWithOwner }"
_REVIEW = (
    "isDraft baseRefName reviewDecision mergeStateStatus "
    "latestOpinionatedReviews(first: 20) { nodes { state } pageInfo { hasNextPage } }"
)


@dataclass(frozen=True)
class _PageSelection:
    field: Literal["headRefName", "baseRefName", "qualifiedName"]
    ref: str
    after: str | None
    fields: str
    states: tuple[PullRequestState, ...] | None = None

    def render(self, alias: str, variables: dict[str, object], declarations: list[str]) -> str:
        declarations.append(f"${alias}: String!")
        variables[alias] = self.ref
        args = ["first: 10"]
        if self.after is not None:
            cursor = f"{alias}_after"
            declarations.append(f"${cursor}: String!")
            variables[cursor] = self.after
            args.append(f"after: ${cursor}")
        if self.field == "headRefName":
            args.append("orderBy: {field: CREATED_AT, direction: DESC}")
            if self.states is not None:
                states = f"{alias}_states"
                declarations.append(f"${states}: [PullRequestState!]!")
                variables[states] = self.states
                args.append(f"states: ${states}")
        else:
            args.append("states: OPEN")
        selection = f"{{ nodes {{ {self.fields} }} pageInfo {{ hasNextPage endCursor }} }}"
        if self.field == "qualifiedName":
            return (
                f"{alias}: ref(qualifiedName: ${alias}) "
                f"{{ associatedPullRequests({', '.join(args)}) {selection} }}"
            )
        args.insert(0, f"{self.field}: ${alias}")
        return f"{alias}: pullRequests({', '.join(args)}) {selection}"


@dataclass(eq=False, frozen=True)
class GitHubQueries:
    """GraphQL reads in one repository. The transport owns authentication and its deadline."""

    request: GraphQLRequest
    owner: str
    repository: str
    host: str = "github.com"
    max_selections: int = 20

    def __post_init__(self) -> None:
        if not 1 <= self.max_selections <= 20:
            raise ValueError("max_selections must be between 1 and 20")

    def pull_request(self, number: int | Node[int]) -> Node[PullRequest | None]:
        """Look up a pull request by number, including its state."""
        return _Query(self, "pullRequest", _pull_request, lift(number))

    def default_branch(self) -> Node[str | None]:
        """Look up the repository's default branch."""
        return _Query(self, "defaultBranchRef", _name)

    def repository_id(self) -> Node[str]:
        """Read the repository's GraphQL ID."""
        return _Query(self, "id", _repository_id)

    def pull_requests_by_head(
        self,
        head: str,
        *,
        states: tuple[PullRequestState, ...] | None = None,
        after: str | None = None,
    ) -> Node[PullRequestPage[LandingPullRequest]]:
        """Read one newest-first page by unqualified head name."""
        if states is not None and any(
            state not in ("OPEN", "CLOSED", "MERGED") for state in states
        ):
            raise ValueError("Invalid pull request state")
        selection = _PageSelection("headRefName", head, after, _LANDING, states)
        return _Query(self, "pullRequest", _landing_page, page=selection)

    def open_pull_requests_by_base(
        self, base: str, *, after: str | None = None, include_reviews: bool = True
    ) -> Node[PullRequestPage[ProtectedPullRequest]]:
        """Read one page of open pull requests targeting an unqualified base name."""
        fields = f"{_QUEUE} {_REVIEW}" if include_reviews else _QUEUE
        selection = _PageSelection("baseRefName", base, after, fields)
        return _Query(
            self,
            "pullRequest",
            lambda value: _page(value, lambda pr: _protected_pr(pr, include_reviews)),
            page=selection,
        )

    def open_pull_requests_for_ref(
        self, ref: str, *, after: str | None = None, include_reviews: bool = True
    ) -> Node[PullRequestPage[ProtectedPullRequest] | None]:
        """Read one page of open PRs associated with a qualified ref, or None if absent."""
        fields = f"{_QUEUE} {_REVIEW}" if include_reviews else _QUEUE
        selection = _PageSelection("qualifiedName", ref, after, fields)

        def decode(value: object) -> PullRequestPage[ProtectedPullRequest] | None:
            if value is None:
                return None
            return _page(
                _object(value).get("associatedPullRequests"),
                lambda pr: _protected_pr(pr, include_reviews),
            )

        return _Query(self, "pullRequest", decode, page=selection)


class _Query[T](Node[T]):
    def __init__(
        self,
        github: GitHubQueries,
        field: str,
        decode: Callable[[object], T],
        number: Node[int] | None = None,
        *,
        page: _PageSelection | None = None,
    ) -> None:
        self.github = github
        self.field = field
        self.decode = decode
        self.number = number
        self.page = page

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return () if self.number is None else (self.number,)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return self.github

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        number = None if self.number is None else self.number.get()
        if self.number is not None and (type(number) is not int or not 1 <= number < 2**31):
            # Reject invalid GraphQL variables before they can invalidate other selections.
            raise ValueError("A pull request number must be a positive GraphQL Int")
        yield RepositoryResource(
            self.github.host,
            self.github.owner,
            self.github.repository,
            self.field,
            number,
        )
        if self.page is not None and self.page.field == "qualifiedName":
            yield RepositoryResource(
                self.github.host, self.github.owner, self.github.repository, "ref"
            )

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    def describe(self) -> str:
        query = self.field if self.page is None else f"{self.page.field}={self.page.ref}"
        return f"GitHub {self.github.owner}/{self.github.repository} {query}"

    @override
    @classmethod
    def starts_process(cls, plan: Plan) -> bool:
        return False

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[_Query[object]], plan: Plan) -> None:
        github = nodes[0].github
        for group in batched(nodes, github.max_selections, strict=False):
            if plan.aborting:
                for node in group:
                    plan.leave(node)
                continue
            try:
                results = _request(group, github)
            except Exception as error:  # noqa: BLE001
                results = [(None, error)] * len(group)
            for node, (result, error) in zip(group, results, strict=True):
                if error is None:
                    plan.set_result(node, result)
                else:
                    plan.fail(node, error)


def _request(
    nodes: Sequence[_Query[object]], github: GitHubQueries
) -> list[tuple[object, Exception | None]]:
    variables: dict[str, object] = {"owner": github.owner, "name": github.repository}
    declarations = ["$owner: String!", "$name: String!"]
    selections: list[str] = []
    aliases = {f"q{i}": node for i, node in enumerate(nodes)}
    for alias, node in aliases.items():
        if node.page is not None:
            selections.append(node.page.render(alias, variables, declarations))
        elif node.number is None:
            field = "defaultBranchRef { name }" if node.field == "defaultBranchRef" else "id"
            selections.append(f"{alias}: {field}")
        else:
            declarations.append(f"${alias}: Int!")
            variables[alias] = node.number.get()
            selections.append(
                f"{alias}: pullRequest(number: ${alias}) "
                "{ number state headRefName baseRefName isCrossRepository author { login } }"
            )

    query = (
        f"query({', '.join(declarations)}) {{ repository(owner: $owner, name: $name) "
        f"{{ {' '.join(selections)} }} }}"
    )
    response = github.request(query, variables)
    errors: dict[str, Exception] = {}
    for item in _array(response.get("errors", [])):
        error = _object(item)
        message = _field(error, "message", str)
        path = _array(error.get("path", []))
        if len(path) < 2 or path[0] != "repository" or str(path[1]) not in aliases:
            raise GitHubQueryError(message)
        errors.setdefault(str(path[1]), GitHubQueryError(message))

    results: list[tuple[object, Exception | None]] = []
    for alias, node in aliases.items():
        if (error := errors.get(alias)) is not None:
            results.append((None, error))
        else:
            try:
                # A non-null field error can null the enclosing repository. Keep any
                # alias-specific error even when the rest of the results are unavailable.
                repository = _object(_object(response.get("data")).get("repository"))
                if alias not in repository:
                    raise GitHubQueryError(f"GitHub omitted selection {alias}")
                result = node.decode(repository[alias])
            except GitHubQueryError as error:
                results.append((None, error))
            else:
                results.append((result, None))
    return results


def _object(value: object) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise GitHubQueryError("Expected a GraphQL response object")
    return cast(Mapping[str, object], value)


def _array(value: object) -> Sequence[object]:
    if not isinstance(value, list):
        raise GitHubQueryError("Expected a GraphQL response array")
    return cast(list[object], value)


def _field[T](data: Mapping[str, object], key: str, kind: type[T]) -> T:
    value = data.get(key)
    if not isinstance(value, kind):
        raise GitHubQueryError(f"Invalid GitHub field {key}")
    return value


def _name(value: object) -> str | None:
    return None if value is None else _field(_object(value), "name", str)


def _pull_request(value: object) -> PullRequest | None:
    if value is None:
        return None
    data = _object(value)
    author = data.get("author")
    return PullRequest(
        _field(data, "number", int),
        _field(data, "state", str),
        _field(data, "headRefName", str),
        _field(data, "baseRefName", str),
        _field(data, "isCrossRepository", bool),
        None if author is None else _field(_object(author), "login", str),
    )


def _repository_id(value: object) -> str:
    if not isinstance(value, str):
        raise GitHubQueryError("Invalid GitHub repository ID")
    return value


def _optional_string(data: Mapping[str, object], key: str) -> str | None:
    if key not in data:
        raise GitHubQueryError(f"GitHub omitted field {key}")
    return None if data[key] is None else _field(data, key, str)


def _page[T](value: object, decode: Callable[[object], T]) -> PullRequestPage[T]:
    data = _object(value)
    info = _object(data.get("pageInfo"))
    has_next_page = _field(info, "hasNextPage", bool)
    end_cursor = _optional_string(info, "endCursor")
    if has_next_page and end_cursor is None:
        raise GitHubQueryError("GitHub indicated another page without an end cursor")
    return PullRequestPage(
        tuple(decode(node) for node in _array(data.get("nodes"))),
        has_next_page,
        end_cursor,
    )


def _landing_page(value: object) -> PullRequestPage[LandingPullRequest]:
    return _page(value, _landing_pr)


def _landing_pr(value: object) -> LandingPullRequest:
    data = _object(value)
    merge = data.get("mergeCommit")
    return LandingPullRequest(
        _field(data, "number", int),
        _field(data, "state", str),
        _field(data, "isDraft", bool),
        _field(data, "isCrossRepository", bool),
        _field(data, "headRefOid", str),
        _field(data, "baseRefName", str),
        None if merge is None else _field(_object(merge), "oid", str),
    )


def _protected_pr(value: object, include_reviews: bool) -> ProtectedPullRequest:
    data = _object(value)
    review = None
    if include_reviews:
        reviews = _object(data.get("latestOpinionatedReviews"))
        review = PullRequestReview(
            _field(data, "isDraft", bool),
            _field(data, "baseRefName", str),
            _optional_string(data, "reviewDecision"),
            _field(data, "mergeStateStatus", str),
            tuple(_field(_object(node), "state", str) for node in _array(reviews.get("nodes"))),
            _field(_object(reviews.get("pageInfo")), "hasNextPage", bool),
        )
    return ProtectedPullRequest(
        _field(data, "number", int),
        _field(data, "state", str),
        _field(data, "isInMergeQueue", bool),
        _field(_object(data.get("repository")), "nameWithOwner", str),
        review,
    )
