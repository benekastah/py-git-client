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
- `TrackingRef(remote, ref, prefixes)` is where a push updates the remote's tracking ref,
  under the literal starts of the remote's fetch destinations (`refs/remotes/origin/` for
  `+refs/heads/*:refs/remotes/origin/*`), once read, and while no node before the push
  that hasn't run may write config. A push by a URL keeps them unknown: git updates the
  tracking refs of every remote whose URL matches it after rewriting both
  (`url.<base>.insteadOf`), which the plan doesn't reimplement. Pushes to one remote never
  overlap through it (git refuses to fetch two refs into one tracking ref). Pushes to two
  remotes do while their prefixes aren't known, or if they're prefix-related: a conservative
  bound, not git's refspec matching, whose false positives cost only reordering. While
  unknown, it may be any local ref under `refs/` but a branch or tag. If the plan's own read
  of the refspecs fails, it doesn't read them again that run (a config read's may still
  tell them).

## The rules, as implemented

- **Reads hoist.** A node may run once its inputs are done, if no node before it in program
  order that hasn't run may conflict with it. So a read runs as early as it can, up to the
  last earlier write that may affect it.
- **Rounds.** Each round runs every node that may run, but for those that write while a read
  may run: the reads that may run go first, so the writes left wait only for each other.
  Nodes of one class and batch key that run in a round are one group, run by one call
  (`execute_group`): one git process, where git has a batch form.
- **Pushes.** Pushes don't conflict with each other, except two of one ref, and two to
  remotes whose tracking refs may be shared. A remote's pushes in a round are one `git push`
  (non-atomic by default: each branch succeeds or fails alone; `atomic=True`, or
  `Plan(atomic_pushes=True)`, makes it all or nothing). Pushes of different refs to remotes
  with their own tracking refs run at once.
- **Tracking refs, read lazily.** Whether two remotes share tracking refs matters only where
  it is all that keeps two nodes apart (pushes to both that could run together or be
  reordered, a read of a ref under `refs/remotes/`). Then the remotes' fetch refspecs
  (`remote.<name>.fetch`, every value) are read from `git config --list`: free if a config
  read runs that round anyway, else one process, made only if it pays for itself (see
  Costs). A config write forgets them. Pushes to one remote, or pushes in turn anyway, read
  nothing.
- **Repeated and differing pushes.** A push that repeats the nearest earlier push of its ref
  of its remote in the same run (same force, lease and atomic), with no node between that
  may write anything a push reads or writes, its own remote-tracking ref included (git sets
  it even when the remote is up to date), is that push. It judges tracking refs as if their
  prefixes weren't known, so its answer doesn't depend on whether the plan read them, and
  leaves out other pushes' tracking-ref writes (one this push's shares is set to the same
  branch's commit). Such a push reports the first push's report (CREATED, say, where git,
  asked again, would say UP_TO_DATE), failure included. Two that differ, with
  nothing between, are the author's mistake: `ConflictingPushes`, naming both, raised before
  anything runs if both are known then, else failing the second.
- **Failures.** A batched group fails as a whole: a push git refuses whole (a missing branch,
  a pre-push hook refusing one), a typed config read with one value git can't type. That
  differs from running its nodes one at a time, and is accepted by design.
- **The first failure halts the plan.** The processes its round started before it are
  collected, and nothing more starts, not even the round's later groups (a group whose
  `execute_group` fails as it starts stops the round there; a node whose `batch_key`,
  `reads` or `writes` raises, or that `settle` fails, as the round is chosen, leaves out of
  it every node after it in program order). `execute()` raises
  `ExecutionException`, for the first failure in program order, with a `PlanState` (also
  `Plan.state()`): the nodes that ran (with readable results), those that failed (with their
  errors), those that didn't run, and which of the ones that ran can't be undone
  (`Node.irreversible`: a push), so a tool can tell its user how to recover.
