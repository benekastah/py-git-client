# Issues

What's wrong with what's built: bugs, and gaps against the rules in `AGENTS.md` and
`PROJECT_AGENTS.md`, most severe first. New work is in [roadmap.md](roadmap.md). When a change
fixes one, remove it in the same change; when a change leaves something wrong, add it.

- **A reader's `status` can still run a program a submodule's config names.** A
  `ReadOnlyGit`'s `status` turns off each filter driver the repository's config defines (`-c
  filter.<name>.clean=` and `.process=`), but git's status of a submodule (unless
  `ignore_submodules` is "dirty" or "all") runs in the submodule, whose own config can define
  other drivers. Fix, if a tool reads untrusted repositories with submodules: read each
  submodule's config too (one more read each), or a git option to come that turns filters off.
- **`ls_remote` through a `ReadOnlyGit` can run a program the repository's config names.**
  Reaching a remote, git runs `core.sshCommand`, `remote.<name>.uploadpack` (for a local or
  ssh remote), a credential helper or a `remote-<scheme>` helper, from any config the
  repository's included. Fix, if a tool reads untrusted repositories: take URLs, not remote
  names, and override those keys, or refuse a repository whose config sets them.

- **`patch_id` ids change with the repository's attributes.** git reads them from the
  worktree's `.gitattributes` (uncommitted edits too, not the diffed commits') and
  `info/attributes`, which no option skips (`--attr-source`, git 2.40, replaces only the
  first), so a file marked `binary` or `-diff` there (or with a `diff.<driver>.binary` driver)
  is hashed by its blobs' ids, not its lines: the same change gets another id in a checkout
  whose attributes differ. The user's and the system's are overridden. Fix, if a tool needs
  ids that match across checkouts: a git option to come.

- **A plan's `Push` may take a branch for pushed that a push URL never got.** Where git
  rejects some branch, a node is done if every destination git reported finished its report
  and pushed the branch; but git stops at a push URL it can't reach, so the URLs after it
  aren't in the report at all, and a branch pushed to the ones before is taken for done, and
  not pushed again on a retry. Knowing which URLs git would have tried means reading the
  remote's push URLs (`remote`'s `RemoteUrls`) before the push: the same config, read by git.

- **`repository_state` reads what libgit2 reads, which isn't always what git does.** It
  misses a cherry-pick or revert of several commits that git keeps only in its sequencer
  state, gives one state where git has several (a merge during a bisect), and reads a
  repository git refuses (e.g. with a broken `HEAD`) as NONE, where `git status` raises
  NotARepositoryError; a repository libgit2 can't open (reftable, SHA-256) raises a plain
  `GitError`, where git reads it. It reads the repository `GIT_DIR` names, but refuses
  GIT_COMMON_DIR and GIT_WORK_TREE (ValueError). The README says to use `in_progress` where that
  matters. Fix, if a tool needs it: ask libgit2 for the sequencer state too, once pygit2 offers it.
