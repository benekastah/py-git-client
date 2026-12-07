# py-git-client's own rules

What's true of py-git-client alone. `AGENTS.md` has the rules it shares with every project
made from python-template; where the two disagree, this file wins. Keep this file current when
the shape of the code or a rule here changes.

## Shape of the code

- `src/git_client/client.py`: `ReadOnlyGit`, which the library's reads take (commands it
  fixes), `Git`, which extends it and which its writes take, and `find_git`; `Backend`, what answers
  a client's reads (and config writes), and `libgit2_read`, where every in-process read and
  config write applies it (libgit2's
  answer, `GIT_NEEDED` for git's, or `NeedsGitError`); `start_process` and
  `start_popen`, where every git process starts, through a client's private `_process` and
  `_popen`; `check_sequence`, which refuses an iterable that isn't a sequence where the
  library reads a parameter twice; `read_process`, `read_popen` and `read_output`, which the reads run through, and
  the private runners the writes run through (`git_process`, `git_popen`, `git_run`,
  `git_run_bytes`, `git_ok`, `git_succeeds`, `git_passthrough`); `write_config_changes`,
  `Git.write_configs`' work a change at a time (the Plan's `WriteConfig` reads how far a
  failure got); and
  `GitCache`, the opt-in repository metadata store shared across clients. A client's settings
  for every command (`git_dir`, `work_tree`, `config`, `literal_history`, ...) reach git as
  the variables it reads (`client_variables`, and `environment_for`, which builds each
  command's environment; `added_environment` for native.py's reads). When a cache is
  attached, `rev-parse` can gather uncached metadata alongside the requested values
  (`where_questions`, `read_where`, `ask_where`).
- `src/git_client/errors.py`: `GitError`, and the subclass each failure git describes raises
  (and `DetachedHeadError`, the library's own finding);
  `NoAnswerError` (a timeout, or not started), which isn't a `GitError`.
- `src/git_client/current.py`: what a `CurrentBranch()` needs before git runs: `head_branch`,
  the branch HEAD points at (libgit2's `native.head_target`, or one `git symbolic-ref`), and
  `check_on_branch`, which every typed function that takes a revision calls, raising
  `DetachedHeadError` where one holds a `CurrentBranch()` and HEAD is on no branch.
- `src/git_client/native.py`: the libgit2 reads: `open_repository`, which opens a client's
  repository afresh for each call (so a read sees what git wrote before it) and raises
  `Unanswerable` for each case it detects libgit2 would read unlike git (documented there);
  `read_local_objects`, objects named by full SHA-1 ids; `rev_parse_names`,
  `symbolic_full_names`, `git_dir`, `git_common_dir` and `show_toplevel` (`rev_parse`'s, the
  syntax libgit2 reads as git does documented at `_REVISION`); `object_format`
  (`object_id_length()`'s); `read_object_info` (CatFile's
  names), `ls_tree` and `config_list`; `merge_base`, `is_ancestor` and `independent`
  (`merge_base`'s); `walk`, a revision walk's commits in git's order (the forms libgit2 walks
  as git does documented there); `branch_heads` (porcelain's `rebase`, as `for_each_ref` gives them);
  `operation_state`; and `read_repository_state`
  (`repository_state`'s); and the one libgit2 write, `write_config` (`Git.write_configs`'
  sets and unsets of the repository's own config, the differences from git's documented
  there).
- `src/git_client/plan/retrying.py`: what a `Retry` does — `RetryPolicy` (the errors, the
  attempts and the wait as one object), and `linear_backoff` and `exponential_backoff`, which
  build a wait. The library ships no policy and no node declares one, for the reason in that
  module's docstring.
- `src/git_client/plan/github.py`: the plugin pilot, reads and writes. One internal node
  class batches pull-request and default-branch selections through a caller-supplied
  GraphQL transport; `CreatePullRequest` and `UpdatePullRequest` are the writes, each
  class's batched through the same transport with an alias each (GraphQL runs a document's
  mutations one after another, so each node's write is made as running it alone would be; a
  failure leaves the aliases GitHub answered done and sends no chunk after it), each giving
  back the pull request GitHub left (a write returns the state it reached, as the Git writes
  do). Resource overlap uses host and
  repository identity, while batch compatibility uses the configured client instance. The
  write nodes are the library's own because a write subclasses `Effect`, which
  `git_client.plan` doesn't export; `docs/plugin-plan-nodes.md` has the contract.
  `CreatePullRequest`, `UpdatePullRequest` and `ClosePullRequest` are the pull-request
  writes, and `GitHubQueries.select` reads a caller's own GraphQL selection in the round's
  request (one field, no variables of the caller's, and a selection GitHub refuses fails the
  request's other reads too).
  GitHub's stacks of pull requests take a second transport (`GitHubQueries.rest`, answering an
  HTTP status and the decoded JSON, since a 404 is an answer there): `pull_request_stack`
  reads one, and `CreateStack`, `AddToStack` and `Unstack` write them, none batched.
- `src/git_client/performance.py`: opt-in timing for typed reads, Git process lifetimes,
  and active CatFile work. Detailed recordings include Plan phases, Map callbacks and native
  attempts. The monotonic clock and thread IDs let callers combine inclusive intervals.
- `src/git_client/cat_file.py`: `CatFile`, the long-lived `git cat-file --batch-command`.
- `src/git_client/batch.py`: the reads and writes that answer many questions, or make many
  changes, in one git process: `config_list`, `config_get` (finding keys as git does, through
  `config_key`, git's documented rule for a key's case) and `config_get_colorbool`;
  `for_each_ref` (`Ref`, `Track`); `rev_parse` in each of its modes; `patch_id`;
  `merge_file`; and `update_ref` (`RefUpdate`). `config_list`, `config_get` and `rev_parse`
  answer through libgit2 where it reads as git does; the rest always run git. Two take more
  than one process: `rev_parse`'s names take one more `git cat-file --batch-check` after each
  name cat-file exits on (and `symbolic_full_name` one `git rev-parse` per name), and
  `patch_id` takes one `git patch-id` for all its specs. It shares generation and hashing
  of distinct diffs from `git diff-tree -p --stdin`, including the whole patches of commits
  selected by compatible path-filtered Git walks (`shared_patch_walks`). Other Git walks
  use `git log -p`. A CatFile resolves explicit diffs' names.
- `src/git_client/revisions.py`: the revision objects (`Rev`: a str name, or `CurrentBranch`,
  `Head`, `Parent`, `Ancestor`, `Peel`, `TreePath`, `IndexPath`, `Upstream`, `Push`, `Reflog`,
  `PreviousBranch`; and `AllParents`, `SymmetricDifference` and `MergeBase` for walks and
  diffs), `Name`, a str name with the operators as methods (on the objects too), and
  `revision_arg`, which writes one as git's syntax (`walk_arg` a walk's item, ranges too), and
  `many`, which takes a parameter's one revision or several as a tuple; and
  `uses_current_branch` and `held`, which find a `CurrentBranch()` in what a function's given.
- `src/git_client/revision_syntax.py`: `parse_revision` and `parse_revisions`, which read
  git's revision syntax (e.g. a user's) into those objects, and a `Revisions`.
