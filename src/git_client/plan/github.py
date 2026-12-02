"""Batch the repository and pull-request reads used by git-stack through an injected transport."""

from collections.abc import Callable, Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import batched
from typing import cast, override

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


class _Query[T](Node[T]):
    def __init__(
        self,
        github: GitHubQueries,
        field: str,
        decode: Callable[[object], T],
        number: Node[int] | None = None,
    ) -> None:
        self.github = github
        self.field = field
        self.decode = decode
        self.number = number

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

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    def describe(self) -> str:
        return f"GitHub {self.github.owner}/{self.github.repository} {self.field}"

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
        if node.number is None:
            selections.append(f"{alias}: defaultBranchRef {{ name }}")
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

    repository = _object(_object(response.get("data")).get("repository"))
    results: list[tuple[object, Exception | None]] = []
    for alias, node in aliases.items():
        if (error := errors.get(alias)) is not None:
            results.append((None, error))
        else:
            try:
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