- **Retries resume.** `execute()` again runs what failed, what didn't run, and nodes added
  since; what succeeded isn't repeated. A failed group resumes only the members its run
  didn't report done, from its typed result's per-member reports: a push's branches git
  pushed are done, and only the others push again. Members with no report (a group that
  failed before git reported anything) run again whole. (When more node families come:
  `delete_branches`' `deleted`, a fetch's reported refs, `write_configs`' per-change results;
  `update_refs` and `ref_transaction` are all or nothing.) A retry runs after everything the
  earlier run did, so it isn't program order. A node done in an earlier run is a barrier:
  nothing is judged across it (no repeated push reaches past it).
- **No threads.** A round starts every group's git process (through the client's `popen`,
  with stdout and stderr in temporary files), then collects each in turn, in the calling
  thread. On Ctrl-C, every process started is stopped together; a second Ctrl-C kills them.
  The round's nodes that hadn't finished are `interrupted` in `Plan.state()`: what they did
  is unknown (a push may have updated the remote, wholly or in part), so the irreversible
  ones count in `irreversible`; a retry runs them again.
- **Observing.** The client's `PerformanceRecorder` records each process's start and exit
  (while the plan waits for one process, it polls the round's others every 10 ms, so one
  collected after a slower one is recorded as ending within 10 ms of its exit; an exit
  while the plan is busy elsewhere is recorded when it next polls); `git_calls` counts
  them; a `Git` subclass overriding `popen` sees each start (the plan's process must be the
  first its `popen` starts through the base `popen`). `FakeGit` answers a plan's processes
  from its responses, so a project can unit-test its plans.
