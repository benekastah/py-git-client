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
