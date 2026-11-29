# State of the work (paused 2026-11-29, evening, moving to the laptop)

Nothing is running. `docs/in_progress.md` is the plan: read it first. This file adds what a
session needs to pick up where this one stopped.

## Where things are

- `main` has the whole 0.1.0 API (reads through libgit2, argument modes, revision objects,
  no `env=`, scoped objects, private runners, typed results) and #120 (Windows and git 2.36
  fixes). Its CI is green on every job.
- Branch `review-fixes` (pushed, 14 commits, unreviewed): the whole-code review's security
  and bug fixes. Left on it: the tests, docs and minor findings listed in step 9 of
  `docs/in_progress.md`. Then a fresh review, the full suite, push to `main`.
- Branch `plan-on-0.1` (pushed, 3 commits, unreviewed): the Plan's core ported onto 0.1.0.
  Left: `plan-config`, `plan-pushes` (step 7), then review and push. An open question for
  you there: whether to get back the overlap of independent groups (threads, or non-blocking
  typed functions), which the blocking typed functions lost.
- The old prototype stays on branch `plan-prototype` (PR #74, draft); close it once
  `plan-on-0.1` lands.
- Step 8, the release: date the CHANGELOG section first; you run `dev.py release 0.1.0`.

## How we've been working

- No PRs: Opus agents build on local branches (a worktree each), fresh Sonnet agents review
  until no bug or should-fix, the full suite runs locally on the branch rebased onto
  origin/main, then it's pushed to `main` as one squashed commit per branch (`git
  commit-tree`: the title, then a list of the branch's commits). Work in parallel where it
  doesn't collide. Failures only other systems show get one PR (as #120 did).
- You authorized force pushes with leases, and merging. Never skip a hook.
- The tools (git-stack, git-recommit, move-forward) aren't changed: CHANGELOG entries say
  exactly what each must change.

## To resume on the laptop

```sh
git fetch origin && git switch main && git pull --ff-only
git worktree add ../py-git-client-fixes review-fixes
git worktree add ../py-git-client-plan2 plan-on-0.1
```
