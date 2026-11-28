# The plan: design and rules

`git_client.plan` (a prototype, not exported yet) runs a tool's git operations in as few git
processes as git's batch forms allow, with the result running them one at a time would give.

```python
plan = Plan(git)
force = ConfigValue("example.push-with-force").as_bool()
pushes = [plan.add(Push("origin", branch, force=force)) for branch in branches]
plan.execute()  # 2 processes: one typed config read, one `git push` of every branch
pushes[0].get()  # what git reported for that branch
```

A node is a value or an operation (`ConfigValue`, `TypedConfig`, `WriteConfig`, `Push`, `Map`,
`Value`); its fields are nodes too (`lift` wraps a plain value), read with `get()` once they've
run. `plan.add()` adds an op, and `plan.execute()` runs every node not done yet.

## Semantics

- **Sequential.** A plan gives what running its nodes one at a time in program order gives:
  the ops in `add()` order, each after the nodes it reads (its inputs, and `after=`)
  (`Plan.order()`).
- **The optimizer only hoists.** A node runs earlier than program order says only where that
  can't change a result.
- **Results don't depend on batching or reordering, for plans that succeed.** With failures,
  they may: a batched group fails as a whole (see below).
- `Plan(git, reorder=False)` runs one node at a time, in program order. The rules that
  change the program itself (identical pushes, `ConflictingPushes`) hold in both modes.

## Resources and conflicts

Each node declares what it reads and writes (`Node.reads`, `Node.writes`, asked once its inputs
are done), as typed resources. Two nodes conflict when one writes what the other reads or
writes. A node that declares nothing (`None`) conflicts with everything, and so does one whose
inputs haven't run (its resources aren't known yet).

- `ConfigValue`, `TypedConfig` read `CONFIG` and `LocalRef("HEAD")`, and write nothing.
- `WriteConfig` writes `CONFIG`, and reads nothing.
- `Push(remote, branch)` reads `CONFIG`, `LocalRef("HEAD")` and `LocalRef(branch)`, and writes
  `RemoteRef(remote, branch)` and `TrackingRef(remote, branch)`.
- `Map` and `Value` read and write nothing.

- `LocalRef("HEAD")`: config depends on HEAD's branch, through `includeIf "onbranch:"`.
- `RemoteRef` overlaps the same ref at any remote: a remote's name and its URL, or two URLs,
  may be one repository.
- `TrackingRef` overlaps every local ref under `refs/` but branches and tags, and no other
  `TrackingRef` (see the assumptions).

## The rules, as implemented

- **Reads hoist.** A node may run once its inputs are done, if no node before it in program
  order that hasn't run may conflict with it. So a read runs as early as it can, up to the
  last earlier write that may affect it.
- **Rounds.** Each round runs every node that may run, but for those that write while a read
  may run: the reads that may run go first, so the writes left wait only for each other.
  Nodes of one class and batch key that run in a round are one group, run by one call
  (`execute_group`): one git process, where git has a batch form.
- **Pushes.** Pushes don't conflict with each other, except two of one ref. A remote's pushes
  in a round are one `git push` (non-atomic by default: each branch succeeds or fails
  alone; `atomic=True`, or `Plan(atomic_pushes=True)`, makes it all or nothing). Pushes of
  different refs to different remotes run at once.
- **Repeated and differing pushes.** A push that repeats the nearest earlier push of its ref
  of its remote (same force, lease and atomic), with no node between that may write
  anything a push reads or writes, is that push: it reports the first push's report (CREATED,
  say, where git, asked again, would say UP_TO_DATE), failure included. Two that differ, with
  nothing between, are the author's mistake: `ConflictingPushes`, naming both, raised before
  anything runs if both are known then, else failing the second.
- **Failures.** A batched group fails as a whole: a push git refuses whole (a missing branch,
  a pre-push hook refusing one), a typed config read with one value git can't type. That
  differs from running its nodes one at a time, and is accepted by design. A failed node's
  dependents don't run (`get()` raises `Skipped`, naming the node that failed and chained
  from its error); the nodes independent of it still run. `execute()` raises
  `ExecutionException` for the first failure in program order.