- **Scheduling.** Finding the order with the fewest git processes is a combinatorial
  optimization, NP-hard in general. The rounds are a greedy heuristic: they get the large
  wins (reads hoisted into one batch, a remote's pushes in one), not a promised minimum.
  A round costs O(n²) for n nodes, a plan O(n³) at worst.

## Costs

Costs are for reports and tests, in nanoseconds. A node weighs its disk I/O (if any), plus its
process start (if any), plus a base (`Node.weight`); a group weighs one process start plus
each member's I/O and base (`Node.group_cost`). The weights, by system, are named in
`plan/cost.py`:

- `process_spawn_cost`, starting one ordinary git process: 1,000,000 on Linux (measured here:
  `git rev-parse HEAD` 1.0 ms, `for-each-ref` 2 ms), 5,000,000 on macOS (4-7 ms), 24,000,000 on
  Windows (about 24 ms on GitHub's runners);
- `disk_io_cost`, one small ordinary disk read in-process (pygit2): 20,000 on Linux, 50,000 on
  macOS, 100,000 on Windows, all unmeasured. Reserved: no node does in-process I/O yet
  (`Node.does_io` is False for each), so it, and the tests' spawn:io profiles, weigh nothing
  until the planned native reads (pygit2) become nodes;
- `node_base_cost`, a node's own Python-level work: 100;
- `thread_start_cost`: reserved, used by nothing until threads are decided (see Planned:
  threads).

They are placeholders, to calibrate from measured durations of each kind of node
(`PerformanceRecorder`). A plan's cost is a sum: starting a process is CPU-bound, so starting
several at once doesn't make it free. `Plan.report()` (and `PlanState`) gives:

- `initial`: the nodes each alone, in program order (no batching, hoisting or settling);
- `optimized`: the groups the plan ran (a settled node weighs the base), and an estimate for
  the nodes not run yet (grouped where their batch keys are known); a retry adds what it
  runs again;
- `probes`: reads made only to find out whether an optimization applies (the remotes'
  tracking refs), kept apart, as they may not pay off;
- `ratio` (optimized / initial) and `saved`, and `suspicious`: a plan of a process start or
  more, with nodes that could share a group, optimized to more than 9/10ths of its cost.

They catch bugs: `optimized <= initial` always holds for a plan that didn't fail (else a
`PlanCostWarning`, the plan's bug); `suspicious` is logged (debug) for a human to look at.
The plan's rules stay rule-based (fewest processes); the one decision the costs make is that
an optional read pays for itself: the tracking refs are read only if knowing them saves more
than the read, which depends only on a process start dominating.

## Complexity

For a plan of n nodes, each declaring r resources (few):

- **A round is O(n² · r) at worst:** each node left is checked against the earlier nodes
  still waiting (`Plan.conflicts`, comparing their resources), up to the first that
  conflicts.
- **Rounds are usually few**, about one per write barrier, since most nodes batch. A chain
  of nodes that each conflict with every other takes a round per node, but each node stops
  at its first check: about n²/2 checks in all. The worst case is a chain where each node
  conflicts only with the one before it (A writes x, B reads x and writes y, C reads y and
  writes z...): a round per node, each node checking every one before it, about n³/6
  checks against n processes, O(n³ · r).
- `order()` is O(n + e) (e the inputs and `after=` edges); `state()` and `report()` are
  O(n); running a round adds O(n) Python work.

At about 1 µs per check (an estimate, not measured), the checks of that worst-case chain
cost more than its process starts on Linux (about 1 ms each) from n ≈ 80, and
more than the starts plus git's own run time (2 ms or more each) from n ≈ 110. On macOS and
Windows, where a start costs 5 to 24 times more, that break-even is far higher. Typical plans
(tens of nodes, most of them batching, so few rounds) are far below it. See the roadmap for
indexing the waiting nodes by resource, and measuring the per-check cost.

## Testing

The randomized tests compare `reorder=True` with `reorder=False` on plans that succeed, and
check `optimized <= initial` for each, on every cost profile. `tests/plan_helpers.py` names the
profiles (`COST_PROFILES`: each system's weights, and two extremes of a process start against
a disk read, 10:1 and 10000:1), set by patching the weights, never by the system CI runs on;
and the representative scenarios with the least share of their initial cost the optimizer
must save (`COST_REDUCTIONS`, with `COST_REDUCTIONS_BY_PROFILE` where a profile differs, e.g.
a plan of disk reads saves less where I/O is dear), checked by `assert_cost_reduced`. Each
threshold is what the optimizer saves now less a margin of about a tenth. One scenario saves
nothing (threshold 0, ratio exactly 1), so a false optimization fails too. Each new node
family adds a scenario at least; a change that lowers a threshold says why.

## Assumptions

- **Hooks are well behaved** (`Plan(safe_hooks=True)`, the default). A batched command runs
  each hook as the commands one by one would. A hook may change the worktree or index (a
  formatter in pre-commit whose changes go in the commit) or fail its operation (tests in
  pre-push), but makes no surprise commit and touches no unrelated ref or config: a node
  declares what git itself touches. A tool that wants hooks out of the way passes
  `no_verify` to the operations that take it (commit, push). With `safe_hooks=False`, every
  node whose operation can run a hook (`Node.runs_hooks`) is a barrier, conflicting with
  every node but those of its own commute class (`Node.commute_class`): pushes still batch
  and commute among themselves (a batched push runs its pre-push hook once, which is
  accepted). `Push` runs hooks; the config nodes, `Map` and `Value` don't. Of the operations
  still to come, as githooks lists them and git 2.56 runs them (checked with a hook that
  logs its name): commit, merge, cherry-pick, revert, rebase, switch, reset, worktree add,
  fetch and every ref write (`update_refs`, `ref_transaction`, branch writes, through the
  reference-transaction hook) run hooks. For `Push`, the plan also assumes that the tags
  and submodules `push.followTags` and `push.recurseSubmodules` push touch nothing other
  nodes read or write.
- **No fetch refspec maps a ref onto a branch or tag** but one of the same name (a mirror's
  maps each onto itself), which a push leaves where it was.
- **No concurrent writers.** The caller holds a lock (git-stack does) and retries promptly,
  so nobody else writes during `execute()` or between a failure and its retry: hoisted
  reads, a known answer, and a retry that skips what its run reported done all presume it.
  Between two runs, the caller may change anything: a push added after a run is never taken
  for a repeat of one done before it (`Plan.ran_before`).
- **Server side effects aren't modelled** (a server's hooks, CI started by a push).
- **Credential prompts.** Processes that run at once (pushes to two remotes) may prompt on
  the terminal at once: give the plan a credential helper, or `GIT_TERMINAL_PROMPT=0`.

## Before export

`git_client.plan` isn't exported from `git_client` yet. Before it is:

- **The public API:** which of `git_client.plan`'s names `git_client` exports, and whether
  node classes outside the library are supported (they give results through `Plan.set_result`,
  `fail` and `copy_outcome`, which refuse a node the plan isn't running or settling now, or
  one with an outcome already, and read outcomes with `Node.done` and `error`).
- **A README section** with a runnable example (`tests/test_readme.py` runs it).
- **A CHANGELOG entry** under the version `main` carries.
- **`PROJECT_AGENTS.md`:** "Shape of the code" entries for `plan/` (`running`, `nodes`,
  `config`, `pushing`, `resources`, `cost`), and a rule for plans (program order, hoisting
  only, typed resources, every process started through `plan.start`).
- **`docs/issues.md`** entries for the assumptions above (no concurrent writers, well-behaved
  hooks, the fetch-refspec assumption) and for anything still wrong then.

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
- **The cost estimate in the performance record**, next to the plan's wall time, and weights
  calibrated from measured per-node-type durations (`PerformanceRecorder`). Scenarios for
  refs, reflogs and changed-paths reads and for write batches come with those node families.
- Not needed: choosing a backend per node by cost (pygit2 or a process): the project's rule
  already takes pygit2 where the behaviour is identical.
- Not planned: **config-read elision** (reads are cheap; includes and other scopes would
  make it unsound), **dead-write elimination** (git performs both writes), reducing two
  pushes of one ref to the last, and cancelling writes.

## Planned: threads (not decided)

Whether a thread would ever save anything, decided by the costs (`thread_start_cost` in
`plan/cost.py`, reserved for it): a thread pays only where the blocking in-process work it
overlaps weighs more than starting it. For independent blocking operations in-process (pygit2
reads and writes that release the GIL, large disk reads), the saving is the sum of their
costs less the largest, which must exceed `thread_start_cost` for each thread added. Never a
thread to wait on a git process: processes already run at once once started (start all,
collect in turn), and in-process work runs in the calling thread while they do. Pure-Python
parsing doesn't overlap under the GIL: only calls that release it do, so measure pygit2's
first.

## Planned: undo (design only, not implemented)

Undo is optional, and costs extra reads, so it's opt-in (`Plan(undo=...)`, or per node). A
node can be undone only if the plan has the state before it, read before it runs:

- a config write: the key's value before (a config read);
- a ref write (`update_refs`, `ref_transaction`, create, rename or delete a branch,
  `set_upstream`): the refs before (a refs read; a deleted branch's tip);
- a push: the remote's branch before (`ls-remote`), undone by a push back with a lease,
  which a server or its hooks may refuse, and after which CI may already have run;
- a working-tree operation (reset, merge, rebase, cherry-pick, commit, switch): the HEAD
  before, restored at best effort (`reset --hard` or a checkout can destroy uncommitted
  changes, and hooks have side effects);
- object writes (`write_trees`, `write_commit`, `hash_blobs`) need none: they leave only
  unreferenced objects.

What can't be undone is an implicit commit point: a push without the remote's branch read
before, removing a dirty worktree, what hooks did. On a failure with undo on, the plan
rolls back to the last commit point (one of those, or an explicit marker), and reports
where it stands.
