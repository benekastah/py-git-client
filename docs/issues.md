# Issues

What's wrong with what's built: bugs, and gaps against the rules in `AGENTS.md` and
`PROJECT_AGENTS.md`, most severe first. New work is in [roadmap.md](roadmap.md). When a change
fixes one, remove it in the same change; when a change leaves something wrong, add it.

- **`patch_ids` ids change with the attributes git reads.** git reads them from the worktree's
  `.gitattributes` (uncommitted edits too, not the diffed commits'), `info/attributes` and
  `core.attributesFile`, so a file marked `binary` or `-diff` there (or with a
  `diff.<driver>.binary` driver) is hashed by its blobs' ids, not its lines: the same change
  gets another id than under git's defaults, and another in another checkout. The ones from
  outside the repository could be overridden (e.g. `-c core.attributesFile=`), if a tool needs
  ids that match across users.
- **`repository_state` reads what libgit2 reads, which isn't always what git does.** It
  misses a cherry-pick or revert of several commits that git keeps only in its sequencer
  state, gives one state where git has several (a merge during a bisect), and reads a
  repository git refuses (e.g. with a broken `HEAD`) as NONE, where `git status` raises
  NotARepositoryError; a repository libgit2 can't open (reftable, SHA-256) raises a plain
  `GitError`, where git reads it. It reads the repository `GIT_DIR` names, but refuses
  GIT_COMMON_DIR and GIT_WORK_TREE (ValueError). The README says to use `operations_in_progress` where that matters. Fix, if a tool needs it:
  ask libgit2 for the sequencer state too, once pygit2 offers it.
- **`RepoTemplates.build` reuses a template of the same name silently.** Two test modules
  that each build a template `name` with a different `make` share whichever ran first in that
  worker, so a test fails only under some orders (it happened with two "submodule"s). Fix:
  remember each name's `make` and raise when another asks for the name.
- **`dev.py coverage` warns that a data file "isn't a coverage data file".** With
  `patch = ["subprocess"]`, each Python process the tests start is measured, and the tests in
  `tests/test_timeouts.py` kill some (the tools and hooks under a timeout or a signal) before
  they write their data, leaving an empty `.coverage.*` file. `coverage combine` skips it, so
  the report and the check are right, but the warning is noise in the output and CI's log.
- **The testing plugin lists git's environment variables itself.** `GIT_ENVIRONMENT_VARIABLES`
  hard-codes the variables `git rev-parse --local-env-vars` lists (among others it must
  clear), so one a later git adds isn't cleared, and leaks from a hook into the tests. Fix:
  clear what that command prints, and list only the rest (identity, editor, askpass, ...).
- **The testing plugin finds repositories by their layout.** `_repositories` decides in
  Python that a directory is one (a `.git` directory, or `HEAD`, `config` and `objects` for a
  bare one), which `PROJECT_AGENTS.md` says not to do (git decides). Fix: keep the walk (git
  can't list repositories), but ask git of each candidate directory (`rev-parse --git-dir`)
  rather than guess from its files.
- **Some tests assert the exact command line a function runs.** The tests that run real git
  (`git_run(` as setup, and as the oracle that reads the result back) test git's behavior and
  are fine. But `FakeGit` tests and `git_calls` assertions that compare a whole argv (e.g.
  `["add", "--update"]`) pin how the library calls git, not what git does, and fail on a
  harmless change of flags. Counting processes (the batching rule) and checking which
  command ran are worth keeping. Fix: audit those assertions, keep the process counts and
  the ones a real-git test can't cover, and drop or loosen the rest, as its own change.