- **Retries.** `execute()` again runs what's left (failed, skipped, or added since), in
  program order among themselves, after everything the earlier run did: so a failed node
  runs after nodes that followed it and ran (a push that failed before a later URL change
  goes to the new URL). A node done earlier still counts where it is for what it wrote.
- **No threads.** A round starts every group's git process (through the client's `popen`,
  with stdout and stderr in temporary files), then collects each in turn, in the calling
  thread. On Ctrl-C, every process started is stopped together; a second Ctrl-C kills them.
- **Observing.** The client's `PerformanceRecorder` records each process's start and exit;
  `git_calls` counts them; a `Git` subclass overriding `popen` sees each start. `FakeGit`
  answers a plan's processes from its responses, so a project can unit-test its plans.
- **Scheduling.** Finding the order with the fewest git processes is a combinatorial
  optimization, NP-hard in general. The rounds are a greedy heuristic: they get the large
  wins (reads hoisted into one batch, a remote's pushes in one), not a promised minimum.
  A round costs O(n²) for n nodes, a plan O(n³) at worst.

## Assumptions

- **Hooks aren't modelled.** The declared resources say what git itself touches. Hooks
  (pre-push, reference-transaction, post-checkout, pre-commit, pre-rebase, ...) run any
  program, which may read or write anything. A node whose git operation runs hooks that can
  matter (working-tree operations, commits, when they come) declares nothing, and is a
  barrier. For `Push`, the plan assumes its pre-push hook, and the tags and submodules
  `push.followTags` and `push.recurseSubmodules` push, touch nothing other nodes read or
  write.
- **Shared remote-tracking refs.** A push also updates the remote's tracking refs
  (`refs/remotes/<remote>/...`, as its fetch refspecs map them). If two remotes' refspecs map
  onto one local ref, pushes to both write it, and their order would matter: the plan
  assumes it doesn't. No fetch refspec maps a ref onto a branch or tag but one of the same
  name.
- **Server side effects aren't modelled** (a server's hooks, CI started by a push).
- **Credential prompts.** Processes that run at once (pushes to two remotes) may prompt on
  the terminal at once: give the plan a credential helper, or `GIT_TERMINAL_PROMPT=0`.

## Planned rules (not implemented yet)

- **Pure reads by full object id** hoist to the plan's start and dedupe plan-wide; their only
  barriers are what writes objects (fetch, `write_trees`, `write_commit`).
- **Read-read dedupe** between writes: equal reads with no write between them that may affect
  them run once.
- **Exclusive working-tree operations** (switch, reset, merge, cherry-pick, revert, commit,
  rebase, worktree add and remove) as barriers: they run hooks, so they declare nothing.
- **The batching API rule:** a typed function git can batch takes one or more items, so a
  group is one call.
- Not decided: **ref-id-only elision**, a read of a ref's id after a write of that ref with a
  known new value, valid only if the write succeeded (a reference-transaction hook may refuse
  it), never for symrefs (`HEAD`) or replace refs, nor for fields the write doesn't set
  (upstream, track, dates).
- Not planned: **config-read elision** (reads are cheap; includes and other scopes would
  make it unsound), **dead-write elimination** (git performs both writes), reducing two
  pushes of one ref to the last, and cancelling writes.

## Planned: commit points and rollback (design only, not implemented)

On a failure, undo back to the last commit point: an explicit marker, or an irreversible
operation (an implicit one); without one, roll back the whole plan. Undo needs the state
before each write: batched snapshot reads (refs, config) at the plan's start, a process
each.

- **Undone by writing back the state read before:** ref and config writes (`update_refs`,
  `ref_transaction`, create, rename and delete branch, `set_upstream`, `write_configs`).
- **No undo needed:** object writes (`write_trees`, `write_commit`, `hash_blobs`), which leave
  unreferenced objects.
- **Best effort:** working-tree operations (reset, merge, rebase, cherry-pick, commit,
  switch), undone by restoring HEAD from the saved state; but `reset --hard` or a checkout can
  destroy uncommitted changes, and hooks have side effects.
- **Not undoable:** a push (only by pushing back, which a server or its hooks may refuse, and
  CI may have run already), removing a dirty worktree, whatever hooks did. These are
  implicit commit points.
