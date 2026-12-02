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

## Paused (2026-12-02): this branch, `dry-fetch-overlay`

The maintainer's decision: in a dry run, reads after skipped writes are answered as if those
writes had run (a dry Fetch's reported tracking refs; HEAD after a Switch or Reset), wherever
certain; the rest stays unknown; a real run asks again. Built (3 commits); the builder's checks:
static passes, the full suite fails only `main`'s own 4 tests (below). To finish:

1. `main`'s CI is red since the 12-01 commits (node table missing `ErrorBoundary`,
   test_sequences missing `ErrorBoundary`/`CompareReplayedTrees` cases, two RefTransaction tests
   on git 2.56, and more on other systems: see main's latest CI run). Branch `main-ci-fixes` has
   a WIP commit (unfinished, unreviewed): finish, test, PR, merge; then `git stack pull --latest
   dry-fetch-overlay`.
2. A fresh review of this branch (it was stopped before reporting): soundness first (can a
   dry-run answer differ from the real run's?), nothing deciding in Python what git decides,
   and whether ~1250 lines should split (shared mechanism + Fetch, then the HEAD writes).
3. Then the maintainer's implicit-argument decisions (PROJECT_AGENTS.md, "No implicit arguments
   in a plan"), one branch after this: `Upstream(b)`/`Push(b)`/`PreviousBranch()`/`Reflog(b, n)`
   as resolving nodes like `ReadHead`; a str "HEAD" revision refused in plan nodes;
   `CreateBranch.track` required; `Fetch(prune=False)` passes `--no-prune`; `Switch` and
   `WorktreeAdd` pass `--no-guess`; `CompareReplayedTrees` lifts its pairs; required arguments
   checked when a node is made. Config defaults otherwise stay implicit; `Fetch(remote)` uses
   the remote's configured mapping, as its definition.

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