- `src/git_client/history.py`: `rev_list`, a `git rev-list` for the commits a `Revisions`
  describes, parsed into `Commit`s (or counted, `count=True`, in-process where libgit2 walks
  as git does: `walk_in_process`, which `diff_tree`'s and `patch_id`'s walks take too); and
  `reflog`, one `git log
  --walk-reflogs` for many refs' reflogs, parsed into `ReflogEntry`s; and `format_patch`, one
  `git format-patch --stdout --root` for a `Revisions`' commits.
  `read_walk_output` uses the client's OS argument budget to move line-safe path filters
  to stdin. An argument-size launch failure is a typed error, and a walk retries once
  when it can move paths off the command line.
- `src/git_client/ancestry.py`: `merge_base`, libgit2's where it answers as git does (see
  `native.merge_base`) or one `git merge-base`, in its modes too
  (`is_ancestor=IsAncestor(...)`, `independent=True`, `fork_point=ForkPoint(...)`).
- `src/git_client/diffs.py`: `diff_tree`, one `git diff-tree --stdin` for many diffs (raw,
  numstat or a `Patch`), after a CatFile resolves their names (and libgit2, or one `git
  rev-parse`, their `MergeBase`s' merge bases), or a `git rev-list` lists a walk's commits;
  and `ls_tree`, libgit2's (`native.ls_tree`)
  or a `git ls-tree -z`. `PATCH_CONFIG`, `diff_tree_lines` and `diff_tree_texts` (and
  `_Output`'s splitting at headers) are `patch_id`'s too, and `OWN_ATTRIBUTES_CONFIG` its own:
  a change to them changes patch ids.
- `src/git_client/blame.py`: `blame`, one `git blame --porcelain` per file, and its parser.
- `src/git_client/merging.py`: `merge_tree`, a CatFile for the names, then many `git
  merge-tree --write-tree` in one process.
- `src/git_client/pushing.py`: `push`, many `PushUpdate`s in one `git push`, and what git
  reported at each destination (`PushResult`, parsed from `--porcelain`).
- `src/git_client/worktree.py`: `status`, a worktree's (`git status --porcelain=v2 -z`),
  and `worktree_list`, the repository's (`git worktree list --porcelain -z`); what a worktree is
  in the middle of: `repository_state`, libgit2's `RepositoryState` (in-process, through
  `native.read_repository_state`); `rebase_in_progress` and the other `*_in_progress`, git's
  answer from libgit2's state where it can tell (`_LIBGIT2_ORDER`, through
  `native.operation_state`), as the operation's object (`stopped.py`'s, or a `Bisect`),
  generic over the client it holds, or None; and `in_progress`, from `git status`'s
  headlines; `worktree_add`, `worktree_remove`,
  `worktree_prune` and `worktree_lock`, `git worktree`'s writes.
- `src/git_client/hooks.py`: `hook_run` (`git hook run`) and `stripspace` (`git stripspace`).
- `src/git_client/remotes.py`: `fetch`, and what it did to each ref; `ls_remote` and
  `remote`; `remote_add` and `remote_set_head`.
