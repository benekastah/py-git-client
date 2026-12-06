"""The GitHub a plan talks to: its pull-request reads and writes through an injected GraphQL
transport, and its stacks of pull requests through an injected REST one."""

from collections.abc import Callable, Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import batched
from typing import Literal, Self, cast, override

from git_client.client import check_sequence
from git_client.plan import Node, Plan, PlanError, Resource, lift
from git_client.plan.nodes import Effect, shown

type GraphQLRequest = Callable[[str, Mapping[str, object]], Mapping[str, object]]

type RestRequest = Callable[[str, str, Mapping[str, object] | None], tuple[int, object]]
"""A REST call to the repository's host: the method, the path under its API root, and a JSON
body or None, answering the HTTP status and the decoded JSON (None where there was no body).

It answers a status rather than raising, because one status is an answer rather than a failure:
a repository without stacked pull requests says 404 to a stack being made (see CreateStack).
A transport that reaches nothing at all raises, and the node reports that."""


class GitHubQueryError(RuntimeError):
    """An unsuccessful GraphQL selection or a malformed response."""


@dataclass(frozen=True)
class PullRequest:
    """The fields git-stack uses when looking up a pull request by number, and `id`, GitHub's
    node id for it, which a write of the pull request takes (GitHub's mutations name a pull
    request by id, never by number)."""

    number: int
    state: str
    head: str
    base: str
    fork: bool
    author: str | None
    id: str
    url: str


