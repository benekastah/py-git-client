# Roadmap

What's left to build in py-git-client. Only what's still to do lives here: when something
is done, remove it in the same change. What's wrong with what's built is in
[issues.md](issues.md).

- **Drop `quiet`, and let a client stop suppressing output instead.** `quiet` is on five
  functions (`switch`, `reset`, `merge`, `commit`, `pull`, all in `porcelain.py`) and asks git
  to print less. But the library captures git's output and reads or discards it, so by default
  there is nothing for `--quiet` to spare the caller: it can only matter where output isn't
  captured, which is `inherit_output`. So the useful option is the other one — a client-level
  "don't suppress", for a tool that wants git's output to show as it would from a shell, in
  place of passing `inherit_output` to each call. `push` already takes no `quiet` and its
  docstring says why (there, `--quiet` would make a `PushResult` wrong, not just terser).

  Three things to settle when doing it, none of them assumed here:
  - **`inherit_output` inherits stderr but still captures stdout**, so whether `quiet` can
    ever matter depends on which stream each command's chatter uses. Measure it per command
    against real git rather than reasoning about it; an attempt to measure it while writing
    this entry gave results too inconsistent to record.
  - **`--quiet` isn't uniformly about output in git.** `git diff --quiet` means "exit 1 if
    there are differences" — a different operation. So a typed function must never map a
    `quiet` parameter straight onto `--quiet`; check each command's own meaning.
  - Removing a parameter from five public functions is a breaking change, so it goes in a
    breaking release.
- **Declared costs, checked by tests (after the Plan).** Each typed function declares what it
  costs, as a model rather than a number, since cost depends on the backend, the number of
  items and whether a repository needs a fallback: e.g. `@cost(git=Processes(1))` for a git
  command, `@cost(libgit2=Processes(0), fallback=Processes(1))` for an in-process read, and
  whether it batches (one process however many items). The Plan's cost model reads these to
  predict a plan's cost before running it. Two contract tests keep them true: every public
  function that runs git declares a cost; and representative calls under `Backend.GIT`,
  `SMART` and a forced fallback, with one item and many, measure processes (`git_calls`) and
  in-process reads (`PerformanceRecorder`) and must match the declaration. Composites declare
  their own total rather than derive it from the functions they call (their calls are often
  conditional), and the test checks it. Start with processes and in-process reads; I/O only
  if the Plan ever needs to tell two zero-process options apart.
- **A template that stands in for an existing repository.** `RepoTemplates.copy` copies only
  what `build` made, so a test module that wants its own template on top of a `repo` already
  made (e.g. a per-module fixture) needs extra plumbing; git-recommit's tests hit this.
- **`git apply --cached` in a `TemporaryIndex`.** git-stack's `is_rebased_copy`
  (`git_stack/git.py:1344`) applies each commit's patch (`git show --binary --full-index`)
  to a temporary index with `git apply --cached --3way`, through the raw runners and
  `GIT_INDEX_FILE`; typed `show` and `apply(index=)` would let it use a `TemporaryIndex`.
- **`rev_list` of one side of a symmetric difference.** git-stack's GitHub adapter
  (`git_stack/adapters/github.py:940`) runs `git rev-list --cherry-pick --right-only
  --no-merges a...b` through the raw runners, now private; `Revisions` has `cherry_pick` but
  no `right_only`/`left_only` (with step 3b's `SymmetricDifference`).
- **The stages of unmerged paths.** git-recommit reads `git ls-files --unmerged` for each
  conflicted path's stage blobs; `status`'s `Unmerged` entries give the paths and how each
  side changed them, not the blobs: `ls_files(unmerged=True)`, say, with the stages' modes
  and ids.
- **Batched ahead/behind counts of pairs.** `for_each_ref(ahead_behind=)` counts many refs against one
  base, and `push_track` against where git would push each; move-forward still runs one `git
  rev-list --left-right --count` per branch that tracks a local branch (rare), each against
  its own base (`<remote>/<branch>`, which git's `%(push)` names only under some
  `push.default`s); one process for several pairs would replace them.
- **More reads through libgit2.** `for_each_ref`, `rev_list`, `diff_tree` and `blame` are
  git processes yet, and so are `merge_base`'s `fork_point` and `octopus`, more than two
  commits, and two whose merge base is neither of them (pygit2 has no `git_merge_bases` to
  tell whether there are several); `reflog` too (git's `log -g` skips entries whose commit it
  can't read, which the parity needs worked out), and `worktree_list` (pygit2 gives no lock
  reason or HEAD per worktree). `rev_parse`'s `git_path` needs a path API pygit2 lacks, and
  its `git_common_dir` in a repository with linked worktrees, the common directory pygit2
  doesn't give. CatFile's `read` takes full ids, but in-process `info` of a name could give
  its content too.
- **Fold `repository_state` into the `*_in_progress` reads**, if the API audit agrees: they
  answer as git does from the same libgit2 state.