- `src/git_client/repository.py`: `init` and `clone`, one git each.
- `src/git_client/tags.py`: `tag`, one `git tag` each, its `annotate` a str or porcelain's
  `Message`.
- `src/git_client/objects.py`: `mktree` (one `git mktree --batch` for many trees) and
  `commit_tree` (`git commit-tree`, one process each); `replace`, and `replace_delete` (one
  `git replace -d` for many); and `hash_object` (`git hash-object`).
- `src/git_client/stash.py`: `stash_push`, `stash_pop` and `stash_create`, a `git stash`
  subcommand each.
- `src/git_client/maintenance.py`: `pack_refs`, `repack`, and `verify_pack` (one `git
  verify-pack -v` for many packs, parsed into `PackedObject`s).
- `src/git_client/submodule.py`: `submodule_add`.
- `src/git_client/index.py`: `snapshot_tree` (the working tree as a tree, in a temporary copy
  of the real index: the one place the library copies a file in a git directory); `add`
  (`git add`, many paths in one process, `--update`, `--all` or `--intent-to-add`), `mv`
  (`git mv`) and `update_index` (`--index-info`), each one process for many; `apply` (`git
  apply`, from the top, to the worktree or `--cached`); and `read_tree`, `write_tree` and
  `ls_files`; `TemporaryIndex`, an index other than the repository's (a path, or a temporary
  file its `with` block makes), which `add`, `update_index`, `apply`, `read_tree` and
  `write_tree` take as `index=`, and whose methods call them.
- `src/git_client/branches.py`: `branch`, one `git branch` in the mode it's given (`create`,
  `delete`, `move` or `set_upstream`: a name, or a `CreateBranch` (`new_branch` makes one of
  a name), `DeleteBranches`, `MoveBranch` or `SetUpstream`; `switch` and `worktree_add` take
  `CreateBranch` too),
  `symbolic_ref` (`git symbolic-ref`, which reads one too, given no target), and
  `check_ref_format`, a `git check-ref-format --branch`.
- `src/git_client/transaction.py`: `ref_transaction`, a `RefTransaction` over one long-lived
  `git update-ref --stdin` (reading its replies with `cat_file.Output`).
