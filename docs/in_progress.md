# Work in progress

What's being built now, what each piece blocks, and the order to finish it in. `roadmap.md`
has what's left to build after this, and `issues.md` what's wrong with what's built. Each PR
that finishes a step removes it here, and each decision that changes the plan updates it.

All of it leads to one breaking release, 0.1.0 (the maintainer's choice over 0.0.3: the API
changes throughout), after which git-stack, git-recommit and move-forward migrate once. The
goal: a small public API of typed functions, one per git command, named after it; no raw
command lines or environment from callers; as few git processes as possible, with pygit2
answering in-process wherever it can; and then a `Plan` that batches and reorders those
functions.

## Decisions for this effort (2026-11-29)

The maintainer's answers to the questions asked before starting, so the work can run without
stopping:

- **Scope today:** step 1 for `rev_parse`, `in_progress` and the per-operation reads, and the
  simple reads (`cat_file`'s reads, `ls_tree`, `reflog`, `merge_base`, `config_get` and
  `config_list`, `worktree_list`); the other reads (`for_each_ref`, `rev_list`, `diff_tree`,
  `blame`) go to `roadmap.md`. Steps 2 to 6 in full. The Plan (7) and the tools' migration (8)
  come after the release, as their own effort.
- **Process:** each PR goes through a review loop (fresh reviewer agents, Sonnet), merges once
  it's clean and CI passes, bottom of the stack first. The maintainer authorized the merges and
  `--force` pushes (with leases) this needs.
- **The tools aren't changed here.** git-stack, git-recommit and move-forward move to 0.1.0
  later, on their own. So every change's CHANGELOG entry says, in enough detail to act on, what
  each tool must change: e.g. git-stack keeps its lock holder in the lock file's contents
  instead of giving every git `GIT_STACK_LOCK_HELD` through its `Git.environment` override,
  which is private now.
- **Backend:** `Git(..., backend=Backend.SMART)`, with `Backend.GIT`, `Backend.LIBGIT2` and
  `Backend.SMART`, on `Git` and `ReadOnlyGit`, replacing `native=`. Under `LIBGIT2` a function
  with no libgit2 path at all (a hook-running write, `status`) still runs git, and its
  docstring says so: strict only refuses to work around a difference or fall back.
- **`rev_parse`:** one mode per call, with overloads: `rev_parse(git, *names) -> list[str |
  None]`; `git_path=[...] -> list[Path]`; `git_dir=True -> Path`; `git_common_dir=True ->
  Path`; `show_toplevel=True -> Path | None`; `symbolic_full_name=True` for `Head`.
  `git_paths_and_head` goes: in-process, combining modes saves nothing.
- **Revisions are objects, not syntax.** A revision a function takes is a `str` that is only a
  name (a ref name, a full or short id, `HEAD`), or an object: `Upstream(branch)`,
  `Push(branch)`, `Parent(rev, n)`, `Ancestor(rev, n)`, `Peel(rev, type)`, `TreePath(rev,
  path)`, `Reflog(ref, n)`, `PreviousBranch(n)`, `IndexPath(path, stage)` (`:<stage>:<path>`, a
  staged blob), `AllParents(rev)`, and for ranges `Revisions(b, exclude=a)` (`a..b`),
  `SymmetricDifference(a, b)` (`a...b` in a walk) and `MergeBase(a, b)` (`a...b` in a diff). A
  string with an operator (`~ ^ : @{ ..`, which git's ref-name rules forbid in a name) raises
  ValueError. Each object writes the syntax git accepts (`Upstream("feat")` as
  `feat@{upstream}`, a bare branch name), and libgit2 answers it through its own API rather
  than its revision parser, where it can. `Name(name)` is a name with the operators as methods
  (`Name("HEAD") - 2`, `.parent(n)`, `.peel(type)`, `/ "path"`, `.upstream`, `.push`, `a ^ b`),
  and so are the objects. No function takes git's syntax in a str: a revision a user typed (a
  tool's argument, e.g. "HEAD~2") is read with `parse_revision` (a walk's with
  `parse_revisions`), which maps git's documented operators to the objects and leaves names to
  git. `rev_parse` takes objects too, refusing operators in a str.