@dataclass(frozen=True)
class RepositoryResource(Resource):
    """A field or object in a GitHub repository.

    Set `number` for a specific pull request and omit it for the PR collection. Omit `field`
    for every field of the repository, which is what a selection of the caller's own reads
    (`GitHubQueries.select`): opaque GraphQL text, so the library can't say which fields it
    asks for and must take it for all of them.
    The host identifies the service independently of the credentials used to reach it.
    """

    host: str
    owner: str
    repository: str
    field: str | None
    number: int | None = None

    @override
    def overlaps(self, other: Resource) -> bool:
        return (
            isinstance(other, RepositoryResource)
            and self.host.casefold() == other.host.casefold()
            and self.owner.casefold() == other.owner.casefold()
            and self.repository.casefold() == other.repository.casefold()
            and (self.field is None or other.field is None or self.field == other.field)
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
# What a pull request's own fields are, for a read of one and for what a write of one gives
# back: a write answers with the state it reached, as the Git writes do (PROJECT_AGENTS.md).
_PULL_REQUEST = "number state headRefName baseRefName isCrossRepository author { login } id url"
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
    """One repository on GitHub, and how a plan talks to it: `request` for the GraphQL reads
    and writes, and `rest` for the few things GitHub has no GraphQL for (its stacks of pull
    requests). A transport owns authentication and its deadline.

    The nodes of one of these share its reads' requests and judge what they touch by its host,
    owner and repository, so a plan wants one per repository, reused."""

    request: GraphQLRequest
    owner: str
    repository: str
    host: str = "github.com"
    max_selections: int = 20
    rest: RestRequest | None = None

    def __post_init__(self) -> None:
        if not 1 <= self.max_selections <= 20:
            raise ValueError("max_selections must be between 1 and 20")

    def select[T](
        self,
        fields: str,
        decode: Callable[[object], T],
        *,
        number: int | Node[int] | None = None,
        root: bool = False,
    ) -> Node[T]:
        """A read of the caller's own selection, batched with this client's other reads in its
        round: `fields` is one GraphQL field and whatever it selects, and `decode` reads the
        answer to it.

        Where it goes depends on the other two. By default it is a field of the repository
        (`select("defaultBranchRef { name }", ...)`); with `number`, the fields of that pull
        request (`select("isDraft reviewDecision", ..., number=7)`); with `root`, a field of
        the query itself, for what isn't under a repository at all (a search of the viewer's
        pull requests, say).

        Two things to know, both of which follow from the selection being the caller's own
        text spliced into a document shared with the round's other reads. It must be one
        field, since an alias names one: `"a b"` is not a selection, `"a { b c }"` is. And a
        selection GitHub refuses fails every read in that request, not only this one — the
        reads of other callers in the round included — so a tool settles its selections rather
        than building them from anything it hasn't checked. The document takes no variables of
        the caller's: write what you need into `fields`, which is what a tool that builds its
        own documents does anyway, and mind that what you write there GitHub reads as query
        text.

        What it reads, the library can't tell from that text, so it orders the read as one of
        every field of the repository, `number` narrowing it to that pull request (see
        RepositoryResource): it batches with the round's reads as any read does, and waits for
        a write before it in program order that it may be asking about."""
        if root and number is not None:
            raise ValueError("a selection is the query's own or a pull request's, not both")
        return _Query(
            self,
            "select",
            decode,
            None if number is None else lift(number),
            selection=_Selection(fields, root=root),
        )

    def pull_request_stack(self, number: int | Node[int]) -> Node[PullRequestStack | None]:
        """Read the stack a pull request is in, or None if it is in none: one REST call."""
        return _StackRead(self, lift(number))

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


@dataclass(frozen=True)
class _Selection:
    """A caller's own GraphQL selection (see GitHubQueries.select): one field and what it
    selects, and whether it belongs to the query itself rather than the repository."""

    fields: str
    root: bool = False


class _Query[T](Node[T]):
    def __init__(
        self,
        github: GitHubQueries,
        field: str,
        decode: Callable[[object], T],
        number: Node[int] | None = None,
        *,
        page: _PageSelection | None = None,
        selection: _Selection | None = None,
    ) -> None:
        self.github = github
        self.field = field
        self.decode = decode
        self.number = number
        self.page = page
        self.selection = selection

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
            # A selection of the caller's own (GitHubQueries.select) is GraphQL text the
            # library doesn't read, so it reads every field of the repository as far as
            # ordering goes: else it would hoist past a write of what it asks for. Numbered,
            # it is still that pull request's (the selection sits inside pullRequest(number:)).
            None if self.selection is not None else self.field,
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
    variables: dict[str, object] = {}
    declarations: list[str] = []
    selections: list[str] = []
    rooted: list[str] = []
    aliases = {f"q{i}": node for i, node in enumerate(nodes)}
    for alias, node in aliases.items():
        if (own := node.selection) is not None:
            if own.root:  # the query's own field, not the repository's
                rooted.append(f"{alias}: {own.fields}")
            elif node.number is None:
                selections.append(f"{alias}: {own.fields}")
            else:
                declarations.append(f"${alias}: Int!")
                variables[alias] = node.number.get()
                selections.append(f"{alias}: pullRequest(number: ${alias}) {{ {own.fields} }}")
        elif node.page is not None:
            selections.append(node.page.render(alias, variables, declarations))
        elif node.number is None:
            field = "defaultBranchRef { name }" if node.field == "defaultBranchRef" else "id"
            selections.append(f"{alias}: {field}")
        else:
            declarations.append(f"${alias}: Int!")
            variables[alias] = node.number.get()
            selections.append(f"{alias}: pullRequest(number: ${alias}) {{ {_PULL_REQUEST} }}")

    # A root selection sits beside the repository, not inside it, so its answer is read from
    # the data rather than from the repository (see the results below). A round of root
    # selections alone asks the repository nothing, and then names it nowhere: GraphQL
    # refuses a document that declares a variable it doesn't use, so $owner and $name are
    # declared with the wrapper that takes them.
    repository = ""
    if selections:
        variables |= {"owner": github.owner, "name": github.repository}
        declarations[:0] = ["$owner: String!", "$name: String!"]
        repository = f"repository(owner: $owner, name: $name) {{ {' '.join(selections)} }}"
    taken = f"({', '.join(declarations)})" if declarations else ""
    query = f"query{taken} {{ {repository} {' '.join(rooted)} }}"
    response = github.request(query, variables)
    errors: dict[str, Exception] = {}
    for item in _array(response.get("errors", [])):
        error = _object(item)
        message = _field(error, "message", str)
        path = _array(error.get("path", []))
        # A repository field's error names the repository first; a root selection's
        # (GitHubQueries.select(root=True)) names its alias straight away.
        named = ""
        if path and str(path[0]) in aliases:
            named = str(path[0])
        elif len(path) >= 2 and path[0] == "repository" and str(path[1]) in aliases:
            named = str(path[1])
        if not named:
            raise GitHubQueryError(message)
        errors.setdefault(named, GitHubQueryError(message))

    results: list[tuple[object, Exception | None]] = []
    for alias, node in aliases.items():
        if (error := errors.get(alias)) is not None:
            results.append((None, error))
        else:
            try:
                # A non-null field error can null the enclosing repository. Keep any
                # alias-specific error even when the rest of the results are unavailable.
                data = _object(response.get("data"))
                own = node.selection
                at_root = own is not None and own.root
                answers = data if at_root else _object(data.get("repository"))
                if alias not in answers:
                    raise GitHubQueryError(f"GitHub omitted selection {alias}")
                result = node.decode(answers[alias])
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
        _field(data, "id", str),
        _field(data, "url", str),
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


class _Mutation(Effect[PullRequest]):
    """A GitHub write, through the same transport its reads take, and batched as they are: a
    round's writes of one class for one client share a request, an alias each (see
    `batch_key`), which is what git-stack does by hand today. Of one class, since a plan
    groups by class before it asks for a batch key: creations share a request and updates
    share another, and a plan that interleaves them in program order pays a request for each
    run of one kind (roadmap.md has it as left to do).

    A dry run skips it and says it would run, as it does any Effect with no dry run of its own:
    GitHub offers none. It starts no git process, so a plan weighs it as in-process work (it
    weighs no round trip at all: see roadmap.md); and until a node can say it blocks on I/O
    apart from starting a process, it runs in the calling thread, serially with git."""

    irreversible = True
    runs_hooks = False
    # A document's mutations run one after another, so a group keeps program order among its
    # own members and two that conflict may still share one (see batch_key).
    batches_in_order = True

    def __init__(self, github: GitHubQueries, after: Iterable[Node[object]] = ()) -> None:
        super().__init__(after)
        self.github = github

    @override
    @classmethod
    def starts_process(cls, plan: Plan) -> bool:
        return False

    def _repository(self, field: str, number: int | None = None) -> RepositoryResource:
        return RepositoryResource(
            self.github.host, self.github.owner, self.github.repository, field, number
        )

    def document(self) -> tuple[str, str, Mapping[str, object]]:
        """The mutation's name, its input type, and the fields of its input."""
        raise NotImplementedError  # pragma: no cover - each write names its own mutation

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        """One request for a round's mutations of this class for one client, as for its reads
        (a plan groups by class before it asks this, so two classes never share a document).
        GraphQL runs the mutations of a document one after another, in the order their fields
        appear (the specification's: a mutation's root fields are executed serially), so each
        node's write is made as running it alone would make it, and program order within the
        group is kept by `batches_in_order`. What a batch costs is a partial failure: a
        mutation after one that fails has still been made, so the group gives each node the
        result of its own alias, and stops at the chunk that failed (see `execute_group`)."""
        del plan
        return self.github

    @override
    def asked_after(self) -> Iterable[Node[object]]:
        """What it reads, not its `after` too: the questions below read only those, so a node
        ordered after unrelated work still says what it writes before that work has run."""
        return self._reads()

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        chunks = list(batched(nodes, nodes[0].github.max_selections, strict=False))
        for position, group in enumerate(chunks):
            if plan.aborting:
                for node in group:
                    plan.leave(node)
                continue
            try:
                results = _mutate(group)
            except Exception as error:  # noqa: BLE001 - the transport's, reported on each node
                results = [(None, error)] * len(group)
            for node, (result, error) in zip(group, results, strict=True):
                if error is None:
                    plan.set_result(node, result)
                else:
                    plan.fail(node, error)
            if any(error is not None for _, error in results):
                # A write that fails halts the plan, so the chunks after this one aren't sent:
                # left for the caller to decide about, as a WriteConfig group's changes are.
                for later in chunks[position + 1 :]:
                    for node in later:
                        plan.leave(node)
                return


class CreatePullRequest(_Mutation):
    """Open a pull request, and give back the pull request GitHub made.

    The repository's node id is an argument, not something this looks up (a plan takes no
    implicit arguments: PROJECT_AGENTS.md), so pass `GitHubQueries.repository_id()`. Order it
    after the push that publishes its head branch with `after=(push,)`: GitHub refuses a head
    it can't see, and nothing about the push's resources says it publishes this branch.

    It writes the repository's pull requests as a collection, not one pull request, since the
    number GitHub will give it isn't known before it runs: so every read of a pull request
    waits for it. Narrowing that would mean knowing the number in advance, which only GitHub
    does.

    A failure here may still have opened the pull request: a request whose connection drops
    after GitHub ran the mutation fails the node, and `PlanState.irreversible` names only the
    nodes that ran, so it won't name this one. Don't run it again on a failure without reading
    whether the pull request now exists — that is what a second one for the same branch comes
    from."""

    def __init__(
        self,
        github: GitHubQueries,
        repository_id: Node[str],
        *,
        base: str | Node[str],
        head: str | Node[str],
        title: str | Node[str],
        body: str | Node[str] | None = None,
        draft: bool = False,
        maintainer_can_modify: bool | None = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(github, after)
        self.maintainer_can_modify = maintainer_can_modify
        self.repository_id = repository_id
        self.base, self.head, self.title = lift(base), lift(head), lift(title)
        self.body = None if body is None else lift(body)
        self.draft = draft

    @override
    def _reads(self) -> Iterable[Node[object]]:
        given = (self.repository_id, self.base, self.head, self.title, self.body)
        return [node for node in given if node is not None]

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return (self._repository("pullRequest"),)

    @override
    def describe(self) -> str:
        return (
            f"GitHub {self.github.owner}/{self.github.repository}"
            f" open pull request {shown(self.head)} into {shown(self.base)}"
        )

    @override
    def document(self) -> tuple[str, str, Mapping[str, object]]:
        fields: dict[str, object] = {
            "repositoryId": self.repository_id.get(),
            "baseRefName": self.base.get(),
            "headRefName": self.head.get(),
            "title": self.title.get(),
            "draft": self.draft,
        }
        if self.maintainer_can_modify is not None:
            fields["maintainerCanModify"] = self.maintainer_can_modify
        if self.body is not None:
            fields["body"] = self.body.get()
        return "createPullRequest", "CreatePullRequestInput", fields


class ClosePullRequest(_Mutation):
    """Close a pull request: GitHub's `closePullRequest`. Gives back the pull request as
    GitHub left it, whose `state` says so.

    It takes the pull request as a node rather than a number, as `UpdatePullRequest` does and
    for the same reason: the mutation names it by node id, while the resource it writes needs
    its number. Closing one leaves the repository's pull requests as a collection changed too
    (a listing of the open ones takes in what this closes), which the numbered resource
    already orders, so a read of any pull request waits for it."""

    def __init__(
        self,
        github: GitHubQueries,
        pull_request: Node[PullRequest | None],
        *,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(github, after)
        self.pull_request = pull_request

    def _given(self) -> PullRequest:
        """The pull request to close, once the node that gives it has run."""
        pull_request = self.pull_request.get()
        if pull_request is None:
            raise GitHubQueryError(
                f"{self.github.owner}/{self.github.repository} has no such pull request to close"
            )
        return pull_request

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.pull_request,)

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return (self._repository("pullRequest", self._given().number),)

    @override
    def describe(self) -> str:
        return (
            f"GitHub {self.github.owner}/{self.github.repository}"
            f" close pull request {shown(self.pull_request, _numbered)}"
        )

    @override
    def document(self) -> tuple[str, str, Mapping[str, object]]:
        return "closePullRequest", "ClosePullRequestInput", {"pullRequestId": self._given().id}


class UpdatePullRequest(_Mutation):
    """Change an open pull request: its base, its title, its body, or any of them together,
    in one mutation, as GitHub's `updatePullRequest` takes them. Gives back the pull request
    as GitHub left it.

    The pull request is a node, not a number, because the mutation names it by its GitHub node
    id and the resource it writes needs its number: a `GitHubQueries.pull_request(...)` read
    or a `CreatePullRequest` gives both."""

    def __init__(
        self,
        github: GitHubQueries,
        pull_request: Node[PullRequest | None],
        *,
        base: str | Node[str] | None = None,
        title: str | Node[str] | None = None,
        body: str | Node[str] | None = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(github, after)
        if base is None and title is None and body is None:
            raise ValueError("UpdatePullRequest takes a base, a title or a body to change")
        self.pull_request = pull_request
        self.base = None if base is None else lift(base)
        self.title = None if title is None else lift(title)
        self.body = None if body is None else lift(body)

    @override
    def _reads(self) -> Iterable[Node[object]]:
        given = (self.pull_request, self.base, self.title, self.body)
        return [node for node in given if node is not None]

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return ()

    def _given(self) -> PullRequest:
        """The pull request to write, once the node that gives it has run. A read of one that
        GitHub doesn't have answers None (`GitHubQueries.pull_request`), which is this node's
        own failure to report: without this it would be an AttributeError from `writes`."""
        pull_request = self.pull_request.get()
        if pull_request is None:
            raise GitHubQueryError(
                f"{self.github.owner}/{self.github.repository} has no such pull request to update"
            )
        return pull_request

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        # The one pull request is enough for a listing too: a RepositoryResource with no
        # number is the collection, and overlap takes a missing number on either side to
        # mean every number, so this already orders `open_pull_requests_by_base` and the
        # rest. Writing the collection as well would only hold back reads of other pull
        # requests by number, which a change to this one can't affect.
        return (self._repository("pullRequest", self._given().number),)

    @override
    def describe(self) -> str:
        changed = ", ".join(
            name
            for name, value in (("base", self.base), ("title", self.title), ("body", self.body))
            if value is not None
        )
        return (
            f"GitHub {self.github.owner}/{self.github.repository}"
            f" update pull request {shown(self.pull_request, _numbered)}"
            f" ({changed})"
        )

    @override
    def document(self) -> tuple[str, str, Mapping[str, object]]:
        fields: dict[str, object] = {"pullRequestId": self._given().id}
        for name, node in (
            ("baseRefName", self.base),
            ("title", self.title),
            ("body", self.body),
        ):
            if node is not None:
                fields[name] = node.get()
        return "updatePullRequest", "UpdatePullRequestInput", fields


def _numbered(pull_request: PullRequest | None) -> str:
    """A pull request as `describe` shows it. The read that gives one answers None where
    GitHub hasn't got it, which the write reports as its failure: a description of that write
    is wanted while reporting it, so it says so rather than raising in its turn."""
    return "#?" if pull_request is None else f"#{pull_request.number}"


def _mutate(nodes: Sequence[_Mutation]) -> list[tuple[PullRequest | None, Exception | None]]:
    """Make the group's mutations in one request, and give each node its own pull request or
    its own error. An alias GitHub answered stands even where another failed, or where the
    request as a whole failed: those mutations were made, and throwing their answers away
    would lose the number and id of a pull request this had just opened. So an error naming no
    alias of ours is reported only on the aliases GitHub left unanswered, and where it
    answered them all, the writes succeeded and the error goes unreported. An error naming one
    of our aliases is likewise only its failure if GitHub gave that alias no pull request."""
    github = nodes[0].github
    variables: dict[str, object] = {}
    declarations: list[str] = []
    selections: list[str] = []
    aliases = {f"m{index}": node for index, node in enumerate(nodes)}
    names: dict[str, str] = {}
    for alias, node in aliases.items():
        name, input_type, fields = node.document()
        names[alias] = name
        declarations.append(f"${alias}: {input_type}!")
        variables[alias] = dict(fields)
        selections.append(
            f"{alias}: {name}(input: ${alias}) {{ pullRequest {{ {_PULL_REQUEST} }} }}"
        )

    document = f"mutation({', '.join(declarations)}) {{ {' '.join(selections)} }}"
    response = github.request(document, variables)
    errors: dict[str, Exception] = {}
    # Typed as what the decoding raises, which is what the handlers below catch.
    whole: GitHubQueryError | None = None  # an error naming no alias of ours
    reported: Sequence[object] = ()
    try:
        reported = _array(response.get("errors", []))
    except GitHubQueryError as malformed:
        whole = malformed
    for item in reported:
        try:
            error = _object(item)
            message = _field(error, "message", str)
            path = _array(error.get("path", []))
        except GitHubQueryError as malformed:
            whole = whole or malformed
            continue
        if not path or str(path[0]) not in aliases:
            whole = whole or GitHubQueryError(message)
        else:
            errors.setdefault(str(path[0]), GitHubQueryError(message))

    given = response.get("data")
    data: Mapping[str, object] = {} if given is None else _object(given)
    results: list[tuple[PullRequest | None, Exception | None]] = []
    for alias in aliases:
        pull_request = None
        # GraphQL nulls a field whose resolver failed, so an alias answered null is one GitHub
        # didn't answer: what explains it is the error it reported, for the alias or for the
        # request, not this failing to read an object out of the null.
        answered = data.get(alias) is not None
        if answered:
            try:
                pull_request = _pull_request(_object(data[alias]).get("pullRequest"))
            except GitHubQueryError as malformed:
                errors.setdefault(alias, malformed)
        if pull_request is not None:
            # GitHub answered this alias, so its mutation was made: the answer stands even
            # where GitHub reported an error for the alias (a field of it, say) or for the
            # request as a whole. Failing it instead would lose the number and id of a pull
            # request just opened, and a caller's retry would open a second one.
            results.append((pull_request, None))
            continue
        # An error of the whole request explains a missing answer; without one, this alias
        # alone went unanswered.
        missing = (
            f"GitHub omitted {names[alias]} {alias}"
            if not answered
            else f"GitHub returned no pull request for {alias}"
        )
        results.append((None, errors.get(alias) or whole or GitHubQueryError(missing)))
    return results


@dataclass(frozen=True)
class PullRequestStack:
    """A stack of pull requests GitHub holds: its own number, and the pull requests in it, in
    the order GitHub gives them."""

    number: int
    pull_requests: tuple[int, ...]


@dataclass(frozen=True)
class StackLink:
    """What making a stack did: `stack` is the one GitHub made, or None where the repository
    has no stacked pull requests at all (its answer to that is a 404, which is a fact about
    the repository rather than a failure: see CreateStack)."""

    stack: int | None

    @property
    def linked(self) -> bool:
        """Whether GitHub made a stack."""
        return self.stack is not None


def _stacks_path(github: GitHubQueries, *under: object) -> str:
    """A repository's stacks, or something under them: `repos/<owner>/<name>/stacks`."""
    return "/".join(["repos", github.owner, github.repository, "stacks", *map(str, under)])


def _rest(
    github: GitHubQueries, method: str, path: str, body: Mapping[str, object] | None = None
) -> tuple[int, object]:
    """Make a REST call to the repository, or say it was given no way to (`GitHubQueries.rest`,
    which `_Stacks.check` asks for before a plan runs)."""
    if github.rest is None:
        raise GitHubQueryError(_NO_REST.format(github.owner, github.repository))
    return github.rest(method, path, body)


_NO_REST = (
    "{}/{} was given no REST transport (GitHubQueries' `rest`), which GitHub's stacks of"
    " pull requests need"
)


class _Stacks:
    """What the stack nodes share: the repository, and the resource they touch.

    A stack says which pull requests belong to it, so a write of one is a write of every
    stack in the repository as far as ordering goes (a `RepositoryResource` with no number),
    and a read of one pull request's stack reads that pull request's. Overlap takes a missing
    number for every number, so a read of any stack waits for a write of any.

    A write also declares the pull requests themselves, because nothing says GitHub leaves
    their bases alone: a tool takes a stack apart before it retargets the pull requests in it
    (git-stack does), which is reason to think the two are not independent, and the rule for
    what a node declares is that uncertainty is declared rather than assumed away
    (PROJECT_AGENTS.md). A write that knows which pull requests it touches declares those; one
    that doesn't (`Unstack`, given only the stack) declares the collection.

    GitHub has no way to make several of these calls at once, and git-stack makes at most one
    per stack, so none of them batches (`Effect.batch_key`, and the read's own key)."""

    github: GitHubQueries

    def check(self, plan: Plan, before: Sequence[Node[object]]) -> None:
        """`Node.check`, which the stack nodes inherit from here (this mixin is no Node
        itself, so it can't say `override`). Says that this repository was given no way to
        make REST calls before anything runs,
        rather than after the writes before it have been made (`Node.check`)."""
        del plan, before
        if self.github.rest is None:
            raise PlanError(_NO_REST.format(self.github.owner, self.github.repository))

    def _stack_resource(self, number: int | None = None) -> RepositoryResource:
        return self._repository_resource("stack", number)

    def _pull_request_resource(self, number: int | None = None) -> RepositoryResource:
        return self._repository_resource("pullRequest", number)

    def _repository_resource(self, field: str, number: int | None) -> RepositoryResource:
        return RepositoryResource(
            self.github.host, self.github.owner, self.github.repository, field, number
        )


class _StackRead(_Stacks, Node[PullRequestStack | None]):
    """`GitHubQueries.pull_request_stack`: one GET of the repository's stacks for a pull
    request. Answers None where GitHub reports the pull request in no stack."""

    def __init__(self, github: GitHubQueries, number: Node[int]) -> None:
        self.github = github
        self.number = number

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.number,)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        del plan
        return id(self)  # one call each: GitHub takes one pull request at a time

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return (self._stack_resource(self.number.get()),)

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def starts_process(cls, plan: Plan) -> bool:
        return False

    @override
    def describe(self) -> str:
        return (
            f"GitHub {self.github.owner}/{self.github.repository}"
            f" stack of pull request {shown(self.number)}"
        )

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            if plan.aborting:
                plan.leave(node)
                continue
            number = node.number.get()
            try:
                status, answer = _rest(
                    node.github, "GET", f"{_stacks_path(node.github)}?pull_request={number}"
                )
                plan.set_result(node, _stack_of(status, answer, number))
            except Exception as error:  # noqa: BLE001 - the transport's, reported on the node
                plan.fail(node, error)


class _StackWrite[T](_Stacks, Effect[T]):
    """A REST write of the repository's stacks: one call, in the calling thread, as the
    GraphQL writes are (see docs/plugin-plan-nodes.md). A dry run skips it and says it would
    run: GitHub offers no dry run of these."""

    irreversible = True

    def __init__(self, github: GitHubQueries, after: Iterable[Node[object]] = ()) -> None:
        super().__init__(after)
        self.github = github

    @override
    @classmethod
    def starts_process(cls, plan: Plan) -> bool:
        return False

    @override
    def asked_after(self) -> Iterable[Node[object]]:
        """What it reads, not its `after` too: the questions below read only those, so a node
        ordered after other work still says what it writes before that work has run. These
        are always given an `after` (a stack is made of pull requests that must exist, and
        taken apart before their bases move), so without this every one would be a barrier."""
        return self._reads()

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return ()

    def _call(self) -> tuple[int, object]:
        raise NotImplementedError  # pragma: no cover - each write makes its own call

    def _answer(self, status: int, answer: object) -> T:
        raise NotImplementedError  # pragma: no cover - each write reads its own answer

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            if plan.aborting:
                plan.leave(node)
                continue
            try:
                status, answer = node._call()
                plan.set_result(node, node._answer(status, answer))
            except Exception as error:  # noqa: BLE001 - the transport's, reported on the node
                plan.fail(node, error)


class _LinkingStack[T](_StackWrite[T]):
    """A stack write given the pull requests it links, which it declares beside the stacks."""

    pull_requests: tuple[Node[int], ...]

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        yield self._stack_resource()
        for number in self.pull_requests:
            yield self._pull_request_resource(number.get())


class CreateStack(_LinkingStack[StackLink]):
    """Link pull requests into a stack on GitHub: one POST of the repository's stacks.

    A repository that has no stacked pull requests answers 404, which this gives back as
    `StackLink(stack=None)` rather than failing: whether the feature is there at all is a fact
    about the repository, and a tool asks once per push and carries on either way (git-stack's
    `stacks_api` returns False for it). Any other refusal fails the node, carrying GitHub's
    message.

    Order it after the pull requests it links have been made (`after=`), since GitHub can only
    stack pull requests it has."""

    def __init__(
        self,
        github: GitHubQueries,
        pull_requests: Sequence[int | Node[int]],
        *,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(github, after)
        check_sequence(pull_requests, "CreateStack's pull_requests")
        if not pull_requests:
            raise ValueError("CreateStack takes the pull requests to link")
        self.pull_requests = tuple(lift(number) for number in pull_requests)

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return self.pull_requests

    @override
    def describe(self) -> str:
        linked = ", ".join(f"#{shown(number)}" for number in self.pull_requests)
        return f"GitHub {self.github.owner}/{self.github.repository} stack {linked}"

    @override
    def _call(self) -> tuple[int, object]:
        return _rest(
            self.github,
            "POST",
            _stacks_path(
                self.github,
            ),
            _linking(self.pull_requests),
        )

    @override
    def _answer(self, status: int, answer: object) -> StackLink:
        if status == 404:  # no stacked pull requests in this repository: an answer, not a fault
            return StackLink(None)
        _refused(status, answer, "stack the pull requests")
        return StackLink(_field(_rest_object(answer, "the stack it made"), "number", int))


class AddToStack(_LinkingStack[None]):
    """Add pull requests to a stack GitHub already has: one POST under the stack. Unlike
    `CreateStack`, a refusal here is a failure carrying GitHub's message, 404 included: the
    stack was there to be added to, so GitHub saying otherwise is news."""

    def __init__(
        self,
        github: GitHubQueries,
        stack: int | Node[int],
        pull_requests: Sequence[int | Node[int]],
        *,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(github, after)
        check_sequence(pull_requests, "AddToStack's pull_requests")
        if not pull_requests:
            raise ValueError("AddToStack takes the pull requests to add")
        self.stack = lift(stack)
        self.pull_requests = tuple(lift(number) for number in pull_requests)

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.stack, *self.pull_requests)

    @override
    def describe(self) -> str:
        added = ", ".join(f"#{shown(number)}" for number in self.pull_requests)
        return (
            f"GitHub {self.github.owner}/{self.github.repository}"
            f" add {added} to stack {shown(self.stack)}"
        )

    @override
    def _call(self) -> tuple[int, object]:
        return _rest(
            self.github,
            "POST",
            _stacks_path(self.github, self.stack.get(), "add"),
            _linking(self.pull_requests),
        )

    @override
    def _answer(self, status: int, answer: object) -> None:
        _refused(status, answer, f"add to stack {self.stack.get()}")


class Unstack(_StackWrite[None]):
    """Take a stack apart: one POST under it. A refusal fails the node with GitHub's message.

    It writes the repository's pull requests as a collection, not any one of them: it is given
    a stack, not the pull requests in it, so which ones it frees isn't known before it runs."""

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return (self._stack_resource(), self._pull_request_resource())

    def __init__(
        self, github: GitHubQueries, stack: int | Node[int], *, after: Iterable[Node[object]] = ()
    ) -> None:
        super().__init__(github, after)
        self.stack = lift(stack)

    @override
    def _reads(self) -> Iterable[Node[object]]:
        return (self.stack,)

    @override
    def describe(self) -> str:
        return f"GitHub {self.github.owner}/{self.github.repository} unstack {shown(self.stack)}"

    @override
    def _call(self) -> tuple[int, object]:
        return _rest(
            self.github, "POST", _stacks_path(self.github, self.stack.get(), "unstack"), None
        )

    @override
    def _answer(self, status: int, answer: object) -> None:
        _refused(status, answer, f"unstack {self.stack.get()}")


def _linking(pull_requests: Sequence[Node[int]]) -> Mapping[str, object]:
    return {"pull_requests": [number.get() for number in pull_requests]}


def _refused(status: int, answer: object, doing: str) -> None:
    """Raise unless GitHub took the REST call, saying what it said of it."""
    if 200 <= status < 300:
        return
    message = ""
    if isinstance(answer, Mapping):
        found = cast("Mapping[str, object]", answer).get("message")
        message = f": {found}" if isinstance(found, str) else ""
    raise GitHubQueryError(f"GitHub refused to {doing} (HTTP {status}){message}")


def _rest_object(answer: object, of: str) -> Mapping[str, object]:
    """`answer` as a JSON object, said in REST's terms rather than GraphQL's."""
    if not isinstance(answer, Mapping):
        raise GitHubQueryError(f"GitHub answered {of} with no object: {answer!r}")
    return cast("Mapping[str, object]", answer)


def _rest_array(answer: object, of: str) -> Sequence[object]:
    """`answer` as a JSON array, said in REST's terms rather than GraphQL's."""
    if not isinstance(answer, Sequence) or isinstance(answer, (str, bytes)):
        raise GitHubQueryError(f"GitHub answered {of} with no list: {answer!r}")
    return cast("Sequence[object]", answer)


def _stack_of(status: int, answer: object, number: int) -> PullRequestStack | None:
    """The stack GitHub reports a pull request in, from its list of them."""
    if status == 404:
        return None  # no stacked pull requests here, so this one is in none
    _refused(status, answer, f"say which stack #{number} is in")
    # GitHub answers a list of the stacks a pull request is in, each with its own number and
    # the pull requests in it as objects (git-stack reads the same shape through `gh api`).
    # A pull request is in at most one, so the rest of the list, if GitHub ever sent one,
    # would say nothing this answers.
    found = _rest_array(answer, f"the stacks of #{number}")
    if not found:
        return None
    stack = _rest_object(found[0], f"the stack of #{number}")
    return PullRequestStack(
        _field(stack, "number", int),
        tuple(
            _field(_object(entry), "number", int) for entry in _array(stack.get("pull_requests"))
        ),
    )