- `src/git_client/porcelain.py`: the porcelain writes (`switch`, `reset`, `merge`,
  `cherry_pick`, `revert`, `rebase`, `commit`, `restore`, `pull`, `am`), one
  git each; `Message`, a message and its cleanup, which `commit`, `merge` and `tags.tag` take,
  and `Amend`, `commit`'s `amend`; and `sequence`, which goes on with, aborts or skips a
  stopped operation through its function's `action=` (`continue_`, `abort` and `skip` call it),
  their output captured (read only for errors) or the tool's (`inherit_output`). Each returns
  what it did, read from the repository with the library's reads (in-process where libgit2
  answers) before and after git runs, never from git's output: the new HEAD (`commit`,
  `reset`, `switch`), the commits made (`cherry_pick`, `revert`, `am`), a `MergeResult`
  (`merge`, `pull`: HEAD and a `MergeKind`) or a `RebaseResult` (HEAD and the branches
  `update_refs` moved, against the branches before, `native.branch_heads`');
  `_sequence_editor.py`, the script `rebase(stop_at=)` gives git as its sequence editor, which
  marks those commits "edit" in the todo list.
- `src/git_client/bisect.py`: `bisect_start`, which returns a `Bisect` (holding its `Git`,
  its methods calling the others), and `bisect_good`, `bisect_bad`, `bisect_skip` and
  `bisect_reset`, a `git bisect` each, each step parsed into a `BisectStep` from what git
  prints for people (it has no machine-readable form).
- `src/git_client/stopped.py`: a stopped operation as an object holding its client
  (`StoppedRebase`, `StoppedCherryPick`, `StoppedRevert`, `StoppedMerge`, `StoppedAm`), generic
  over it, whose methods call porcelain's `continue_`, `abort` and `skip`, returning what those
  do: only one holding a `Git` writes (its methods take such a `self`, and `client.writer`
  raises TypeError otherwise); making
  one reads nothing, and `StoppedRebase.branch()` reads what `git branch` says of HEAD.
- `src/git_client/config_file.py`: the changes `Git.write_configs` makes
  (`ConfigSet`, `ConfigUnset`, `ConfigAdd`, `ConfigRenameSection`), and what each did
  (`ConfigResult`).
- `src/git_client/plan/`: the `Plan` (`running`), which handles optional checkout restoration,
  failure callbacks, and the nodes that hold a body of their own (`_Wrapping`, the library's
  private base: `ErrorBoundary`, which contains its body's failure, and `Retry`, which runs
  the body again for the errors the caller names; neither inherits the other). It binds Git clients to nodes, probes and expansions
  through `WithGit`, hoists reads and batches each round's nodes of one client, class and batch
  key into one `execute_group`. That method calls the library's typed functions. In a
  dry run (`execute(dry_run=True)`), only its pure nodes (`Node.pure`) and the writes' own
  dry runs (`Node.dry_runs`: `Fetch`'s), by the same scheduler, the reads after the writes
  it doesn't make answering as if they had run where those say exactly what they'd do
  (`would_be`: `Node.would_be`, `Node.as_if`); what every
  node has, `Map` (whose function may add nodes: `Plan.expand`), `Value` and `Effect`
  (`nodes`); the resources nodes declare (`resources`);
  what a node weighs, by system and by the client's backend (`cost`); `ReadHead`, what
  `CurrentBranch()` and `Head()` are in a plan, a read of HEAD that `lift` makes where one is
  given (`head`); and the git-backed
  nodes, each module a typed function's family: config reads and writes (`config`), pushes
  and their probe of the remotes' tracking refs (`pushing`), reads of refs and what names them
  (`refs`: `rev_parse`, `for_each_ref`, `check_ref_format`, `git var`), history reads
  (`history`: ancestry, walks, reflogs, patch ids) and tree and object reads (`trees`:
  merges, diffs, `ls_tree`, CatFile reads), patches replayed in a temporary index (`index`:
  `ApplyPatches` and `CompareReplayedTrees`, each a `with TemporaryIndex` block that
  declares a read. Comparisons share patch reads at each step and stop at the first unequal
  tree; see docs/plan.md,
  Replaying patches), and the
  porcelain and worktree writes and the
  reads of a worktree (`porcelain`: nodes use their scoped client; an operation git stops
  fails its node with `OperationStopped`), ref
  and branch writes and ref checks (`ref_writes`: `update_ref`, `branch`'s modes,
  `symbolic_ref`'s write, `VerifyRefs` and `RefTransaction` over `ref_transaction`), and remotes
  (`remotes`: fetches, `ls_remote`, `remote`). One scheduler chooses a run's rounds, groups
  and threads (`Plan._round` and `_runs`), for `execute` and, given a simulation, for what
  the plan predicts (`_predict`: `optimized_cost`'s estimate, and `str(plan)`'s schedule
  before it runs; after, `str(plan)` shows the rounds `execute` recorded); each node says
  what it does in git's terms (`Node.describe`, `str(node)`; a group, `describe_group`).
  Public as `git_client.plan`, whose `__all__`
  is its API: `Plan`, its errors and state, and the nodes, each named after its typed function
  (ten as names of `git_client` that mean something else: `ConfigValue`, `Push`, `Reflog`,
  `IsAncestor`, `ForkPoint`, `Merge`, `Commit`, `Status`, `InProgress`, `RepositoryState`).
  `git_client` exports `Plan`, its errors and `PlanState` and `CostReport`, imported on first
  use (its `__getattr__`), so `import git_client` doesn't pay for the plan's modules. Node
  classes outside the library aren't supported yet: a node class's hooks, the `Plan` methods
  they call, the base classes and the resources are the library's own (said in `Node`'s and
  `Plan`'s docstrings), free to change. `docs/plan.md` has its design and rules.
- `src/git_client/testing.py`: a pytest plugin for projects that use the library: the tests'
  git config and isolation, the real git, repository templates, fixtures (`git_calls`,
  `fresh_find_git`, `outside_any_repository`), and `FakeGit`. It may import pytest; nothing
  else in `src/` may.
- `src/git_client/__init__.py`: the public API; anything not exported there (or in `testing`)
  is private.
- `tests/`: the tests, against real repositories, through the `git_client.testing` plugin (see
  `tests/conftest.py`).
- `dev_project.py`: this project's commands for `dev.py`: `release` (see the README).

## Rules for this project

- **`docs/in_progress.md` is the plan for the work in flight**: what each piece is for, its
  state, what blocks what, and the order to finish it in. A PR that finishes a step, or a
  decision that changes the plan, updates it in the same change.
- **Keep runtime dependencies few and justified.** The maintainer isn't worried about them,
  but each needs a reason and the maintainer's go-ahead before it's added. Today one is
  required: `pygit2` (libgit2, from wheels), for the reads libgit2 answers in-process (see
  `Backend`, and `repository_state`). It's imported where it's
  used, not at import time, which it would make about 65% slower; but nothing copes with it
  missing. The `pygit2` extra is empty, kept so `py-git-client[pygit2]` still installs.
- **pygit2 where it can; git where libgit2 would answer differently.** Use pygit2 (libgit2)
  wherever possible: it answers in-process, with no git process. Where its behavior differs
  from git's, detect whether the case at hand uses the difference (e.g. a repository with
  replace refs, reftable or SHA-256, a partial clone), and send it to pygit2 if not and to
  one git process if so. Where a difference is insignificant, or has a workaround, consider
  pygit2 anyway: a workaround costs at most one git process, ideally none. Whether libgit2
  behaves as git does is decided from their documentation, and their code where that's not
  enough, not by testing libgit2 ourselves; each difference the library works around, and
  how it's detected, is documented in the code, and the detection tested. Reads always go to
  libgit2, so their cost is predictable; each read's docstring says what it costs (in-process,
  and when it takes a git process). A client's backend chooses: git alone, libgit2 alone
  (strict: it raises where a case needs a workaround or git), or libgit2 with workarounds and
  fallbacks applied automatically (the default): `Backend.GIT`, `Backend.LIBGIT2` and
  `Backend.SMART`, through `libgit2_read` (config writes too). A read with no libgit2 path yet runs git under every
  backend, and says so. `FakeGit` uses `Backend.GIT`, as it can't fake in-process reads.
  `repository_state` is libgit2's own answer by the maintainer's choice, beside
  `in_progress`, git's. Some differences can't be detected without
  reimplementing git, so those stay git processes: the network (push, fetch), hooks (libgit2
  runs none, hooks are never skipped, and finding out in Python whether one is installed
  would itself reimplement git), signing, filters, merge strategy (libgit2's merge isn't
  merge-ort), and what depends on git config semantics (`--fork-point`, `status`). So a
  write that can trigger a hook (`update-ref`'s reference-transaction hook, commit, merge,
  rebase, cherry-pick, checkout, reset, worktree commands) is a git process; but where hooks
  are the only difference and the caller skips them (`no_verify=True`), it's pygit2. Config
  writes run no hook: a set or unset of the repository's own config is pygit2's (by the
  maintainer's decision, 2026-11-30: `native.write_config`, through `libgit2_read`), but a
  key with several values, an include in the file, keys and values the two take or write
  differently, the file's permissions or a symbolic link, a held lock and an environment
  libgit2 can't be given, which are git's (documented there, each detection tested); adds,
  section renames and other files or scopes stay git processes (libgit2's `set_multivar`
  writes a value unescaped, and its section rename reads every level).
- **A git client only: never reimplement git.** The library starts git (or asks libgit2
  where it's equivalent, above) and parses the answer. It never decides in Python what git
  decides: no walking objects, refs or worktrees, no reading or editing files in a git
  directory, no parsing git config, no ported algorithms or rules (merge-base, config
  syntax, ref names, ...). Using libgit2 where it's equivalent isn't reimplementing; code of
  ours that does any of those still is. The exceptions, by the maintainer's choice:
  `snapshot_tree` copies the index file, unread, as a temporary index (`GIT_INDEX_FILE`),
  which only git reads and writes, so git keeps its stat cache; and the revision parser
  (`revision_syntax.py`) maps git's documented revision operators (`gitrevisions(7)`) to the
  objects, leaving every name, opaque, to git or libgit2 to resolve (no ref-precedence or
  short-id rules), and refusing what it doesn't map. It follows two small rules of git's that
  it relies on: `HEAD@{upstream}` is the current branch's upstream
  (`Upstream(CurrentBranch())`), and
  `u`, `upstream` and `push` in `@{...}` match in any case. Before adding a function, ask
  which git command answers it.
- **No raw subprocess access for library users: typed functions for every operation.**
  Functions take typed arguments and keyword switches; callers never pass command-line syntax
  around (`push` takes `PushUpdate`s and `atomic=...`, not refspecs and `--atomic`). They
  return parsed results, from plumbing or documented machine-readable formats, covering the
  fields consumers need and extended as they need more. The runners that take a command
  line (`git_process`, `git_run` and the rest in `client.py`) are private, the library's own:
  plumbing a caller needs becomes public API, typed like the rest (the tests use the
  private runners only to test the runners themselves, and error mapping of commands that
  fail on purpose, and setup with no typed form yet).
- **New API follows what the tools that build on this need** (the maintainer, 2026-12-06).
  Being a complete git client is nice to have, not a goal: a function nobody calls still costs
  the time to build it, the tests to hold it and the reviews to keep it true. So a command gets
  a function when git-stack, git-recommit or move-forward wants one, not to fill in the set.
  This doesn't mean taking anything away: what's there stays until the maintainer says
  otherwise, since the API is a contract those tools build on (a scan of their sources on
  2026-12-06 matched no use of about half the public names, but return types are used without
  being named and errors are caught by base class, so that count is no list of candidates).
  The rule below says what shape a function takes, once it's wanted.
- **The public API is as small as it can be: one function per git command or subcommand,
  named after it** (`tag`, `mv`, `remote_add`, `stash_push`, `worktree_lock`), git's options
  as its arguments and keyword switches rather than more functions. A mode of one command
  is an option of its function too, even where it returns something different (typed with
  overloads: `git branch -d` reports what it deleted). A mode is an object where it has
  options of its own (`MoveBranch`, `ForkPoint`), taking a str too where it has a simple case
  (`branch(create="topic")`, `CreateBranch("topic")` at `Head()`, or
  `create=CreateBranch(...)`), and a literal or bool where it has
  none (`diff_tree(output="numstat")`, `merge_base(independent=True)`). A group of options
  git takes the same on several commands is one object they share: `CreateBranch` for `git
  branch`, `git switch -c` and `git worktree add -b`; `Message` for `git commit`, `git merge`
  and `git tag`. A function that isn't one git command (a composite or shortcut) needs a
  strong justification, such as an extremely common use (`snapshot_tree`). Before adding a
  function, ask which git command it is, and name it so.
- **A command's function takes every option the library supports for it** (`rebase`,
  `diff_tree`, ...).
- **No helpers that only call a more general function.** The exceptions are going on with a
  stopped operation: `continue_`, `abort` and `skip` call `sequence`, which calls the
  operation's own function (`rebase(action="continue")`); and the scoped objects' methods
  (`StoppedRebase.continue_`, ..., `Bisect.good`, ..., `TemporaryIndex.read_tree`, ...), which
  call the typed functions of their names with the object's state (its client, operation or
  index). Such a function never builds the command line itself.
- **Revisions are objects, not syntax.** A function that takes a revision takes a `Rev`
  (`revisions.py`): a str is only a name, and each of git's operators an object, written as
  git's syntax by `revision_arg`, which every revision given to git goes through (it checks a
  str's too, and refuses a range object: only a walk, through `walk_arg`, or a diff writes
  one). A str holding what git's syntax gives a meaning to and its ref-name rules forbid
  (`~ ^ : .. @{`), or "", "@", a leading "-" or a control character, raises ValueError: that
  isn't porting git's ref-name rules (git still judges whether a name is valid), only
  refusing what it would read as more than a name. No function takes git's syntax in a str
  (`rev_parse` neither): a user's revision syntax is read with `parse_revision` or
  `parse_revisions` into the objects first. **What git takes implicitly is given
  explicitly** (the maintainer's decision for 0.1.1): the current branch is `CurrentBranch()`,
  always a branch (`Upstream(CurrentBranch())` is `@{upstream}`, `Reflog(CurrentBranch(), n)`
  `@{n}`, never HEAD's reflog; every function given one checks HEAD first, `check_on_branch`,
  raising `DetachedHeadError` before git runs where it's detached, and
  `tests/test_current_branch.py` has a case for every parameter that can hold one); HEAD's
  commit is `Head()` ("HEAD" is still a name). A default may be `Head()` itself, never None
  meaning it, as "Head() is then part of the tree once constructed" (the maintainer's rule), so
  a plan's node reads HEAD for it (a `ReadHead`, or for a `CreateBranch`'s, which git reads as
  "HEAD", the node's own read): `reset`'s commit, a `CreateBranch`'s start point
  (so `create="x"` is `CreateBranch("x")`), a `ForkPoint`'s commit, `tag`'s target and
  `bisect_bad`'s commit. Nothing defaults to `CurrentBranch()`: `rebase`'s upstream and branch
  and `pull`'s source are given, as are `bisect_good`'s and `bisect_skip`'s commits (one at
  least) and `restore`'s source with `staged`; where None means something else (`restore`'s
  source alone: the index; `bisect_reset`'s: where the bisect started), it stays, documented;
  an explicit None where it once meant HEAD raises TypeError naming `Head()`. In a plan, each is
  a read of HEAD where it's given (`plan.head`).
- **No raw environment in the API.** An environment variable git reads is an implementation
  detail: each one a caller needs is an optional argument, named for what it does rather
  than for the variable, of the function it affects (`index=`, a `TemporaryIndex`, for
  `GIT_INDEX_FILE`), or of `Git` and `ReadOnlyGit` for one that applies to every command a
  client runs. The one exception is `hook_run(env=)`: a hook is the user's own program and
  may rely on any variable, which the library can't model.
- **Every typed function that git can batch batches.** Its signature always accepts one or
  more of the thing that can be batched (a sequence parameter; results keyed by or ordered
  like the input), never one function for the single case and another for the batch case.
  Where git has a way to do the work for many items in one process (`rev-parse` with many
  arguments, `for-each-ref` with many patterns, `log -g`, `diff-tree --stdin`,
  `merge-tree --stdin`, `update-ref --stdin`, `cat-file --batch`, `mktree --batch`,
  `branch -d` with many names, `fetch --multiple` for many remotes or groups, not
  refspecs), use it; where git has no batch form, the function takes one item and callers
  run more processes, which is fine. The API audit of 0.1.0 brought every function to this
  shape; a new one is written this way from the start.
- **A sequence parameter read more than once refuses an iterator.** Where the library reads
  a parameter typed `Sequence` twice (to check it, then to give it to git), a generator or
  other iterator is empty the second time and the call quietly does less than it was asked,
  so it raises TypeError first (`check_sequence`); one read once, and every parameter typed
  `Iterable`, takes any iterable. Which parameters those are isn't a list to keep by hand:
  `tests/test_sequences.py` has a case for every collection parameter of the public API, fails
  if one is added or renamed without its case, and for each either asserts the refusal or
  that an iterator builds the same command as a list, so a parameter can't be read twice
  unguarded whichever way it's classified.
- **A variadic parameter refuses the collection itself** (`check_spread`), with a TypeError
  naming the parameter and saying to spread it: a caller who writes `merge_base(git, commits)`
  meant `*commits`, and without this the collection reaches the code that takes each item for
  one, which says something else entirely (an unreachable branch reached, a list with no
  `encode`, a list used as a dict key), or, in a plan's node, is kept until the plan runs and
  fails far from the call. `tests/test_sequences.py` covers these too: its discovery counts a
  variadic whatever its annotation says, since that names one item (`*commits: Rev`), so a
  new one can't be added without its case either. `write_configs` is the exception, and says
  why: a collection given as a change is more often one of the wrong shape than one to
  spread.
- **The plan reorders and batches aggressively** to do the fewest operations it can,
  especially the fewest git subprocesses.
- **A node belongs to one plan** (the maintainer, 2026-12-05: "only fresh nodes"). `plan.add`
  claims the node, everything it reads, and an error boundary's body (`Node._plan`,
  `Plan._claim`), and refuses one another plan holds. A plan resumes its own nodes, taking what
  they answered for the state of the repository, so a node another plan answered would be a
  barrier it never asks again, giving that plan's answer as its own, and one another plan
  failed would simply be run a second time. A `Value` runs in no plan and passes freely
  between them: `Value(node.get())` carries an answer from one plan to the next. A class that
  holds nodes anywhere but its inputs, added nodes and probes declares them in
  `Node.enclosed`, or they escape the claim.
