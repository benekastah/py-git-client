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
(`Stopped*`, `Bisect`, `TemporaryIndex`), private raw runners, and typed results (the writes
return what they did; the `*_in_progress` reads give the `Stopped*` object). The reads left on
git are in `roadmap.md`.

| Step | Work | Blocked by | Blocks |
|---|---|---|---|
| 9 | [Whole-code review fixes](#9-whole-code-review-fixes) | nothing | 8 |
| 7 | [The Plan](#7-the-plan) | nothing | 8 |
| 8 | [Release 0.1.0](#8-release-010-and-the-tools-migration) | 9, 7 | nothing |

**The Plan ships in 0.1.0** (the maintainer, 2026-11-29), so step 7 blocks the release: the
whole effort was for the Plan ("the goal" above), and releasing without it ships the
scaffolding and not the thing it was built for. That makes the Plan's export preconditions
(`docs/plan.md`, Before export) release-blocking too, and `client-stop-running` with them,
since the threads change needs it.

**How this effort works (the maintainer's choices, 2026-11-29):** no PRs for now. Each step is
built by Opus agents on local branches (one worktree each), reviewed by fresh Sonnet agents
until a review finds no bug or should-fix, the full suite run locally (`python3 dev.py tests`,
and `python3 dev.py static`) on the branch rebased onto origin/main, then pushed straight to
`main` as one squashed commit per branch (title, then a list of the branch's commits). CI
failures on other systems get a PR of their own, as #120 fixed Windows and git 2.36. The
maintainer authorized force pushes with leases and merging; the release (`python3 dev.py
release 0.1.0`) is theirs to run.

## Picking this up

**`main`'s own suite is red** until `no-walk-paths` lands:
`tests/test_history.py::test_no_walk_still_filters_the_commits_given` fails at `5ab1020`
(git 2.55), so land that branch first or every other branch's suite run has a known failure
in it.

Two traps this effort hit, worth not repeating:

- **`core.hooksPath` is unset in the maintainer's clone**, so `git_hooks/pre-commit` and
  `pre-push` run for nothing — not for a commit in the clone, and not in any worktree, which
  shares the clone's config. `dev.py install` sets it (`dev.py:674`), or set it by hand. Until
  then the formatting and static checks the hooks would run have to be run by hand.
- **Read `python3 dev.py static`'s exit code, not its last lines.** It runs each check even
  when another fails, so Ruff's complaint scrolls past above a clean basedpyright summary and
  the output ends with "0 errors, 0 warnings, 0 notes" for a tree that fails. Two branches
  were reported clean this way when they weren't.

### The branches in flight

Twelve local branches, none merged, none pushed except where noted. Each is a worktree
`../py-git-client-<topic>` with its own `.venv`. "Reviewed" means a fresh agent with no
context but the diff found no bug or should-fix, which the process requires before landing.

| Branch | Commits | Review | Left to do |
|---|---|---|---|
| `no-walk-paths` | 3 | 2 rounds, both fixed | a third pass on `c0e2b55..HEAD` |
| `review-fixes` | 18 | **clean** (0 bugs, 0 should-fixes) | nothing; land it |
| `minor-findings` | 10 | 1 round, fixed | re-review `8a23a53..HEAD` |
| `client-stop-running` | 3 | 1 round (2 bugs), fixed | re-review `b144a62..HEAD` |
| `cover-errors-and-templates` | 7 | 3 rounds, **unfixed** | see below: a decision, then fix |
| `cover-native-fallbacks` | 1 | none | review |
| `cover-batch-probe` | 2 | none | review |
| `changelog-trim` | 1 | none | review |
| `remove-state-md` | 1 | none | review (one file deleted) |
| `plan-on-0.1` | 6 | none | review; then the work in step 7 |
| `handoff` | 1 | n/a | this file |

Five reviews found **five bugs**, every one in code written during this effort and none
catchable by the suite as it stood, so don't skip the step for the small branches:
`cover-batch-probe` rests on unverified claims about git 2.41 and 2.42, and
`cover-native-fallbacks` on claims about what libgit2 refuses.

**`cover-errors-and-templates` is the one branch left in a bad state.** Its two config-lock
coverage commits are fine. Its `RepoTemplates.build` fix (`1b9d0b1`) has produced a bug in
each of three review rounds, every one the same shape — an input the comparison can't see,
failing toward a *silent* template share, which is the bug the fix exists to prevent:
`__defaults__` (round 1), then `id(make.__globals__)`, which records the dict's identity
rather than its contents, so an ordinary `monkeypatch.setattr(module, "NAME", ...)` between
two builds still compares equal (round 3, reproduced). Also, `2d05630` deleted
`test_a_locked_config_file_for_a_client_that_reports_one_command_line` on my instruction and
reopened branch `398->411` in `errors.py`; that was my mistake and the test should go back.
The decision to make before touching it again:

1. **Patch again:** swap `id(make.__globals__)` for `inspect.getclosurevars(make).globals`,
   reduced recursively like the closure cells. Small, fixes the known hole, leaves the next
   unseen input open.
2. **Delete the problem:** key a template on `(test module, name)` and compare no functions
   at all. `make.__module__` is `conftest` for all 33 templates built through `repo_from`, so
   that doesn't discriminate — but `repo_from` is a pytest fixture and can take `request` and
   use `request.module.__name__`, which is ordinary pytest. The data says no template is
   built from two modules today, so the only cost is a duplicate build in a case that doesn't
   arise.
3. **Drop the fix:** keep the coverage commits, drop `1b9d0b1`, leave the entry in
   `docs/issues.md`. Three review rounds on a test-infrastructure papercut is a real cost.

(2) is the recommendation: it removes the bug class rather than bounding it, which matters
because this ships in a plugin other projects depend on and the failure is a silent
cross-test share that only bites under some test orderings.

### Landing order

Every branch merges onto `main` cleanly on its own. Five pairs conflict, all but one in
shared docs: `CHANGELOG.md` (`cover-errors-and-templates`, `minor-findings`, `plan-on-0.1`),
`docs/in_progress.md` (`cover-batch-probe`, `cover-native-fallbacks`, `handoff`),
`tests/test_revision_syntax.py` (`cover-errors-and-templates`, `review-fixes`), and — the one
code conflict — `src/git_client/blame.py` and `history.py` (`minor-findings`,
`review-fixes`). `review-fixes` also still carries the old "(a shape-audit PR is planned)"
line that `minor-findings` edits around. Landing one at a time, rebasing each on the last,
dissolves all of it:

`no-walk-paths` → `remove-state-md` → `cover-native-fallbacks` → `cover-batch-probe` →
`changelog-trim` → `handoff` → `client-stop-running` → `review-fixes` →
`cover-errors-and-templates` → `minor-findings` → `plan-on-0.1`

`no-walk-paths` first because `main` is red without it; `review-fixes` before
`minor-findings` because it's the larger of the code-conflicting pair.

## 9. Whole-code review fixes

Five fresh agents reviewed `main` at bf9538e, one part each (client core, reads, writes, tests,
docs and tooling). Their findings are being fixed on branch `review-fixes` (pushed; 14
commits on c9aee36, unreviewed; static clean, full suite 1948 passed).

**Done on `review-fixes`:**
- Security: `blame` takes `--no-textconv`, so a `ReadOnlyGit` blame of an untrusted repository
  runs no textconv program (the other diff reads already ran none; a test checks all four).
- Option injection: config writes put `--end-of-options` before keys and section names;
  `var()` refuses a name starting with "-"; `update_ref` refuses an empty ref or a NUL;
  `verify_pack` passes `--`; `PushUpdate.target` and `FetchRefspec.destination` refuse ""
  or ":"; a path object in a walk, blame's start/end, `cherry_pick`, `revert` or `reset`
  raises TypeError (`commit_arg`).
- Bugs: `commit(amend=True, author=...)` takes the author (`--reset-author`); `rebase` refuses
  a branch with neither upstream nor root; `CatFile.read` of a SHA-256 id under
  `Backend.LIBGIT2` raises `NeedsGitError`; `NeedsGitError` pickles; skip sets
  `GIT_EDITOR=":"`; one place validates sequence actions; `parse_revisions("^@^@")` is refused.
- `fetch` raises on failure as `push` does: `FetchRejectedError` (new) with the report as
  `.result` for rejected refs, the `GitError` git's message names otherwise.
- `stash_create`'s exit-1 branch is real (a stale index) and now tested.
- Recorded, not fixable: `status` through a `ReadOnlyGit` runs a `filter.<driver>.clean`
  program on files whose stat changed (no option stops it): in `issues.md` and the README.

**All of step 9's work is written** (2026-11-30), spread over the branches listed above rather
than all on `review-fixes`, which was already 976 changed lines, past the ~800 the rapid-
development rule asks to split at. What each branch holds:

- `review-fixes`: the 14 original fixes, plus the config-lock test speedup, three stale doc
  lines, the `dev.py release` size guard, and a rewrap. **Reviewed clean.**
- `cover-native-fallbacks`: one parametrized test showing each `Unanswerable` reason in
  `native.py` falls back to git. It names the reasons it can't construct (ProgramData config,
  `compatObjectFormat`, a few unreachable ones) in a comment, and reports three things in
  `native.py` worth a look: the "peels to a" raise looks like dead code, the NUL check is
  unreachable through the public API, and `test_home_changed_since_libgit2_started_falls_back`
  doesn't show the fallback its name promises.
- `cover-batch-probe`: the system-config probe's fallback (driven by `GIT_CONFIG_NOSYSTEM`,
  not the git version, so the test runs everywhere) and the ahead/behind field combination.
  `_NO_AHEAD_BEHIND` itself can't be covered on a modern git — the `ahead-behind` atom exists
  from 2.41, and faking the error would need a mock — so those lines stay uncovered except in
  the `oldest-git` job; if the coverage gate is ever pinned, that's the expected miss. It also
  found that `test_where_git_reads_the_system_config_is_asked_once_per_git` unsets
  `GIT_CONFIG_NOSYSTEM`, so on old git in CI it reads the runner's real `/etc/gitconfig` —
  a breach of "tests keep to themselves", worth fixing.
- `cover-errors-and-templates`: `errors.py`'s config-lock parsing branches, the
  `RepoTemplates.build` fix (see the warning above), `make_revisions` and the `revs` fixture
  moved to `conftest.py`, and one `reads_git_in_german` helper.
- `changelog-trim`: the superseded 0.1.0 entries marked and trimmed. It bought 1,134
  characters (107,759 → 106,625), so **the size problem stands**: 18,375 characters of
  headroom, 85% used, with other branches still appending. Real relief needs the per-tool
  migration tables moved out of the notes into a doc they link to. The `dev.py release` guard
  on `review-fixes` makes an over-long section fail the release loudly rather than silently
  truncate, so this is safe to leave until it actually crosses.
- `minor-findings`: the seven minor findings, each its own commit, plus the two sequence
  parameters the first pass missed (`rebase`'s `stop_at`, `update_ref`'s `updates`), empty
  positive `for_each_ref` filters refused, and `tests/test_sequences.py` — a case for every
  collection parameter of the public API that fails if one is added or renamed without it, so
  the iterator rule is kept by a test rather than by a list in the docs.
- `client-stop-running`: `stop_running()`, the client as a context manager, and dropping
  client picklability. Needed by step 7's threads change, so release-blocking.
- `no-walk-paths`, `remove-state-md`: see the branch table.

**To finish:** the reviews and re-reviews in that table, the decision on
`cover-errors-and-templates`, then land them in the order above and remove this step.

## 7. The Plan

**Why:** a `Plan` collects typed operations as a graph of nodes, and runs them in the fewest
git processes: it batches what git can batch, hoists reads up to the nearest earlier write
that affects them, and merges pushes to one remote.

**State:** being ported from the prototype (PR #74, branch `plan-prototype`, unchanged) onto
the 0.1.0 API, on branch `plan-on-0.1` (pushed; 3 commits on main, about 2100 lines,
unreviewed; static clean, full suite 1956 passed). Ported: the core
(`src/git_client/plan/`: nodes, resources, cost, running), tests with fake nodes (including
300 random seeds per cost profile), `docs/plan.md` for the core with a "What 0.1.0 changed"
section, and three fixes found in re-reviewing the prototype's last fixes (a failing node's
round runs the writes before it; a settle without an outcome fails the node; an interrupted
run counts as failed for the cost check).

**How far it isn't:** the engine is built and **nothing connects it to git**. `plan/` holds
`Plan`, `Node`, `Value`, `Map`, `Effect`, resources, cost and running; not one node wraps a
typed function, and the tests drive fake nodes from `tests/plan_helpers.py`. That's 0 nodes
against 88 public typed functions — or 38, if "the ones the tools use first" is the bar, since
50 of the 88 are referenced by none of git-stack, git-recommit or move-forward (they're
pre-migration, so that count is indicative, not exact). Since the Plan now ships in 0.1.0 it
must also be *exported*, so `docs/plan.md`'s "Before export" list is release-blocking: the
`ConfigValue` and `Push` name clashes with `git_client.ConfigValue` and `git_client.Push`,
whether node classes outside the library are supported, and `issues.md` entries for the
no-concurrent-writers and well-behaved-hooks assumptions. Exporting it also adds the Plan's
API to a CHANGELOG section already at 85% of GitHub's limit (see `changelog-trim` above).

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
- **`ConfigRead(pure=False)`**: a config read the plan never drops. A flag, not a class of its
  own, because a group is keyed by `(type(node), batch_key)` and two classes could not
  collapse into the single `config_list` the group already reads. It opts out of being dropped
  and nothing else, so it still hoists and groups. Since the group reads every key either way:
  a group runs if any member is `pure=False` or wanted, and is dropped only when every member
  is elidable and unread — so one such read pins its whole group, which is its real cost. Not
  for a read that must see a hook's config change; that's `safe_hooks`.
- **Node retryability goes to `roadmap.md`, not built.** Two states, not three: either we know
  a node can be run again or we don't, and uncertainty is as good as knowing it can't be. So a
  predicate defaulting to False, lifted by the node's class (a read, whatever the error) or by
  the error (`ConfigLockedError`, `PushRejectedError`, a refusal raised before git ran), never
  by a timeout, an interrupt or a git the plan stopped. Automatic retry can't be safe until
  that exists: `execute()`'s resume re-runs everything without an outcome, interrupted nodes
  included, so it would silently repeat an interrupted `commit` that in fact landed.

**To finish:**
- Review `plan-on-0.1`, which is unreviewed. Its four newest commits are design notes; the one
  code commit is the core port.
- `plan-config`: `ConfigValue` reading every key in one `config_list` (in-process under
  SMART), `TypedConfig` through `config_get(type=)`, `WriteConfig` through `write_configs`,
  and `ConfigRead(pure=False)` above; a `CONFIG` resource; backend-dependent costs; the
  prototype's config tests with typed setup; the README and plan.md sections.
- `plan-pushes`: `Push` through the typed `push` (per-node outcomes from
  `PushRejectedError.result`; any other error fails the group), tracking refs and their
  probe (nearly free under SMART), `ConflictingPushes`, repeat settling, the random real-git
  test; re-check the prototype's repeat-check (b96d986) and push-by-URL (3f2a0f5) fixes;
  push tests that relied on concurrency rewritten for sequential groups.
- The threads change, after `client-stop-running` lands; then the unused-read warning.
- Enough nodes to be worth exporting, and the "Before export" list in `docs/plan.md`.
- A fresh review of each branch, the full suite, push to `main`.
- After the Plan: declared costs checked by tests (`roadmap.md`).
- Designed, not built: commit points with rollback, the cost model's per-system costs, node
  retryability.

## 8. Release 0.1.0 and the tools' migration

**To finish:**
- Steps 9 and 7 first: nothing has landed on `main` yet, so the release is as far away as the
  branch table above says.
- Date CHANGELOG's "## 0.1.0 (unreleased)" in a commit first: `dev.py release` refuses an
  undated section, and (since `review-fixes`) refuses notes over GitHub's 125,000-character
  limit, which the section is at 85% of.
- The maintainer runs `python3 dev.py release 0.1.0` (an agent never does).
- git-stack, git-recommit and move-forward re-pin and migrate, each a PR, following the
  CHANGELOG's "What a tool may need to change".
