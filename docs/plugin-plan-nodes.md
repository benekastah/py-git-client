# Plugin nodes in Plans

Plan owns dependency ordering, resource conflicts, error boundaries and the sequential
baseline (`optimize=False`). A plugin declares which resources an operation reads or
writes and which ready nodes can share transport. Its executor combines those nodes
into requests and returns an outcome per node. The scheduler asks for declarations
during prediction, so declarations must be deterministic and perform no I/O.

## First slice

Use the two repository selections git-stack already combines in
`open_pull_request_by_number()`: a pull request by number and the default branch.
Use one internal GraphQL query node with typed factories so the existing grouping
by node class and batch key can combine these two shapes. Scope batches by request
client identity and repository. The calling application supplies a transport, including
authentication and a deadline. Keep the pilot in a separate module with no GitHub
logic in the scheduler.

1. Publish the narrow read-node contract: inputs, resource declarations, batch key,
   group execution and per-node outcomes. A plugin resource can declare overlap with
   a collection as well as an individual object. An undeclared operation is a barrier.
2. Build an aliased GraphQL request with variables. Bound each request to a small
   number of these fixed-size selections. Keep successful alias results when another
   alias fails. If an error cannot be attributed to one alias, fail the affected
   request. Test the transport with fixtures rather than GitHub.
3. Verify batching and resource-based reordering, client isolation, sequential
   execution, and isolation across error boundaries. Keep GitHub writes out of the
   first slice. When a mutation arrives, model its affected PR and collections and
   express dependencies on Git operations explicitly, for example `after=[push]`.
4. Wire these operations into git-stack after verifying response and error parity,
   including authentication, the viewer lookup, and missing pull requests. Expand
   to additional requests only where git-stack has a caller.

If more typed node classes need to share batches directly, consider a shared batch
executor keyed by executor and client identity. Keep GraphQL selection building,
service limits and error decoding in the plugin. HTTP concurrency needs its own
timeout and cancellation contract before these requests can run in worker threads.


## Supported write-node hooks

A write subclasses `Effect[T]` (the library's own base, not exported from
`git_client.plan`, which is why the GitHub writes live in `plan/github.py` rather than in a
tool) and adds to the read contract below:

- Return the resources it changes from `writes()`, and the nodes it reads from `_reads()`;
  `after=` orders it behind work whose resources don't say what it does, as a push doesn't
  say which branch it publishes.
- Name no value the service would fill in: a plan takes no implicit arguments
  (`PROJECT_AGENTS.md`), so a repository id or a pull request is an argument, usually another
  node's result.
- Give back the state it reached, not an account of the change, as the Git writes do: a
  mutation's own response is the service's answer, not a parsed delta.
- `irreversible = True` where the operation can't be undone, so `PlanState.irreversible`
  tells a caller recovering by hand what it is looking at.
- A dry run skips it and reports that it would run (`Node.dry_runs` stays False: GitHub offers
  no dry run of its own), and nothing it would have written is predicted.
- It may batch, where the service's batch form keeps each node's operation and its order:
  GraphQL runs a document's mutations one after another, in the order their fields appear, so
  a round's GitHub writes of one class share a request with an alias each and declare
  `batches_in_order`. The cost is a partial failure — the mutations before a failing one have
  been made — so `execute_group` gives each node the answer of its own alias rather than
  failing a group whole, keeps an answer even where the error named the request as a whole or
  that very alias (a field error means that field resolved to null, so a payload that parses
  in full proves the write was made), and leaves the chunks after a failure unsent, as a
  write's failure halts the plan.
- It runs in the calling thread, serially with git, because `starts_process() == False` tells
  the scheduler there is no process to overlap. A node that blocks on I/O without starting a
  process can't yet say so (see roadmap.md, "Plugin nodes for services such as GitHub"), so a
  stack of ten pull requests is ten serial round trips.

`CreatePullRequest` and `UpdatePullRequest` in `plan/github.py` are the two written so far.
`UpdatePullRequest` takes the pull request as a node rather than a number, since GitHub's
mutation names it by node id while the resource it writes needs its number; a
`GitHubQueries.pull_request(...)` read or a `CreatePullRequest` gives both. A creation writes
the repository's pull requests as a collection, not one of them, because the number GitHub
will give it isn't known before it runs.

A caller that needs fields this module doesn't decode asks for them itself, rather than the
module growing a reader for each: `GitHubQueries.select(fields, decode, number=..., root=...)`
is a `_Query` like the rest, so it batches with the round's other reads of that client. The
contract is narrow on purpose — one field, no caller variables, and a refusal fails the whole
request — because the text goes into a document shared with reads the caller doesn't own. The
text is opaque to the library, so the node declares a `RepositoryResource` with no field at
all, which overlaps every field of that repository (`number=` keeps the number): a read it
can't parse mustn't hoist past a write of what it asks for. A round of root selections alone
asks the repository nothing, and then the document names neither `$owner` nor `$name`, which
GraphQL requires of a variable it declares.

GitHub's stacks of pull requests have no GraphQL, so they take a second transport,
`GitHubQueries.rest`: a call of a method, a path and a JSON body, answering **the HTTP status
and the decoded JSON** rather than raising. The status is an answer there, not only a failure
— a repository with no stacked pull requests says 404 to one being made — and a node decides
what each status means:

- `github.pull_request_stack(n)` reads the stack a pull request is in, or None (404, or an
  empty list).
- `CreateStack` links pull requests into one, and gives `StackLink(stack=None)` for a 404:
  whether the repository has the feature at all is a fact about it, and a tool asks once per
  push and carries on either way.
- `AddToStack` and `Unstack` act on a stack that is already there, so every refusal fails the
  node, 404 included, carrying GitHub's message.

None of them batches: GitHub has no way to make several such calls at once, and a tool makes
at most one per stack. They write the repository's stacks as a collection, so a read of any
pull request's stack waits for a write of any — which is what lets a tool put an unstack
between its other writes in one plan.

## Supported read-node hooks

Subclass `Node[T]` and return dependencies from `inputs()`. Return resource sets
from `reads()` and `writes()` (empty writes for a read). Resources are hashable, and
either resource may report overlap. A batch key promises that any scheduler-selected
group of the same class and key can be executed together. `execute_group()` may emit
each outcome with `Plan.set_result()` or `Plan.fail()`. Use `starts_process() == False`
for the synchronous external read pilot. Other scheduler internals can still change.

`git_client.plan.github.GitHubQueries` accepts a synchronous transport that receives
the GraphQL document and variables and returns the decoded response envelope. Reuse
a client instance to batch its reads. Lookups from separate clients stay in separate
requests, but resource conflicts still use host and repository rather than credentials.

## Connection pages

Use `pull_requests_by_head(head, states=..., after=...)` for the newest-first
landing history. Use `open_pull_requests_by_base(base, after=...)` and
`open_pull_requests_for_ref(qualified_ref, after=...)` for protection checks.
Set `include_reviews=False` for queue-only checks. Each result is one page of
typed records with its own continuation cursor. A missing associated ref returns
None, while an error attributed to that alias fails the node. A next page
without a cursor is a response error.

These nodes can share a request with each other and with `repository_id()`
and `default_branch()` when using one client. The caller owns repeated-cursor
checks, landing selection, and protection decisions.