- **No implicit arguments in a plan** (the maintainer, 2026-12-02). Every value git would otherwise
  fill in from the repository's state (the current branch, HEAD's commit, a branch's configured
  upstream or remote, ...) is an argument of the node, a node in the plan's graph, never left for
  git to choose: that is what orders it after the writes before it (a Switch) and lets a dry run
  report it as it would be. A default is allowed only where the library puts that node in
  automatically (as `Head()` and `CurrentBranch()` become `ReadHead` nodes); otherwise the argument
  is required.
- **A node is batchable or retryable only when it really is** (the maintainer, 2026-12-01, as tools
  start asking for nodes). Batchable: nodes share a git process (a batch key, a join) only where
  git's batch form preserves each node's requested operation and its side effects, and
  keeps any order it depends on, shown from git's docs or source and a test. Hooks run
  normally for each actual Git invocation. The scheduler may split an oversized group at
  node boundaries, so a hook can see smaller groups of updates. Keep explicitly atomic
  operations intact. A pre-launch size failure can be split only where none of the group's
  work needs to be undone or repeated. A read may split and let the other reads finish,
  and a write that fails leaves later chunks for the caller to retry. Where
  that's unknown or only mostly so, it runs alone: one git of its own, and, where what it reads or
  writes isn't known for sure either, declaring none (unknown resources make it a barrier: nothing
  moves past it, no group runs beside it). A missed batch costs processes, a wrong one costs
  correctness. Retryable: no node declares a failure of its own safe to run again (the
  maintainer, 2026-12-05, reversing a planned per-node `retry_safe(error)`), which is not the
  same as the chunking above, where the plan knows it has done nothing yet: `execute()` again
  resumes, and a caller that wants a failure run again wraps the work in a `Retry` and names
  the errors, since only the caller knows what its nodes leave behind when they fail.
