# Work in progress

What's being built now, what each piece blocks, and the order to finish it in. `roadmap.md`
has what's left to build after this, and `issues.md` what's wrong with what's built. Each PR
that finishes a step removes it here, and each decision that changes the plan updates it.

0.1.0 is released (2026-11-30, `v0.1.0`): the typed API, libgit2 reads, and the Plan. `main`
carries 0.1.1 (unreleased): what git-stack needs to run every git operation through a plan, and
making the current branch and HEAD explicit. git-stack is on the 0.1.0 API (its draft stack
#147..#153) and is porting its commands to plans; it reports what it needs to this effort.

## How this effort works

- **PRs now** (since the 0.1.0 release): each branch is built on a worktree of its own, tracked
  by git stack in the group `release-0.1.1`, reviewed by fresh Sonnet agents until a review
  finds no bug or should-fix (`review-loop`), moved onto the latest `main` with `git stack pull
  --latest <branch>` (a plain restack won't move a branch on the root), given its line in
  CHANGELOG's `## 0.1.1 (unreleased)` section, checked locally (`python3 dev.py static`, reading
  its exit code, and the full `python3 dev.py tests`), published with `git stack push --prs`
  (a draft PR; write its description, the first line saying an AI agent wrote it, and label it
  `enhancement`), and squash-merged once CI passes on every system. The maintainer authorized
  these merges ("start merging 0.1.1 branches after a review loop", 2026-12-01).
- **Nodes are batchable or retryable only when they really are** (PROJECT_AGENTS.md): a batch
  gives each node the same answer, side effects and hooks as alone; its failures may differ in
  which or how, but a node mustn't fail where alone it would succeed (the maintainer confirmed,
  2026-12-01: so pushes a pre-push hook could refuse one of run alone); in doubt it runs alone.
  Put this in every node builder's brief and every node review.
- **A plan runs for real once** (the maintainer, 2026-12-06): `execute` raises a `PlanError` on a
  second real run, dry runs excepted, since "it's best to build the plan you want, execute it, and
  build a new plan if you need another execution". Resuming is still what a `Retry`'s body does
  across its attempts, so `Plan.ran_before` and the nodes that read it stay. A tool going on from a
  failed run builds a fresh plan of fresh nodes, carrying an answer over as `Value(node.get())`.
- **CI on other systems catches what Linux can't** (macOS' regex library, Windows' file
  locking, git 2.36): never skip waiting for it.

## Done for 0.1.1 (on `main`)

- #124: `ConfigColorbool`, `RepositoryPath("git_path", name)`, `switch(warn_ambiguous_refs=)`
  and the `Switch` node's.
- #125: `inherit_output=True` on the write nodes (live output; each such node a git of its own,
  its round in the calling thread).
- #126: `ApplyPatches` (patches replayed in a temporary index of the node's own, for git-stack's
  `is_rebased_copy`), and `Node.asked_after()`.
- #127: the current branch and HEAD's commit are explicit (`CurrentBranch()`, `Head()`,
  `DetachedHeadError`; in a plan, nodes resolved at their place in program order). Breaking:
  CHANGELOG's 0.1.1 "What a tool may need to change" lists each old → new. The maintainer's
  rule for defaults: "as long as Head() is part of the tree once constructed, it's fine".

## Next, as git-stack asks

A git-stack session relayed seven asks (2026-12-05); the maintainer approved the first four,
in this order, each landing on `main` on its own:

1. **Equal nodes group together** — done, on `main`: two nodes of one class given equal
   arguments are one group (`Node.batch_key` is `fields_key` by default), so git-stack builds
   a node wherever it needs a read instead of keeping a registry of shared node objects.
2. **Only fresh nodes** — done, on `main`: a node belongs to one plan (`Node._plan`, `Plan._claim`), so
   a node another plan answered can't be taken for a barrier of this one's, and one another
   plan failed can't be run a second time, which git-stack met.
3. **No retries by default, with an explicit `Retry` node** — done, on `main`:
   `Retry(body, on=...)`
   wraps a body as `ErrorBoundary` does, sharing a private base with it rather than
   inheriting it, and nothing inherits from `Retry`. The caller names the errors that may be
   retried, and that is the whole rule: the maintainer reversed the planned per-node
   `retry_safe(error)` predicate (2026-12-05), since only the caller knows what its nodes
   leave behind when they fail, so the library carries no retryability knowledge and the
   roadmap entry that specified it is gone.
