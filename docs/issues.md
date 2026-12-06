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
- **A plan assumes nobody else writes the repository while it runs**, nor between a failure
  and its retry. A read the plan ran early then gives what was there before another process's
  write, where running in order would have seen it, and a retry skips what the first run did
  as if nothing had changed since. Fix: a
  tool holds a lock around a plan and its retry (git-stack does); the plan could check refs it
  read with a `VerifyRefs` before writing, at a process's cost.
- **A plan assumes hooks are well behaved** (`safe_hooks=True`, the default): a hook that
  commits, or writes a ref or config its node doesn't declare, can change what a read the
  plan moved before or after it gives, so its result differs from running the nodes in order.
  Fix: `Plan(git, safe_hooks=False)` for repositories whose hooks aren't known, which makes
  every node that can run one a barrier, or `no_verify` where a node takes it.
- **`ConfigList` can never batch, and wouldn't read once if it did.** It doesn't override
  `batch_key`, so it keeps `Node`'s default, `id(self)` ("each node is a group of its own"),
  and its `execute_group` loops `for node in nodes: plan.set_result(node,
  config_list(plan.git))` — a read per member, where its sibling `ConfigValue` returns `None`
  from `batch_key` and reads `config_list` once for the whole group. So three `ConfigList()`
  nodes in one plan run three `git config --list` (measured, under `Backend.GIT`), and the
  loop is dead code, since the class can only ever be handed one node. Two classes reading
  the same config, one batching and one not, reads as an oversight rather than a decision,
  and `ConfigList` is the dearer read. Fix: `batch_key` returning None and the read hoisted
  out of the loop, as `ConfigValue` has it.

  Both halves are needed, and that generalizes: a `batch_key` that doesn't depend on identity
  groups equal nodes that aren't the same instance (checked: with a shared key,
  `execute_group` is called once with all three), but the group still reads once per member
  unless `execute_group` reads once and shares the answer out. Worth knowing before keying any
  class by its arguments, which would be a cheaper approximation of roadmap.md's read-read
  dedupe. It stays sound across an intervening write for free, since groups form only within
  a round and a conflicting write puts the second read in a later one; but it suits pure reads
  alone, or a write whose duplicate leaves the state asked for (PROJECT_AGENTS.md, "Two nodes
  asking for the same thing may be done once"), never one that compounds; and keying by
  arguments reaches only what hashes, not a `Node` argument (identity), a `Map`'s `fn` or a
  `RefTransaction`'s dict.

  **Return the arguments, not a hash of them.** `groups` is a `dict[Hashable, list[Node]]`, so
  a key is matched by `__hash__` and then `__eq__`: a tuple of the arguments is compared by
  value, and two nodes group only where their arguments are really equal. A literal
  `hash((...))` would group two different reads that collide, and `execute_group` would then
  hand one node the other's answer — silently, and with nothing to debug it by. The tuple
  fails closed, the hash fails wrong.
- **A plan's estimate weighs an `ErrorBoundary` as one git start, not its body.** The
  boundary starts no git of its own (`Node.starts_process`'s default, True, says it does), and
  its body's nodes run as a plan of their own, outside the enclosing plan's estimate and its
  `plan.report()`, so a boundary around many gits looks cheap, and one around in-process reads
  dear, and the boundary may run in a thread as a git would. Fix: weigh a boundary as the sum
  of its body's groups (each a group of its own, as the body never batches), starting no
  process itself.
- **On Windows, `stop_running` waits 5 seconds for nothing, then leaves git's lock files.**
  It stops each git as an interrupt does (`client._stop`, `interrupted=True`), which on
  Windows waits the grace for git to exit on the Ctrl-C it shares the console for; but outside
  an interrupt (a tool stopping its threads' gits) nothing reached git, which is then killed
  with taskkill, its lock files (e.g. index.lock) left behind, as for a timeout. Its docstring's
  "git is asked to stop first" holds on Linux and macOS only. Fix: say whether an interrupt is
  being handled (the Plan knows), and kill at once otherwise; and say so in the docstring.
- **A plan weighs a fetch as one git where git before 2.41 takes two.** `fetch` tries
  `--porcelain` (git 2.41's) first, and an older git refuses it, so each of `Fetch`'s runs
  starts a second git, which `Fetch.group_cost` doesn't count: the plan's costs on such a git
  are low, though what it runs is right. Fix: remember, per git program, that it refuses
  `--porcelain`, and weigh (and run) one git there.
- **A plan takes only refs named HEAD to be symbolic** (HEAD, and `refs/remotes/<remote>/HEAD`
  under its remote's refs). A read of another symbolic ref doesn't declare the ref it points
  at, so it can run before a write of that ref and give the old value. Fix: a tool doesn't
  make other symbolic refs (the plan's `SymbolicRefWrite` refuses them); else a read would
  declare every ref, at the cost of hoisting nothing past a ref write.
- **A plan assumes no two remotes it fetches from have a tag of one name at different
  objects** (git keeps the first a fetch brings). Fetches keep program order today, so the
  results are still program order's; a later change that reorders fetches of different
  options would make which tag is kept depend on the reordering. Fix, before such a change:
  keep the fetches that may bring tags in program order (they conflict among themselves now:
  [plan.md](plan.md), Remotes).
- **The plan's `Fetch` returns None, not what it did** (against "writes return what they
  did"). git's report (`fetch --porcelain`) names the local refs a fetch wrote, not the
  remote each came from, so a `--multiple` fetch's report can't be split among its nodes
  without porting git's refspec matching (and the tags it follows can't be told apart at
  all); giving each node the whole report would make its result depend on batching. A fix:
  each node reads the refs its remote's configured refspecs map to (as git expands them,
  e.g. a typed read of a remote's refspecs and `for_each_ref` of their destinations) before
  and after the group, a read each side; git-stack needs none of it today.

- **`patch_id` ids change with the repository's attributes.** git reads them from the
  worktree's `.gitattributes` (uncommitted edits too, not the diffed commits') and
  `info/attributes`, which no option skips (`--attr-source`, git 2.40, replaces only the
  first), so a file marked `binary` or `-diff` there (or with a `diff.<driver>.binary` driver)
  is hashed by its blobs' ids, not its lines: the same change gets another id in a checkout
  whose attributes differ. The user's and the system's are overridden. Fix, if a tool needs
  ids that match across checkouts: a git option to come.

- **A plan's `Push` may take a branch for pushed that a push URL never got.** Where git
  rejects some branch, a node is done if every destination git reported finished its report
  and pushed the branch; but a push URL can be left out of the report altogether: one git
  can't reach (git stops there, so the URLs after it are left out too), or one whose pre-push
  hook refused it (git goes on to the next). A branch pushed to the others is then taken for
  done, and not pushed again on a retry. Knowing which URLs git tried means reading the
  remote's push URLs (`remote`'s `RemoteUrls`) before the push: the same config, read by git.

- **`repository_state` reads what libgit2 reads, which isn't always what git does.** It
  misses a cherry-pick or revert of several commits that git keeps only in its sequencer
  state, gives one state where git has several (a merge during a bisect), and reads a
  repository git refuses (e.g. with a broken `HEAD`) as NONE, where `git status` raises
  NotARepositoryError; a repository libgit2 can't open (reftable, SHA-256) raises a plain
  `GitError`, where git reads it. It reads the repository `GIT_DIR` names, but refuses
  GIT_COMMON_DIR and GIT_WORK_TREE (ValueError). The README says to use `in_progress` where that
  matters. Fix, if a tool needs it: ask libgit2 for the sequencer state too, once pygit2 offers it.

- **No read of the branches a stopped rebase's `--update-refs` will move.** git keeps them in
  `rebase-merge/update-refs`, which the library doesn't read (it reads no git-directory file),
  and no git command lists them: `git status` shows only the last todo lines done and the next
  ones, `git branch` and `for-each-ref`'s `%(worktreepath)` mark none of them, and libgit2
  opens no rebase of git's merge backend ("interactive rebase is not supported"). git refuses
  to move or delete them itself (`git branch -f` and `-d` say "used by worktree at ..."), so a
  tool (git-stack's `rebasing_in`) relies on those refusals, or records the branches it passed
  to its own `rebase(update_refs=True)`; `StoppedRebase.branch()` gives the rebased branch.
  Fix: a git command that lists them, if git adds one.

- **A config write from a linked worktree asks git where the config is.** pygit2 gives no
  common directory, so `Git.write_configs`' in-process sets and unsets take one `git rev-parse`
  per call there (none with a `GitCache` that holds the answer), and `Backend.LIBGIT2` raises
  `NeedsGitError`; a `PerformanceRecorder` sees that `rev_parse` as a read. libgit2 also checks
  the file (a key's values, the includes) before it locks it, where git checks under the lock,
  so another process's write between the two is met unlike git would meet it (a set of a key
  that has just gained a second value leaves one, where git refuses). Tools that write the
  config at once are rare, and the Plan's groups take turns. Fix: the common directory from
  pygit2, if it offers it; the race, if libgit2 checks under its lock.

- **A config write libgit2 makes to a hand-edited file can differ from git's** (the
  maintainer's choice: libgit2 writes them, with no detection, see `native.write_config`). A
  section header sharing its line with an entry (`[a] b = 1 # c`), which git never writes:
  libgit2's set or unset of any key, even an unrelated one, duplicates or keeps that entry,
  where git handles it. A value with an unterminated quote (`b = "x`): git refuses the file
  (exit 128), libgit2 writes it back repaired. A deprecated `[a.x]` header with
  `ConfigSet("a.X.b", ...)`: git appends to `[a.x]` (whose subsection it reads in lower case),
  libgit2 writes a new `[a "X"]`. Fix, if it matters: have git write such files (a detection
  and a fallback).

- **A `Map`'s typing can't follow a function that returns a node at times and another value
  at others** (but None): `Map(fn)` is typed as its value, while the plan adds the node and
  gives its result. Fix: none in Python's types; such a function returns a list (`[]` or
  `[node]`) or ends with a `Value` (see `docs/plan.md`, Maps that add nodes).

- **`PatchId`'s description shows its spec's `repr`** (`PatchId CommitPatches(revisions=
  Revisions(include=('b',), ...))`), long in `str(plan)`. Fix: describe a `CommitPatches` as its
  walk's revisions (`b ^main`), a `DiffPatch` as its diff.

- **libgit2's walks and ancestry ignore grafts where a commit-graph exists.** libgit2 reads a
  commit's parents from the commit-graph file first (commit_list.c's git_commit_list_parse),
  which knows no grafts (`info/grafts`), and applies grafts only to a commit it parses; git
  stops reading the commit-graph where there are grafts. So in a repository with both,
  `merge_base`'s in-process modes and the in-process walks (`native.walk`) may answer from the
  history without the grafts, where git answers with them. Grafts are deprecated, and git
  writes no commit-graph while they're there, so it takes one written before them. Fix: send a
  repository with grafts to git, once the library can tell without reading its git directory
  (pygit2 doesn't say).
- **Many public signatures can't be evaluated at runtime.** Names used only in annotations
  (`Plan`, `PushResult`, `os`, ...) are imported under `TYPE_CHECKING`, the library's way
  around circular imports, so `inspect.signature`, `typing.get_type_hints` and tools built on
  them raise NameError for about 140 public callables (e.g. `PushRejectedError.__init__`,
  `WorktreeAdd.__init__`, every node's `reads`); type checkers and the library itself are
  unaffected. Fix, if a tool introspects the API: import what annotations name at runtime where
  no cycle forbids it, and a test that every public signature evaluates.