- **Two nodes asking for the same thing may be done once** (the maintainer, 2026-12-05), where
  doing it once leaves the state both asked for, and both then get the answer of the one that
  was made. `Push` already works this way: two `Push("origin", "main")` nodes in a plan run one
  `git push` with one refspec and one pre-push hook, and both nodes answer with the ref it
  left at the remote (`PushReport.pushed`), which is the same for either. A merged answer
  must describe the state reached, never git's account of the delta: there the two nodes would
  read `CREATED` and `UP_TO_DATE`, the second an artifact of the redundant push being removed.
  So `push` says where it left each ref (`PushResult.pushed` and `deleted`, from git's report:
  the maintainer's decision, 2026-12-07, that it must cost no git command, which rules out
  reading the ids, since git reports none for a ref it creates), and the per-ref report stays
  beside it for what the state can't say (`push.followTags`' refs, a destination that wasn't
  reached, and a rejection's reason). It applies to a write whose duplicate leaves the same
  state, never to one that compounds: two `Commit`s are two commits, and a node that changes
  state makes the next one's situation different, so it isn't a duplicate at all.
- **The API is a contract.** git-stack, git-recommit and move-forward build on it, and the
  README's examples stay true (`tests/test_readme.py` runs its Python blocks, with git 2.36
  or newer, the oldest supported; a block that starts `# Needs git X.Y.`, alone in a block of
  its own, runs only on that git or newer; a `print(...)` alone on its line followed by `#
  Prints:` and comment lines is checked to print those lines). They depend on
  `git+https://github.com/benekastah/py-git-client@main` (or a tag), locked to a commit by
  their uv.lock.