4. **GitHub writes as nodes** — the two pull-request writes done: `CreatePullRequest` and
   `UpdatePullRequest` in `plan/github.py`, batched through the transport its reads already take
   (a round's writes of one class share one request, an alias each), ordered by the resources
   they declare. The maintainer chose the library as their author (2026-12-06), since a write
   subclasses `Effect`, which `git_client.plan` doesn't export; `docs/plugin-plan-nodes.md` now
   has the write contract beside the read one. `PullRequest` gained a required `id`, GitHub's
   node id, which a write of one takes.

   The four stack calls are done too, which git-stack asked for (2026-12-06): it wants them
   in a plan, since without them its push needs three executions instead of one — its
   `unstack` runs after the orphan closures and before the retargets, and its link after the
   draft creations. `GitHubQueries.rest` is their transport, answering an HTTP status and the
   decoded JSON rather than raising, because one status is an answer: `CreateStack` gives
   `StackLink(stack=None)` for a 404 ("no stacked pull requests here"), while `AddToStack` and
   `Unstack` fail on any refusal, carrying GitHub's message, since the stack was there to act
   on. `pull_request_stack` reads the stack a pull request is in. None of them batches, there
   being at most one call per stack.

   The five things git-stack's push needed of them are done as well (2026-12-06):
   `PullRequest` carries `url`, a creation takes `maintainer_can_modify`, `ClosePullRequest`
   closes the drafts its `--force` orphans, and `GitHubQueries.select(fields, decode,
   number=..., root=...)` reads a selection of the caller's own in the round's request. A
   selection is text the library doesn't read, so the node declares every field of the
   repository (`RepositoryResource` with no field, narrowed by `number`) rather than hoist
   past a write of what it asks for. The fifth was a bug: a mutation alias GitHub answered
   null was read as answered, hiding the error that explained it.

   What git-stack still wants, and nothing else does: a node able to declare blocking I/O
   apart from starting a process (roadmap), without which these run serially with git. It has
   said it doesn't need cross-class batching or a round-trip weight.

Then, out of order, the fifth, which the maintainer took up on 2026-12-07:

5. **`Push`'s result as the state it reached** — done, on `main`: `PushResult.pushed` and
   `deleted` are the remote's refs a push left and removed, and a plan node's `PushReport`
   answers with its own (`pushed`), so two nodes of one ref say the same thing instead of
   `CREATED` and `UP_TO_DATE`. The state is read from git's report, which names the refs in
   full, and so costs no git command: the maintainer's constraint ("I don't want it to cost an
   extra git command") ruled out saying what each ref now points at, since git reports no id
   for a ref it creates and resolving the sources here would be a read. The roadmap has what's
   left of it.

Of the other two, 6 (**a read of the branches a stopped rebase's `--update-refs` will move**) is
in `issues.md` as something no git command answers, and 7 (**older `plan-port.md` gaps**) is
git-stack's own to check per command.

git-stack's port of its writes (untrack, restack, pull, push) into plans will find more; the
roadmap has candidates (`Rebase` declaring narrower writes, a `CommitTree` node, seeding a plan
with known answers, `str(plan)` saying a group has no batch form, the ~140 public signatures
introspection can't evaluate). Release 0.1.1 once git-stack's planned commands work.

### One Plan per git-stack command

Sync can handle expected errors with node callbacks and put fail-fast work inside an error boundary
with cleanup after it. GitHub calls can stay outside the Plan for the sync port.

**Git clients within a Plan.** Use `WithGit(git, nodes)` to select a client for a subtree.
The Plan supplies the default client.
Nodes added by a Map inherit its scope. A nested WithGit may select another client.
A scope can consume values from nodes owned by the outer graph without changing
those nodes' clients.

WithGit instances using the same Git client object can schedule and batch their
ready nodes together. The wrapper alone adds no ordering constraint. Resource
conflicts, explicit dependencies and error boundaries still apply. Distinct Git
objects stay in separate batches even when they point at the same directory. Start
with conservative ordering across different clients while accounting for shared refs
and objects and worktree-local HEAD, index and files. This covers the command worktree,
detached integration builds, temporary config and literal-history clients.

Exercise the same-client case with a batchable read in each of two scopes and a
conflicting write between same-client scopes. Check that Map expansions inherit the
client, distinct clients never batch, and a ref update in one worktree is visible to a
read in another without mixing up their HEADs.

## Implicit arguments in plans

Follow the maintainer's decisions in PROJECT_AGENTS.md. Add resolving nodes for
`Upstream(b)`, `Push(b)`, `PreviousBranch()` and `Reflog(b, n)` like `ReadHead`. Refuse
a literal `"HEAD"` revision in plan nodes, require `CreateBranch.track`, pass
`--no-prune` for `Fetch(prune=False)` and `--no-guess` for `Switch` and `WorktreeAdd`,
and check required arguments when nodes are made. Config defaults otherwise stay
implicit. `Fetch(remote)` uses the remote's configured mapping.

## Picking this up

**On git 2.55.0 and 2.55.1, one assertion is skipped** (`paths` with
`Revisions(no_walk=True)`): git's own regression (dd4bc01c0a), fixed in 2.56.0.

Traps this effort hit:

- **`core.hooksPath` may be unset in a clone**, so `git_hooks/pre-commit` and `pre-push` run
  for nothing (and in every worktree, which shares the clone's config). `dev.py install` sets
  it, or set it by hand.
- **Read `python3 dev.py static`'s exit code, not its last lines.** It runs each check even
  when another fails.
- **A pytest started in the background has SIGINT ignored**, and git inherits it;
  `tests/test_timeouts.py` restores the default handler per test (`gits_take_sigint`).
- **The shell is zsh**: `$b:refs` is a modifier (`:r`), and an unquoted `$list` isn't split;
  run loops that build git arguments under `bash -c`.
- **Pushing straight to `main` from a script that also runs checks** is refused by the
  permission check: run the checks, then push in a separate step.
