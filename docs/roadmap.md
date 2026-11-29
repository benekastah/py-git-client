# Roadmap

What's left to build in py-git-client. Only what's still to do lives here: when something
is done, remove it in the same change. What's wrong with what's built is in
[issues.md](issues.md).

- **A template that stands in for an existing repository.** `RepoTemplates.copy` copies only
  what `build` made, so a test module that wants its own template on top of a `repo` already
  made (e.g. a per-module fixture) needs extra plumbing; git-recommit's tests hit this.
- **`git apply --cached` in a `TemporaryIndex`.** git-stack's `is_rebased_copy`
  (`git_stack/git.py:1344`) applies each commit's patch (`git show --binary --full-index`)
  to a temporary index with `git apply --cached --3way`, through the raw runners and
  `GIT_INDEX_FILE`; typed `show` and `apply(index=)` would let it use a `TemporaryIndex`.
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
