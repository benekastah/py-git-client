# Issues

What's wrong with what's built: bugs, and gaps against the rules in `AGENTS.md` and
`PROJECT_AGENTS.md`, most severe first. New work is in [roadmap.md](roadmap.md). When a change
fixes one, remove it in the same change; when a change leaves something wrong, add it.

- **`status` through a `ReadOnlyGit` can run a program the repository names.** git runs a
  file's `filter.<driver>.clean` (the driver its `.gitattributes` names, the program the
  config does) to compare a file whose stat information changed, so the status of an
  untrusted repository can start a program, though `--no-optional-locks` keeps it from
  writing the index. No option turns filters off in `status`, and turning off each driver
  (`-c filter.<name>.clean=`) would mean listing the attributes in Python; reading the
  attributes from an empty tree (`--attr-source`, git 2.40) would change what status reports
  for a file a filter or eol conversion changes. Fix, if a tool reads untrusted
  repositories: an option for that, refusing such repositories, or a git option to come.

- **`patch_id` ids change with the attributes git reads.** git reads them from the worktree's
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
  GIT_COMMON_DIR and GIT_WORK_TREE (ValueError). The README says to use `in_progress` where that
  matters. Fix, if a tool needs it: ask libgit2 for the sequencer state too, once pygit2 offers it.
- **Each in-process CatFile request lists every ref.** The check for replace refs (which can
  be named in any hex case, and met beyond the requested object) lists all refs, as pygit2
  has no glob: about 8ms a request with 20,000 packed refs, against 0.1ms from `git cat-file`.
  `rev_parse` and the other reads do it once per call. Fix: a CatFile could check once until
  its process starts or it's closed, as its process reads replace refs once.
- **`*_in_progress` reads the git directory itself.** `native.operation_state` checks whether
  a `sequencer` directory exists, against the rule that the library never reads files in a
  git directory. Fix: ask libgit2 for the sequencer state, once pygit2 offers it, or leave
  those cases to git.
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
- **A tool started with SIGINT ignored stops git only by killing it.** git inherits the
  ignored SIGINT (e.g. from a tool started with `&` in a script, or under `nohup`-like
  wrappers), so a timeout, an interrupt or `stop_running` asks it to stop in vain, waits the
  whole 5 seconds, and kills it, with no chance to remove its lock files. The tests take
  SIGINT back for the gits they start (`tests/test_timeouts.py`'s `gits_take_sigint`). Fix, if
  a tool needs it: say in the README that such a tool should take SIGINT back
  (`signal.signal(signal.SIGINT, signal.default_int_handler)`), or reset it for git without a
  `preexec_fn`, which would cost `posix_spawn`.
