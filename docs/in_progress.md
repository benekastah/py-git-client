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
  which or how, but (as written there) a node mustn't fail where alone it would succeed; in
  doubt it runs alone. Put this in every node builder's brief and every node review.
- **CI on other systems catches what Linux can't** (macOS' regex library, Windows' file
  locking, git 2.36): never skip waiting for it.

## Done for 0.1.1 (on `main`)

- #124: `ConfigColorbool`, `RepositoryPath("git_path", name)`, `switch(warn_ambiguous_refs=)`
  and the `Switch` node's.
- #125: `inherit_output=True` on the write nodes (live output; each such node a git of its own,
  its round in the calling thread).
- #126: `ApplyPatches` (patches replayed in a temporary index of the node's own, for git-stack's
  `is_rebased_copy`), and `Node.asked_after()`.

## In progress: `explicit-head-0.1.1` (pushed, draft PR; not reviewed yet)

`CurrentBranch()` and `Head()`, the maintainer's decisions (2026-12-01): an argument meaning
the current branch, or HEAD's commit, is an explicit object, never None or a default; a
detached HEAD raises `DetachedHeadError` before git runs; in a plan they are `ReadHead` nodes,
resolved at their place in program order (after earlier Switch and other HEAD writes: "they
represent a dependency on the current state of things"). Breaking: the CHANGELOG's 0.1.1 "What
a tool may need to change" lists each old → new. Built (2 commits; full suite passed: 3146).

**To finish, in order:**
1. Changes the maintainer approved after the build, not made yet:
   - keep `create="x"` as shorthand for `CreateBranch("x", Head())` on `branch`, `switch` and
     `worktree_add` (and their nodes), documented as that (the build made `start_point`
     required and dropped the str form). The maintainer's rule for such defaults: "as long as
     Head() is part of the tree once constructed, it's fine": a default of `Head()` (not
     None) is allowed wherever the constructed object holds `Head()`, so a plan sees the
     dependency on HEAD (e.g. `CreateBranch(name, start_point=Head())`); reconsider the other
     now-required `Head()` arguments (reset, tag, ForkPoint, bisect_bad, restore's staged
     source) in that light;
   - `CreateBranch(x, Head(), track=True)` raises, pointing at `CurrentBranch()` as the start
     point (in a plan `Head()` is a commit id, which tracks nothing);
   - `switch(git, CurrentBranch())` raises before git (it renders `HEAD`, which git refuses).
2. Keep the build's stricter calls (the maintainer didn't object): `rebase(root=True)` needs a
   branch; `pull(git, "origin")` with no branches raises; `bisect_good`/`bisect_skip` need a
   commit.
3. A fresh review (`review-loop`), CI on every system, merge.
4. Tell git-stack the migration list (its session, if open: `git-stack-agent-skills`).

## Open questions for the maintainer

- **May a batch make a node fail where alone it would succeed?** (e.g. a `pre-push` hook
  refusing one ref fails the whole `git push`). PROJECT_AGENTS.md says no for now; #125 keeps
  each live-output push alone because of it.
- **The `0.1.1` integration branch** (git stack integration of the group): its sources have
  merged; keep it (refresh with `git stack restack 0.1.1`) or delete it.

## Next, as git-stack asks

git-stack's port of its writes (untrack, restack, pull, push) into plans will find more; the
roadmap has candidates (`Rebase` declaring narrower writes, a `CommitTree` node, seeding a plan
with known answers, `str(plan)` saying a group has no batch form, the ~140 public signatures
introspection can't evaluate). Release 0.1.1 once git-stack's planned commands work.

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
