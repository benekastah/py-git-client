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
  afterwards (in-process, from libgit2), never git's printed text, so its type is the same
  under any backend: `commit` the new commit's id; `merge` and `pull` a `MergeResult(head,
  kind)`, `kind` an enum (up to date, fast-forward, merge); `cherry_pick`, `revert` and `am`
  the new commits' ids; `rebase` always a `RebaseResult(head, moved_refs=...)`, whether or not
  `update_refs` moved any; `reset`, `switch` and `restore` the new HEAD where useful, else
  None; `bisect_*` a `BisectStep` (maintainer, confirmed each). Text stays only where it is the
  answer (`stripspace`, `format_patch`, `hook_run`'s hook output). Failures keep git's message
  in the error.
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
(`Stopped*`, `Bisect`, `TemporaryIndex`) and private raw runners. The reads left on git are in
`roadmap.md`.

| Step | Work | Blocked by | Blocks |
|---|---|---|---|
| 3c | [Typed results](#3c-typed-results): built, one review round fixed | nothing | 9 |
| 9 | [Whole-code review](#9-whole-code-review) | 3c | 10 |
| 10 | [Tests on Windows and git 2.36](#10-tests-on-windows-and-git-236) | nothing | 8 |
| 7 | [The Plan](#7-the-plan) | nothing | nothing |
| 8 | [Release 0.1.0](#8-release-010-and-the-tools-migration) | 3c, 9, 10 | nothing |

The Plan (7) can go before or after the release: its nodes wrap the typed functions.

**How this effort works (the maintainer's choices, 2026-11-29):** no PRs for now. Each step is
built by Opus agents on local branches (one worktree each), reviewed by fresh Sonnet agents
until a review finds no bug or should-fix, the full suite run locally (`python3 dev.py tests`,
and `python3 dev.py static`) on the branch rebased onto origin/main, then pushed straight to
`main` as one squashed commit per branch (title, then a list of the branch's commits). CI
failures on other systems wait for step 10's one PR. The maintainer authorized force pushes
with leases and merging; the release (`python3 dev.py release 0.1.0`) is theirs to run.

## 3c. Typed results

**State:** built on two branches, pushed to origin (not `main`): `typed-results` (fb4c2a3:
`MergeTreeResult` rename, `FakeGit.respond(once=True)`, the writes' results, and fixes for the
first review: annotated tags peeled, a rebasing pull that drops every local commit is
`REBASE`, `rebase`'s branch snapshot in-process) and `typed-results-stopped` (759d636, on it:
the `Stopped*` methods pass `author`/`committer`; `rebase_in_progress(git: C) ->
StoppedRebase[C] | None` and the others, generic over the client, a `ReadOnlyGit` included,
whose writing methods need a `Git` (`TypeError` otherwise); `bisect_in_progress` gives a
`Bisect[C]`). The full suite passes at each tip (1863 and 1876). The maintainer accepted
`MergeTreeResult` and `MergeKind.REBASE`.

**To finish:**
- A fresh review of the fix commits fb4c2a3 and 759d636; fix and review again until clean.
- Rebase both onto origin/main, run the full suite, push to `main` as two commits.

## 9. Whole-code review

As AGENTS.md says, after a run of merges: several fresh agents review the whole code at one
commit of `main`, each one part (each module, the tests, the tooling and CI, the docs against
the code), reporting to the lead agent, which fixes what it should and records the rest in
`issues.md`. Known small items to include: `parse_revisions("^@^@")` parses where git refuses
it; `native.operation_state` checks for the `sequencer` directory itself (against "never read
the git directory", recorded in `issues.md`); each in-process `CatFile` request lists every ref
(about 8 ms with 20,000 refs).

## 10. Tests on Windows and git 2.36

`main`'s CI fails on Windows (5 tests) and on the oldest-git job (git 2.36, 2 tests); Linux,
macOS, static and coverage pass. One PR fixes them (the maintainer's choice). Failing on
579b367:
- Windows: `test_ls_files_lists_the_index` (a file name with a newline, which Windows can't
  make: skip it there), `test_a_checkout_reached_through_a_symbolic_link` (a path compared
  through a link), `test_grafts_are_read_as_git_reads_them` (libgit2 refuses the grafts file:
  "invalid parent OID", likely CRLF line endings in the file the test writes), and a
  `UnicodeDecodeError` in `os.environ` decoding (a non-UTF-8 value set by a test).
- git 2.36: `test_symbolic_full_name_of_more_than_a_ref_is_gits[name0]` (`rev-parse
  --symbolic-full-name main@{upstream}` fails on 2.36), and one in
  `tests/test_libgit2_reads.py:243` (likely `test_where_git_reads_the_system_config_is_asked_once_per_git`:
  the pre-2.42 path of the system-config probe), plus `test_tree_entries_*` on one of the two.
Read the CI log (`gh run view --log-failed`) for the exact list before fixing.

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
- Every typed function as a node.
- Reads through libgit2 cost no process, which changes the cost model and what's worth
  batching.
- Designed, not built: commit points with rollback to the last one, and the cost model's
  per-system costs (see `docs/plan.md`).

## 8. Release 0.1.0 and the tools' migration

**To finish:**
- The maintainer runs `python3 dev.py release 0.1.0` (an agent never does).
- git-stack, git-recommit and move-forward re-pin and migrate, each a PR, following the
  CHANGELOG's "What a tool may need to change".
