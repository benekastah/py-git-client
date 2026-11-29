# State of the work (paused 2026-11-29, moving to the laptop)

Nothing is running. `docs/in_progress.md` on `main` (e6c4185) is the plan: read it first. This
file adds what isn't in the repo.

## Where things are

- `main` has today's steps 1 to 6 and 3b: reads through libgit2 (`Backend` GIT/LIBGIT2/SMART,
  `rev_parse`, the `*_in_progress` reads), argument modes and the renames, revision objects
  (`Name`, `parse_revision`), no `env=`, `Stopped*`/`Bisect`/`TemporaryIndex`, private raw
  runners. Each landed after a clean review loop and the full suite passing locally.
- Step 3c (typed results) is on origin branches, not `main`: `typed-results` (fb4c2a3) and
  `typed-results-stopped` (759d636). Next: a fresh review of those two fix commits, then
  rebase onto origin/main, full suite, push to `main` as two squashed commits.
- Then step 9 (whole-code review) and step 10 (one PR for the CI failures on Windows and git
  2.36; `main`'s CI fails there, Linux/macOS/static/coverage pass).
- The Plan prototype: PR #74, branch `plan-prototype`, worktree `../py-git-client-plan` (on
  this machine only). Its last fixes were never re-reviewed.
- Your draft `src/git_client/plan.py` (untracked) vanished from the main checkout today, as did
  this file; it was restored from a transcript of the session that read it (2026-11-27/28), so
  edits after that read are lost. Both are on branch `laptop-handoff`.

## How we've been working (your choices today)

- No PRs for now: Opus agents build on local branches (a worktree each), fresh Sonnet agents
  review until no bug or should-fix, the full suite runs locally on the branch rebased onto
  origin/main, then it's pushed straight to `main` as one squashed commit per branch (title and
  a list of the branch's commits, `git commit-tree`). Work in parallel where possible.
- You authorized force pushes (with leases) and merging. You run `dev.py release 0.1.0`.
- The tools (git-stack, git-recommit, move-forward) aren't changed: each CHANGELOG entry says
  exactly what they must change.
- Next release is 0.1.0.

## Decisions to remember (also in memory and in_progress.md's decisions)

- Public API: one function per git command; modes as options (objects with their own
  options, str shorthand); no helpers but `continue_`/`abort`/`skip` and the scoped objects'
  methods; no `env=` but `hook_run(env=)`; revisions are objects, a str only a name;
  `parse_revision` for user input (a documented exception to "never reimplement git").
- pygit2: reads always through libgit2 under SMART; detect differences and fall back to one
  git process; insignificant differences stay on libgit2; no tests of libgit2 itself.
- A function raises if git fails; bools for yes/no; per-item results; writes return what they
  did, read from the repository afterwards, never git's printed text.
- Step 3c: `MergeTreeResult` rename and `MergeKind.REBASE` accepted; `Stopped*[C]` generic over
  the client, so a `ReadOnlyGit` can read them but only a `Git` can write.

## On the laptop

```sh
git fetch origin
git switch main && git pull --ff-only
git show origin/laptop-handoff:handoff/state.md > state.md
git show origin/laptop-handoff:handoff/plan.py.txt > src/git_client/plan.py
```
