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
| 7 | [The Plan](#7-the-plan) | nothing | nothing |
| 8 | [Release 0.1.0](#8-release-010-and-the-tools-migration) | 9 | nothing |

The Plan (7) can go before or after the release: its nodes wrap the typed functions.

**How this effort works (the maintainer's choices, 2026-11-29):** no PRs for now. Each step is
built by Opus agents on local branches (one worktree each), reviewed by fresh Sonnet agents
until a review finds no bug or should-fix, the full suite run locally (`python3 dev.py tests`,
and `python3 dev.py static`) on the branch rebased onto origin/main, then pushed straight to
`main` as one squashed commit per branch (title, then a list of the branch's commits). CI
failures on other systems get a PR of their own, as #120 fixed Windows and git 2.36 (`main`'s
CI is green on every job since). The maintainer authorized force pushes with leases and
merging; the release (`python3 dev.py release 0.1.0`) is theirs to run.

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

**To finish (numbers from the review brief):**
- Tests: the config-lock tests wait git's 1 s lock timeout each (about 14 s of a 16 s suite):
  give them `config={"core.configLockTimeout": "0"}` as `tests/test_errors.py`'s line-279
  test does; cover the system-config probe's pre-2.42 fallback and `_NO_AHEAD_BEHIND`
  (`batch.py`), each `Unanswerable` reason in `native.py` (a parametrized test showing the
  read falls back to git), and `errors.py`'s config-lock parsing branches;
  `RepoTemplates.build` raises when a name is built with a different make; move
  `make_revisions` out of `tests/test_revisions.py`; one helper for the two `german` locale
  fixtures.
- Docs: in the CHANGELOG's 0.1.0 section, mark the entries later ones supersede (patching
  `Git.process`, `ReadOnlyError`/any `env`, `git.run("config", ...)`, `resolve`, the
  "Changed" section's wording) and trim superseded text, since the section (about 104 KB) is
  near GitHub's 125,000-character release-notes limit; make `dev.py release` refuse notes
  over it; drop the CHANGELOG mapping of git-stack's `--cherry-pick --right-only a...b`
  (no typed form yet); PROJECT_AGENTS.md: the batching rule's "shape-audit PR is planned"
  (done) and `batch.py`'s shape line; `roadmap.md`'s "step 3b's SymmetricDifference".
- Minor: `format_patch` recorded as a read; `timeout=` on `config_list`, `config_get`,
  `config_get_colorbool`, `for_each_ref` and `merge_tree`; `for_each_ref`'s `contains` and the
  like take several; peel types from `typing.get_args(PeelType)`; a NUL in `diff_tree`,
  `Revisions` or `blame` paths raises ValueError; a generator where a sequence is expected
  raises a clear TypeError; `hash_object` uses `pathlib`.
- Then: a fresh review of the branch's commits, the full suite, push to `main`, and remove
  this step.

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

**What 0.1.0 changed (open question for the maintainer):** nodes call typed functions only, and
those block, so a round's independent groups run one after another, where the prototype ran
them at once without threads (e.g. pushes to two remotes no longer overlap). The process count
is the same. Getting the overlap back needs non-blocking typed functions or threads. Also: the
plan's `ConfigValue` and `Push` clash with the exported `git_client.ConfigValue` and
`git_client.Push` (a revision); fine while the plan isn't exported, listed under "Before
export" in `docs/plan.md`.

**To finish:**
- `plan-config` (on `plan-on-0.1`): `ConfigValue` reading every key in one `config_list`
  (in-process under SMART), `TypedConfig` through `config_get(type=)`, `WriteConfig` through
  `write_configs`; a `CONFIG` resource; backend-dependent costs; the prototype's config tests
  with typed setup; the README and plan.md sections.
- `plan-pushes`: `Push` through the typed `push` (per-node outcomes from
  `PushRejectedError.result`; any other error fails the group), tracking refs and their
  probe (nearly free under SMART), `ConflictingPushes`, repeat settling, the random real-git
  test; re-check the prototype's repeat-check (b96d986) and push-by-URL (3f2a0f5) fixes;
  push tests that relied on concurrency rewritten for sequential groups.
- A fresh review of each branch, the full suite, push to `main`.
- After the Plan: declared costs checked by tests (`roadmap.md`).
- Designed, not built: commit points with rollback, the cost model's per-system costs.

## 8. Release 0.1.0 and the tools' migration

**To finish:**
- Date CHANGELOG's "## 0.1.0 (unreleased)" in a commit first: `dev.py release` refuses an
  undated section.
- The maintainer runs `python3 dev.py release 0.1.0` (an agent never does).
- git-stack, git-recommit and move-forward re-pin and migrate, each a PR, following the
  CHANGELOG's "What a tool may need to change".
