# Changelog

What each version of py-git-client changes for a tool that uses it. Versions are released
as git tags (`vX.Y.Z`), each with a GitHub release of its section; see the README's
"Releasing". The version `main` carries, not yet released, says "(unreleased)".

## 0.1.0 (unreleased)

### What a tool may need to change

- `push(..., inherit_output=True)` leaves `stderr` None, `PushRejectedError`'s `result.stderr`
  too: a tool printing it allows None. The terminal shows no ref lines then (`--porcelain`'s are
  in `stdout`): a tool shows each ref's outcome from `destinations`.
- A `ReadOnlyGit`'s `status`, and `in_progress`, run no filter driver's program
  (`filter.<driver>.clean` or `.process`), which an untrusted repository's config could name:
  they read the config and turn each driver off, so a file a driver (e.g. git-lfs's) changes may
  be reported modified. A `Git`'s `status` runs them as before; `filters=` overrides either. A
  `FakeGit` test of `in_progress` responds to `["config", "--list"]` too (e.g. `b""`).
- `revert_in_progress` and `cherry_pick_in_progress` take a `git status` (`Backend.LIBGIT2`:
  raise `NeedsGitError`) wherever libgit2 sees neither stopped, nothing in progress included:
  the library no longer looks in the git directory for git's sequencer state.
- A client can't be pickled or deep-copied: `pickle.dumps(git)` and `copy.deepcopy(git)` raise
  TypeError, where each gave a client with an empty cache before, and `GitCache` and
  `PerformanceRecorder` no longer define `__reduce__` or `__deepcopy__` (pickling one of those
  alone now fails with the standard library's own message rather than a deliberate one).
  `copy.copy(git)` still works and shares the cache, as it did. A client holds a lock
  and the git processes it has in flight, and neither crosses a process or a copy. Every client
  is thread-safe: share one across threads as it is, and in another process make one of the
  same arguments. No tool did either (git-stack, git-recommit and move-forward were checked),
  so this drops unused surface rather than a working path. Errors are still picklable, so a
  tool using a process pool still gets its failures back.
- Functions are named after the git command they run (the rule in `PROJECT_AGENTS.md`), so
  these are renamed, with no other change; this section's entries below use the old names:
  `add_worktree` → `worktree_add`, `remove_worktree` → `worktree_remove`, `prune_worktrees` →
  `worktree_prune`, `worktrees` → `worktree_list`, `run_hook` → `hook_run`,
  `valid_branch_name` → `check_ref_format`, `refs` → `for_each_ref`, `reflogs` → `reflog`,
  `tree_entries` → `ls_tree`, `remote_refs` → `ls_remote`, `remotes` → `remote`,
  `write_trees` → `mktree`, `write_commit` → `commit_tree`, `merge_trees` → `merge_tree`,
  `update_refs` → `update_ref`, `patch_ids` → `patch_id`, `config` → `config_list`,
  `config_values` → `config_get`, `color_enabled` → `config_get_colorbool`, and `commits` →
  `rev_list`; and `merge_trees`' `MergeResult` → `MergeTreeResult`, as `MergeResult` is now
  what `merge` and `pull` return (see the entry on typed results below; none of git-stack,
  git-recommit and move-forward names it). The old names are removed, with no aliases: a tool
  that imports one fails at import, until it uses the new name. The module
  `git_client.remote` is `git_client.remotes`, as `remote` is now a function's name.
- A command's modes are its function's options, a name for a mode's simple case or an object
  for its options, so `git branch`'s writes are one function, `branch`, given exactly one mode
  (ValueError otherwise): `create_branch(git, name, start, force=, track=)` becomes
  `branch(git, create=name)` or `branch(git, create=CreateBranch(name, start, force=,
  track=))`; `delete_branches(git, names, force=)` becomes `branch(git, delete=names)` (a
  name, names, or `DeleteBranches(names, force=True)`), still returning `DeletedBranches`,
  and taking a sequence where `delete_branches` took any iterable (make a generator a list);
  `rename_branch(git, old, new, force=)` becomes `branch(git, move=MoveBranch(old, new,
  force=))`; and `set_upstream(git, name, upstream)` becomes `branch(git,
  set_upstream=SetUpstream(name, upstream))`. `switch` and `worktree_add` take the same
  `CreateBranch`: `switch(git, name, create=True, start_point=start, track=False)` becomes
  `switch(git, create=CreateBranch(name, start, track=False))` (its `force=True` is
  `--force-create`), and `switch(git, name, orphan=True)` becomes `switch(git, orphan=name)`;
  `switch` no longer takes `start_point` or `track`, and its `target` is optional, given only
  to switch to an existing branch or, with `detach`, a commit: `switch(git, target,
  track=True)`, which had git create the branch `target` from the remote branch of that
  name, becomes `switch(git, create=CreateBranch(target, start_point=remote_branch,
  track=True))`. `worktree_add(git, path, create=...)` creates a branch there (`-b`, or `-B`
  with `force`; a `track` of "inherit" raises ValueError, as `git worktree add` doesn't take
  it), its `commit` required only without `create`. This section's entries below use the old forms.
- `git merge-base`'s modes are one function too, `merge_base(git, *commits, all=,
  octopus=)`: `merge_bases(git, a, b, *more, all=, octopus=)` becomes `merge_base(git, a, b,
  *more, all=, octopus=)` (with `octopus`, one commit will do; fewer raise ValueError);
  `is_ancestor(git, ancestor, descendant)` becomes `merge_base(git,
  is_ancestor=IsAncestor(ancestor, descendant))`; `independent(git, *commits)` becomes
  `merge_base(git, *commits, independent=True)`; and `fork_point(git, upstream, commit)`
  becomes `merge_base(git, fork_point=ForkPoint(upstream, commit))`, whose `commit` may be
  left out for HEAD's. Each returns what it did.
- `count(git, revisions)` becomes `rev_list(git, revisions, count=True)`, which takes
  `max_count` too. `any_commit` is gone: `any_commit(git, revisions)` becomes
  `rev_list(git, revisions, count=True, max_count=1) == 1`.
- `changed_paths`, `line_changes` and `patches` were each one `git diff-tree --stdin` in
  another output format, so they are one function, `diff_tree(git, diffs, *, output=...)`,
  with the same other options and results: `changed_paths(git, diffs, ...)` becomes
  `diff_tree(git, diffs, ...)` (`output="raw"`, the default, as git's); `line_changes(git,
  diffs, ...)` becomes `diff_tree(git, diffs, output="numstat", ...)`; and `patches(git,
  diffs, context=, binary=, ...)` becomes `diff_tree(git, diffs, output=Patch(context=,
  binary=), ...)`.
- A message and its cleanup are one group, `Message(text, cleanup=None)`, which `commit`'s
  `message`, `merge`'s `message` and `tag`'s `annotate` take (a str being a message with
  git's cleanup): `commit(git, m, cleanup="verbatim")` becomes `commit(git, Message(m,
  cleanup="verbatim"))`, and `commit` no longer takes `cleanup`. `tag(git, name, target,
  message=m)` becomes `tag(git, name, target, annotate=m)`, which git now cleans up as it
  does by default ("strip": comment lines and surrounding blank lines dropped), where it kept
  the message as it was: `annotate=Message(m, cleanup="verbatim")` keeps it, but adds no
  final newline. `merge` takes a `Message` too, but not a bytes one (ValueError), as `git
  merge` reads no message on stdin.
- `commit`'s `amend` is True or an `Amend`: `commit(git, amend=True)` without a message,
  which kept HEAD's, becomes `commit(git, amend=Amend(no_edit=True))`; `amend=True` (or
  `Amend()`) now needs a message. `commit` no longer takes `no_edit`: `commit(git,
  no_edit=True)`, which took the message a stopped cherry-pick or revert prepared, becomes
  `continue_(git, "cherry-pick")` (or `"revert"`), the same only for a single or last pick:
  `continue_` goes on with the picks after it too, where `commit` made the one commit. A tool
  that wants that one alone commits with a message of its own.
- `remote_set_head`'s `branch` is `head`, and it takes `auto=True` (with `head` None), which
  points the remote's HEAD where the remote says (`git remote set-head --auto`, asking the
  remote). A tool that passed `branch=` by name passes `head=`.
- `restore`'s `ours=True` and `theirs=True` are `side="ours"` and `side="theirs"`, one
  option, as git takes one side or the other.
- `hash_blobs` and `hash_blob_at` are gone, as they only ran `git hash-object`, which
  `hash_object` runs: `hash_blobs(git, contents)` becomes `hash_object(git, contents,
  write=True)`, and `hash_blob_at(git, path, content, write=, paths_from_top=)` becomes
  `hash_object(git, [content], path=path, write=, paths_from_top=)[0]`.
- `no_operation_in_progress` is gone: a tool checks `operations_in_progress(git)` (the same
  one `git status`), e.g. `if found := operations_in_progress(git) - {"bisect"}:`, and
  says or raises what it wants. `OperationInProgressError` no longer takes `operation=`: it
  reads the operation from git's message only.
- `bisect_start` returns a `Bisect` (see "Added"), not a `CommandOutput`: a tool that read
  the commit to test from its `stdout` reads `bisect_start(...).first_step.next`. It moved
  from `git_client.porcelain` to `git_client.bisect` (`from git_client import bisect_start`
  is unchanged). git-stack, git-recommit and move-forward don't call it.
- `update_index`, `read_tree` and `write_tree` take `index=`, a `TemporaryIndex`, in place
  of `index_file=` (a path), and `add` takes it too: `read_tree(git, tree,
  index_file=path)` becomes `read_tree(git, tree, index=TemporaryIndex(git, path))` (a
  relative path still from the client's directory), or, for a file the library makes and
  removes, `with TemporaryIndex(git) as index:` and `read_tree(git, tree, index=index)` or
  `index.read_tree(tree)` (`index.update_index(entries)`, `index.add(paths, ...)` and
  `index.write_tree()` too). All use of a temporary index stays inside its `with` block,
  whose end removes the file. The same goes for a tool that sets `GIT_INDEX_FILE` in `env=`
  for these commands, which step 4 removes:
  - git-recommit's `Session` (`git_recommit/session.py:432`: `read-tree`, then for each
    commit `update-index -z --index-info` and `write-tree`, in a `tempfile` directory's
    `index`) becomes `with TemporaryIndex(self.git) as index:`, `index.read_tree(self.base)`,
    and for each commit, still inside the block, `index.update_index([IndexEntry(mode, blob,
    path), ...])` (its `entry()`'s lines; mode "0" with a zero id removes a path) and `tree =
    index.write_tree()`. Its `commit-tree` needs no index: it drops `| env`.
  - git-recommit's `worktree_commit` (`git_recommit/revisions.py:148`: a copy of the real
    index, `git add --all` or `--update -- :/`, `write-tree`) becomes `tree =
    snapshot_tree(git, include_untracked=include_untracked)`, then its `commit-tree`.
  - git-stack's `is_rebased_copy` (`git_stack/git.py:1345`) can make its `read-tree` and
    `write-tree` a `TemporaryIndex`'s, inside its block, but its `git apply --cached --3way`
    in that index has no typed function yet (see `docs/roadmap.md`), so it keeps
    `GIT_INDEX_FILE` there, set to `index.path`.
- `Git`, `ReadOnlyGit` and `FakeGit` take no `env`, and have no `env` attribute: an
  environment variable git reads is the library's business, so each one a tool set for every
  command is a setting named for what it does: `git_dir` (GIT_DIR), `work_tree`
  (GIT_WORK_TREE), `object_directory` (GIT_OBJECT_DIRECTORY), `ceiling_directories` (a list
  of paths: GIT_CEILING_DIRECTORIES), `config` (`{key: value}`, for GIT_CONFIG_COUNT,
  GIT_CONFIG_KEY_<n> and GIT_CONFIG_VALUE_<n>: the client appends them after any the
  environment gives, so a tool no longer counts them), `global_config` (GIT_CONFIG_GLOBAL)
  and `literal_history=True` (GIT_NO_REPLACE_OBJECTS=1 with an empty GIT_GRAFT_FILE and
  GIT_SHALLOW_FILE). They're fixed when the client is made (a tool that changed
  `git.env[...]` makes another client, sharing its `GitCache`), and `read_only()` keeps them.
  A relative ceiling directory, or one holding `os.pathsep`, raises ValueError, and so does a
  command of a client with `config` if the environment's GIT_CONFIG_COUNT is one git refuses.
  `FakeGit`'s `Call.env` holds both the settings' variables and a command's own, each as
  text (a path through `os.fsdecode`).
  Any other variable a tool set for git (e.g. GIT_TRACE, TERM) it sets in `os.environ`, which
  git gets as it is. The raw runners (`run`, `run_bytes`, `ok`, `succeeds`, `passthrough`,
  `process`, `popen`), which took a command's `env`, and `Git.environment` are private now
  (see the raw runners' entry below). What each tool changes:
  - move-forward passes no `env` (its `env_var=MOVE_FORWARD_GIT` stays): nothing.
  - git-stack makes no client with `env`, and passes it only to raw runners, which keep it
    for now. Before they go private: its `LITERAL_HISTORY_ENV` (core.py, `stale_trunk_fork`
    and `check_ancestry`: GIT_NO_REPLACE_OBJECTS, GIT_GRAFT_FILE, GIT_SHALLOW_FILE) becomes a
    client made with `literal_history=True`, given to `merge_base` and `rev_list`; the
    `url.<url>.insteadOf` probe it counts into GIT_CONFIG_COUNT (git.py,
    `_default_at_resolved_url`) becomes a client made with `config={f"url.{url}.insteadOf":
    probe}`, given to `ls_remote`; its GIT_INDEX_FILE for the upstream-rebase check (git.py:
    `read-tree`, `apply --cached`, `write-tree`) moves to a `TemporaryIndex` (above); and its
    `StackGit.environment` override, which gives every git (and so the hooks a nested
    git-stack runs) GIT_STACK_LOCK_HELD from `ProcessEnv`, goes once `environment` is private:
    git-stack keeps the lock holder in the lock file's contents instead, which a nested
    git-stack reads (agreed; `ProcessEnv.environ()` for `gh` is git-stack's own and stays).
  - git-recommit makes no client with `env`, and passes it only to raw runners: its
    GIT_INDEX_FILE (revisions.py's `add` and `write-tree`; session.py's `read-tree`,
    `update-index` and `write-tree`) moves to a `TemporaryIndex` (above); its GIT_AUTHOR_NAME,
    GIT_AUTHOR_EMAIL and GIT_AUTHOR_DATE for `commit-tree` (session.py's `_author_env`, and
    its replay of later commits) become `commit_tree(git, tree, parents, message,
    author=Signature(name, email, date, raw_date=...))`, whose `raw_date` takes a date as
    `--date=raw` printed it; and its GIT_SEQUENCE_EDITOR for `rebase -i` (edit_commit.py)
    becomes `rebase(git, f"{sha}^", stop_at=[sha], inherit_output=True)` (or `root=True`),
    whose own sequence editor marks those commits "edit".
- No typed function takes `env` but `hook_run` (a hook may rely on any variable): `commit`,
  `merge`, `cherry_pick`, `revert`, `rebase`, `am`, `switch`, `reset`, `pull`, `sequence`,
  `continue_`, `abort`, `skip`, `push`, `fetch` and `ls_remote` no longer take it. Who makes
  a commit is an argument instead, a `Signature` with its date, as `commit_tree` takes it
  (whole, whatever the environment says; ValueError for one with no date): `author` and
  `committer` on `commit`, `merge`, `revert`, `pull`, `sequence`, `continue_` and `skip` (an
  `author` only for a merge's or a revert's, and on `pull` for a merge commit: ValueError
  with `rebase=True`), and `committer` on `cherry_pick`, `rebase` and `am`, whose commits
  keep their authors. An abort makes no commit: one given either raises ValueError.
  So `commit(git, m, env={"GIT_AUTHOR_NAME": n, "GIT_AUTHOR_EMAIL": e, "GIT_AUTHOR_DATE":
  d})` becomes `commit(git, m, author=Signature(n, e, date))`; a config change in `env` (e.g. GIT_CONFIG_COUNT for a URL
  rewrite, given to `fetch` or `ls_remote`) is a client made with `config={...}`; and any
  other variable (GIT_EDITOR, GIT_SSH_COMMAND, ...) the tool sets in `os.environ`. git-stack,
  git-recommit and move-forward pass `env` to none of these functions: nothing to change.
- `rebase`'s `upstream` defaults to None, which is now the branch's upstream, as `git rebase`
  takes it: a rebase from the root is `rebase(git, root=True)`, where it was `rebase(git,
  None)`.
- pygit2 (`>=1.21.0,<2`, bundling libgit2 1.9.7) is a dependency now, installed from its
  wheels (no compiler) for every system and Python the library supports. A tool no longer
  needs the `pygit2` extra: `py-git-client[pygit2]` (git-stack's `pyproject.toml:11`) still
  installs, the extra being empty, and can become `py-git-client`. Nothing copes with pygit2
  missing any more: native reads no longer fall back to git when it can't be imported.
- A git that doesn't exit when asked to stop (e.g. one waiting for an editor) is killed after
  5 seconds, not a quarter of a second (see "Fixed"). So, with such a git, a call with a
  timeout raises `GitTimeoutError` up to the timeout plus 6 seconds after it started (it was
  plus 1.25) on Linux and macOS, and an interrupt takes up to 5 seconds longer to raise
  `KeyboardInterrupt`, on every system. A tool with its own deadline or watchdog around a
  call, or tests that time how soon a timeout returns, may need to allow for that.
- `Git.run` (with `strip`, the default) strips only ASCII space, tab, CR and newline from the
  ends of git's output, no longer U+0085, U+2028, U+2029 or other characters `str.strip()`
  takes: a ref name or path printed last keeps such a final character. A tool that relied on
  those being stripped strips them itself.
- `refs()` no longer takes `fields` (raw `--format` names), and `Ref` has no `fields`: a tool
  asks for the typed attributes instead. move-forward's `push_target`
  (`src/move_forward/plugins/git/client.py:289`, `push:remotename`, `upstream:remotename` and
  `upstream:remoteref`) passes `remotes=True` and reads `push_remote`, `upstream_remote` and
  `upstream_remote_ref`. A tool (or test) that built a `Ref` with `fields` as its sixth
  argument drops it.
- All Git subprocesses close extra inheritable file descriptors or handles. Remove the
  `close_fds` keyword from calls to `Git`, `ReadOnlyGit` and `FakeGit`, and remove imports
  of `CLOSE_FDS`.
- `Git.resolve(name)` and `ReadOnlyGit.resolve(name)` are gone: `rev_parse` resolves many
  names in one process (see its entry below), so `git.resolve(name)` becomes `rev_parse(git,
  name)[0]`, and a tool that resolved several names in a row passes them all at once.
  move-forward's `src/move_forward/plugins/git/actions.py:215` changes so; `CatFile.resolve`
  is unchanged.
- A `ReadOnlyGit` offers only the library's reads, each a command the library fixes:
  `var`, `prefix()`, `cdup()` and `object_id_length()`, and `resolve`, `refs`, `config`,
  `git_paths`, `git_paths_and_head`, `git_dir`, `git_common_dir` and `CatFile`, which take one.
  `run`, `run_bytes`, `ok`, `succeeds`, `passthrough`, `process`, `popen`, `command` and
  `environment` were `Git`'s alone, and are private now (see the raw runners' entry below): a
  tool that ran a command through a `ReadOnlyGit` (e.g. `reader.run("log", ...)`) uses the
  typed function for it. A type checker flags each such call (#70).
- `ReadOnlyError` is gone, as nothing is refused: a tool drops its `except ReadOnlyError`
  (#70).
- `patch_ids` takes typed specs, not command lines: `patch_ids(git, *commands,
  paths_from_top=...)` becomes `patch_ids(git, [spec, ...])`, each spec a `CommitPatches` (a
  `Revisions` walked by `git log -p`, with `reverse`, `full_diff` and `context`) or a
  `DiffPatch` (a `Diff`: a commit or a pair (old, new), with `reverse` and `context`). It still
  takes a `ReadOnlyGit`, as it runs only the commands it builds. git-stack's
  `GitClient.commit_patch_ids` (`git_stack/git.py:1328`, called from
  `git_stack/adapters/git.py:130` and `:197`) passes `["log", "-p", "--no-merges",
  "--full-diff", tip, "--not", branch, "--", *files]` as
  `CommitPatches(Revisions(tip, branch, merges=False, paths=files), full_diff=True)`,
  `["diff", base, branch]` as `DiffPatch((base, branch))`, `["log", "-p", "--no-merges", "-R",
  "-U0", "--no-prefix", f"{base}..{tip}"]` as `CommitPatches(Revisions(tip, base,
  merges=False), reverse=True, context=0)`, and `["diff", "-R", "-U0", "--no-prefix", old,
  new]` as `DiffPatch((old, new), reverse=True, context=0)`. It drops `--no-prefix`: `reverse`
  gives a reversed patch the id of a revert. The diffs take one `git diff-tree -p --stdin` (and
  a `CatFile`) for all, not a `git diff` each. Ids differ from the old ones where git-stack
  passed `--no-prefix` (now always `a/` and `b/`), for binary files (`--full-index`), under
  `core.quotePath=false` for the paths git quotes, under `diff.suppressBlankEmpty=true`, and
  for a merge in a `first_parent` walk (which has no patch now): a tool that kept ids from an
  earlier version computes them again. A `FakeGit` test responds to `["-c",
  "diff.suppressBlankEmpty=false", "-c", "core.quotePath=true", "log"]`.
- `patch_ids` gives every patch `-M --inter-hunk-context=0 --diff-algorithm=myers
  --submodule=short` and 3 lines of context (unless a spec asks for others), and a root
  commit's patch too, so `diff.renames`, `diff.context`, `diff.interHunkContext`,
  `diff.algorithm`, `diff.submodule` and `log.showRoot` no longer change its ids: under such
  config, its ids become those git gives by default (a commit that only moves a submodule, or a
  root commit, is no longer dropped) (#52, #55).
- `git_common_dir` takes a client, not a directory, and asks git, where it read the
  repository's files: `git_common_dir("path/to/repo")` becomes
  `git_common_dir(Git("path/to/repo"))`. It raises `NotARepositoryError` where it returned
  None, finds a subdirectory's repository, and follows `GIT_DIR`, `GIT_COMMON_DIR` and
  `GIT_WORK_TREE` (the client's `env`'s and `os.environ`'s), as git does: a tool run from a git
  hook (whose environment can name the hook's repository) that asks of another repository
  removes them from `os.environ` first (#65, #69).
- `config_key` is gone. `config()`'s keys are exactly what `git config --list -z` prints:
  section and name in lower case, the subsection as written. So `config(git).get(
  "init.defaultBranch")` finds nothing, with no error: a tool looks up `"init.defaultbranch"`
  (`branch.Topic.pushremote` keeps `Topic`), lower-casing the section and name of each key it
  looks up, or writing its constant keys that way. git-stack (`config_key` in
  `git_stack/git.py`, for `stack.perfLog`, `stack.perfLogMaxBytes` and `core.sshCommand`) and
  move-forward (`RepoConfig.get`, given camelCase keys) must. For a key a user typed, a tool
  runs `git config --get <key>`, which takes it in any case; it exits 1 both for a key that
  isn't set and for one that isn't valid, which it says only on stderr (#67).
- `Git.write_config` is `Git.write_configs`, which takes changes, not `git config`'s
  arguments, and returns a `ConfigResult` for each, not git's output:
  `git.write_config("k", "v")` becomes `git.write_configs(ConfigSet("k", "v"))`, and
  `git.write_config("--unset", "k")` becomes `git.write_configs(ConfigUnset("k"))`, which
  returns `NOT_FOUND` (or `SEVERAL_VALUES`) where git exits 5, rather than raise. Raw
  arguments raise `TypeError`, making no change (#61, #64).
- Repository metadata caching is opt-in. On `Git`, `ReadOnlyGit`, and `FakeGit`,
  pass `cache=GitCache()` to reuse answers. Callers pinned to a development commit
  that used `remember_for=` should switch to the same cache argument.
  A cache keeps answers until it is cleared or discarded. Give a long-lived service
  a fresh cache per refresh and share it among clients within that refresh.
  `read_only()` shares the original client's cache. `cache.clear()` or `git.forget()`
  invalidates the answers for every client sharing it.
- The cache covers `prefix()`, `cdup()`, `object_id_length()`, `git_paths`,
  `git_dir`, and `git_common_dir`. An explicit `object_id_length=` still takes
  precedence. HEAD, refs, config, object lookups, and the configured hooks path are read afresh.
- Without a cache, metadata calls ask Git for the requested values without warming
  unrelated metadata. Tests that script `FakeGit` must match the new arguments and
  output. For example, `git_paths(git, "HEAD")` asks only
  `rev-parse --path-format=absolute --git-path HEAD` and expects one path line.
  Pass `cache=GitCache()` in tests that exercise the batched cache warm-up.
- `resolve` sends cat-file a name of all zeros first, as `CatFile` does: a `FakeGit`
  answering `cat-file --batch-check` prints `0000000000000000000000000000000000000000 missing`
  as its first line, then a line for each name, or `resolve` raises `GitError` (#54).
- `GitTimeoutError` and `NotStartedError` are `NoAnswerError`s, no longer `GitError`s, so
  `except GitError` no longer takes "git didn't answer" for "git said no" (e.g. a timed-out
  `rev-parse @{upstream}` for "no upstream"). A tool that catches `GitError` to report any
  failure (e.g. at its top level) catches `(GitError, NoAnswerError)`; one that catches them by
  name needs no change (#54).
- A name of the wrong type (e.g. a tree where git wants a commit) raises `WrongTypeError`, a
  `GitError`, from `run` and the like and from `CatFile.verify` and `read`, where it raised a
  plain `GitError`: `type(error) is GitError` no longer holds for it (#50).
- An object git finds damaged (e.g. a corrupt loose object) raises `CorruptObjectError`, a
  `GitError`: from `CatFile` and `resolve`, where its name resolved to None (or `verify` and
  `read` raised `UnknownRevisionError`), and from `run` and the like, where it raised a plain
  `GitError` or `UnknownRevisionError`. A missing name still resolves to None (#50, #54).
- An object a partial clone lacks and couldn't fetch (its promisor remote unreachable, say)
  raises `MissingObjectError`, a `GitError` (with git 2.39 and newer, which names the object),
  from a `Git`'s `run` and the like, `resolve` and `CatFile`: where `run` raised `RemoteError`,
  `resolve` raised it for a name git reads an object for (e.g. `HEAD:path`, `HEAD^{tree}`) but
  gave None for a bare full id, `CatFile`'s `info` and `resolve` gave None, its `verify` raised
  `UnknownRevisionError` and its `read` a plain `GitError`. A tool catches `MissingObjectError`
  around those calls too (it caught `RemoteError` around `run`), and in a partial clone, its
  `is None` checks of a `Git`'s `resolve` and `CatFile` no longer see None for such a name:
  they get the error (#52, #55).
- For a name cat-file says only "<name> missing" of, `CatFile.verify` and `read` raise an
  `UnknownRevisionError` whose `stderr` is rev-parse's `fatal: bad revision '<name>'` (with
  ": git exited without saying why" where cat-file exited), not "<name> missing": a tool that
  compared `stderr` with `f"{name} missing"` (as git-recommit does) tests `reason == ""` (#53).
- A `CatFile` whose client has a `timeout` holds each request to it: one not answered in time
  (e.g. waiting on a lazy fetch in a partial clone) kills the process and raises
  `GitTimeoutError`, where it waited as long as it took. A tool whose requests may take longer
  gives its CatFile a client with a longer timeout, or none (#53).
- `ObjectInfo` has `warnings`, which its equality includes: `info(name) == ObjectInfo(id,
  type, size)` is False when git warned of the name (e.g. an ambiguous one); compare `id`,
  `type` and `size` (#53).
- A command whose output the library reads (`run`, `run_bytes`, `ok`, `succeeds`,
  `process(capture_output=True)`) reads nothing from stdin unless given `input`, where it read
  the tool's: a tool that had git read its own stdin (e.g. `hash-object --stdin`) passes
  `input=sys.stdin.buffer.read()`, or runs git with `passthrough` (#52).
- `merge_file` no longer takes `options` (merge-file's raw switches): `style` ("merge",
  "diff3" or "zdiff3", whatever merge.conflictStyle says; None: as it says), `favor`
  ("ours", "theirs" or "union") and `marker_size` say the same. No tool passes `options`
  (git-recommit's `GitClient.merge_file`, `git_recommit/git.py:181`, passes only `labels`), so
  none changes; one that did passes `style="diff3"` for `["--diff3"]`, and so on.
- A client's reads go to libgit2 by default: `Git` and `ReadOnlyGit` take
  `backend=Backend.SMART` (libgit2 in-process, with one git process where libgit2 would answer
  differently), `Backend.GIT` (git alone, as before) or `Backend.LIBGIT2` (libgit2 alone,
  raising `NeedsGitError` where it can't answer as git would). It replaces `native=`, which
  `ReadOnlyGit` and `Git.read_only()` no longer take: `ReadOnlyGit(..., native=True)` becomes
  `ReadOnlyGit(...)`, `git.read_only(native=True)` becomes `git.read_only()` (which now keeps
  the client's backend), and a tool that wants every read to be a git process passes
  `backend=Backend.GIT`. A `Git` reads in-process too now (only `ReadOnlyGit` did): `CatFile`
  and `rev_parse`, as their entries below say (with this change alone, full SHA-1 ids, maybe
  with `^{<type>}`). What each tool must
  change, or check:
  - git-stack: `StackGit` overrides `environment`, which in-process reads don't see: they
    read the client's settings (one that sets `GIT_DIR`, `GIT_CONFIG_GLOBAL`, `HOME` and the
    like has git answer), and the override stops applying to git processes too once
    `environment` is private (see `env`'s entry above: GIT_STACK_LOCK_HELD moves into the lock
    file's contents); `PatchGit` overrides `run`, which no in-process read calls, so it needs none
    either. Its `PerformanceRecorder` records each in-process read as a read with no process:
    a report that counted git processes per read counts fewer.
  - git-recommit: `GitClient`'s `CatFile(self, weak=True)` answers full ids in-process until
    a request starts its process; `GitClient.run` and `run_bytes`, which it overrides, never
    saw `CatFile`'s requests, so nothing changes for them.
  - move-forward: `Git(..., timeout=...)` no longer bounds the reads libgit2 answers, which
    take no timeout (`native=True` reads ran git where there was one); a read that must be
    bounded passes `backend=Backend.GIT`.

  A missing object named by a full id is answered in-process (None, or
  `UnknownRevisionError` from `verify` and `read`, as git gives). `FakeGit` uses
  `Backend.GIT`, so its responses still answer every read. The testing plugin points libgit2's
  XDG and ProgramData config search at an empty directory, as it gives git a config of its own.
- `rev_parse` replaces `resolve`, `git_paths`, `git_dir`, `git_common_dir`, `toplevel` and
  `git_paths_and_head` (and `Head`), one mode per call (git's `rev-parse` options):
  `resolve(git, *names)` is `rev_parse(git, *names)`; `git_paths(git, *names)` is
  `rev_parse(git, git_path=[*names])`; `git_dir(git)`, `git_common_dir(git)` and
  `toplevel(git)` are `rev_parse(git, git_dir=True)`, `rev_parse(git, git_common_dir=True)`
  and `rev_parse(git, show_toplevel=True)`; and `git_paths_and_head(git, *names)` is two
  calls, `rev_parse(git, git_path=[*names])` and `rev_parse(git, "HEAD",
  symbolic_full_name=True)`, whose `[name]` is `Head.branch` ("refs/heads/main"), "HEAD" for
  `Head(detached=True)`, or None for `Head()`. That's a process more where the paths were
  asked with HEAD. `PerformanceRecorder` names those reads "rev_parse". What each tool
  changes:
  - git-stack: `git_client.git_common_dir(git)` (`git_stack/git.py`) becomes
    `rev_parse(git, git_common_dir=True)`, and `git_client.git_paths(git, *names)`,
    `rev_parse(git, git_path=[*names])`. Its `toplevel()` is its own, so it doesn't change.
  - git-recommit: `GitClient.git_paths` wraps `git_client.git_paths(self, *names)`, which
    becomes `rev_parse(self, git_path=[*names])`; its callers don't change.
  - move-forward: `git_dir(git)` and `git_common_dir(git)` (re-exported by
    `move_forward.api.git`) become `rev_parse(git, git_dir=True)` and `rev_parse(git,
    git_common_dir=True)`.
- `rev_parse` answers in-process (with `Backend.SMART` or `Backend.LIBGIT2`): names in the
  syntax libgit2 reads as git does (refs, ids, `@`, `@{u}`, `@{<n>}` of HEAD, `^`, `~`,
  `^{<type>}`, `<rev>:<path>`), full ref names, the git directory, the common one (without
  linked worktrees) and the top. Any other syntax in a call (FETCH_HEAD and the other
  capitalized names git reads from files, `@{push}`, `@{-1}`, dates, `:/text`, ...) sends the
  whole call to git with `Backend.SMART`, and raises `NeedsGitError` with `Backend.LIBGIT2`,
  as does a name libgit2 finds nothing for (`@{u}` with no upstream, `@{<n>}` past the
  reflog) and a directory that's no repository. One difference is accepted: a lowercase
  file at the top of the git directory (`.git/foo`), which git reads first for the name
  `foo` and libgit2 doesn't. A `Git` subclass that overrides `process` no longer sees those
  reads (use `Backend.GIT` to keep them git's), and they aren't kept in a `GitCache`: a tool
  that counted on a cache's stale answer (none known) passes `Backend.GIT`.
- `operations_in_progress` is `in_progress`, unchanged, with no alias: importing
  `operations_in_progress` raises ImportError, so a tool renames its imports and calls. None
  of git-stack, git-recommit and move-forward uses it (git-stack's
  `ensure_no_operation_in_progress` is its own), so none changes. `rebase_in_progress`,
  `am_in_progress`, `merge_in_progress`, `revert_in_progress`, `cherry_pick_in_progress` and
  `bisect_in_progress` are new: each gives that operation if it's in progress as git status
  would say, as its object (`StoppedRebase`, `StoppedAm`, `StoppedMerge`, `StoppedRevert`,
  `StoppedCherryPick`, `Bisect`, holding the client given and generic over it), or None,
  in-process where libgit2 can tell as git would, else from one `git status`. A tool that
  asked `"rebase" in operations_in_progress(git)` for one operation can ask
  `rebase_in_progress(git)`, usually without a process, and, from a `Git`, go on with or abort
  what it gives (`if stopped := rebase_in_progress(git): stopped.abort()`). The objects'
  methods write, so they take a `self` holding a `Git`: on one holding a `ReadOnlyGit` a type
  checker refuses them, and they raise `TypeError`.
- `merge_base` answers in-process (with `Backend.SMART` or `Backend.LIBGIT2`), for names in
  the syntax `rev_parse` answers in-process: `is_ancestor` (libgit2's
  `git_graph_descendant_of`), `independent`, and with no mode, two commits where one is the
  other's ancestor or they share no history (libgit2's `git_merge_base`). Where their merge
  base is neither of them (pygit2 can't list several, of which git picks one), the
  repository has replace refs, or a name names nothing or no commit, it's one `git
  merge-base` (`NeedsGitError` with `Backend.LIBGIT2`); `fork_point`, `octopus` and more
  than two commits are git's whatever the backend. No tool calls `merge_base` yet (it
  replaces `is_ancestor`, `merge_bases`, `independent` and `fork_point`, whose entries above
  say what each changes), so none changes for this.
- `CatFile` answers in-process (until its process starts) any name in the syntax `rev_parse`
  sends to libgit2 (see its entry), not only full ids,
  but a name git would warn of (one that expands to several refs) stays git's, so
  `ObjectInfo.warnings` stay git's. `ls_tree` without paths, `config_list` and `config_get`
  without a type are in-process too. With `Backend.LIBGIT2`, `NeedsGitError` comes from
  `CatFile` for other syntax and a name git would warn of; from `ls_tree` for paths, and for
  a name that names nothing or names a blob (git says which); and from `config_list` and
  `config_get` for an include, `extensions.worktreeConfig`, a type, config in the
  environment (`GIT_CONFIG_COUNT`), or a system-wide config git reads from another file than
  libgit2 does (e.g. Homebrew's git, which reads `$(prefix)/etc/gitconfig`; libgit2 reads
  `/etc/gitconfig`). To tell, the first config read in a process (per git program) runs
  `git var GIT_CONFIG_SYSTEM` (before git 2.42, `git config --system --show-origin --list`),
  whatever the backend but `Backend.GIT`. A tool or test that counts git processes
  (`git_calls`, a `PerformanceRecorder`) sees fewer: `diff_tree` takes no `cat-file` for
  names libgit2 resolves, and `config_list` and `config_get` take
  none after that first `git var`. Of the tools, only git-recommit's `CatFile(weak=True)`
  reads any of these (git-stack reads its config file itself), and it answers names in-process
  now too; none needs to change.
- Revisions are objects, not git's syntax (`git_client.revisions`, the README's
  "Revisions"): a `str` revision is only a name (a ref's, an object id, "HEAD"), and one that
  holds an operator (`~`, `^`, `:`, `..`, `@{`), is "" or "@", or starts with `-` raises
  ValueError, starting no git. Each operator is an object: `"x~2"` → `Ancestor("x", 2)`,
  `"x^"`/`"x^2"` → `Parent("x")`/`Parent("x", 2)`, `"x^{commit}"` → `Peel("x", "commit")`
  (`"x^{}"` → `Peel("x")`), `"x:path"` → `TreePath("x", "path")`, `"x@{upstream}"` (or
  `@{u}`) → `Upstream("x")` (a bare branch name), `"@{upstream}"` → `Upstream()`,
  `"x@{push}"` → `Push("x")`, `"x@{2}"` → `Reflog("x", 2)`, `"@{-1}"` → `PreviousBranch()`,
  `"@"` → `"HEAD"`, and a ref whose name starts with `-` is given in full (`refs/heads/-x`).
  `Revisions` takes them, and for ranges: `Revisions("b", exclude="a")` is `a..b` as before;
  `"a...b"` → `SymmetricDifference("a", "b")`; `"x^@"` → `AllParents("x")` (an include or an
  exclude); `"^x"` → an exclude. A `Revisions` with `no_walk` no longer checks its includes
  for ranges (a str can't hold one), but refuses a SymmetricDifference;
  `Revisions(cherry_pick=True)` takes one `Rev` as its include and one as its exclude, not a
  range object. The index's `":path"` (`":2:path"`) → `IndexPath("path")` (`IndexPath("path",
  2)`). No function takes git's syntax in a str (`rev_parse` neither, below): a revision a user
  typed (e.g. a tool's argument, "HEAD~2") is read with `parse_revision`, or a walk's with
  `parse_revisions`, into the objects (see "Added"); a message search (`:/text`,
  `x^{/text}`) or a reflog date has none, and raises ValueError there.
- `merge_base` (its commits, `IsAncestor`, `ForkPoint`), `diff_tree`'s `Diff` (and
  `DiffPatch`'s), `ls_tree`, `BlameRequest` and `CatFile.info`, `resolve` and `verify` take
  a `Rev`, and so does `rev_parse` (its names, `symbolic_full_name`'s too), so a str with an
  operator raises there too: `rev_parse(git, "main~1")` → `rev_parse(git, Ancestor("main",
  1))`, or for what a user typed, `rev_parse(git, parse_revision(text))`. `CatFile` and
  `rev_parse` raise ValueError for a str that isn't a name ("", or with a line break or a
  NUL), where they gave None, or `UnknownRevisionError` from `verify`; and a name starting
  with `-` (e.g. `merge_base(git, "-x", ...)`) is given in full (`refs/heads/-x`).
  A `Diff` can be a `MergeBase(a, b)`, git diff's `a...b`: its merge base libgit2's, or for
  those libgit2 can't be sure of, one `git rev-parse` more for all of them.
- The writes take a `Rev` too: `switch`'s target, `CreateBranch`'s start point, `reset`,
  `merge`, `cherry_pick`, `revert`, `rebase` (its upstream, branch and `onto`),
  `bisect_start`, `bisect_good`, `bisect_bad`, `bisect_skip` and `bisect_reset` (and
  `Bisect`'s methods; `skip` no longer takes git's `a..b`), `restore`'s source, `tag`'s
  target, `worktree_add`'s commit, `read_tree` (and `TemporaryIndex.read_tree`),
  `commit_tree`'s tree and parents, `replace` and `replace_delete`, `RefUpdate`'s and
  `RefTransaction`'s values, `PushUpdate`'s source, and `for_each_ref`'s `contains`,
  `no_contains`, `merged`, `no_merged`, `points_at` and `ahead_behind` (where a `TreePath`
  or `IndexPath`, which names no commit, raises TypeError). A name starting with `-` raises
  ValueError in each, where `switch`, `merge`, `rebase`, `tag` and `read_tree` gave it to git
  as a name: give the ref in full (`refs/heads/-x`).
- `RefUpdate(ref, new, old="")` raises ValueError, where `update_ref` took `""` as None (the
  ref may be anywhere): give None. No tool passes `""` (move-forward's
  `plugins/git/actions.py:171` passes all zeros).
- git-recommit and move-forward break as soon as they upgrade: they give `CatFile.resolve`
  and `verify` git's syntax, which now raises ValueError there. Each fix:
  - Names the tool builds become objects. git-recommit's `GitClient.commit_sha`
    (`git_recommit/git.py:113`, `f"{rev}^{{commit}}"`) takes a `Rev` and resolves
    `Peel(rev, "commit")`, and its caller `edit_commit.py:21` gives it `Parent(sha)` for
    `f"{sha}^"` (and `rebase` its onto, `Parent(sha)`, once typed); `GitClient.tree`
    (`git.py:133`, `f"{sha}^{{tree}}"`) → `Peel(sha, "tree")`; move-forward's
    `plugins/git/actions.py:167` (`f"{sha}^{{commit}}"`) → `Peel(sha, "commit")`.
  - What a user typed (git-recommit's `GitClient.resolve_commit`, `git.py:120`, for the
    command line's revisions, e.g. `HEAD~6`, verifying `f"{rev}^{{commit}}"` to report git's
    reason) is read with `parse_revision(rev)` first, then verified as before:
    `CatFile.verify(Peel(parse_revision(rev), "commit"))` still raises UnknownRevisionError
    with git's reason (e.g. "no upstream configured for branch 'main'"), or WrongTypeError.
    `parse_revision` raises ValueError, naming the form, for what it doesn't read (a message
    search, a reflog date, `x^!`), which the tool reports as it does git's reason.

  git-stack gives git its syntax through `Git.process` and `Git.run` (e.g.
  `GitClient._resolve`, `git_stack/git.py:834`), which are private now (see the raw runners'
  entry): those calls move to the typed functions, with the objects below.
- What git-stack, git-recommit and move-forward pass as git's syntax, and its objects, as
  they move from `Git.run` to the typed functions:
  - `f"{a}..{b}"` (git-stack's `core.py`, `git.py`, `stack.py`, `integrations.py`,
    `adapters/git.py`; git-recommit's `session.py`, `oldcommits.py:131`, `revisions.py`, and
    `edit_commit.py:16`'s `rev-list --merges f"{sha}..HEAD"`) → `Revisions(b, exclude=a)`
    (`Revisions("HEAD", exclude=sha, merges=True)`); `rev-list --left-right --count
    f"{a}...{b}"` (move-forward's `plugins/git/client.py:436`) → `for_each_ref(git, a,
    ahead_behind=b)` where `a` is a ref.
  - `rev-list` or `log` with `x --not y z` (git-stack's `adapters/git.py:132,143,202`,
    `adapters/github.py:942,944`, `core.py:937`; move-forward's
    `plugins/git/client.py:394`) → `Revisions(x, exclude=[y, z])`.
  - `blame f"{base}..{tip}"` (git-recommit's `oldcommits.py:202`) → `BlameRequest(path, tip,
    start=base)`.
  - `f"{branch}@{{upstream}}"` (git-stack's `git.rev`, `core.py`, `stack.py`, `git.py`,
    `adapters`; move-forward's `plugins/git/actions.py:215,250`) → `Upstream(branch)`.
    Where a tool reads the upstream's name (`rev-parse --abbrev-ref`, `--symbolic-full-name`:
    git-stack's `git.py:1047`, move-forward's `plugins/github/setup.py:33`, of
    `"@{upstream}"`), that's a rev-parse question, not a revision to pass.
  - `f"{x}^{{commit}}"` / `f"{x}^{{tree}}"` / `f"{x}^{{{kind}}}"` (git-stack's
    `git.py:668,829`, `stack.py:1051`, `push_repair.py:35`; git-recommit's and
    move-forward's, above) → `Peel(x, "commit")`, `Peel(x, "tree")`, `Peel(x, kind)`.
  - `f"{m}^"` (git-stack's `adapters/git.py:196`; git-recommit's `edit_commit.py:21`, above)
    → `Parent(m)`.
  - A range or revision a user types (git-recommit's `revisions.py` and its `HEAD~6`
    argument) is read with `parse_revision` or `parse_revisions`, as above, and its objects
    (or the ids they resolve to) go to the typed functions. git-stack's own `is_branch_name`
    (`git.py:123`) need not change.
- Every process a client starts (its typed reads', writes', `CatFile`'s and
  `ref_transaction`'s, and its raw runners') starts in its private `_process` or `_popen`,
  no longer in `Git.process` or `Git.popen`, which are gone (see the raw runners' entry
  below): an override or patch of them no longer sees anything. To count or time them, give
  the client a `PerformanceRecorder`, or in tests use the testing plugin's `git_calls`
  fixture, which sees every process, a `ReadOnlyGit`'s too.
  The tools' tests that patch `Git.process` change so: git-stack's `git_calls` fixture
  (`tests/conftest.py:211`) gives way to the plugin's (which it overrides), and
  `tests/operations.py:127` (recording each git with its `-C` directory, now a `GitCall`'s
  `directory`) and `tests/test_git.py:31` record with the plugin's `git_calls` too. A test
  that checks what a process printed or makes one fail has no process seam of its own:
  git-stack's `tests/test_branch_names.py:34`, which checks each process's stderr for
  ambiguity warnings, runs the command on real git and checks the result (or the error it
  raises), and move-forward's `_hangs` (`tests/plugins/test_git_local.py:450`), which makes
  one command raise `GitTimeoutError`, which a `FakeGit`'s responses (output and an exit
  status) can't, runs a fake git (`program=`, a script with a launcher) that hangs on that
  command, under a short `timeout`. A `FakeGit` stands
  in for `_process` and `_popen` too: a faked subclass's own `process` no longer runs for the
  library's commands.
- `push` raises when git fails, where it returned the report: `PushRejectedError` when git
  rejects one or more of its updates (a ref whose status is `REJECTED`, in a dry run too),
  with the report as the error's `result`; for any other failure, the `GitError` git's
  message names (`RemoteError` for a destination it can't reach, a plain `GitError` where the
  pre-push hook refused one), with no report. So a report it returns is of a push that
  succeeded everywhere (`returncode` 0). The raw runners no longer raise
  `PushRejectedError` for a `git push` whose stderr says ` ! [rejected]`: it's a plain
  `GitError` there. What the tools change: git-stack's `GitClient.push_report`
  (`git_stack/git.py:339`) runs `push` inside `git_errors()`, which would turn a rejection
  into a `StackError`, so `Stack`'s report of a partial push (`git_stack/stack.py:3181`,
  `describe_partial_push`) would no longer run for one: it catches `PushRejectedError` around
  `push` and goes on with `error.result` as before (printing its `stdout` and `stderr`, and
  returning it). For a push that failed otherwise (a hook's refusal at one push URL, an
  unreachable one) there's no report to describe now: `git_errors()` turns it into a
  `StackError` with git's stderr, which names the destination, so the `if result.returncode
  == 0: return` in `publish_to_multiple_destinations` becomes unconditional after the call.
  move-forward's `push_branch` (`src/move_forward/plugins/git/actions.py:222` and `:230`) runs
  `git.run("push", ...)`; the typed `push(git, remote, [PushUpdate(ref,
  f"refs/heads/{branch}")], set_upstream=...)` raises a `GitError` for any failure, as `run`
  did (`PushRejectedError` for a rejection), which it catches already. git-recommit doesn't
  push.
- The raw runners are gone from `Git`: `run`, `run_bytes`, `ok`, `succeeds`, `passthrough`,
  `process` and `popen` are private (the library's own `git_run`, `git_process` and so on, in
  `git_client.client`), and so are `command` and `environment` (`_command`, `_environment`).
  No tool runs a command line through a client: each operation is a typed function. A tool's
  subclass that overrides one of them (git-recommit's `GitClient.run` and `run_bytes`,
  `git_recommit/git.py:63` and `:82`, and git-stack's `PatchGit.run`,
  `git_stack/git_command.py:65`, whose `super().run` no longer exists; git-stack's
  `StackGit.environment`, never called now: see `env`'s entry above, GIT_STACK_LOCK_HELD
  moving into the lock file) moves to the typed functions. A test that patches
  `Git.process` or `Git.popen` (git-stack's `tests/conftest.py`, `tests/operations.py`,
  `tests/test_branch_names.py`, `tests/test_git.py`; move-forward's
  `tests/plugins/test_git_local.py`) fails at `monkeypatch.setattr`: there's no public
  process seam, so it uses a `FakeGit` (to answer commands) or the plugin's `git_calls` (to
  see them, with each one's `directory`; see the entry on `_process` above). A test that runs
  git through a client to set up a repository or read one back uses the typed functions
  (`init`, `clone`, `switch`, `branch`, `add`, `commit`, `push`, `fetch`, `tag`,
  `remote_add`, `worktree_add`, `update_ref`, `write_configs`, `merge`, `rebase`), and for
  git's own answer to check against, or a command with no typed form (`checkout`, `gc`,
  `version`, an alias through `-c`), a subprocess helper of its own, as py-git-client's
  `tests/oracle.py` is: move-forward's tests do so throughout (e.g.
  `tests/plugins/test_actions.py:67`, `:185`, `:207`, `:290` and `:319`, `Git(...).run("push",
  ...)`, become `push`; also `tests/test_init.py`, `tests/test_git.py` and, in
  `tests/plugins/`, `test_git_changes.py`, `test_git_watch.py`, `test_git_stack.py`,
  `test_git_local.py` and `test_github_derive.py`), git-recommit's `tests/helpers.py:69`
  (`process("show", ...)`, an oracle) and git-stack's `tests/test_locking.py:109` (an alias
  through `-c`); their tests that call their own client's methods follow those methods. What each raw call becomes, by command, for the calls that name their
  command (all three tools' `run`, `ok`, `succeeds`, `passthrough`, `run_bytes` and
  `process`; git-stack's `GitClient.run(*args)` and the like pass on their callers'):
  - `rev-parse`: `rev_parse(git, *names)` for `--verify` and plain names (git-stack's `HEAD`
    and `refs/heads/<b>`, move-forward's `--verify`); `--abbrev-ref HEAD`, `--symbolic-full-name`
    and `branch --show-current`: `rev_parse(git, "HEAD", symbolic_full_name=True)`;
    `--show-toplevel`: `show_toplevel=True`; `--absolute-git-dir`: `git_dir=True`.
  - `merge-base`: `merge_base(git, a, b)` (and `all=True`); `--is-ancestor` (git-stack's `ok`,
    move-forward's `ok`, git-recommit's `succeeds`, which also took a name that names nothing
    for no: catch `UnknownRevisionError`): `merge_base(git, is_ancestor=IsAncestor(a, b))`;
    `--independent`: `independent=True`; `--fork-point`: `fork_point=ForkPoint(...)`.
  - `rev-list` (`--max-count`, `--merges`, `--no-merges`, `--reverse`, `--parents`,
    `--cherry-pick`, git-recommit's `--no-commit-header --format=%h %s`), `log --format=...`
    (`%s`, `%ae`, `%h %s`, `%an <%ae> %ad %s`) and git-stack's `show -s --format=%P` and
    `%B`: `rev_list(git, Revisions(...), max_count=, reverse=, messages=, short_ids=)`, whose
    `Commit`s have the parents, author, committer, dates, message and short id; `log
    --walk-reflogs`: `reflog`. git-stack's `rev-list --cherry-pick --right-only` of `a...b`
    (`git_stack/adapters/github.py:940`) has no typed form yet (see `docs/roadmap.md`).
  - Branches: `branch` (create, `--move`, `-D` (move-forward), `--unset-upstream`:
    `branch(git, set_upstream=SetUpstream(name, None))`), `switch`, `reset`, `merge`
    (`--ff-only`, `--no-ff`: `ff=`), `cherry-pick -x` (`record_origin=True`) and `--skip`
    (`skip`), `revert --no-edit` through `passthrough` (`revert(..., inherit_output=True)`),
    `commit --all` (move-forward: `commit(git, message, all=True)`), `symbolic-ref`
    (`symbolic_ref`), `update-ref` and `update-ref --stdin` (`update_ref`, or
    `ref_transaction` for git-stack's prepare-then-abort check), `show-ref --verify`
    (move-forward: `rev_parse`), `for-each-ref` (`for_each_ref`, `track=True` for
    `%(upstream:track)`).
  - Worktrees and the index: `worktree list`, `add`, `remove`, `prune` (`worktree_list`,
    `worktree_add`, `worktree_remove`, `worktree_prune`), `status --porcelain` (`status`),
    git-stack's `diff --name-only --diff-filter=U` and `ls-files -u` for the unmerged paths
    (`status`'s `Unmerged` entries), `ls-files -z` (move-forward: `ls_files`), git-recommit's
    `add --all` and `--intent-to-add` (`add(all=, intent_to_add=)`), `read-tree`,
    `write-tree`, `update-index -z` (`read_tree`, `write_tree`, `update_index`, or a
    `TemporaryIndex`). git-recommit's `ls-files --unmerged`, for the stages' blob ids, has no
    typed form yet (see `docs/roadmap.md`).
  - Diffs: git-stack's `diff` of two commits (`--quiet`, `--name-only -z`, and patches, in
    `git_stack/adapters/git.py`): `diff_tree(git, [(old, new)], output=...)` (an empty
    result for `--quiet`'s no difference, "name-status" for the paths, `Patch()` for
    patches); `diff --cached --quiet HEAD` (`git_stack/integrations.py:897`): `status`'s
    entries staged in the index.
  - Objects and trees: `cat-file blob` (`CatFile.read`), `ls-tree` (`ls_tree`), `mktree`,
    `commit-tree` (`mktree`, `commit_tree`), `merge-tree --write-tree` (`merge_tree`).
  - Config and variables: `config --get`, `--type=bool`, `--type=int`, `--type=bool-or-str`
    and git-recommit's `config core.commentChar` and `commit.cleanup` (`config_get(git,
    *keys, type=...)`), `config --get-colorbool` (`config_get_colorbool`), move-forward's
    `config` (`config_list`), `var` (`git.var(name)`), git-recommit's `-c
    core.commentChar=... stripspace` (`stripspace(git, text, strip_comments=,
    comment_char=)`).
  - Remotes: `fetch` (`fetch`), `push` (`push`, see the entry on `PushRejectedError` above),
    `remote` and `remote get-url` (`remote`), `ls-remote --heads` and `--symref`
    (`ls_remote(heads=, symrefs=)`).
  - move-forward's `git stack ...` (`src/move_forward/plugins/git_stack/client.py:17` and
    `actions.py:85`) isn't git's: it runs git-stack. A plain subprocess of `git stack` would
    lose what the client gave it (the timeout, stopping git's process group past it, the
    `stopping` check, and the `GitError`/`NoAnswerError` it raises), so move-forward runs
    git-stack's own entry point or calls its Python API, with a timeout and stopping of its
    own.
- The porcelain writes return what they did, read from the repository (in-process where
  libgit2 answers), not what git printed: `CommandOutput` is gone. `commit` returns the new
  commit's id; `reset` and `switch` HEAD's commit afterwards (None on a branch with no
  commits yet); `merge` and `pull` a `MergeResult(head, kind)`, `kind` a `MergeKind`
  (`UP_TO_DATE`, `FAST_FORWARD`, `MERGE`, and for `pull` `REBASE`); `cherry_pick`, `revert` and `am` the
  commits they made, oldest first; `rebase` a `RebaseResult(head, moved_refs)`, `moved_refs`
  the other branches `update_refs` moved, by full name, to their new commits (empty if none);
  `restore` and every abort None. `continue_`, `skip` and `sequence` (and the `Stopped*`
  methods) return what the operation they go on with does, and their types say so for a
  literal operation (`continue_(git, "rebase")` is a `RebaseResult`); an `action="abort"` is
  typed to return None, taking only `inherit_output`, `stdout` and `timeout`. A tool that read
  a write's `stdout` or `stderr` reads the result instead, or runs with `inherit_output` to
  show git's output; captured output is still in an error's message. The reads add no process
  but where libgit2 can't answer them as git would (then one `git cat-file --batch-check`
  before and one after, and for `rebase` one `git for-each-ref` before), and for `pull` (one
  `git cat-file --batch-check` after, as only git reads FETCH_HEAD). A `FakeGit` test of a write responds to those reads too (see the README's
  "Porcelain writes"; `respond(..., once=True)` answers a read before git runs differently from
  the one after). None of git-stack, git-recommit and move-forward calls these functions yet,
  or reads what the commands they become printed (their raw calls discard it: `run("merge",
  ...)`, `run("reset", ...)`, `passthrough(...)`'s exit status), so none must change for this;
  when they move to them (see the raw runners' entry above), the results replace reads they make
  now: git-stack's `apply` (`git_stack/integrations.py:860`, `build["head"] =
  worktree.run("rev-parse", "HEAD")` after `merge_step` or `pick_step`) takes `merge(...).head`
  or the last of `cherry_pick(...)` (none where `pick_step` skips an empty pick: HEAD as it was),
  and its batch restack (`git_stack/core.py:848`, `rebase --update-refs`, then `git.tip(branch)`
  for each branch of the chain to find the ones git left) takes `rebase(..., update_refs=True)`'s
  `moved_refs`, which lacks each branch git didn't move (and the rebased branch itself, whose
  commit is `head`).

### Added

- A client is a context manager: `with Git(...) as git` stops the gits still in flight when the
  block ends, by any way out, and starts no more (each command then raises `NotStartedError`,
  as under a `stopping` that says so). Its `read_only()` view shares the block, and the two
  share one set of in-flight gits, so `stop_running()` on either stops both. A tool that wants
  the client to go on afterwards calls `stop_running()` instead of using a block.
- `ReadOnlyGit.stop_running()` and `Git.stop_running()` stop the gits the client has in flight,
  from any thread, as a timeout or an interrupt stops one: git is asked to stop first, so it
  removes its lock files, and killed if it hasn't exited 5 seconds later. `KeyboardInterrupt`,
  and an exception from a SIGTERM handler, reach the main thread alone, so a git another thread
  waits on used to run on until it finished or timed out; a tool that runs commands in threads
  now stops them with this, alongside a `stopping` that keeps the next from starting. The
  command whose git is stopped raises `GitError`, as it does for a git any other process
  killed. A `CatFile`'s process is stopped too, and started again by its next request; the
  request whose process it stops as it starts raises `GitError`.
- `MergeKind`, `MergeResult` and `RebaseResult`, what `merge`, `pull` and `rebase` return (see
  "What a tool may need to change"), and `GoingOn`, the actions that go on with a stopped
  operation ("continue" and "skip"), which the writes' types use.
- `FakeGit.respond(..., once=True)`: a response that answers the next matching command alone,
  after which a later response answers them, for a command run more than once with different
  answers (e.g. the reads of HEAD before and after a porcelain write).
- `parse_revision(text)` reads one revision in git's syntax (e.g. a tool's argument) into its
  object (`"HEAD~2"` → `Ancestor("HEAD", 2)`), and `parse_revisions(texts)` a walk's, as `git
  rev-list` takes them, into a `Revisions` (`"main..feat"` → `Revisions("feat",
  exclude="main")`). Only git's documented operators are read; each name is left as it is, a
  `Name`. A message search, a reflog date, `x^!` and `x^-` raise ValueError naming the form.
- `Name(name)`: a name, as a str is (and equal to it), with git's operators as methods, each
  making its object: `Name("HEAD") - 2` (`Ancestor`), `.parent(n)`, `.peel(type)`, `/ "path"`
  (`TreePath`), `.upstream` and `.push`, and `a ^ b` (`SymmetricDifference`); the objects have
  them too, but `TreePath`.
- `snapshot_tree(git, include_untracked=False)` writes a tree of the working tree as `git
  stash` records it (in a temporary index copied from the real one) and returns its id, and
  `add(git, paths, update=False, all=False, intent_to_add=False)` is `git add` for many paths
  (each literal, from the top) in one process.
  A tool that writes a tree of the worktree through its own `GIT_INDEX_FILE` and `git add`
  can call `snapshot_tree` instead (git-recommit's `worktree_commit`), and one that runs `git
  add` through the raw runners, `add` (git-recommit's `git add --intent-to-add`).
- `git_paths` takes a `timeout`, each of its git processes'.
- `init` and `clone` (`bare`, `initial_branch`, `object_format`, `separate_git_dir`;
  `no_checkout`, `filter`), `tag` (lightweight, or annotated with `message`),
  `remote_add` and `remote_set_head`, `symbolic_ref` (and, with no target, its read, `short`
  too), `mv` (`git mv`, many in one
  process), `update_index` (many `IndexEntry`s in one `update-index --index-info`), and
  `read_tree` and `write_tree` (each with `index_file=`, e.g. a temporary index). With
  them the library's tests run no command of their own for these; git-recommit's session
  index (`read-tree`, `update-index --index-info`, `write-tree`, `git_recommit/session.py:433`)
  can use the last three.
- `stash_push`, `stash_pop` and `stash_create`; `replace` and `replace_delete` (many in one
  `git replace -d`); `submodule_add`; `bisect_start`; `format_patch` (a `Revisions`' commits as
  one mailbox, read from the root with `--root`, as rev-list reads them, whatever the user's
  `format.*` config) and `am`; `pack_refs`, `repack` and `verify_pack` (many packs in one,
  each object a `PackedObject`); and `worktree_lock`. Each is one git command or subcommand,
  named after it.
- `write_configs` takes `ConfigAdd` (`--add`) and `ConfigRenameSection` (`--rename-section`)
  beside `ConfigSet` and `ConfigUnset`, and `file=` (`--file`) or `scope=` (`--global`,
  `--system`, `--local`, `--worktree`).
- `merge`, `cherry_pick`, `revert`, `rebase` and `am` take `action="continue"`, `"abort"` or
  `"skip"` (`--continue`, ...) for a stopped operation; `sequence(git, operation, action)`
  calls the operation's function with it, and `continue_`, `abort` and `skip` call `sequence`
  (`abort` and `skip` take `"rebase"` and `"am"` now too). Going on keeps git's prepared
  message (no editor opens unless `edit`).
- `hash_object(git, contents, type=, literally=, write=, path=, paths_from_top=)` is `git
  hash-object` for any type of object, as it is or through a path's filters.
- `restore` (`git restore`, many paths in one; `staged` alone leaves the worktree, as git),
  `pull`, and `ls_files` (the index's paths);
  `switch(orphan=)`, `merge(no_commit=)`, `rebase(apply=, root=)`, `push(dry_run=)`,
  `init(ref_format=)`, and `commit(no_edit=, cleanup=)` with a bytes message (`--file=-`).
- Two ways to ask what a worktree is in the middle of, each taking a `ReadOnlyGit` (the
  README's "Operations in progress" has a table of what each says of each stopped state).
  `repository_state(git)` gives libgit2's state as a `RepositoryState` (NONE, MERGE,
  CHERRYPICK_SEQUENCE, REBASE_INTERACTIVE, ...: libgit2's names), in-process, with no git
  started. It misses a cherry-pick or revert of several commits that git keeps only in its
  sequencer state (stopped by a file in the way of the first commit, or a conflict committed
  with `git commit`), and gives one state at a time. `operations_in_progress(git)` gives the
  set of operations ("merge", "cherry-pick", "revert", "rebase", "am", "bisect") one `git
  status` says are in progress, as git itself sees them, those included. `no_operation_in_progress(git)` raises
  `OperationInProgressError` for the first of them (rebase, am, cherry-pick, revert, merge;
  not a bisect alone), whose message is then "a rebase is in progress", not a git failure's
  (`OperationInProgressError` takes `operation=`, and `GitError` a `message=` of its own).
  git-stack's `operation_in_progress` (`git_stack/git.py:906`, a stat of six paths from
  `git rev-parse --git-path`, or pygit2's) becomes, where the gaps don't matter,
  `repository_state(git) != RepositoryState.NONE`: after its own rebases
  (`git_stack/core.py:675`, `864`) and its single-commit picks and merges in an integration
  worktree (`git_stack/integrations.py:897`, `917`, `972`). Where they do, it calls
  `no_operation_in_progress` (or `operations_in_progress`): after `cherry-pick --ff
  *commits` (`git_stack/core.py:1049`), whose stop before changing anything libgit2
  misses, and for its gates before each command, where a user's own pick may be unfinished
  (`ensure_no_operation_in_progress`, `git_stack/core.py:392`, and its 14 callers in
  `git_stack/stack.py`; `settle_waiting`, `core.py:575`; `stack.py:1081`).
- `Revisions(..., no_walk=True)` lists only the commits it includes, each once, none of their
  ancestors (`--no-walk`), still filtered by `merges`, `paths`, `author` and `since`, for
  `commits`, `count`, `any_commit` and `CommitPatches`. It raises ValueError with an
  `exclude`, or an include holding `..`, `^!` or `^-` anywhere or starting with `^`, which
  without a walk would drop only the commits named (a message search holding them, e.g.
  `HEAD^{/fix..bar}`, is refused too). git-stack's
  `identity_counts("--no-walk", *commits)`
  (`git_stack/core.py:1042`, run as `log --format=%an <%ae> %ad %s` at `git_stack/git.py:1332`)
  becomes `commits(git, Revisions(commits, no_walk=True))`, each identity from its `author`
  (`raw_date` for `%ad`) and `subject`.
- `commits(..., short_ids=True)` gives each `Commit` a `short_id`, its id as git abbreviates it
  (`%h`: `core.abbrev`, made longer where needed to be unique), from the same process.
  git-recommit's `_old_commits` (`git_recommit/session.py:106`, `rev-list --format=%h %s`) and
  git-stack's `Integrations.preflight` (`git_stack/integrations.py:462`, `log --format=%h %s
  recorded..current`) become `commits(git, Revisions(...), short_ids=True)`, each line
  `f"{commit.short_id} {commit.subject}"`. For ids without a walk, `Revisions(ids,
  no_walk=True)`: `rev-parse --short` takes one id per process.
- `refs(..., short_names=True)` gives each `Ref` a `short_name` and an `upstream_short_name`
  ("" with no upstream configured, or one git can't map to a remote-tracking ref; a gone one
  is still named), as git shortens them for showing
  (`%(refname:short)`, `%(upstream:short)`: "heads/v1" where a tag is named v1 too), in the
  same process. git-stack's `rev-parse --abbrev-ref <branch>@{upstream}`
  (`git_stack/core.py:991`, `1153`, `1275`, `git_stack/stack.py:931`) becomes `refs(git,
  f"refs/heads/{branch}", short_names=True)[f"refs/heads/{branch}"].upstream_short_name`.
  Unlike `rev-parse`, which fails (128) for an upstream whose ref is gone, it names a gone
  upstream too ("origin/gone"): a tool that wants the old result also passes `track=True` and
  takes `ref.track.gone` as "". `core.py:991` and `1275` run only once the upstream resolves
  (`rev`, `remote_branch`), so they don't depend on it; `stack.py:931` (whether a renamed
  branch keeps its upstream) and `1153` (no trunk upstream) read "" from `check=False` for a
  gone one, so they do. Its `symbolic-ref --short refs/remotes/<remote>/HEAD`
  (`git_stack/stack.py:1036`) needs nothing new: `Ref.symref` gives the full name it then
  strips. Keep full names for anything but showing: git's short name of a ref can change when
  another ref is made.
- `toplevel(git)`: the top of the client's worktree, as `git rev-parse --show-toplevel` prints
  it (absolute, symlinks resolved), or None in a bare repository or a git directory, from a
  process of its own, kept in a `GitCache`. git-stack replaces `rev-parse --show-toplevel`
  (`git_stack/git.py:1069`, and the pygit2 guess before it, `1060-1067`); move-forward, its
  `quiet_git(cwd, "rev-parse", "--show-toplevel")` (`src/move_forward/asking.py:218`),
  catching `NotARepositoryError` outside any repository.
- `patches(git, diffs, *, renames=True, context=3, binary=False, ignore_submodules=False,
  paths=(), pathspecs=())` gives each of many diffs' patch, file by file (`FilePatch`: the
  `TreeChange`, the line counts `line_changes` gives, and the file's part of the patch, as
  bytes, from its `diff --git` line), with full object ids, `-U<context>` and `--binary`, from
  the same two processes as `changed_paths`. git-recommit's `load_diff`
  (`git_recommit/diff.py:288`: `diff-tree ... --raw --numstat -p -U3 --full-index -z base
  tip`) and its `_split_diff` and `_patch_parts` parsers (`diff.py:198-253`) become
  `patches(git, [(base, tip)], renames=...)`, each `FilePatch` giving its entry, whether it's
  binary (`added is None`) and the lines its hunk parser reads.
- `blame(git, requests)` says which commit each line of a file came from: for each
  `BlameRequest(path, end, start=None, *, reverse=False, ignore_revs_file=None)`, a
  `BlameLine` per line (its number, commit, number and path in that commit, content as bytes,
  `boundary`, and the commit and path before it), from one `git blame --porcelain --root` each
  (git blames one file per process), after `cdup()`, the path being from the top. Only
  `ignore_revs_file`'s commits are passed over, never `blame.ignoreRevsFile`'s. git-recommit's
  `_blame` (`git_recommit/oldcommits.py:204-209`: `blame --porcelain --ignore-revs-file=
  [--reverse] span -- cdup+path` and its `BLAME_ENTRY` regex, twice per touched text file)
  becomes `blame(git, [BlameRequest(path, tip, start=None if root else base,
  reverse=reverse)])`, mapping `line.line` to `line.commit`; both of a file's requests can go
  in one call. `--root` changes only `boundary` (a root commit isn't one), which it doesn't read.
- `write_trees(git, trees, *, missing=False)` writes many trees, each a list of `TreeEntry`s
  (one name each, in any order), with one `git mktree -z --batch`, and `write_commit(git, tree,
  parents, message, *, author=None, committer=None, sign=False)` a commit with one `git
  commit-tree` (git has no form that writes many), its identities typed (`Signature`, its
  date required) and set for that one process, its message bytes (or a str, as UTF-8)
  stored as they are, `sign` giving `-S` (True) or `-S<key>`. Neither runs a hook nor touches
  an index or ref. git-recommit replaces its temporary-index route, `read-tree`, then
  `update-index -z --index-info`, `write-tree` and `commit-tree -F -` with `GIT_AUTHOR_*` for
  each new commit (`git_recommit/session.py:433-447`), with one `write_trees` for each depth of
  the trees of all the new commits and one `write_commit` each, and no `post-index-change`
  hook. It then builds each rebuilt directory's entries, and the nesting, itself, reading the
  base's entries for those directories (one `tree_entries(..., recursive=True)`, or one per
  directory), where `read-tree` read them all into the index. It also replaces `commit-tree`
  of each later commit (`session.py:556`: `author=` the `Signature` `commits()` read, whose
  `raw_date` keeps the date as its `%ad --date=raw` copy does), `mktree` of no entries for the
  empty tree (`revisions.py:60`: `write_trees(git, [[]])`), and `commit-tree -m` of its
  worktree commit (`revisions.py:151`, whose tree still comes from `add` on a copied index,
  `:147-150`): `-m` ends the message with a newline, which `write_commit` doesn't add, so it
  passes `"Uncommitted changes\n"`.
- `Signature.raw_date`: the date as git's `--date=raw` prints it, which `commits()` sets, and
  `write_commit` writes, so a date git prints raw but a datetime can't hold (`date` None,
  e.g. past the year 9999) survives a copy; one git can't read (no raw date) doesn't. `==`
  leaves it out, and it defaults to None, so a tool's own `Signature(name, email, date)` is
  unchanged.
- A tree given where git wants a commit, or a commit where it wants a tree, in `commit-tree`
  (`... is not a valid 'commit' object`) raises `WrongTypeError`, not a plain `GitError`.
- `run_hook(git, name, *args, ignore_missing=True, env=None)` runs a hook with one `git hook run`
  (git 2.36), wherever git finds it, and returns a `HookResult` (exit status, and stderr, which
  holds all the hook printed: git sends its stdout there), raising `GitError` only where git ran no
  hook and said why. git-recommit replaces its `process("hook", "run", "--ignore-missing",
  "commit-msg", "--", path)` (`git_recommit/session.py:495-497`).
- `stripspace(git, text, *, strip_comments=False, comment_char=None)`, one `git stripspace`,
  which a `ReadOnlyGit` offers. git-recommit replaces its `run("-c",
  "core.commentChar=...", "stripspace", ...)` (`git_recommit/editor.py:89`). It still chooses
  the character for core.commentChar=auto in Python (`editor.py:63-66`): stripspace takes
  `auto` as "#", and git has no command that chooses as `git commit` does.
- `add_worktree(git, path, commit, *, detach=False)`, `remove_worktree(git, path, *,
  force=False)` and `prune_worktrees(git)`, `git worktree add`, `remove` and `prune`, one process
  each. git-recommit replaces `worktree add --quiet --detach`, `worktree remove --force` and
  `worktree prune` (`git_recommit/validate.py:35`, `50`, `52`; its `checkout --detach --force`
  in the worktree, `:37`, waits for a typed `switch`), and git-stack `worktree remove [--force]`
  and `worktree add --quiet --detach` (`git_stack/integrations.py:321`, `914`). If the
  post-checkout hook fails, `add_worktree` raises `GitError` though git added the worktree:
  git-stack (`integrations.py:914`) raises and leaves it for its next call to reopen as cached;
  a tool that doesn't want it calls `remove_worktree(..., force=True)`.
- `ref_transaction(git, *, message=None, deref=True, timeout=...)`, for a `with` block: a
  `RefTransaction` over one `git update-ref --stdin -z`, whose `update`, `delete` and `verify`
  changes git checks and locks at `prepare()`, before the tool commits (`commit()`) or aborts
  (`abort()`, or the block's end) them. git-stack replaces its hand-built `start`, changes,
  `prepare`, `commit`/`abort` input (`git_stack/git.py:314`, called from `integrations.py:1017`)
  with it, `deref=False` for its `option no-deref`, and can now decide after `prepare` rather
  than before. A step that runs past `timeout` stops git: on Windows that kills it, leaving a
  prepared transaction's lock files behind, and on any system a commit stopped partway may have
  made only some of its changes (see the README).
- Typed branch writes, each one `git branch` on a `Git`, names after `--end-of-options`:
  `delete_branches(git, names, *, force=False)` deletes many with one `git branch
  --delete`/`-D` (and their config), each git can, and returns `DeletedBranches` (each
  deleted branch's full id, git's exit status, and its reasons for the others), raising only
  for a failure not of one branch; `create_branch(git, name, start_point=None, *, force=False,
  track=None)` (`track`: True, False, "inherit", or None for git's config);
  `rename_branch(git, old, new, *, force=False)`; and `set_upstream(git, branch, upstream)`,
  None to remove it. `valid_branch_name(git, name)` (a read) asks `git check-ref-format
  --branch`, and says no to a name git expands (`@{-1}`). git-stack replaces `branch --quiet
  --delete --force` (`git_stack/core.py:1239`), `branch --quiet --track` (`stack.py:754`,
  `777`, `780`; `track=True`), `--no-track` (`stack.py:1016`; `track=False`), `--move`
  (`stack.py:934`), `--set-upstream-to=` (`stack.py:760`, `3457`), `--unset-upstream`
  (`stack.py:947`), and its two `check-ref-format` runs (`stack.py:1403`) with one
  `valid_branch_name`; move-forward replaces `branch -D`
  (`src/move_forward/plugins/git/actions.py:104`, `127`) and its one `branch -D` per line
  (`actions.py:195`) with one `delete_branches(..., force=True)` per repository, reporting
  each name not in `deleted` as failed, with `stderr`. Unlike `git.run`, `delete_branches`
  doesn't raise when a branch isn't deleted: git-stack's untrack (`core.py:1239`) checks
  `branch in result.deleted` before saving its state. move-forward passes each name once: a
  name given twice makes git delete none of that repository's branches (its loop deleted the
  first and reported the second as failed); and its per-name failure text becomes git's
  `stderr` for all of them, as git's reasons aren't one per name.
- Porcelain writes, one git each, typed: `switch(git, target, *, detach, create,
  start_point, track, force, quiet)`, `reset(git, commit=None, *, mode, quiet)`, `merge(git,
  commit, *, ff, message, edit, quiet)`, `cherry_pick(git, *commits, ff, record_origin,
  allow_empty)`, `revert(git, *commits, edit)`, `commit(git, message=None, *, all, amend,
  allow_empty, no_verify, quiet)`, `abort(git, operation)` and `skip(git, operation)`. Each
  returns a `CommandOutput` (stdout and stderr), raises `ConflictError` for a conflict that
  stopped it and `GitError` for any other failure (a hook's refusal too), and takes
  `inherit_output=True` (and `stdout=`) to leave git's input and output the tool's, as
  `passthrough` does. Hooks run; no editor opens unless `edit=True`, which needs
  `inherit_output`. They replace:
  - git-stack's `run("reset", "--quiet", "--keep", t)` (`git_stack/core.py:1112`) with
    `reset(git, t, mode="keep", quiet=True)`, and `run("merge", "--ff-only", "--quiet",
    new)` (`core.py:1185`) and move-forward's (`plugins/git/actions.py:290`) with
    `merge(git, new, ff="only", quiet=True)`.
  - git-stack's `passthrough("cherry-pick", "--ff", *commits)` (`core.py:1045`) with
    `cherry_pick(git, *commits, ff=True, inherit_output=True, stdout=...)`, and
    `passthrough("revert", "--no-edit", *commits)` (`stack.py:1025`) with `revert(git,
    *commits, inherit_output=True, stdout=...)`: catching `ConflictError`, and on any other
    `GitError` still checking `operation_in_progress()`, as now. Stops that aren't
    conflicts (a commit that's become empty, which raises `EmptyCherryPickError` with
    captured output; a pick of several commits stopped partway by an untracked file) raise a
    plain `GitError` with the operation still in progress.
  - The integration worktree's `run("merge", "--no-ff", "--no-edit", "-m", m, tip)`,
    `run("cherry-pick", "-x", "--allow-empty", c)` and `run("cherry-pick", "--skip")`
    (`integrations.py:882, 892, 898`) with `merge(git, tip, ff="no", message=m)`,
    `cherry_pick(git, c, record_origin=True, allow_empty=True)` and `skip(git,
    "cherry-pick")`, a `ConflictError` in place of the `ls-files -u` check; and its
    `ok(command, "--abort")` (`integrations.py:969`) with `abort(git, command)`, in a `try`:
    `abort` raises `GitError` where `ok` returned False.
  - git-stack's `switch` calls (`git.py:904`, `core.py:1237, 1321`, `stack.py:484, 1148`,
    `integrations.py:930, 992`) with `switch(git, ..., quiet=True)` (`detach=True`;
    `create=True, start_point=..., track=False`), `inherit_output=True` for the passthrough
    at `stack.py:1148`. git-stack's `-c core.warnAmbiguousRefs=false` has no typed form: with
    captured output git's warning of a name that's both a branch and a tag is only in
    `stderr`, but at `stack.py:1148`, with `inherit_output`, it reaches the user.
  - git-recommit's `run("reset", "--quiet")` (`git_recommit/session.py:527`) with
    `reset(git, quiet=True)`, and move-forward's `run("commit", "--all", "--quiet", "-m",
    WIP_MESSAGE)` (`plugins/git/actions.py:307`) with `commit(git, WIP_MESSAGE, all=True,
    quiet=True)`.
- `rebase(git, upstream, branch=None, *, onto=None, update_refs=None, stop_at=())`: one
  `git rebase`, typed like the porcelain writes (a `ConflictError` for a conflict stop,
  `inherit_output`). `update_refs` True is `--update-refs` (git 2.38; older git raises
  `GitError`), False `-c rebase.updateRefs=false` (any git), None the config; `upstream`
  None is `--root`. `stop_at` (full ids) makes it interactive (with `-c core.abbrev=no`),
  the library's sequence editor marking those commits "edit". It replaces:
  - git-stack's `passthrough("rebase", "--no-update-refs" | "--update-refs", "--onto",
    parent_tip, base, branch)` (`git_stack/core.py:672, 848`) with `rebase(git, base, branch,
    onto=parent_tip, update_refs=False | True, inherit_output=True, stdout=...)`: catching
    `ConflictError`, and on any other `GitError` still checking `operation_in_progress()`,
    as now (a stop that isn't a conflict, e.g. a commit that's become empty, is a plain
    `GitError` with the rebase still in progress).
  - git-recommit's `passthrough("rebase", "--interactive", "--no-autosquash", ...)` with its
    own `GIT_SEQUENCE_EDITOR` (`git_recommit/edit_commit.py:29`, `sequence_editor.py`) with
    `rebase(git, f"{sha}^" if <sha has a parent> else None, stop_at=[sha],
    inherit_output=True)`. git-recommit keeps its own checks that `sha` is an ancestor of
    HEAD and that no merge follows it: `rebase` flattens merges without a word, as `git
    rebase -i` does.
- `fetch(git, remotes, refspecs=(), *, prune=False, tags=None, write_fetch_head=True,
  inherit_output=False, stdout=None)` fetches from each of `remotes` (a sequence: a str raises
  `TypeError`, an empty name `ValueError`, as git would fetch the default remote) with one `git
  fetch --porcelain --jobs=1`, several remotes or a group with `--multiple`, one after another
  (git takes remote names and groups there, not URLs, and refspecs for one remote only:
  `ValueError` with several; a group with refspecs makes git exit 128), refspecs typed as
  `FetchRefspec(source, destination=None, *, force=False)`, and returns a `FetchResult` (exit
  status, output, and each `FetchRef` git reported, every remote's together, as git names the
  local ref, not the remote; with its `FetchStatus` and old and new ids; `refs` None before git
  2.41, where it runs fetch again without `--porcelain`). It fetches no submodules on any git (git
  takes no `--recurse-submodules` with `--porcelain`; on older git it passes
  `--no-recurse-submodules`), where `git fetch` by default fetches the commits a fetched
  superproject commit needs: a tool that wants them runs `git submodule update`. Its output is
  captured, so it shows no progress, and with `--porcelain` git prints no summary (older git's
  goes to `stderr`). With `inherit_output`, git's input and output are the tool's (stdout to
  `stdout`, if given), as `passthrough` gives them: it runs once without `--porcelain` (whose
  refusal by an older git would reach the user), its `stdout`, `stderr` and `refs` None, so
  `FetchResult.stdout` and `stderr` are `str | None`. It raises when git fails, as `push`
  does: `FetchRejectedError` (a `GitError`) for a rejected ref, its `result` the `FetchResult`
  with every ref git reported, and otherwise the `GitError` git's message names (e.g.
  `RemoteError` for a remote among several that couldn't be fetched, the others fetched); with
  `inherit_output`, or before git 2.41, a plain `GitError`. git-stack can replace `fetch --quiet --no-write-fetch-head <remote> <refspecs>`
  (`git_stack/stack.py:3039`, `git_stack/adapters/github.py:580`) and `passthrough("fetch",
  "--prune", remote)` (`git_stack/git.py:1223`, with `inherit_output=True`); move-forward, `fetch
  --quiet <remote>` and `fetch --quiet . <commit>:refs/heads/<branch>`
  (`src/move_forward/plugins/git/actions.py:260`, `283`). git-stack's fetch of each remote in turn
  (`git_stack/stack.py:2155-2156`, `2170-2171`) can be one `fetch(git, remotes, prune=True,
  inherit_output=True)`, one process where it ran one per remote, but that isn't the same:
  git-stack stops at the first remote that fails, saying "fetching X failed", where the one
  process fetches the rest and exits 1 without saying which (only git's own "could not fetch X"
  does, on the terminal); its `events.Fetching(name)` before each remote has no counterpart; and a
  `branch.<b>.remote` that holds a URL (`upstream_remotes` leaves out only `.`) makes `--multiple`
  exit 128, fetching none, where the loop fetched each.
- `remote_refs(git, remote, patterns=(), *, heads=False, symrefs=False, env=None)`: what a
  remote has, from one `git ls-remote`, as a `RemoteRefs` (each ref's id, and with `symrefs`
  each symbolic ref's target). git-stack replaces `ls-remote --symref <remote> HEAD`
  (`git_stack/git.py:1087`, reading `symrefs["HEAD"]`), its probe at a push URL (`1202`,
  passing its `GIT_CONFIG_COUNT` rewrite as `env`) and `ls-remote --heads -- <remote> <refs>`
  (`git_stack/stack.py:3036`, `3666`).
- `remotes(git, names=None, *, fetch_urls=True, push_urls=True)`: by remote, the URLs git
  fetches it from and pushes it to (`RemoteUrls(fetch, push)`, `()` for a kind not asked
  for), rewritten as git rewrites them (`insteadOf`, `pushInsteadOf`), from `git remote
  get-url --all` and `--push --all` (a process for each remote and kind: `git remote -v`
  gives only a remote's first fetch URL); `[]` gives `{}` with no process, and `names=None`
  every remote `git remote` lists (one process more; with neither kind of URL, just the names,
  from that one process). git-stack replaces `remote get-url --push --all`
  (`git_stack/git.py:1131`) and `remote get-url` (`git_stack/adapters/github.py:1981`), and
  can drop its own reading of `insteadOf`, `pushInsteadOf` and `pushurl`
  (`git_stack/git.py:353-370`, `580-610`, `1110-1190`) for comparing what git gives with the
  configured URLs; move-forward, `git remote` and a `remote get-url` for each
  (`src/move_forward/plugins/github/setup.py:34`, `36`) with `remotes(git, push_urls=False)`
  (1 + N processes, as now); and git-stack's `git remote` (`git_stack/git.py:1006`, names
  only) with `list(remotes(git, fetch_urls=False, push_urls=False))` (1 process, every remote
  git lists). Asked for URLs, it takes only a remote the repository's own config names,
  unlike `fetch` and `remote_refs`.
- `status(git, *, untracked=, ignored=, ignore_submodules=, renames=, branch=)` reads a
  worktree's status from one `git --no-optional-locks status --porcelain=v2 -z`, which
  doesn't refresh the index, so a `ReadOnlyGit` offers it: typed entries (`Changed`,
  `Renamed`, `Unmerged`, `Untracked`, `Ignored`, with a `SubmoduleState`), and with
  `branch`, HEAD's commit, branch, upstream and ahead/behind counts. `worktrees(git)` lists
  the repository's worktrees from one `git worktree list --porcelain -z` (`Worktree`: path,
  HEAD, branch, bare, detached, and the reasons it's locked or prunable). A tool replaces its
  `git status --porcelain` runs and parsers (emptiness becomes `not status(...).entries`),
  and its `git worktree list --porcelain` runs and parsers.
- `reflogs(git, *refs)` reads many refs' reflogs with one `git log --walk-reflogs`: by each
  ref as given (a full name, `HEAD` or `refs/...`: ValueError otherwise), its entries newest
  first, each a `ReflogEntry` (index, the commit's id, who moved the ref, and git's message
  as written); [] for a ref with no reflog. It replaces git-stack's one `log
  --walk-reflogs` per branch in `reflog_tips` (`git_stack/git.py:1233`, `entry.id` for `%H`)
  and `finished_rebase` (`git.py:1242`, which compares `entry.message` with its `rebase
  (finish): ...` text itself), both given `refs/heads/<branch>` already, so a tool can read
  all its branches' reflogs at once. Unlike those, run with `check=False`, a ref that names
  nothing raises `UnknownRevisionError`, failing the whole call: a tool passes only refs
  that exist, or catches it.
- `is_ancestor(git, ancestor, descendant)`, `merge_bases(git, a, b, *more, all=False,
  octopus=False)`, `independent(git, *commits)` and `fork_point(git, upstream, commit)` ask
  `git merge-base` (`--is-ancestor`, plain or `--all` and `--octopus`, `--independent`,
  `--fork-point`) with typed results: a bool, a list of ids (one, unless `all`), a list of
  ids, an id or None. `merge_bases` of more than two commits is one answer, as git gives it.
  git's no (exit 1) is False, [] or None; any other failure raises (`UnknownRevisionError`
  for a name that names nothing, `WrongTypeError` for one that names no commit). They replace
  a tool's `ok`/`succeeds("merge-base", "--is-ancestor", ...)` (git-stack `git_stack/git.py:679`,
  `700`, `705`; git-recommit `git_recommit/git.py:141`; move-forward
  `src/move_forward/plugins/git/actions.py:275`), `run("merge-base", ...)` (git-stack
  `core.py:1087`, `stack.py:3915`; git-recommit `revisions.py:35`), `--all` (git-stack
  `core.py:723`), `--independent` (`stack.py:4005`) and `--fork-point` (`stack.py:567`). A
  tool whose wrapper answered False or "" for a name that names nothing (git-recommit's
  `succeeds`; git-stack's `ok`, `git_stack/git.py:306`, which wraps `succeeds`, so its
  `is_ancestor` at `git.py:679` and `700`; and its `check=False`) catches
  `UnknownRevisionError` where it relied on that. `fork_point` gives None for a full id the
  repository lacks, of which git says nothing, and raises for an error git reports reading
  upstream's reflog. git-stack's `core.py:723` and `check_ancestry`, which pass `env=` for
  one call, use a client made with that `env`.
- A failure whose stderr has git's wrong-type message (`error: object <id> is a <type>, not a
  <type>`, or `...: expected <type> type, but the object dereferences to <type> type`) and no
  other message the library knows raises `WrongTypeError` (a `GitError`) where it raised
  `GitError`, e.g. `merge-base --fork-point` of a tree, or `branch <name> <tree>`.
- `commits(git, revisions, *, max_count=None, reverse=False, topo_order=False, messages=False)`
  lists the commits a typed `Revisions` describes (includes, excludes, `merges`,
  `first_parent`, `cherry_pick`, `since`, `author`, `paths`), each a `Commit` (id, parents,
  author and committer `Signature`s with aware dates, subject, and the whole message if asked;
  a tool handles a `date` of None, for a commit that records no date or one a datetime can't
  hold), from one `git rev-list` given the revisions on stdin. `count` and `any_commit` ask the
  same with `--count` and `--max-count=1`. A tool replaces its raw `rev-list` and `log` calls
  that list, count or test ranges: e.g. `git.run("rev-list", "--max-count=1", "--merges",
  f"{base}..{tip}")` becomes `any_commit(git, Revisions(tip, exclude=base, merges=True))`,
  `--format=%H%x00%an...` with `--date=raw` becomes the `Commit`'s fields. `author` matches
  the author the commit records, with no mailmap, where `git log --author` reads one by default
  (log.mailmap); and the top of the worktree is the path `""`: `"."` matches nothing, so
  move-forward's derive.py, whose `PurePosixPath(path).parent` gives `"."` for top-level
  files, passes `""` for them.
- `changed_paths(git, diffs, *, renames=True, ignore_submodules=False, paths=(),
  pathspecs=())` lists the paths each of many diffs changes (`TreeChange`: status, path, old
  and new mode and object id, and a rename's old path and similarity), and `line_changes`, with
  the same arguments, how many lines each adds and removes per path (`LineChange`; None for a
  binary file). A diff is a commit, against its parent, or a pair (old, new) of commits or
  trees, each any revision. Two processes for all of them: a `CatFile` to resolve the names,
  and `git diff-tree --stdin -z`; so a `FakeGit` can't answer them. Renames are found by
  default, as porcelain `diff` and `log` find them (a rename is its new path alone), within
  `diff.renameLimit`. A tool replaces its per-diff runs: git-stack's `changes_something`
  (`git_stack/adapters/git.py:108`, `diff --quiet`: an empty list) and `changed_files`
  (`adapters/git.py:231`, `diff --name-only -z`), one per branch, by one call for all
  branches, and `batch_line_changes` (`git.py:741`) and its hand parser by `line_changes`;
  git-recommit's `match` (`git_recommit/session.py:194`, `pathspecs=`, `renames=False`) and
  `_old_commits`' `diff-tree --stdin` and parser (`oldcommits.py:138`, `renames=False`, with
  `commits()` for each commit's author); move-forward's `_my_dirs`
  (`src/move_forward/plugins/git/client.py:306`) and git-stack's `disjoint_source_paths`
  (`git_stack/integrations.py:780`, `renames=False`), `log --name-only` and `--name-status
  -z`, by `commits()` and `changed_paths` of their ids, which give the same paths (a merge's,
  which `log` doesn't list by default, aren't listed either).
- `tree_entries(git, tree, paths=(), *, recursive=False)` lists a tree's entries (`TreeEntry`:
  mode, type, object id, path from the top), from one `git ls-tree -z --full-tree`, its paths
  taken literally. A tool replaces its raw `ls-tree` runs and parsers: git-recommit's
  `add_unchanged` (`git_recommit/session.py:333`, run per file: one call with all the paths
  instead) and `_trees` (`oldcommits.py:255`, `recursive=True`), and git-stack's
  `disjoint_source_paths` listing (`git_stack/integrations.py:801`).
- `refs()` takes for-each-ref's filters, `contains`, `no_contains`, `merged`, `no_merged` and
  `points_at`, and its order, `sort` (`SortKey`s, the first deciding) and `count`; and fills
  in typed `Ref` attributes when asked, in the same one process: `track=True` gives `track`,
  a `Track(ahead, behind, gone)` as git says it (`%(upstream:track)`); `push_track=True`,
  `push_track` (`%(push:track)`) and `push`; `remotes=True`, `upstream_remote`,
  `upstream_remote_ref`, `push` and `push_remote`; `dates=True`, `committer_date`, a
  `datetime`; and `ahead_behind="<base>"`, `ahead_behind`, `(ahead, behind)`, from git 2.41's
  `%(ahead-behind:<base>)` (before 2.41, one `git rev-list --left-right --count` per ref).
  Calls without them run the same `git for-each-ref` as before. This replaces raw
  `for-each-ref` runs in tools: move-forward's branch listing and its `_TRACK_RE`
  (`src/move_forward/plugins/git/client.py:200`, which `track=True, remotes=True, dates=True`
  cover); git-stack's `local_branches` (`git.py:901`), per-branch `%(upstream:track)`
  (`git.py:1003`, `track=True` for all branches at once), `chain_to_restack`'s `--contains
  --merged` (`core.py:809`), `find_parent`'s `--merged --no-merged` (`stack.py:3992`), and
  its `rev-parse --abbrev-ref <b>@{upstream}` (`core.py:1153`, `1275`: `upstream`, which
  `refs()` always reads). An `ahead_behind` base that names nothing raises
  `UnknownRevisionError` on every git. A filter given None filters nothing: a tool whose base
  can be None (git-stack's `chain_to_restack`, `core.py:809`, whose `base` comes from config)
  handles that itself, rather than list every branch.

- `config_values(git, *keys, type=None)` reads keys' values as git reads them as a type
  (`ConfigType`: `git config --type`'s), the last of each, or None where a key isn't set,
  with one `git config --get-regexp` per call, so one per type. It replaces a tool's
  `git.run("config", "--type=bool", "--get", key, check=False)` and the like, which took a
  process per key, in git-recommit (`diff.renames`, `commit.gpgSign`, `commit.cleanup`,
  `core.commentChar`), git-stack (`merge.verifySignatures`, `stack.perfLog`,
  `stack.perfLogMaxBytes`, its GitHub stacks setting) and move-forward
  (`branch.<name>.remote`, `user.email`). Keys are as `config()` gives them: a tool writes
  `"commit.gpgsign"`, not `"commit.gpgSign"`, which finds nothing. A value git can't read as
  the type raises `GitError`, where `check=False` gave "".
- `color_enabled(git, key, *, stdout_is_tty)`: whether to color output, as `git config
  --get-colorbool` decides, replacing git-stack's `git.run("config", "--get-colorbool",
  "color.stack", tty, check=False)`.
- `push(git, remote, updates, *, atomic=False, set_upstream=False, no_verify=False,
  inherit_output=False)` makes many `PushUpdate`s (a target ref, a source or None to delete,
  per-ref `force` and `lease`) with one `git push`, and reports each destination and ref's status,
  including partial success and full old and new object IDs for ref updates when Git reports them.
  A destination whose push failed outright (e.g. an unpacker error) is reported with `done` False;
  a nonzero `returncode` while every listed destination is done and accepted means one failed
  before git reported any ref (e.g. a pre-push hook refused it), as `stderr` says. A `PushUpdate`
  whose source starts with `+` or is `""` raises ValueError: only `force` forces, and only None
  deletes. With `inherit_output`, git's stdin and stderr are the tool's, as `passthrough` gives
  them (progress, hints, the remote's messages, prompts), and `stderr` is None, so
  `PushResult.stderr` is `str | None`; its stdout is still captured for the report, with a
  pre-push hook's stdout before it, shown only once git is done. git-stack can replace
  `passthrough("push", ..., f"--force-with-lease={ref}:{tip}", remote, f":{ref}")`
  (`git_stack/git.py:1218`) with `push(git, remote, [PushUpdate(ref, None, lease=tip)],
  no_verify=no_verify, inherit_output=True)`, and `passthrough("push", "--atomic", ...)`
  (`git_stack/stack.py:3144`) with `push(git, remote, updates, atomic=True, ...,
  inherit_output=True)`, which also gives it each destination's report.

- Reads through libgit2 (pygit2), in-process: `Backend` and `NeedsGitError` (see "What a
  tool may need to change"), and `rev_parse` and `CatFile` answered in-process (see
  their entries there).
- Pass `performance=PerformanceRecorder()` to a client to collect in-memory events
  with monotonic start and end times. Share a recorder across clients or threads.
  `read_only()` carries it forward, and `recorder.events` gives an immutable snapshot
  in start order. A typed read that consults Git or pygit2 records a `read` event.
  A fully cached answer records nothing.
- A `process` event records a Git launch, with a PID for a successful launch and
  `end=None` until the exit is observed. A native pygit2 read has no subprocess
  event. CatFile records active startup, exchanges, and shutdown as `process_work`
  intervals. Use those intervals for CatFile wall time so idle gaps in the persistent
  process's lifetime stay out of the total. Take the union of overlapping intervals
  when combining read and subprocess times.
- `ReadOnlyGit.cdup()`, as `git rev-parse --show-cdup` gives it, asked with `prefix()` (#67).
- `git_dir`, the client's own git directory (a linked worktree's own, not the main one), asked
  with `git_common_dir` (#50, #65, #69).
- `git_paths_and_head`: `git_paths`, and what HEAD points at (`Head`: a ref's full name,
  detached, or unknown, as for an unborn branch), from one `git rev-parse` (#58).
- `merge_trees` and `MergeResult`: many pairs of commits (full ids) merged as `git merge-tree
  --write-tree` merges each (git 2.38 or newer, else `GitError`), with one `git merge-tree
  --stdin` from 2.39 (on 2.38, one process each): whether each is clean, its tree and its
  conflicted paths, or why git couldn't merge that pair. It takes a `Git`, as merge-tree
  writes objects (#59).
- `Merge(ours, theirs, base=None)`, which `merge_trees` takes as well as pairs, in the same
  one process: a merge with its own merge base (git 2.40's `merge-tree --stdin` line `<base>
  -- <ours> <theirs>`, else `GitError`), so a cherry-pick of commit C onto ours is
  `Merge(ours, C, base=<C's parent>)`. git-stack can replace `is_rebased_copy`
  (`git_stack/git.py:1345-1372`: `show`, `apply --3way` and `write-tree` per commit) with one
  `merge_trees` of `Merge(<the previous upstream commit, or new_base>, <commit>,
  base=<commit's parent>)` for every commit, comparing each tree with the upstream commit's.
  That is close to what it does now, not the same: for a merge commit among its commits, `git
  show` prints a combined diff (often empty, so nothing is applied) where the Merge brings in
  the second parent's changes, and merge-ort finds renames, which `apply --3way` doesn't; its
  tests should cover both. (Its other raw `merge-tree --write-tree` runs, `git_stack/git.py:1258`,
  `1294` and the one per merge from `1308`, need no base: `merge_trees` already takes them, once
  git-stack resolves their branch names to ids and gathers calls now made one at a time.)
- `Git.write_configs`'s changes: `ConfigSet`, `ConfigUnset` (with a `value`, only that value,
  as `--unset --fixed-value`) and their union `ConfigChange`, and `ConfigResult` (`CHANGED`,
  `NOT_FOUND`, `SEVERAL_VALUES`) (#61, #64).
- `Git.read_only()`: a `ReadOnlyGit` (not of the client's class, so a subclass's `process`
  doesn't see its processes) with the client's settings, sharing what git told the client of
  where things are; a `ReadOnlyGit`'s gives itself (#55, #70).
- `FakeGit().read_only()`: a `ReadOnlyGit` that answers from the fake's responses and records
  in its `calls` (through `FakeGit`'s own `process`, not a faked subclass's) (#55, #70).
- `object_id_length=` (40 or 64) on `Git`, `ReadOnlyGit` and `FakeGit`: a tool that knows the
  length gives it, and `object_id_length()` starts no git (#50).
- `process_groups=False` on `Git`, `ReadOnlyGit` and `FakeGit`: git never gets a process group
  of its own, so a command with a timeout starts faster without a terminal, but what git
  started isn't stopped with it (#52).
- `hash_blob_at(..., paths_from_top=True)`, for a path from the top of the worktree, as git
  reports one, from a client in a subdirectory (going up by `cdup()`), as `patch_ids` has
  (#50, #67).
- `NoAnswerError`, the base of `GitTimeoutError` and `NotStartedError`: git gave no answer.
  It isn't a `GitError` (#54).
- `WrongTypeError`, a `GitError` whose `expected` and `found` say which type git wanted and
  which it found (#50).
- `CorruptObjectError`, a `GitError` for an object git found damaged as it read it (#50).
- `MissingObjectError`, a `GitError` for an object a partial clone lacks and couldn't fetch,
  from git 2.39 (#52, #55).
- `UnknownRevisionError.reason`: from `CatFile`, why the name names nothing, as git said it
  (without its warnings), or "" when it gave no reason (as for most names); from other
  commands, their `stderr` (#53).
- `ObjectInfo.warnings`, from `CatFile.info`: what git warned of the name, e.g. "warning:
  refname 'main' is ambiguous." (#53).
- `ObjectType`, the types `CatFile.read` takes, exported from `git_client` (#50).
- `OperationInProgressError`, a `GitError` for a command git refuses to start because a merge,
  cherry-pick, revert, rebase or `git am` hasn't finished, its `operation` (an `Operation`,
  exported from `git_client`) the one git names (`"merge"`, `"cherry-pick"`, `"revert"`,
  `"rebase"` or `"am"`); and
  `UnmergedPathsError`, a `GitError` for one git refuses because the index has unmerged paths,
  which `git stash pop`'s conflict leaves too, with no operation to continue or abort: a tool
  doesn't tell the user to `--continue` or `--abort` for it. Raised from what git says, so not
  with `inherit_output` (a plain `GitError`). git doesn't refuse every write during another
  operation (the README's "Porcelain writes" says which it does), so they replace git-stack's
  `operation_in_progress()` (`git_stack/git.py:906`, which looks in the git directory itself)
  only before a write git refuses, e.g. a `switch` or a `rebase`, with captured output: attempt
  it and catch them. They don't replace the checks before commands that write only
  git-stack's config (`ensure_no_operation_in_progress`, `core.py:392`, from `stack.py:430,
  504, 614, 815`; `settle_waiting`, `core.py:575`), the integration worktree's when a build
  starts again (`integrations.py:917`), or those after a failed rebase or cherry-pick, or an
  abort, that ask whether it left something stopped (`core.py:675, 864, 1049`,
  `integrations.py:972`): a stop that's neither a conflict nor an empty cherry-pick still
  raises a plain `GitError`. git says whether an operation is in progress only in `git
  status`'s long format, for people, with no machine-readable command; a typed read of it (the
  long format's state line, or `cat-file --batch-check` of `MERGE_HEAD`, `CHERRY_PICK_HEAD`,
  `REVERT_HEAD` and `REBASE_HEAD`) is a separate decision, not made here, so git-stack keeps
  its own check there.
- `EmptyCherryPickError`, a `GitError` for a cherry-pick stopped by a commit that makes no
  change (empty, or its change already in HEAD, even with `allow_empty`), from git's message,
  so with captured output; not for a rebase's pick, which git says to skip with `git rebase
  --skip` (a plain `GitError`). It replaces the check in git-stack's `pick_step`
  (`integrations.py:897`, `operation_in_progress()` and `diff --cached --quiet HEAD` after a
  failed `cherry-pick -x --allow-empty`): catch `EmptyCherryPickError` and `skip(git,
  "cherry-pick")`.
- A stopped operation as an object holding its client: `StoppedRebase(git)`,
  `StoppedCherryPick`, `StoppedRevert`, `StoppedMerge` and `StoppedAm`, whose `continue_()`,
  `abort()` and `skip()` (not a merge's) call those functions, passing `inherit_output`,
  `stdout` and `timeout`, `edit` to a merge's and a revert's `continue_`, and `committer` to
  the methods that go on (and `author` to a merge's and a revert's); they take no `env`.
  Making one reads nothing: `rebase_in_progress` and the like give the one in progress. No
  tool has to change; git-stack's raw `cherry-pick --skip` (`integrations.py:898`) can become
  `StoppedCherryPick(worktree).skip()`, and its `ok(command, "--abort")`
  (`integrations.py:969`) `StoppedMerge(worktree).abort()` or
  `StoppedCherryPick(worktree).abort()`, catching `GitError` where `ok` gave False.
- `bisect_good(git, *commits)`, `bisect_bad(git, commit=None)`, `bisect_skip(git, *commits)`
  and `bisect_reset(git, commit=None)`, one `git bisect` each (`good` and `skip` take many
  commits in one), the steps returning a `BisectStep`: the `next` commit to test (checked
  out), the `first_bad` once found, with only skipped commits left the `candidates`, or, for
  a merge base marked bad (git's exit status 3), the `bad_merge_base`. `bisect_reset`
  without a bisect does nothing, as git does. `bisect_start` returns a `Bisect` holding the
  client and what git said as it started (`first_step`, which stays as it was), whose `good`,
  `bad`, `skip` and `reset` call those; `Bisect(git)` is the one in progress. No tool has to
  change.
- `TemporaryIndex(git, path=None)`: an index other than the repository's for `add`,
  `update_index`, `read_tree` and `write_tree` (see "What a tool may need to change").
- `config_list`, `config_get`, `config_get_colorbool`, `for_each_ref` and `merge_tree` take
  `timeout=`, the seconds each git process they start may run, in place of the client's, as
  every other typed function does.
- `for_each_ref`'s `contains`, `no_contains`, `merged`, `no_merged` and `points_at` each take
  one revision or several, as git takes each of those options more than once: a ref is kept if
  it matches any of `contains`', `merged`'s or `points_at`'s revisions, and only if it matches
  none of `no_contains`' or `no_merged`'s. One revision, or None for no filter, is unchanged.
  An empty `contains`, `merged` or `points_at` raises ValueError, as `count=0` does: matching
  one of no revisions keeps no ref, where git, given none of the option, keeps every one, so a
  tool whose filter can come out empty (`merged=the_branches_it_found`) says what it means for
  that case rather than get them all. An empty `no_contains` or `no_merged` keeps every ref,
  which is what excluding none of them means.
- `Plan` (`git_client.plan`), new: a tool adds typed operations as nodes, each named after
  the typed function it calls, and `execute()` runs them as if one at a time in the order
  added, in as few git processes as git's batch forms allow (reads hoisted up to the writes
  they depend on, a round's nodes of one kind batched, independent gits in threads, and
  libgit2's in-process reads under `Backend.SMART`). Nodes are futures (`get()`, `done`,
  `error`), take other nodes as arguments (`Map` derives values), and order writes with
  `after=` or `plan.sequence`. Its node families cover every git operation git-stack runs:
  config (`ConfigValue`, `WriteConfig`); refs (`RevParse`, `RepositoryPath`, `ForEachRef`,
  `SymbolicRef`, `CheckRefFormat`, `Var`); history (`IsAncestor`, `MergeBases`,
  `Independent`, `ForkPoint`, `RevList`, `RevCount`, `Reflog`, `PatchId`); trees and objects
  (`DiffTree`, `LsTree`, `MergeTree`, `ReadObject`); ref writes (`UpdateRef`, `VerifyRefs`,
  `BranchCreate`, `BranchMove`, `BranchDelete`, `BranchSetUpstream`, `SymbolicRefWrite`);
  remotes (`Fetch`, `LsRemote`, `Remote`, `Push`); porcelain (`Switch`, `Reset`, `Merge`,
  `CherryPick`, `Revert`, `Rebase`, `Commit`, `Sequence`); and worktrees (`Status`,
  `InProgress`, the `*InProgress`, `RepositoryState`, `WorktreeList`, `WorktreeAdd`,
  `WorktreeRemove`). Nodes whose names are `git_client`'s for something else (`ConfigValue`,
  `Push`, `Reflog`, `Merge`, `Commit`, ...) are imported from `git_client.plan`; `git_client`
  exports `Plan`, `PlanError`, `ExecutionException`, `NotExecuted`, `PlanState`,
  `OperationStopped`, `ConflictingPushes` and `CostReport`. The first failure halts the plan
  with `ExecutionException` (its `state`: what ran, failed, didn't run or was interrupted, and
  what can't be undone); `execute()` again resumes; a stopped rebase, merge, cherry-pick or
  revert fails its node with `OperationStopped`. `reorder=` and `safe_hooks=` relax its
  optimizations, `report()` estimates its costs, and `with Plan(git) as plan:` logs at debug
  level the reads nothing used. Node classes of a tool's own aren't supported yet. See the
  README's Plans. Nothing to change for existing tools.
- `str(plan)`: a plan's schedule (batches, threads), predicted before `execute()` by the code
  that schedules it, as `report()`'s estimate now is, and after it, what ran and each outcome.
- `plan.execute(dry_run=True)`: runs the plan's pure reads (and `Map`s) that no skipped write
  precedes, skips every write ("would run", `PlanState.would_run`), and `str(plan)` then shows
  each write with its arguments resolved; a `Fetch` runs git's `fetch --dry-run` (git 2.41+),
  reporting what it would update. A dry run runs none of the user's hooks.
- `fetch(dry_run=True)`: `git fetch --dry-run`, reporting each ref's old and new id; it moves
  no ref, writes no FETCH_HEAD, runs no hook and starts no maintenance (objects arrive).
- `apply` (`git apply`, `--cached`, `--3way`), `TemporaryIndex.apply` and `PatchFailedError`.
- `diff_tree(git, Revisions(...))`: each commit of a walk's changes, by id (`git log --raw`).
- `StoppedRebase.branch()`: the branch a stopped rebase rebases.

### Changed

- A `ReadOnlyGit`'s reads but `config_list` run with `-c core.fsmonitor=false`, so no
  `core.fsmonitor` hook runs as git reads the index for a name such as `:path` (in
  `rev_parse` and `CatFile`); `git_calls` records the command without it (#55, #70).
- The subprocess path of `rev_parse` takes one process for all its names, and one more for
  the names after each that cat-file exits on (e.g. `main@{upstream}` with no upstream),
  where a name it exited on took a second process of its own (#54).
- With a shared cache, threads that ask `object_id_length()` at the same time
  can reuse one Git process's answer (#54).
- Starting git costs less, a command with a timeout most: the environment built for git is
  kept until `os.environ` changes, and whether the tool has a terminal is asked once per
  process and session (#52).
- `patch_id` reads no user's or system's attributes (`-c core.attributesFile=`,
  `GIT_ATTR_NOSYSTEM=1`), so its ids match across users; a `FakeGit` test responds to its
  `log` with that `-c` after the others (see the README).
- A `CatFile` looks for replace refs once until it's closed or its process starts, as its
  process reads them once, where each in-process request listed every ref (about 8ms with
  20,000 refs): one made after its first in-process answer is seen once it's closed.
- Testing: the plugin clears what `git rev-parse --local-env-vars` lists, which
  `GIT_ENVIRONMENT_VARIABLES` no longer repeats.

### Fixed

- `config_get` finds a key as `git config --get` does (section and name in any case, the
  subsection as written), keyed as given: `"stack.perfLogMaxBytes"` found nothing.
- `PushUpdate` raises ValueError for a `target` that's empty or holds a `:`, and
  `FetchRefspec` for a `destination` holding a `:`, which git read as another part of the
  refspec (or of `--force-with-lease`).
- `verify_pack` takes an index whose path starts with "-" as a path (after `--`, and from
  "./", as verify-pack hands it on to `git index-pack` without `--`), where git read it as an
  option.
- A `NeedsGitError` unpickled (e.g. from a worker process) has its message once, where its
  prefix ("libgit2 can't answer as git would: ") came twice.
- `CatFile.read` from a `Backend.LIBGIT2` client raises NeedsGitError for a SHA-256 id, which
  libgit2 can't read, where it ran git, though that backend never falls back.
- `skip` (and `sequence(..., "skip")`, and each operation's `action="skip"`) opens no editor
  (`GIT_EDITOR=":"`), as `continue_` already didn't: going on past a revert started with
  `edit`, git opened the editor on each commit after.
- `commit(amend=..., author=...)` gives the commit that author (`--reset-author`): git kept
  the amended commit's, ignoring the one given.
- `rebase(git, branch=...)` with no `upstream` and no `root` raises ValueError, starting no
  git: git took the branch as the upstream, rebasing HEAD onto it.
- `Revisions` (an include or exclude), `blame` (`end`, `start`), and `cherry_pick`,
  `revert` and `reset` raise TypeError, starting no git, for a `TreePath` or `IndexPath`: a
  path names no commit, and these commands walk, so git read a `..` in its path as a range
  (`rev_list` of `TreePath("HEAD", "x..main")` listed main's commits).
- `update_ref` raises ValueError, starting no git, for a `RefUpdate` whose ref is empty or
  holds a NUL, which ended the field in git's `-z` input: the rest was read as more commands
  (e.g. creating another ref), as `ref_transaction` already refused.
- `Git.write_configs` gives git each change's key (or sections) after `--end-of-options`:
  one starting with "-" was an option, so `ConfigSet("--unset", "a.b")` removed `a.b`; git
  now refuses it as a key (GitError). `Git.var` raises ValueError for a name starting with
  "-" (`var("-l")` listed every variable), starting no git.
- `blame` runs no textconv (`--no-textconv`): git ran the one a repository's config names for
  a file its `.gitattributes` marks, a program a `ReadOnlyGit`'s read of an untrusted
  repository started. Its lines are now the file's own, not the textconv's output.
- `update_index` raises `GitError` for a path git can't have in an index (e.g. one under
  `.git`, or on Windows one with a newline), where it returned as if it had set it: `git
  update-index --index-info` skips such a path, saying "Ignoring path", and exits 0. It still
  sets the other entries.
- `rev_parse(..., symbolic_full_name=True)` of an `Upstream` or `Push` that names nothing
  (e.g. a branch with no upstream) gives None on git before 2.41 too, where it raised
  `GitError`: that git exits 128 there, though asked to be quiet, where newer git exits 1.
- `Backend.LIBGIT2` (and so `Backend.SMART`) on Windows: `rev_parse`'s `git_dir`,
  `git_common_dir` and `show_toplevel` through a symbolic link are git's, a real path, where
  libgit2 gave the path through the link; and a recursive `ls_tree` of a tree with a path
  that isn't UTF-8 is git's, where it raised UnicodeDecodeError.
- `CatFile` no longer splits what git said at U+0085, U+2028 or U+2029, which a ref name can
  hold: a warning in `ObjectInfo.warnings` that quotes such a name is one warning, and
  `UnknownRevisionError.reason` keeps the name whole.
- Config writes recognize a busy lock on paths containing newlines, including with Git's
  performance or Trace2 logging enabled. Retries depend on the reason after the path, which
  can contain text shaped like an exit trace line. Bare performance traces and aliases that
  forward the config arguments also preserve the lock error type, including when Git logs
  fsync or Windows memory counters at exit.
- Cache keys preserve `..` after symlinks in repository paths, so a lookup through
  `link/..` cannot reuse the answer for its lexically normalized path.
- `repo_templates` copies repoint every remote URL as git reads it (`git config
  --get-regexp`, once per repository as the template is built), where the plugin's own
  reading of the config file missed an entry on its section's line and misread a value
  continued on the next line. A repository git can't read is copied as it is (#67).
- A `CatFile` request interrupted once sent (e.g. by Ctrl-C's KeyboardInterrupt) left its
  answer unread, to answer the next request: `resolve("HEAD")` could give another name's id.
  The next request now kills that process, and starts another (#53).
- `CatFile.close()`, and a CatFile's stopping when it's no longer used, could wait forever for
  a process that doesn't exit when its stdin closes (e.g. one waiting on a lazy fetch). It now
  closes the process's stdout too, and kills it if it hasn't exited within a second (#53).
- On Windows, an interrupt (e.g. Ctrl-C) gives git time to handle the Ctrl-C it got too, and
  remove its lock files (e.g. index.lock), before git and what it started are killed; a
  timeout still kills them at once (#52).
- Git, asked to stop on an interrupt, or (on Linux and macOS; on Windows a timeout still
  kills at once) past its timeout, has 5 seconds to exit before it's killed, where it had a
  quarter of a second: on a busy machine git can take longer than that
  to remove its lock files, and was killed first, leaving index.lock behind. Stopping waits
  only until git exits, usually within milliseconds; the 5 seconds are spent only on a git
  that doesn't exit when asked (e.g. waiting for an editor), and a second interrupt still
  kills it at once.
- On Windows, `CatFile.read` of a large object could hold up to about twice its size: the
  thread reading git's output read ahead of it without limit. It now holds at most 8 chunks
  (of at most 64 KiB each) that a read hasn't taken.
- A second interrupt while git cleans up after the first (e.g. Ctrl-C twice) kills git (and
  its group or tree) at once, where it skipped the kill and left them running (#52).
- A `PerformanceRecorder` records a `read` event for `format_patch`, as it does for every
  other typed read: it recorded only the git process the read started.
- `Revisions`' `paths`, `diff_tree`'s `paths` and `pathspecs`, and a `BlameRequest`'s `path`
  raise the library's own ValueError for a path holding a NUL, which git's command line can't
  hold, where subprocess raised its "embedded null byte" instead, and later: after a `cdup()`
  for `blame`, and after a CatFile had resolved every name for `diff_tree`.
- Every parameter typed `Sequence` that the library reads more than once raises TypeError,
  before starting git, for an iterable that isn't a sequence (a generator, a set), naming the
  parameter and saying to pass `list(...)` of it. A tool that passed an iterator got an answer
  read from one already emptied, with no error: `blame` gave [], `fetch` fetched the default
  remote (the very thing its "no remote" ValueError refuses), `rebase` stopped at none of its
  `stop_at` commits and ran through to the tip, a client's `ceiling_directories` left git no
  ceiling, and `diff_tree`'s `paths` filtered nothing; others reached a `len()` of the
  iterator and raised TypeError's "object of type 'generator' has no len()" once git had
  written the objects. Which parameters the library reads twice is its own business and
  changes with it, so a tool that holds an iterator passes `list(...)` of it to any
  `Sequence` parameter. A parameter typed `Iterable` (`push`'s and `update_ref`'s `updates`,
  `fetch`'s `refspecs`) is read once and still takes any iterable.
- `rev_parse(show_toplevel=True)` is git's where a worktree's own config sets `core.worktree`
  (`extensions.worktreeConfig`): libgit2 gave a linked worktree's own path.
- Testing: a template's repository inside a directory laid out as a bare repository, which git
  doesn't read as one, has its remotes repointed too: git, not the layout, says which
  directories are repositories.

## 0.0.2 (2026-11-17)

### What a tool may need to change

- Python 3.15 or newer is required, where 0.0.1 took 3.11: a tool's own `requires-python`
  must be `>=3.15` for uv to resolve this version.
- `Arg`, `EnvValue` and `Timeout` are `type` aliases: annotations take them as before, but
  they aren't the unions at runtime (no `isinstance(x, Arg)`; `Arg.__value__` is the union).
- A `Git` subclass that overrides `run` takes its new `strip` keyword (#21), and one that
  overrides `prefix` takes `timeout` (#23); a type checker flags the old signatures.
- `git_calls` gives `GitCall`s (lists of the arguments, with the `program`): an annotation
  of `list[list[str]]` becomes `list[GitCall]` (#26).
- `ConfigLockedError` is raised only while another process holds the lock (git's "File
  exists"). A lock file git can't make for another reason (a missing directory, no
  permission), or a section's rename or removal under a held lock, is a plain `GitError`
  (#34).
- A `Git` subclass that overrides `popen` takes its new `stderr` keyword and passes it on to
  `super().popen`: CatFile reads git's reasons there (#32).
- Captured commands no longer run with `LC_ALL=C`: git's own messages are still English
  (through `GIT_TEXTDOMAINDIR`), but the hooks, filters, gpg and ssh git starts keep the
  user's locale, and from git 2.39 `log --grep`, `-G`, `-i` and `git grep` match in the
  user's `LC_CTYPE`. A tool that overrode `environment` to keep its users' locale can drop
  the override (#28).
- A tool that overrode `process` and `popen` to start no git at shutdown can pass
  `stopping=` instead, and catch `NotStartedError` (#37).
- A tool that keeps a `CatFile` of its own client can make it with `weak=True`, so the two
  make no reference cycle; `CatFile.git` is now read-only (#31).
- Damage git finds only as it reads a name (e.g. a corrupt object) makes that name resolve
  to None in `CatFile`, as a name git exits on does, where a new process's first request
  raised `GitError` (#31).

### Added

- A `GitCall` (from the testing plugin's `git_calls`) has `directory`, the client's, which
  git ran in (`git -C <directory>`).
- `ReadOnlyGit`, a client that runs only commands that read, refusing any other command,
  option or environment variable (`ReadOnlyError`) before git starts. `Git` extends it, and
  `CatFile`, `config`, `refs` and `patch_ids` take one (#19).
- `run(..., strip=False)`, git's output as it wrote it, and `printable`, for text a tool
  stores or shows (#21).
- `succeeds`, whether git exited 0, where `ok` raises for a failure other than git's no
  (#22).
- `git_common_dir`, read without running git; `git_paths`, many `rev-parse --git-path`s in
  one process; and `ReadOnlyGit.prefix` (#23).
- `patch_ids(..., paths_from_top=True)`, for paths as git reports them (#24).
- Testing: `git_calls` records the program each process ran, and `FakeGit` takes `Git`'s
  keywords, so it can stand in for a tool's own `Git` subclass (#26).
- `Git.write_config(...)`: `git config`, tried again while another process holds the
  config's lock (#30).
- `merge_file`, a three-way merge of contents, and `hash_blob_at`, a blob as `git add`
  would store it at a path, through its filters (#29).
- `stopping=`, a client option (e.g. `event.is_set`): once it says so, no git starts and
  each command raises `NotStartedError` (#37).
- `CatFile(git, weak=True)`, holding its client by a weak reference (#31).
- `CatFile.verify(name)`: the id, or `UnknownRevisionError` with git's reason (e.g. no
  upstream configured), without another process; and `CatFile.read(object_id, type)`, an
  object of that type, peeled as `<id>^{type}` is, else a `GitError` (#32).

### Fixed

- A `GitError` with no exit status says "no exit status", not "timed out", which only a
  `GitTimeoutError` says (#20).
- Testing: tests' git no longer finds a repository above `tempfile`'s temporary directory,
  as it couldn't above pytest's (#25).
- `CatFile` starts no extra cat-file or rev-parse when git exits on a name (`@{u}` with no
  upstream, say), and its process stops when it's no longer used, rather than when the
  garbage collector runs (#31).
- `patch_ids(..., paths_from_top=True)` matches paths case-sensitively, even with
  `GIT_ICASE_PATHSPECS` set (#35).

## 0.0.1 (2026-11-16)

The first release: what git-stack, git-recommit and move-forward share for running git. It
has no dependencies, and needs Python 3.11 or newer and git 2.36 or newer.

### Running git

- `Git(directory, program=, env_var=, env=, timeout=)` runs git as `git -C <directory>`,
  starting it the quickest way each system allows (no working directory, `posix_spawn` where
  Python can use it). `find_git(env_var)` finds git on PATH, or where the tool's own
  variable says, skipping relative PATH entries and, on Windows, refusing a batch file.
- `run` (text, stripped), `run_bytes`, `ok` (exit 0 or git's no, 1), `passthrough` (git's
  output is the user's), `process` and `popen` (for a process that answers requests);
  `resolve` (an object id, or None) and `var` (git's variable, or None with no identity).
- Text passes to git as UTF-8 and paths as bytes, whatever the locale; output decodes with
  surrogateescape (`decode`), so `encode` gives back git's bytes. Commands whose output the
  library reads run with `LC_ALL=C`. `object_id_length` says whether ids are SHA-1's or
  SHA-256's.
- A timeout per client or per command (`CLIENT_TIMEOUT`, `Timeout`). Past it, or on
  Ctrl-C, git is stopped. On Linux and macOS it's first asked to, so it can remove its lock
  files, and without a terminal a command with a timeout runs in a process group of its own,
  so what git started (hooks, ssh) stops with it; on Windows, git and what it started are
  killed (`taskkill /T`). `GitTimeoutError` says it timed out.
- Every git process starts in `process` or `popen`, which a subclass can override.

### Errors

- `GitError`, with the command, exit status, stderr and stdout, and a subclass for each
  failure a tool may handle, read from git's message: `NotARepositoryError`,
  `UnknownRevisionError`, `ConfigLockedError`, `RemoteError`, `PushRejectedError` and
  `ConflictError`.

### Many answers, few processes

- `CatFile`: one long-lived `git cat-file --batch-command` for every lookup (`info`,
  `resolve`, `read`), started again if it exits.
- One process each: `config` (every entry, with `config_key` for git's key names), `refs`
  (refs with their upstreams, symbolic refs and any `for-each-ref` fields), `patch_ids` (for
  many commands, whatever the user's log and diff config), `hash_blobs`, and `update_refs`
  (one transaction, all or none).

### Testing a tool that runs git

- `git_client.testing`, a pytest plugin: every test's git gets a config of its own and is
  cut off from the user's (no global or system config, no network, no background
  maintenance), and runs the real git (`real_git`).
- `repo_templates`: repositories built once per session and copied for each test, with
  their remotes repointed.
- Fixtures `git_config` and `git_config_text` (the tests' git config), `git_calls` (each
  git process a test starts), `fresh_find_git` and `outside_any_repository`; `FakeGit`, a `Git` that starts no process, for unit tests of
  the commands a tool runs.