- **Versions** are 0.Y.Z (0.1.0, after 0.0.2, by the maintainer's choice, as the API changed
  throughout), each released as a git tag, `v0.Y.Z`, and a GitHub release whose notes are its
  CHANGELOG.md section, as often as needed, with `python3 dev.py release 0.Y.Z` (see the
  README). After each release, `main` carries the
  next version (the release command opens that PR), so a change that could break git-stack,
  git-recommit or move-forward is simply released as the next patch version. PRs never change
  the version themselves.
- **CHANGELOG.md** says what each version changes for a tool that uses the library. A PR adds
  its change under the section of the version `main` carries (`## X.Y.Z (unreleased)`),
  saying what a tool must change for it (e.g. an override's new signature). Before
  `dev.py release`, a PR puts the date in place of "unreleased"; the release's PR to the next
  version adds that version's section.
- **Neither client offers a public way to run a command of the caller's**, and the writes
  take a Git: a ReadOnlyGit can't be asked to write because it takes no command line and no
  write takes it, not because the library judges one. A function that
  takes a ReadOnlyGit uses fixed libgit2 reads or runs only commands the library fixes,
  through `read_process`, `read_popen` or `read_output`, which call the client's private
  `_process` and `_popen`. A function that runs any other command takes a Git, and runs it
  through `git_process`, `git_popen` or the other `git_*` runners in `client.py`, which call
  the same two, so an override of them (FakeGit's) sees every process.
- **Every git process starts in `start_process`** (or `start_popen` for one that answers
  requests), which the clients' `_process` and `_popen` call, so the way git is started
  stays the quickest each system allows, a client whose `stopping` says so starts nothing,
  and `git_calls` (which wraps both) and a `PerformanceRecorder` see every process
  (`FakeGit` replaces `_process` and `_popen`, and asks `stopping` too). Launches close
  extra inheritable descriptors or handles. Never pass a working directory (`cwd=`): it keeps Python from
  using `posix_spawn`; use `-C`.
- **Performance recording uses the launch boundary.** Count one Git process per successful
  launch. In-process reads record only the typed read, and cache hits record nothing. CatFile
  records work separately so the lifetime of a persistent process can include idle time.
- **Real git, not mocks, in this library's tests:** what it promises is how git behaves.
  `FakeGit` is for projects using it, to unit-test the commands they run, once this library
  has shown how git answers them. The one exception is `tests/test_sequences.py`, where what's
  asserted is that the library builds the same command from an iterator as from a list: that's
  the library's own doing, git's answer is the same either way, and a FakeGit's record of the
  command (its arguments, stdin and environment) is what shows a parameter lost on a second
  read. Tests set up repositories and check results with the
  typed public API. Where git's own answer is what a typed function is checked against (an
  oracle: `rev-parse --show-prefix` against `prefix`), the test runs the real git with
  `subprocess` through `tests/oracle.py`, not through the library, which would check the
  function against itself, and not a mock, which only pins the command line and can't catch
  a difference between git versions or systems. Tests of the runners themselves (timeouts,
  encodings, process groups) go through `start_process`, `read_process` or the private
  runners (`git_run` and the rest).
- **A function raises if git fails.** A `GitError` (the subclass git's message names), or
  `NoAnswerError` for a timeout or a process that didn't start; so a function that returns
  None succeeded. Where git's exit status answers a yes/no question (`merge_base(
  is_ancestor=...)`, `check_ref_format`), it returns a bool; where git goes on past an item
  it fails, reporting each (`branch(delete=...)`, whose `DeletedBranches` says which it deleted,
  and why not the rest), it returns a result that says which; where the failure is
  the answer (`hook_run`, a hook's refusal), it returns it. `push` and `fetch` raise when git
  fails, a rejected ref too, the report on the error (`PushRejectedError.result`,
  `FetchRejectedError.result`), so a result they return is of a success. Writes return what
  they did, read from the repository afterwards, never git's printed text.
- **Errors are the library's own**, never subprocess's: which `GitError` a failure raises is
  read from git's message (in English: commands whose output is read run with
  `GIT_TEXTDOMAINDIR` naming no directory, which leaves the user's locale to what git runs),
  and each message matched is one a test makes real git print.

## CI

- **main's ruleset requires the "CI passed" check.**
- **`ci.yml`'s time limits are this project's**, lower than the template's 5 minutes: static 1
  minute, coverage 2 (it took 44 to 65 seconds once the Plan's tests landed, late November 2026, and
  was cancelled at 1), the tests 2 on Linux (about 40 to 60 seconds a job) and 4 on macOS and
  Windows, set by `matrix.os` in the tests job's `timeout-minutes`. On macOS, the Plan's tests
  (about 2,940 tests, late November 2026) took the job from about 1.5 minutes to past 2: it was
  cancelled at 2 with 85% of its tests run (126 seconds of pytest; the randomized plan tests, from
  61% to 80% of the run, took a minute of it, as macOS starts processes slower), no one test slow to
  fix; given longer, it took 2.85 minutes (pytest 156 seconds of it). On Windows process starts are
  slower still, so its job takes about 2.2 to 2.85 minutes (late November 2026, pytest 120 to 151
  seconds of it, plus checkout and setup), and runs were cancelled at 3 minutes by the old limit,
  with no one slow test to fix (the slowest is 2 seconds on Linux). The Plan's tests (about 2,150
  tests to 2,580, late November 2026) took Windows past 4 minutes (cancelled at 66% of its tests),
  and in two shards each still took 3.4 to 3.9 minutes (pytest 171 to 193 seconds, plus about 25
  seconds collecting), with the randomized plan tests already split into parts: so Windows runs in
  three shards (`test_shards_windows: 3`). Where an update changes one of those lines, keep this
  project's limit. `project.yml`'s `oldest-git` has 2 too: about a minute when it builds git, 15
  seconds from its cache.
- **`project.yml`'s `oldest-git` job runs the tests with git 2.36**, the oldest the README
  supports, built from kernel.org's tarball and cached; CI's other jobs run the newest. A test
  of what older git can't do is marked `needs_git(major, minor)` (see `tests/conftest.py`).
  Raising the oldest supported git changes the job's `GIT_VERSION` and `GIT_SHA256`, the
  README test's `needs_git`, and the README.