- **Typed results, not output.** A write returns what it did, read from the repository
  afterwards (in-process where libgit2 answers; `pull`'s FETCH_HEAD from one git), never git's
  printed text, so its type is the same under any backend: `commit` the new commit's id;
  `merge` and `pull` a `MergeResult(head, kind)`, `kind` an enum (up to date, fast-forward,
  merge, and for a rebasing pull, rebase); `cherry_pick`, `revert` and `am` the new commits'
  ids; `rebase` always a `RebaseResult(head, moved_refs=...)`, whether or not `update_refs`
  moved any; `reset`, `switch` and `restore` the new HEAD where useful, else None; `bisect_*` a
  `BisectStep` (maintainer, confirmed each). Text stays only where it is the answer
  (`stripspace`, `format_patch`, `hook_run`'s hook output). Failures keep git's message in the
  error.
- **Scoped objects:** `rebase_in_progress(git) -> StoppedRebase | None` (and one for each
  operation) gives the object, whose `continue_()`, `abort()` and `skip()` call those
  functions, which stay, passing `inherit_output`, `stdout` and `timeout` (and `edit` to a
  merge's and a revert's `continue_`), but not `env`. Named `Stopped*` as `Merge` is
  `merge_tree`'s already. `bisect_start` returns a `Bisect`. The porcelain functions still
  raise `ConflictError` when git stops; their return types don't change.
- **Temporary index:** a `TemporaryIndex` (a path, with methods calling `read_tree`,
  `update_index`, `add` and `write_tree`) replaces `index_file=`; `snapshot_tree` uses it.
- **Message:** one `Message(text, cleanup=...)` group for `commit`, `tag(annotate=...)` and
  `merge`, a `str` its simple case. `commit(amend=True | Amend(no_edit=True))`.
  `remote_set_head(head="main" | None, auto=True)`.
- **`PushRejectedError`:** `push` raises it when git rejects an update, with the `PushResult`
  on the error.
- **`FakeGit`:** can't fake in-process reads, so a `FakeGit` client uses `Backend.GIT`.
- **`command` and `environment`** become private with the raw runners.

## Order

Done and on `main`: reads through libgit2 (`Backend`, `rev_parse`, the `*_in_progress` reads,
`CatFile`/`ls_tree`/config/`merge_base` in-process), the typed tests, argument modes and the
API audit, revision objects (`Name`, `parse_revision`), removing `env=`, scoped objects
(`Stopped*`, `Bisect`, `TemporaryIndex`), private raw runners, typed results, the whole-code
review and its fixes (security, option injection, bugs, coverage, docs; landed 2026-11-30),
`stop_running()` and the client as a context manager, and the Plan's core
(`git_client.plan`, not exported yet). The reads left on git are in `roadmap.md`.

| Step | Work | Blocked by | Blocks |
|---|---|---|---|
| 7 | [The Plan](#7-the-plan) | nothing | 8 |
| 8 | [Release 0.1.0](#8-release-010-and-the-tools-migration) | 7 | nothing |

**The Plan ships in 0.1.0** (the maintainer, 2026-11-29), so step 7 blocks the release: the
whole effort was for the Plan ("the goal" above), and releasing without it ships the
scaffolding and not the thing it was built for. That makes the Plan's export preconditions
(`docs/plan.md`, Before export) release-blocking too.

**How this effort works (the maintainer's choices, 2026-11-29):** no PRs for now. Each step is
built by Opus agents on local branches (one worktree each), reviewed by fresh Sonnet agents
until a review finds no bug or should-fix, the full suite run locally (`python3 dev.py tests`,
and `python3 dev.py static`, reading its exit code) on the branch rebased onto origin/main,
then pushed straight to `main` as one squashed commit per branch (title, then a list of the
branch's commits). CI failures on other systems get a PR of their own, as #120 fixed Windows
and git 2.36. The maintainer authorized force pushes with leases and merging; the release
(`python3 dev.py release 0.1.0`) is theirs to run. Reviews are worth it for the small branches
too: on 2026-11-30 they found a false premise (`no-walk-paths`: git 2.55's own regression), a
flaky test, a silent CatFile failure and two scheduling bugs in the Plan.

## Picking this up

**On git 2.55.0 and 2.55.1, one assertion is skipped** (`paths` with
`Revisions(no_walk=True)`): git's own regression (dd4bc01c0a), fixed in 2.56.0.

Traps this effort hit:

- **`core.hooksPath` may be unset in a clone**, so `git_hooks/pre-commit` and `pre-push` run
  for nothing (and in every worktree, which shares the clone's config). `dev.py install` sets
  it (`dev.py:674`), or set it by hand.
- **Read `python3 dev.py static`'s exit code, not its last lines.** It runs each check even
  when another fails, so Ruff's complaint scrolls past above a clean basedpyright summary.
- **A pytest started in the background has SIGINT ignored**, and git inherits it;
  `tests/test_timeouts.py` restores the default handler per test (`gits_take_sigint`).

## 7. The Plan

**Why:** a `Plan` collects typed operations as a graph of nodes, and runs them in the fewest
git processes: it batches what git can batch, hoists reads up to the nearest earlier write
that affects them, and merges pushes to one remote.

**State:** the core is on `main` (`src/git_client/plan/`: nodes, resources, cost, running;
reviewed clean after fixes: a failing question or settle no longer halts the plan early, a
group's failure keeps a member's own error, interrupts are marked wherever they arise; the
random tests include failing nodes and were mutation-checked). `docs/plan.md` describes it,
with what's planned marked so. The prototype (PR #74, branch `plan-prototype`) can be closed.

**How far it isn't:** the engine is built, and its first git-backed nodes are the config ones
(`plan/config.py`: `ConfigValue`, `TypedConfig`, `WriteConfig`, with `ConfigRead(pure=False)`) and
`Push` (`plan/pushing.py`, with its probe of the remotes' tracking refs, `Node.probes`); the
engine's own tests drive fake nodes from `tests/plan_helpers.py`. That's 4 typed functions as nodes
(`config_list`, `config_get`, `write_configs`, `push`) against 88 public typed functions — or 38,
if "the ones the tools use first" is the bar, since 50 of the 88 are referenced by none of
git-stack, git-recommit or move-forward (they're pre-migration, so that count is indicative, not
exact). Since the Plan now ships in 0.1.0 it must also be *exported*, so `docs/plan.md`'s "Before
export" list is release-blocking: the `ConfigValue` and `Push` name clashes with
`git_client.ConfigValue` and `git_client.Push`, whether node classes outside the library are
supported, and `issues.md` entries for the no-concurrent-writers and well-behaved-hooks
assumptions. Exporting it also adds the Plan's
API to a CHANGELOG section already at about 85% of GitHub's release-notes limit.

**Decisions taken 2026-11-29/30, written down in `docs/plan.md` and `roadmap.md`, none built:**
- **Independent groups overlap again, with threads**, not non-blocking typed functions, which
  would tie the plan's timing to the backend. The pool is sized from the costs: one worker per
  group expected to start a process (`Node.starts_process`), the calling thread taking the
  rest, and only where the saving (the group costs' sum less the largest) beats
  `thread_start_cost` per worker; a round whose groups start no process stays wholly in the
  calling thread. `_round` already guarantees the nodes it picks don't conflict with each
  other, so `reads`, `writes` and `conflicts` don't change. What does: `_giving` per group;
  `_cost` and `_probes` added per group and merged in group order, so costs don't depend on
  scheduling (the 300-seed tests); the first failure defined as the node earliest in program
  order, not whichever thread lost; and the interrupt path through `client-stop-running`'s
  `stop_running()`, since KeyboardInterrupt reaches the main thread alone. **A node whose git
  the plan stopped must be marked interrupted, not failed** — `irreversible` is read from
  `ran + interrupted`, so a half-finished push recorded as a plain failure vanishes from what
  a caller is told it can't undo.
- **A warning for a read nothing used.** The plan can't *elide* one (a result is observable
  through another node's `inputs()`, which it sees, or the caller's `get()`, which it can't),
  so `Node.get()` records that a result was read and the warning names the nodes neither
  consumed nor read, once the caller is done with the plan. Where "done" is, is the one open
  question: `with Plan(git) as plan` is the recommendation, for symmetry with the client, but
  it adds a context manager to the Plan's public API, which is now contract.
- **`ConfigRead(pure=False)`** (built since: `ConfigRead.pure`): a config read the plan never drops.
  A flag, not a class of its own, because a group is keyed by `(type(node), batch_key)` and two
  classes could not collapse into the single `config_list` the group already reads. It opts out of
  being dropped and nothing else, so it still hoists and groups. Since the group reads every key
  either way: a group runs if any member is `pure=False` or wanted, and is dropped only when every
  member is elidable and unread — so one such read pins its whole group, which is its real cost. Not
  for a read that must see a hook's config change; that's `safe_hooks`.
- **Node retryability goes to `roadmap.md`, not built.** Two states, not three: either we know
  a node can be run again or we don't, and uncertainty is as good as knowing it can't be. So a
  predicate defaulting to False, lifted by the node's class (a read, whatever the error) or by
  the error (`ConfigLockedError`, `PushRejectedError`, a refusal raised before git ran), never
  by a timeout, an interrupt or a git the plan stopped. Automatic retry can't be safe until
  that exists: `execute()`'s resume re-runs everything without an outcome, interrupted nodes
  included, so it would silently repeat an interrupted `commit` that in fact landed.

**To finish:**
- On `main`: the engine, the config nodes (`plan/config.py`) and the push nodes
  (`plan/pushing.py`). In review: `plan-threads` (independent groups in threads, sized by the
  cost model; interrupts through `stop_running()`; `with Plan(git) as plan:` logging at DEBUG
  the reads nothing used, as the maintainer chose).
- **The Plan covers every git operation git-stack runs** (the maintainer, 2026-11-30). An
  inventory of git-stack found 66 distinct operations; the node families, built in two waves:
  - wave 1 (building): ref and revision reads (`rev_parse`, `for_each_ref`, symbolic refs,
    `check_ref_format`, `var`), history reads (`merge_base`, `rev_list`, `reflog`,
    `patch_id`, `merge_tree`, `diff_tree`, `ls_tree`, CatFile), and the typed functions git-stack
    needs that don't exist yet (one side of a symmetric difference with `--cherry-pick`;
    `apply --cached --3way` into a `TemporaryIndex` and a commit's binary patch; a stopped
    rebase's branch and `--update-refs` list without reading git-dir files; a per-commit
    name-status over a range; exporting `var`);
  - wave 2: remotes (`fetch` of several remotes in one process, `ls_remote`, `remote`), ref
    writes (`update_ref`, ref transactions, `branch` create/move/delete/set-upstream), and
    porcelain and worktrees (`rebase` with `update_refs`, `cherry_pick`, `revert`, `switch`,
    `reset`, `merge`, `status`, `worktree_*`, the in-progress reads).
  Note: git sets one config key per process, so config writes can be ordered but not merged;
  the batching gains are in the per-branch reads across a stack, and fetching several remotes
  at once.
- The "Before export" list in `docs/plan.md`, then export the Plan.
- A fresh review of each branch, the full suite, push to `main`.
- After the Plan: declared costs checked by tests (`roadmap.md`).
- Designed, not built: commit points with rollback, the cost model's per-system costs, node
  retryability.

## 8. Release 0.1.0 and the tools' migration

**To finish:**
- Step 7 first.
- Date CHANGELOG's "## 0.1.0 (unreleased)" in a commit first: `dev.py release` refuses an
  undated section, and (since `review-fixes`) refuses notes over GitHub's 125,000-character
  limit, which the section is at 85% of.
- The maintainer runs `python3 dev.py release 0.1.0` (an agent never does).
- git-stack, git-recommit and move-forward re-pin and migrate, each a PR, following the
  CHANGELOG's "What a tool may need to change".
