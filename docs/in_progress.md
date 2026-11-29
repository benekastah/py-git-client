# Work in progress

What's being built now, what each piece blocks, and the order to finish it in. `roadmap.md`
has what's left to build after this, and `issues.md` what's wrong with what's built. Each PR
that finishes a step removes it here, and each decision that changes the plan updates it.

All of it leads to one breaking release, 0.1.0 (the maintainer's choice over 0.0.3: the API changes throughout), after which git-stack, git-recommit and
move-forward migrate once. The goal: a small public API of typed functions, one per git
command, named after it; no raw command lines or environment from callers; as few git
processes as possible, with pygit2 answering in-process wherever it can; and then a `Plan`
that batches and reorders those functions.

## Decisions for this effort (2026-11-29)

The maintainer's answers to the questions asked before starting, so the work can run without
stopping:

- **Scope today:** step 1 for `rev_parse`, `in_progress` and the per-operation reads, and the
  simple reads (`cat_file`'s reads, `ls_tree`, `reflog`, `merge_base`, `config_get` and
  `config_list`, `worktree_list`); the other reads (`for_each_ref`, `rev_list`, `diff_tree`,
  `blame`) go to `roadmap.md`. Steps 2 to 6 in full. The Plan (7) and the tools' migration
  (8) come after the release, as their own effort.
- **Process:** each PR goes through a review loop (fresh reviewer agents, Sonnet), merges once
  it's clean and CI passes, bottom of the stack first. The maintainer authorized the merges and
  `--force` pushes (with leases) this needs.
- **The tools aren't changed here.** git-stack, git-recommit and move-forward move to 0.1.0
  later, on their own. So every change's CHANGELOG entry says, in enough detail to act on,
  what each tool must change: e.g. git-stack keeps its lock holder in the lock file's
  contents instead of giving every git `GIT_STACK_LOCK_HELD` through its `Git.environment`
  override, which step 6 makes private.
- **Backend:** `Git(..., backend=Backend.SMART)`, with `Backend.GIT`, `Backend.LIBGIT2` and
  `Backend.SMART`, on `Git` and `ReadOnlyGit`, replacing `native=`. Under `LIBGIT2` a function
  with no libgit2 path at all (a hook-running write, `status`) still runs git, and its
  docstring says so: strict only refuses to work around a difference or fall back.
- **`rev_parse`:** one mode per call, with overloads: `rev_parse(git, *names) -> list[str |
  None]`; `git_path=[...] -> list[Path]`; `git_dir=True -> Path`; `git_common_dir=True ->
  Path`; `show_toplevel=True -> Path | None`; `symbolic_full_name=True` for `Head`.
  `git_paths_and_head` goes: in-process, combining modes saves nothing.
- **Revisions are objects, not syntax.** A revision a function takes is a `str` that is only
  a name (a ref name, a full or short id, `HEAD`), or an object: `Upstream(branch)`,
  `Push(branch)`, `Parent(rev, n)`, `Ancestor(rev, n)`, `Peel(rev, type)`, `TreePath(rev,
  path)`, `Reflog(ref, n)`, `PreviousBranch(n)`, `IndexPath(path, stage)` (`:<stage>:<path>`,
  a staged blob), `AllParents(rev)`, and for ranges `Revisions(b, exclude=a)` (`a..b`),
  `SymmetricDifference(a, b)` (`a...b` in a walk) and `MergeBase(a, b)` (`a...b` in a diff).
  A string with an operator (`~ ^ : @{ ..`, which git's ref-name rules forbid in a name)
  raises ValueError. Each object writes the syntax git accepts (`Upstream("feat")` as
  `feat@{upstream}`, a bare branch name), and libgit2 answers it through its own API rather
  than its revision parser, where it can. `Name(name)` is a name with the operators as
  methods (`Name("HEAD") - 2`, `.parent(n)`, `.peel(type)`, `/ "path"`, `.upstream`, `.push`,
  `a ^ b`), and so are the objects. No function takes git's syntax in a str: a revision a
  user typed (a tool's argument, e.g. "HEAD~2") is read with `parse_revision` (a walk's with
  `parse_revisions`), which maps git's documented operators to the objects and leaves names
  to git. `rev_parse` takes objects too, refusing operators in a str.
- **Typed results, not output.** A write returns what it did, read from the repository
  afterwards (in-process, from libgit2), never git's printed text, so its type is the same
  under any backend: `commit` the new commit's id; `merge` and `pull` a `MergeResult(head,
  kind)`, `kind` an enum (up to date, fast-forward, merge); `cherry_pick`, `revert` and `am`
  the new commits' ids; `rebase` always a `RebaseResult(head, moved_refs=...)`, whether or
  not `update_refs` moved any; `reset`, `switch` and `restore` the new HEAD where useful,
  else None; `bisect_*` a `BisectStep` (maintainer, confirmed each). Text stays only where it is the answer (`stripspace`,
  `format_patch`, `hook_run`'s hook output). Failures keep git's message in the error.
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

| Step | Work | Blocked by | Blocks |
|---|---|---|---|
| 1 | [Reads through libgit2](#1-reads-through-libgit2) | nothing | 5, 7 |
| 2 | [Typed tests](#2-typed-tests) | nothing | 6 |
| 3 | [Argument modes and the API audit](#3-argument-modes-and-the-api-audit) | 2 (stacked on it) | 4, 5, 6 |
| 3b | Revision objects (see "Revisions are objects" above): built, every function takes them, and `parse_revision` reads git's syntax | 1, 3 | 4, 6 |
| 3c | Typed results (see "Typed results" above) | 1, 4, 5 | 6 |
| 4 | [Removing `env=`](#4-removing-env) | 3 (author and committer use its `Signature` modes) | 6 |
| 5 | [Scoped objects](#5-scoped-objects) | 3 (sequence actions), 1 (`*_in_progress`) | 6 |
| 6 | [Private raw runners](#6-private-raw-runners) | 2, 3, 4, 5 | 8 |
| 7 | [The Plan](#7-the-plan) | 6 (the final API), 1 (which reads cost a process) | nothing |
| 8 | [Release 0.1.0 and the tools' migration](#8-release-010-and-the-tools-migration) | 6 | nothing |

Steps 2 and 3 are built already and wait on review, which can run while step 1 is built.
Step 1 is built on step 3's branch, so it uses the renamed API rather than conflicting with
it. The Plan (7) can go before or after the release: its nodes wrap the typed functions, so
it only waits for their names and shapes to settle.

## 1. Reads through libgit2

**Why:** fewer processes, at a cost the caller can predict. Reads are where libgit2 is nearly
complete, so they always go to libgit2; writes that run hooks, merge, use the network, filter
or sign stay git processes (one each, always). The rule (in `PROJECT_AGENTS.md` on branch
`api-audit`, till it merges): where libgit2 behaves differently, detect whether the case uses
the difference, sending it to libgit2 if not and to one git process if so; where a difference
is insignificant or has a workaround (at most one git process, ideally none), use libgit2
anyway; where hooks are the only difference and the caller skips them (`no_verify=True`), use
libgit2. Whether libgit2 behaves as git does is decided from the documentation and code of
each, not by testing
libgit2 ourselves.

**State:** pygit2 is a required dependency. Native reads are opt-in (`native=True`) and cover
objects named by full SHA-1 ids; `repository_state` is libgit2's answer, and
`operations_in_progress` git's (one `git status`). `resolve` takes one `git cat-file
--batch-check`, plus one more for each name git exits on, and answers only full ids
in-process.

**To finish:**
- A backend for each client, an enum replacing `native=`, on both `Git` and `ReadOnlyGit`
  (reads are what it governs most), with three values:
  - `GIT`: every operation is a git process, as without libgit2;
  - `LIBGIT2` (strict): libgit2 alone, no workarounds; where a case needs one, or needs git,
    it raises, so the caller sees every place libgit2 can't answer;
  - `SMART` (the default): libgit2, applying workarounds and falling back to one git process
    automatically where a case needs it.

  Its name is open (`backend=Backend.SMART`?). Also open: what `LIBGIT2` does with a function
  that has no libgit2 path at all (a hook-running write): raise, or run git as documented.
- Every read's docstring says what it costs: in-process, and when it takes a git process
  (e.g. "in-process; one git process in a repository with replace refs").
- `PerformanceRecorder` stays the way to observe costs: it counts each git process and
  records each typed read, so a caller can see what a run cost, and the Plan's cost model
  can predict it.
- `rev_parse(git, *names, ...)`: every name answered with libgit2's revparse, with the
  workarounds and fallbacks the backend allows. First, from libgit2's and git's
  documentation and code, which revision syntax libgit2 answers as git does (`@{u}`,
  `@{push}`, `@{-1}`, `^{tree}`, `:path`, `:/text`, reflog dates, ambiguous names and short
  ids), and how to detect or work around the rest (replace refs, reftable, SHA-256, a
  partial clone). It replaces `resolve` and the `rev-parse` reads: `git_paths`, `git_dir`,
  `git_common_dir`, `toplevel` and `git_paths_and_head`. With the revision objects (3b), it
  takes `Rev`s, refusing a str with an operator: user input comes through `parse_revision`.
- The other reads, one by one, the same way: `for_each_ref`, `rev_list`, `config_get` and
  `config_list`, `ls_tree`, `cat_file`'s reads, `merge_base`, `reflog`, ...
- `in_progress` (one `git status`, every operation, as `operations_in_progress` now), and a
  `rebase_in_progress`, `cherry_pick_in_progress`, ... for each operation, from libgit2 with
  no process.
- Open: libgit2 caches the object database and packs, so a read after a git process writes
  must see the write (refresh or reopen).

## 2. Typed tests

**Why:** the raw runners (`Git.run`, `run_bytes`, `ok`, `succeeds`, `passthrough`, `process`,
`popen`) can't become private while the tests use them. Converting the tests also found the
typed functions callers were missing: each one a test needed became public API.

**State:** one linear stack in git stack group `typed-tests`, all drafts, none reviewed and
only the bottom one with CI so far: #106, #107, #108 (batches 1 to 3, the existing typed
functions), #105 (`snapshot_tree`, `add`), #109, #111, #112 (batches 4 to 6: `init`, `clone`,
`tag`, `remote_add`, `mv`, `update_index`, `read_tree`, `write_tree`, stash, replace,
submodule, bisect, format-patch, am, pack-refs, repack, verify-pack, `ls_files`, and options
such as `write_configs(ConfigAdd, ConfigRenameSection)`, `sequence`, `hash_object`, `restore`,
`pull`). Of the 932 raw calls the tests made, 118 remain: tests of the runners, of `FakeGit`
and `git_calls`, of error mapping (which run commands that fail on purpose), oracle calls
(where real git's own answer is what a typed function is checked against), push rejections,
and a few stragglers with typed forms.

**To finish:**
- A cleanup commit for the stragglers that have typed forms (mostly `tests/test_index.py`).
- A fresh-agent review of each PR, bottom first; fixes; CI as each reaches `main`; merges,
  with the maintainer's go, one at a time from the bottom.
- The remaining categories move in step 6.

## 3. Argument modes and the API audit

**Why:** the public API is one function per git command or subcommand, named after it; each
takes every option the library supports for that command; a command's modes are its options (an
object where a mode has options of its own, a string for its simple case, a literal where it
has none); and there are no helpers that only call a more general function (but `continue_`,
`abort` and `skip`). These rules are in `PROJECT_AGENTS.md` on branch `api-audit`, till it
merges.

**State:** branch `api-audit` (#118, on #112) has the rules and the renames
(`worktree_add`, `hook_run`, `check_ref_format`, `for_each_ref`, `reflog`, `ls_tree`,
`ls_remote`, `remote`, `mktree`, `commit_tree`, `merge_tree`, `update_ref`, `patch_id`,
`config_list`, `config_get`, `config_get_colorbool`, `rev_list`; the module
`git_client.remote` became `git_client.remotes`). Branch `api-modes` (on `api-audit`) has a
work-in-progress commit: `branch(create=, delete=, move=, set_upstream=)` with `CreateBranch`,
`DeleteBranches`, `MoveBranch` and `SetUpstream`, replacing `create_branch`,
`delete_branches`, `rename_branch` and `set_upstream`; `switch(create=, orphan=)` and
`worktree_add(create=)`, sharing `CreateBranch` (git takes the same options for `git branch`,
`git switch -c/-C` and `git worktree add -b/-B`).

**To finish:**
- `api-modes`: its README section, CHANGELOG entry and docstrings, then the rest of the modes:
  - `merge_base(*commits, is_ancestor=IsAncestor(...), independent=, fork_point=ForkPoint(...))`,
    replacing `is_ancestor`, `independent` and `fork_point` (overloads type each result);
  - `rev_list(count=True)`, replacing `count`, and dropping `any_commit` (`max_count=1`);
  - `diff_tree(diffs, output="name-status" | "numstat" | Patch(context=, binary=))`,
    replacing `changed_paths`, `line_changes` and `patches`;
  - `tag(annotate=Annotation(message, cleanup=))`, `commit(amend=Amend(no_edit=))` or a
    message source, `remote_set_head` set/delete/auto, `restore(side="ours" | "theirs")`;
  - removing `hash_blobs` and `hash_blob_at` (callers use `hash_object`) and
    `no_operation_in_progress` (callers check `operations_in_progress`).
- Reuse an option group wherever git takes the same one on several commands: `CreateBranch`
  so far; next, author and committer (`Signature`, see step 4), and a message with its
  `--cleanup` (`commit`, `tag`, `merge`).
- Split into PRs of about 800 lines at most; each with a CHANGELOG entry saying what a tool
  changes.

## 4. Removing `env=`

**Why:** an environment variable git reads is an implementation detail, not something a
caller should need to know. Each one a caller needs becomes an optional argument, named for
what it does, of the function it affects, or of `Git` and `ReadOnlyGit` for one that applies
to every command a client runs. The one exception is `hook_run(env=)`: a hook is the user's
own program and may rely on any variable, which the library can't model.

**State:** built, on branches `env-removal` (the client's settings) and `env-functions`
(stacked on it: the typed functions). `Git` and `ReadOnlyGit` take `git_dir=`, `work_tree=`,
`object_directory=`, `ceiling_directories=`, `config=`, `global_config=` and
`literal_history=` in place of `env=`; the functions that make commits take `author=` and
`committer=` (`Signature`s), and the index commands `index=` (a `TemporaryIndex`, step 5);
no typed function takes `env=` but `hook_run`. What the tools pass (see CHANGELOG):
git-stack and git-recommit only to raw runners, move-forward nothing.
The raw runners keep a command's `env`, and `Git.environment` stays public and overridable
(git-stack's `StackGit` overrides it for GIT_STACK_LOCK_HELD), till step 6. No network
argument was needed: no tool passes one (tests set GIT_SSH_COMMAND and the like in
`os.environ`), nor `system_config=` (the testing plugin sets GIT_CONFIG_NOSYSTEM itself).

**To finish:**
- Review and merge both branches.
- git-stack's `GIT_STACK_LOCK_HELD` (passed to the hooks a nested git-stack runs) moves into
  the lock file's contents: a git-stack change, agreed, before step 6 makes `environment`
  private.

## 5. Scoped objects

**Why:** some work is a session, not one command: a ref transaction (prepare, then commit or
abort), a stopped rebase, cherry-pick, revert, merge or am (continue, abort, skip), a bisect
(good, bad, skip, reset), a temporary index. An object for each holds its state, and its
methods call the general functions (`StoppedRebase.continue_()` calls `continue_`),
never building a command line themselves.

**State:** `RefTransaction` (from `ref_transaction`) and `CatFile` exist, and the stopped
operations' objects (`StoppedRebase(git)`, ...: a handle, which reads nothing as it's made),
`Bisect`, from `bisect_start`, and `TemporaryIndex`, which replaced `index_file=`.
`RefTransaction` fits the same shape (an object holding its `Git`, from a function that
starts it) and is unchanged.

**To finish:**
- Step 1's per-operation reads return them: `rebase_in_progress(git)` gives
  `StoppedRebase(git)` or None (they need a `Git`, which a `ReadOnlyGit` read can't give).

## 6. Private raw runners

**Why:** no caller passes a command line: every operation is a typed function.

**State:** every process starts in a client's private `_process` or `_popen` (FakeGit
overrides them; `git_calls`, whose `GitCall` has the directory, and `PerformanceRecorder`
see each); the runners' logic is in private functions (`git_process`, `git_run`, ...); `push`
raises `PushRejectedError` (with the `PushResult`) or the `GitError` git's message names;
in-process reads take the client's settings, not `environment()`; the tests use the private
runners only to test the runners and error mapping, and `tests/oracle.py` as the oracle; the
tests that only pinned a command line real git covers are gone. Branch `private-runners`.

**To finish:** the rename itself, a script run on `private-runners-rename` once step 3b has
landed: `Git`'s `run`, `run_bytes`, `ok`, `succeeds`, `passthrough`, `process`, `popen`,
`command` and `environment` go, the library's calls move to the private functions, and the
README, PROJECT_AGENTS.md and CHANGELOG say so.

## 7. The Plan

**Why:** a `Plan` collects typed operations as a graph of nodes, and runs them in the fewest
git processes: it batches what git can batch, hoists reads up to the nearest earlier write
that affects them, and merges pushes to one remote.

**State:** PR #74 (draft, branch `plan-prototype`, worktree `../py-git-client-plan`), with
config reads and pushes as its first nodes and `docs/plan.md`. Its last fixes (a repeat check
keeping tracking refs, pushes by URL, round selection stopping at a failure, result-API
validation) haven't been re-reviewed. The maintainer's own draft, `src/git_client/plan.py`,
is untracked in the main checkout.

**To finish:**
- Re-review #74's last fixes; rebase it on the renamed API.
- Every typed function as a node, once its name and shape are final (step 6).
- Reads through libgit2 (step 1) cost no process, which changes the cost model and what's worth
  batching.
- Designed, not built: commit points with rollback to the last one, and the cost model's
  per-system costs (see `docs/plan.md`).

## 8. Release 0.1.0 and the tools' migration

**To finish:**
- The maintainer runs `python3 dev.py release 0.1.0` (an agent never does).
- git-stack, git-recommit and move-forward re-pin and migrate, each a PR, following the
  CHANGELOG's "What a tool may need to change".
