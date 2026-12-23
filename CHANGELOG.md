# Changelog

What each version of py-git-client changes for a tool that uses it. Versions are released
as git tags (`vX.Y.Z`), each with a GitHub release of its section; see the README's
"Releasing". The version `main` carries, not yet released, says "(unreleased)".

## 0.1.1 (unreleased)

### What a tool may need to change

A `Plan` runs for real once. A second `execute()` raises a `PlanError`, and so does a dry run
after a real one; dry runs themselves don't count, so a plan may be dry-run as often as a
caller likes, with nodes added between, before its one real run. A tool that resumed a failed
plan by calling `execute()` again now reads `state()` and makes a fresh plan of fresh nodes for
what is left, or wraps the work in a `Retry` and names the errors to have it tried again within
the one run. Resuming was what assumed nobody else had written the repository between the
failure and the retry, and it ran what was left as if nothing had changed since. A `Retry`'s
body plan still resumes, which is where that behaviour now lives.

Building a plan is linear again rather than quadratic in what its nodes reach: `plan.add`
claims the node and what it reads, stopping where the plan holds a node already, so adding a
chain of nodes one at a time no longer walks the whole chain each time (800 chained nodes:
0.17 seconds before, 0.0015 after).

`git_client.plan.github.PullRequest` gained a required `url` field, last, which a tool
reports for a pull request it made. A tool constructing one positionally passes it after the
id; one that only reads them is unaffected, since the read selects the field itself.

`git_client.plan.github.PullRequest` gained a required `id` field, GitHub's node id for the
pull request, which its writes take (GitHub's mutations name a pull request by id, never by
number). A tool constructing one positionally — in its own tests, say — passes the id last;
one that only reads them is unaffected, since the read now selects the field itself.

Three `PlanError` messages about an error boundary's body now describe any node that holds a
body, since `Retry` holds one too: "Error boundary nodes must be exclusive to their body" is
"A body's nodes must be exclusive to it", "Error boundaries cannot contain themselves" is
"A body cannot contain the node it belongs to", and "Error boundary inputs must have completed
before it runs" is "A body's inputs must have completed before it runs". A tool matching on any
of those texts changes it; the rules themselves are unchanged.

A node belongs to one plan: `plan.add(node)` now raises a `PlanError` for a node, anything it
reads, or an `ErrorBoundary` body's node, that another plan has already taken, where both plans
accepted it. A tool that gave a
second plan a node the first had answered was silently given the first plan's answer (the node
was a barrier the second never asked again), and one it had failed was simply run a second
time. Pass `Value(node.get())` to carry an answer from one plan to the next, and build a fresh
node for each plan's reads — two equal nodes are one group now (below), so there's nothing to
gain by sharing one. A `Value` still passes freely between plans, as do nodes the same plan
resumes. `Plan.sequence` no longer orders a node that is in another plan: its `after` is still
the node's own, so an order given after the plan was described changes what it predicts, but
both nodes must be that plan's.

`ConfigValue`, `TypedConfig` and `ConfigColorbool` take no `pure=`: purity is the class's
(`Node.pure`), since one node can't be pure and impure. A caller passing `pure=False` drops it;
nothing else changes, as every config read is pure. A read that had to be made for its own sake
would be a class of its own whose `pure` is False, and would be its own group.

Two nodes of one class given equal arguments are one group, so a plan answers them with one
git where it ran two: a tool needn't share a node object to be answered once, and can build
fresh nodes wherever it needs a read. `Node.batch_key` is the node's own fields by default (a
lifted argument unwrapped to the value it holds), where it was `id(self)`; a field that won't
hash leaves the node grouping with nothing, as before. `Effect` keeps one git each, so writes
are unaffected but for the six that key themselves already (`BranchDelete`, `Fetch`, `Push`,
`UpdateRef`, `VerifyRefs`, `WriteConfig`), and `Map` keeps one of its own, since it runs a
caller's function and may add nodes. Equal reads still never merge across a write that could
change them: a group never spans a round. `ConfigList` gains most — three of them ran `git
config --list` three times, and now read once.

Every variadic parameter of the public API refuses a collection given in place of its items,
with a TypeError naming the parameter and saying to spread it: `merge_base(git, commits)`
becomes `merge_base(git, *commits)`. The 19 are `rev_parse`'s names, `config_get`'s keys,
`for_each_ref`'s patterns, the commits of `merge_base`, `cherry_pick`, `revert`,
`bisect_good`, `bisect_skip`, `Bisect.good` and `Bisect.skip`, `reflog`'s refs, `hook_run`'s
args, `Plan.sequence`'s ops, and the plan nodes `CherryPick`,
`Revert`, `Independent` and `MergeBases` (commits), `ForEachRef` (patterns), `Remote` (names),
`UpdateRef` (updates) and `Map` (inputs). Such a call was broken already, but said so
unhelpfully or not at all: the typed functions raised from an unreachable branch
(`AssertionError`), or that a list has no `encode` or can't be a dict key, while a plan's node
kept the list until the plan ran, so the failure came far from the call that was wrong.
`write_configs` is the exception: a collection there is more often a change of the wrong shape
than one to spread, so it goes on saying what a change is.

Use `Plan(git, optimize=False)` for sequential execution without batching. The
keyword was previously `reorder`.

What git takes implicitly is now explicit: the current branch is given (`CurrentBranch()`),
and a call that left it out raises (TypeError, or ValueError naming what to give) rather than
let git choose; HEAD's commit is `Head()`, the default where git takes it (`reset(git)`,
`tag(git, name)`, `create="x"`, `ForkPoint(upstream)` and `bisect_bad(git)` work as before).

- Plan worktree nodes select their client through `WithGit(git, nodes)`. Replace a node's
  `git=client` argument with `plan.add(WithGit(client, [node]))`.
- `Upstream()`, `Upstream(None)` → `Upstream(CurrentBranch())` (`@{upstream}`); `Push()` →
  `Push(CurrentBranch())`; `Reflog(None, n)` → `Reflog(CurrentBranch(), n)` (`@{n}`), which
  raises `DetachedHeadError` where HEAD is detached rather than read HEAD's reflog as git
  does (`Reflog("HEAD", n)` is HEAD's). None raises TypeError.
- `Name("HEAD").upstream` / `.push` raise ValueError → `CurrentBranch().upstream` / `.push`.
- `parse_revision("@{u}")` (and `HEAD@{u}`, `@{push}`) gives `Upstream(CurrentBranch())`
  (`Push(...)`), and `parse_revision("@{2}")` `Reflog(CurrentBranch(), 2)`, where they gave
  `Upstream()` and `Reflog(None, 2)`.
- `CreateBranch(name, track=True)` (or `"inherit"`), at its default start point, now `Head()`,
  raises ValueError (and `create="x"` keeps meaning `CreateBranch("x")`): Head() names a
  commit, not a branch to track → `CreateBranch(name, CurrentBranch(), track=True)`, which git
  reads as it did "HEAD", tracking the current branch. With `track` None, a branch at `Head()`
  still goes to git as "HEAD", a plan's too, so `branch.autoSetupMerge=always` tracks HEAD's
  branch as before.
- An explicit None where it meant HEAD's commit (`reset(git, None)`, `tag(git, name, None)`,
  `CreateBranch(name, None)`, `ForkPoint(upstream, None)`, `bisect_bad(git, None)`, the plan's
  `Reset(None)` and `ForkPoint(upstream, None)`) raises TypeError → leave it out, or `Head()`.
  None anywhere a revision is taken raises TypeError naming `Head()`, before git runs.
- `switch(git, CurrentBranch())` raises ValueError before git runs (git refuses "HEAD").
- `rebase(git, upstream)` → `rebase(git, upstream, CurrentBranch())` (the branch checked out;
  `Head()` rebases HEAD's commit detached, as git does given "HEAD"); `rebase(git)` (git's
  own, with `--fork-point`) → `rebase(git, Upstream(CurrentBranch()), CurrentBranch())`;
  `rebase(git, root=True)` → `rebase(git, None, CurrentBranch(), root=True)`. A branch None,
  or an upstream None without `root`, raises ValueError; going on (`action=`) takes neither,
  as before. The plan's `Rebase` too.
- `pull(git)` → `pull(git, Upstream(CurrentBranch()))` (`git pull` alone); `pull(git,
  "origin")` (no branches) raises ValueError: give the branches, `pull(git, "origin",
  ["main"])`, or the current branch's upstream.
- `restore(git, paths, staged=True)` → `restore(git, paths, source=Head(), staged=True)`;
  `restore` without `staged` keeps None for the index.
- `bisect_good(git)` / `bisect_skip(git)` with no commit (and the `Bisect` methods) raise
  ValueError → `bisect_good(git, Head())`. `bisect_reset(git)` is unchanged (where the bisect
  started, not HEAD).
- Under `Backend.GIT`, a call given a `CurrentBranch()` runs one `git symbolic-ref --quiet
  HEAD` before its own git (a `FakeGit` test responds to it): under `Backend.SMART` and
  `LIBGIT2`, libgit2 reads HEAD in-process.

### Added

- `rebase` and Plan `Rebase` take `rebase_merges`: True recreates merge commits as it
  replays (`--rebase-merges=no-rebase-cousins`), False flattens them, and None (the default)
  follows Git's configuration. With `apply=True` it raises ValueError, as git's apply backend
  can't recreate merges.
- `PushResult.pushed` and `PushResult.deleted`: where a push left the remote's refs, as git
  named them — the state it reached rather than its account of the delta, so a ref the remote
  already had (`UP_TO_DATE`) is there with the ones the push wrote. A ref counts only where
  every destination git reported finished its report and said so, and a push that returned
  reached every destination. A plan's `Push` answers with its own ref the same way
  (`PushReport.pushed`, None where it deletes it), so two nodes pushing one ref say the same
  thing, where their statuses said `CREATED` and `UP_TO_DATE`. Nothing about either result's
  construction changed, and neither costs a git command: git's report names the refs in full.
  What they don't say is what each ref now points at — reading that would mean resolving each
  source here (see docs/roadmap.md).

- What git-stack's push needs of the GitHub nodes to run as one plan:
  `CreatePullRequest(maintainer_can_modify=...)`, the created pull request's `url` in its
  result, and `ClosePullRequest`, GitHub's `closePullRequest` as a write node (it takes the
  pull request as a node, as `UpdatePullRequest` does, and closes batch together).

- `GitHubQueries.select(fields, decode, *, number=..., root=...)`, a read of the caller's own
  GraphQL selection, batched with that client's other reads in its round: a field of the
  repository by default, the fields of one pull request with `number`, or a field of the query
  itself with `root` (a search of the viewer's pull requests, say). The selection is the
  caller's text spliced into a document shared with the round's other reads, so it must be one
  field (an alias names one), a selection GitHub refuses fails every read in that request, and
  the document takes no variables of the caller's — write what's needed into `fields`. The
  library doesn't read the text, so the node declares every field of the repository (narrowed
  to the pull request by `number`) and never hoists past a write of this plan's that it might
  be asking about.

- `RepositoryResource.field` takes None, for every field of the repository, as `number` already
  took None for every pull request. A tool that builds its own plugin resources may declare one.

- GitHub's stacks of pull requests as plan nodes, through a second transport,
  `GitHubQueries(rest=...)`: a call of a method, a path and a JSON body, answering the HTTP
  status and the decoded JSON rather than raising, since a status is an answer there and not
  only a failure. `github.pull_request_stack(number)` reads the stack a pull request is in, or
  None. `CreateStack(github, numbers)` links pull requests into one and answers
  `StackLink(stack=...)`, whose `stack` is None where the repository has no stacked pull
  requests at all — its 404 is a fact about the repository, so a tool asks once per push and
  carries on either way. `AddToStack(github, stack, numbers)` and `Unstack(github, stack)` act
  on a stack that is there already, so every refusal fails the node with GitHub's message, 404
  included. None of them batches, GitHub having no way to make several such calls at once.
  They write the repository's stacks as a collection, so a read of any pull request's stack
  waits for a write of any — which is what lets an unstack sit between a plan's other writes
  instead of needing a run of its own. A repository given no `rest` says so when one of them
  runs. See docs/plugin-plan-nodes.md.

- `CreatePullRequest` and `UpdatePullRequest` in `git_client.plan.github`: the pull-request
  writes, through the same injected transport as its reads, so they order against a plan's Git
  work by the resources they declare. A read of pull request 43 runs before an update of 42,
  while a read of 42 after it waits; order a creation behind the push that publishes its head
  with `after=(push,)`, since no push says which branch it publishes. `UpdatePullRequest` is
  GitHub's one `updatePullRequest` mutation, so it retargets and rewrites together, and takes
  the pull request as a node (the mutation names it by id, the resource by number: a read or a
  `CreatePullRequest` gives both), and its base, head, title and body may be nodes. A round's
  writes of one class for one client share one request with an alias each, as its reads do,
  since GraphQL runs a document's mutations one after another (two classes never share one: a
  plan groups by class first). Where one fails, the nodes whose aliases GitHub answered are
  still done and only the rest fail, and the chunks after a failing one aren't sent. Each gives
  back the pull request GitHub left, and in a dry run is skipped and reported as a write that
  would run. They run in the calling thread, serially with Git, until a node can declare
  blocking I/O apart from starting a process. See docs/plugin-plan-nodes.md.

- `Retry(body, on=ConfigLockedError, wait=exponential_backoff(0.5))`, a plan node that runs
  its body again where every failure is an error the caller named, up to `attempts` runs in all
  (2 by default), waiting what `wait` says between them (`linear_backoff`,
  `exponential_backoff`, or a callable of the caller's, taking the attempts made so far and
  giving seconds; `Wait` is the type of one, for a tool annotating its own). A wait longer than
  `LONGEST_WAIT`, or that isn't a number, is refused rather than left to `time.sleep`.
  `RetryPolicy(on, attempts, wait)` is the three as one object, passed as `policy=`, for a tool
  that settles its retries once and shares them; naming both `on` and a `policy` is an error.
  The library ships no policy and no node declares one: lock contention, the case that would
  justify one, is retried below a plan already. The body resumes, so an attempt runs the nodes
  that failed and those that didn't run, never what succeeded. Errors to retry are required, by
  `on` or by a `policy`, and a plan still retries nothing of its own: which errors are safe to
  run again is the caller's to say, since only the caller knows what its nodes leave behind when
  they fail. An interrupt ends the body's run as the `KeyboardInterrupt` or `SystemExit` itself,
  which `Retry` doesn't catch, so nothing is retried then; nor is a `PlanError`. `Retry` doesn't
  contain the failure it gives up on — `ErrorBoundary([Retry(body, on=...)])` does both.
  `Retry` is exported from `git_client` and `git_client.plan`, beside
  `ErrorBoundary`; the policy, the backoffs, `Wait` and `LONGEST_WAIT` from `git_client.plan`.

- A Plan dry run predicts direct `UpdateRef` writes and resolves their leases against earlier
  predicted writes, without moving any refs.

- A Plan's dry run answers the reads after a `Fetch`, `Switch`, `Reset` and the commits'
  writes as if they had run, where it can say exactly how (docs/plan.md, Dry runs). This
  includes the tip after a predictable fast-forward-only merge.

- `PerformanceRecorder(detailed=True)` adds Plan scheduling, Map callback, and libgit2 spans.
  Events identify the thread that recorded or launched the work.

- `patch_id` and Plan `PatchId` share patch generation and hashing across compatible
  path-filtered full-diff walks. Each walk keeps its own commit selection and order.

- History walks move large literal path lists to stdin while keeping line-break filenames
  intact. A command the OS refuses to launch because of its argument list raises
  `ArgumentListTooLongError`, a `NotStartedError`. Oversized Plan batches of independent
  nodes can split into smaller invocations, each with normal Git hooks.

- `WithGit(git, nodes)` scopes Plan nodes to a Git client for linked worktrees or different
  settings. Nodes using the same client object may batch across scopes.

- `Node.on_failure()` lets callers handle a node error while independent work continues.
  `ErrorBoundary` contains failures so later Plan nodes can still run. Reordering and batching
  apply within each boundary.

- Plan `ConfigList` reads all effective configuration values, including repeated keys.

- Plan `RefTransaction` verifies ref values under lock and can make a leased ref update
  in that same transaction.

- Plan `Fetch` can redirect inherited stdout with `stdout=`, for tools that reserve stdout
  for structured output.

- `Plan(git, restore_checkout=True)` attempts to restore the starting checkout after
  execution, including on failure.
- `CurrentBranch()`, the branch HEAD points at, always a branch: given to any function (in any
  revision object), it's git's current-branch form (`@{upstream}`, `@{push}`, `@{n}`,
  `rebase`'s no branch, "HEAD" alone), after one read of HEAD, which raises
  `DetachedHeadError` (a `GitError`, exported) before git runs where HEAD is detached. `Head()`,
  HEAD's commit (git's "HEAD"), detached or not, and the default where git takes HEAD's commit
  given none: `reset`'s commit, `CreateBranch`'s start point (so `create="x"`), `tag`'s
  target, `ForkPoint`'s commit and `bisect_bad`'s (a plan reads HEAD for each, as given).
- In a `Plan`, each is a read of HEAD where it's given (`ReadHead`, `plan.head`): ordered after
  the writes of HEAD before it (a `Switch`, ...), so `plan.add(Switch("feat"));
  plan.add(Push("origin", CurrentBranch()))` pushes feat. `Push` takes `CurrentBranch()` as its
  update.

- Plan nodes for what git-stack needs to run every git operation through a plan:
  `ConfigColorbool` (`config_get_colorbool`'s; one git per key, as git takes one);
  `RepositoryPath("git_path", name)` (`rev-parse --git-path`, a round's in one git); and
  `switch(warn_ambiguous_refs=False)` and the `Switch` node's, for a branch a tag shares a name
  with.
- Plan nodes can show git's output live: `inherit_output=True` on `Switch`, `Reset`, `Merge`,
  `CherryPick`, `Revert`, `Rebase`, `Commit`, `Sequence`, `Fetch` and `Push` gives git's
  progress and hook output (and stdin, for a hook's prompt) to the terminal as it runs. Such a
  node is a git of its own, and its round runs in the calling thread, one group at a time.
  `CherryPick` and `Rebase` accept `stdout=` with `inherit_output=True` so tools can reserve
  stdout for structured output.
- `Merge` accepts `quiet=` to control Git's `--quiet` independently of `inherit_output`.
- `ApplyPatches(tree, patches, three_way=...)`: a plan node that replays patches onto a tree in
  a temporary index of its own (read-tree, `apply --cached`, write-tree), giving the tree after
  each, or the patch that didn't apply as its result (`AppliedPatches`), for checking whether a
  branch's commits are a copy of another's. Replays of different branches run in parallel.
- `CompareReplayedTrees(tree, pairs)` compares a replay's intermediate trees in order and
  stops before reading the next patch when a tree differs. Comparisons ready together share
  one binary patch read at each step. A `Head()` or `CurrentBranch()` in its pairs is read
  where it's given, as in any node's arguments.

## 0.1.0 (2026-11-30)

Every git operation is now a typed function named after its git command, taking typed
revisions and options and returning parsed results; a client runs no command line of a
tool's. Reads go to libgit2 (pygit2) in-process where it answers as git would, else to one
git process. The README says how each function works and what it costs.

### What a tool may need to change

The old names here are 0.0.2's, or those of the development commits git-stack, git-recommit
and move-forward were locked to. They are removed with no aliases: a tool that imports one
fails at import.

Renamed or replaced:

- `refs(git, *patterns, fields=)` → `for_each_ref(git, *patterns, ...)`. `fields` and
  `Ref.fields` are gone (a tool that built a `Ref` drops its sixth argument): ask for the
  typed attributes (`track=`, `remotes=`, `dates=`, `short_names=`, ...).
- `config(git)` → `config_list(git)`; `config_key` is gone (see "Config" below).
- `update_refs` → `update_ref`; `RefUpdate(ref, new, old="")` raises ValueError: give None.
- `patch_ids(git, *commands, paths_from_top=)` → `patch_id(git, [spec, ...])` (see "Patch
  ids" below).
- `merge_trees`, `MergeResult` → `merge_tree`, `MergeTreeResult` (`MergeResult` is now what
  `merge` and `pull` return).
- `hash_blobs(git, contents)` → `hash_object(git, contents, write=True)`;
  `hash_blob_at(git, path, content, write=, paths_from_top=)` → `hash_object(git, [content],
  path=path, write=, paths_from_top=)[0]`.
- `git.resolve(name)` (on `Git` and `ReadOnlyGit`) → `rev_parse(git, name)[0]`, many names
  in one call; `CatFile.resolve` stays.
- `git_paths(git, *names)` → `rev_parse(git, git_path=[*names])`; `git_dir(git)` →
  `rev_parse(git, git_dir=True)`; `git_common_dir(path)` (or of a client,
  `git_common_dir(git)`) → `rev_parse(Git(path), git_common_dir=True)`, which asks git: it
  raises `NotARepositoryError` where it returned None, and follows `GIT_DIR`,
  `GIT_COMMON_DIR` and `GIT_WORK_TREE` in `os.environ`.
- `git_paths_and_head(git, *names)` and `Head` → `rev_parse(git, git_path=[*names])` and
  `rev_parse(git, "HEAD", symbolic_full_name=True)` (a branch's full name, "HEAD" when
  detached, None on an unborn branch).
- `git.write_config("k", "v")` → `git.write_configs(ConfigSet("k", "v"))`, and
  `("--unset", "k")` → `ConfigUnset("k")`, returning a `ConfigResult` for each (`NOT_FOUND`
  or `SEVERAL_VALUES` where git exits 5, rather than raise); raw arguments raise TypeError.
- `merge_file(..., options=[...])` → `style=` ("merge", "diff3", "zdiff3"), `favor=`
  ("ours", "theirs", "union") and `marker_size=`.
- `CLOSE_FDS` and `close_fds=` are gone: every git closes extra inheritable descriptors or
  handles.
- `ReadOnlyError` is gone: a `ReadOnlyGit` takes no command line, so nothing is refused.
- `native=` (on `ReadOnlyGit` and `read_only()`) → `backend=` (see "Reads through libgit2").
- `remember_for=` → `cache=GitCache()` (see "Caching").

**A client runs no command line of a tool's.** `Git`'s `run`, `run_bytes`, `ok`,
`succeeds`, `passthrough`, `process`, `popen`, `command` and `environment` are private: a
tool calls the typed function for each command. A subclass that overrides one of them, or a
test that patches `Git.process` or `Git.popen`, no longer sees anything: to see or count
processes, a test uses the testing plugin's `git_calls` fixture (each `GitCall` with its
`directory`), or a tool a `PerformanceRecorder`; to answer commands, a `FakeGit`. A test that
needs git's own answer, or a command with no typed function, runs git with `subprocess`.
`passthrough(*args, stdout=)` becomes the typed function with `inherit_output=True,
stdout=...` (`push` takes no `stdout`). A tool that ran `git stack ...` through a client runs
git-stack's entry point or API instead, with a timeout of its own. A `-c` option given for one
command has no typed form: a client's `config=` sets it, e.g. to turn off what `push` honors
from the user's config (`push.followTags`, `push.pushOption`, ...) or `fetch` (`fetch.prune`,
...), or `core.warnAmbiguousRefs` before a `switch`. The commands the tools ran become:

- `rev-parse` of names (`--verify` too) → `rev_parse(git, *names)`; `--abbrev-ref HEAD`,
  `--symbolic-full-name` and `branch --show-current` → `rev_parse(git, "HEAD",
  symbolic_full_name=True)`; `--show-toplevel`, `--absolute-git-dir` and `--git-path` →
  `show_toplevel=True`, `git_dir=True` and `git_path=[...]`; `show-ref --verify --quiet` →
  `rev_parse` (None for a ref that isn't there); `--abbrev-ref <b>@{upstream}` →
  `for_each_ref(..., short_names=True)`'s `upstream_short_name` ("" with none; it names a
  gone upstream too, which `track=True` reports).
- `merge-base` (`--all`, `--octopus`) → `merge_base(git, *commits, all=, octopus=)`;
  `--is-ancestor` → `merge_base(git, is_ancestor=IsAncestor(a, b))`, a bool (a name that
  names nothing raises `UnknownRevisionError`, where `ok` gave False); `--independent` →
  `independent=True`; `--fork-point` → `fork_point=ForkPoint(upstream, commit)`.
- `rev-list`, `log --format=...` and `show -s --format=...` → `rev_list(git,
  Revisions(...), max_count=, reverse=, messages=, short_ids=)`, whose `Commit`s have the
  parents, author, committer, dates, message and short id; `--count` → `count=True`; `log
  --walk-reflogs` → `reflog`; `rev-list --left-right --count a...b` → `for_each_ref(git, a,
  ahead_behind=b)`'s `ahead_behind`; `rev-list --cherry-pick --right-only --no-merges m...r` →
  `Revisions(r, exclude=m, cherry_pick=True, merges=False)`.
- `log --since --author --name-only` → `Revisions(since=, author=, paths=)` given to
  `rev_list`, and to `diff_tree` for each commit's paths. `author` ignores the mailmap, and
  `paths` are always from the top (`patch_ids`' `paths_from_top=` is gone): the top is `""`,
  not `"."`, which matches nothing.
- `diff` and `diff-tree` (`--quiet`, `--name-only`, `--name-status`, `--numstat`, `-p`) →
  `diff_tree(git, diffs, output="raw" | "numstat" | Patch(...))`; `ls-tree` → `ls_tree`;
  `cat-file` → `CatFile`; `mktree` → `mktree`; `commit-tree` → `commit_tree`;
  `merge-tree --write-tree` → `merge_tree`; `blame --porcelain` → `blame`; `hash-object` →
  `hash_object`.
- `for-each-ref` → `for_each_ref`; `branch` (create, `-d`, `-D`, `--move`,
  `--set-upstream-to`, `--unset-upstream`) → `branch` (below); `check-ref-format --branch` →
  `check_ref_format`; `symbolic-ref` → `symbolic_ref`; `update-ref --stdin` → `update_ref`,
  or `ref_transaction` to prepare and then commit or abort.
- `switch`, `reset`, `merge`, `cherry-pick`, `revert`, `rebase`, `commit`, `restore`,
  `pull` and `am` → the function of that name; their `--continue`, `--abort` and `--skip` →
  `continue_`, `abort` and `skip`; `checkout --detach --force` → `switch(git, target,
  detach=True, force=True)`.
- `status --porcelain`, `ls-files -u` and `diff --cached --quiet` → `status`; `worktree
  list`, `add`, `remove`, `prune`, `lock` → `worktree_list`, `worktree_add`,
  `worktree_remove`, `worktree_prune`, `worktree_lock`; `add`, `mv`, `ls-files`,
  `read-tree`, `write-tree` and `update-index --index-info` → `add`, `mv`, `ls_files`,
  `read_tree`, `write_tree` and `update_index`.
- `config --get` and `--type=...` → `config_get(git, *keys, type=)`; `--get-colorbool` →
  `config_get_colorbool`; `config --list` → `config_list`; `var` → `git.var(name)`;
  `stripspace` → `stripspace`; `hook run` → `hook_run`.
- `fetch`, `push` → `fetch`, `push` (below); `remote` and `remote get-url` → `remote`;
  `remote add`, `remote set-head` → `remote_add`, `remote_set_head`; `ls-remote` (`--heads`,
  `--symref`) → `ls_remote(heads=, symrefs=)`.
- `init`, `clone`, `tag`, `stash`, `replace`, `submodule add`, `format-patch`, `apply`,
  `bisect`, `pack-refs`, `repack`, `verify-pack` and `patch-id` → the function of that name
  (`stash_push`, `bisect_start`, ...).

**No environment in the API.** `Git`, `ReadOnlyGit` and `FakeGit` take no `env` and have no
`env` attribute, and no typed function takes `env` but `hook_run` (`push` neither). A
variable a tool set for every command is a client setting: `git_dir` (GIT_DIR), `work_tree`
(GIT_WORK_TREE), `object_directory`, `ceiling_directories` (a list), `config` (`{key:
value}`, for GIT_CONFIG_COUNT and its keys and values, after the environment's),
`global_config` (GIT_CONFIG_GLOBAL) and `literal_history=True` (GIT_NO_REPLACE_OBJECTS, with
empty GIT_GRAFT_FILE and GIT_SHALLOW_FILE). They're fixed when the client is made: to change
one, make another client, sharing the `GitCache`. GIT_INDEX_FILE is a `TemporaryIndex` given
as `index=` to `add`, `update_index`, `read_tree` and `write_tree` (or `with
TemporaryIndex(git) as index:` and its methods); GIT_AUTHOR_* and GIT_COMMITTER_* are
`author=` and `committer=` `Signature`s, with a date, on `commit_tree` and the porcelain
writes; a GIT_SEQUENCE_EDITOR that marks commits "edit" is `rebase(..., stop_at=[...])`. Any
other variable (GIT_TRACE, GIT_SSH_COMMAND, ...) a tool sets in `os.environ`. `FakeGit`'s
`Call.env` holds the settings' variables and the command's own, as text. No per-client
variable reaches the hooks git runs, as an override of `Git.environment` did: git-stack's
GIT_STACK_LOCK_HELD moves into its lock file's contents, which a nested git-stack reads.

**Revisions are objects, not git's syntax** (the README's "Revisions"). A `str` revision is
only a name: one holding `~`, `^`, `:`, `..` or `@{`, or "", "@", a leading `-` or a control
character, raises ValueError, starting no git, in every function that takes a revision,
`CatFile`'s `info`, `resolve` and `verify` and `rev_parse` included (they gave None or
`UnknownRevisionError` for a name with a line break, or ""). A ref whose name starts with
`-` is given in full (`refs/heads/-x`). The operators become:

- `x~2` → `Ancestor("x", 2)`; `x^`, `x^2` → `Parent("x")`, `Parent("x", 2)`; `x^{commit}`,
  `x^{}` → `Peel("x", "commit")`, `Peel("x")`.
- `x:path` → `TreePath("x", "path")`; `:path`, `:2:path` → `IndexPath("path")`,
  `IndexPath("path", 2)`.
- `x@{upstream}` (`@{u}`), `@{upstream}` → `Upstream("x")`, `Upstream()`; `x@{push}` →
  `Push("x")`; `x@{2}` → `Reflog("x", 2)`; `@{-1}` → `PreviousBranch()`; `@` → `"HEAD"`.
- `a..b` → `Revisions(b, exclude=a)`; `x --not y z` → `Revisions(x, exclude=[y, z])`;
  `a...b` → `SymmetricDifference("a", "b")` (in a diff, `MergeBase(a, b)`); `x^@` →
  `AllParents("x")`.

A revision a user typed is read with `parse_revision(text)`, or a walk's with
`parse_revisions`, into the objects; they raise ValueError, naming the form, for what they
don't read (a message search, a reflog date, `x^!`, `x^-`). `Name(...)` gives the operators
as methods.

**What reads give where a tool ran git with `check=False`.** `config_get` gives None for a
key that isn't set; `rev_parse` gives None for a name that names nothing, and with
`symbolic_full_name`, for an `Upstream` or `Push` that names nothing (no upstream); `git.var`
gives None where no identity is set (GitError for an unknown variable); `merge_base` gives []
for no merge base (`fork_point`, None); `reflog` gives [] for a ref with no reflog. They
raise `UnknownRevisionError` for a revision or ref that names nothing (`ls_tree`, `reflog`,
`merge_base` and its `is_ancestor`), and `ls_remote` raises `GitError` for a remote that
isn't there or can't be reached (no match is an empty result).

**Errors.**

- `GitTimeoutError` and `NotStartedError` are `NoAnswerError`s, no longer `GitError`s: a tool
  that catches `GitError` for any failure catches `(GitError, NoAnswerError)`.
- `WrongTypeError` (a name of the wrong type, e.g. a tree where git wants a commit) and
  `CorruptObjectError` (an object git found damaged) are raised where a plain `GitError` (or
  `UnknownRevisionError`) was, `CatFile` included, which gave None for a damaged object.
  `MissingObjectError` (git 2.39+) is raised for an object a partial clone lacks and couldn't
  fetch, where `RemoteError` was, or `CatFile` gave None.
- `CatFile.verify` and `read` of a name cat-file says only "missing" of raise an
  `UnknownRevisionError` whose `stderr` is rev-parse's (`fatal: bad revision '<name>'`): test
  `reason == ""`, not `stderr == f"{name} missing"`.

**Push.** `push(git, *args, env=)` → `push(git, remote, updates, *, atomic=, dry_run=,
set_upstream=, no_verify=, inherit_output=)`, each update a `PushUpdate(target, source,
force=, lease=)` (a None source deletes). It raises when git fails, where it returned the
report: `PushRejectedError` for a rejected ref, with the report as its `result`, otherwise the
`GitError` git's message names, with no report. `PushResult.stderr` is `str | None` (None with
`inherit_output`), and `PushDestination` has a required `done`.

**Branches and fetch.** `branch(git, delete=names)` (`DeleteBranches(names, force=True)` for
`-D`) returns `DeletedBranches`, which says which it deleted and why not the rest: it doesn't
raise for a branch git couldn't delete. `fetch(git, remotes, refspecs, *, prune=, tags=,
write_fetch_head=, dry_run=, inherit_output=, stdout=)` takes a sequence of remotes (a str
raises TypeError), refspecs as `FetchRefspec(source, destination, force=)` (`fetch .
<commit>:refs/heads/<b>` → `fetch(git, ["."], [FetchRefspec(commit, "refs/heads/<b>")])`),
and raises `FetchRejectedError` for a rejected ref, with its `result`.

**Rebase.** `rebase(git, None)` meant `--root`; now `upstream=None` is the branch's upstream,
as `git rebase` takes it, and a root rebase is `rebase(git, root=True)`. `rebase` flattens
merges (it has no `--rebase-merges`), with `stop_at` too, as `git rebase -i` does.

**Patch ids.** `patch_id` takes typed specs: `CommitPatches(Revisions(...), reverse=,
full_diff=, context=)` for a `git log -p` walk, or `DiffPatch(commit_or_pair, reverse=,
context=)` for a diff. Every patch is made the same whatever the user's config (`-M
--inter-hunk-context=0 --diff-algorithm=myers --submodule=short`, 3 lines of context unless
asked, `a/` and `b/` prefixes, full indexes, no user's or system's attributes), and a root
commit has one. So ids differ from 0.0.2's under config that changed them, where a tool
passed `--no-prefix`, for binary files, and for a merge in a `first_parent` walk (which has
no patch now): recompute stored ids.

**Config.** `config_list`'s keys are exactly what `git config --list -z` prints (section and
name lower-cased, the subsection as written): look up `"init.defaultbranch"`, not
`"init.defaultBranch"`, which finds nothing. `config_get` finds a key in any case git takes.

**Reads through libgit2.** pygit2 (`>=1.21.0,<2`, from wheels) is a required dependency; the
`pygit2` extra is empty, so `py-git-client[pygit2]` can be `py-git-client`. Clients take
`backend=`: `Backend.SMART` (the default: libgit2 in-process, and one git process where it
would answer differently), `Backend.GIT` (git alone, as before) or `Backend.LIBGIT2` (libgit2
alone, raising `NeedsGitError` where it can't answer as git would). `read_only()` keeps the
client's backend. In-process reads take no `timeout`, start no process for `git_calls` to
see, and record a `read` event with no process: a tool that needs every read to be a bounded
git process passes `backend=Backend.GIT`. `FakeGit` uses `Backend.GIT`.

**Caching** is opt-in: pass `cache=GitCache()` to `Git`, `ReadOnlyGit` or `FakeGit`. It
keeps `prefix()`, `cdup()`, `object_id_length()` and the repository's paths git gives
`rev_parse` until `cache.clear()` or `git.forget()`; `read_only()` and `copy.copy` share it.
HEAD, refs, config and objects are read afresh. Without one, a metadata read asks git only
what it was asked: a `FakeGit` test answers that smaller command.

**Clients and processes.**

- A client can't be pickled or deep-copied (TypeError); `copy.copy` still works. Clients
  are thread-safe: share one across threads. Errors are still picklable.
- A git asked to stop (an interrupt, or a timeout on Linux and macOS) has 5 seconds to exit
  before it's killed, not a quarter of a second, so it can remove its lock files: with a git
  that doesn't exit when asked, a timeout can raise `GitTimeoutError` up to 6 seconds late,
  and an interrupt can take 5 seconds longer.
- A `CatFile` whose client has a `timeout` holds each request to it, killing its process and
  raising `GitTimeoutError`, where it waited as long as it took.
- `ObjectInfo` has `warnings` (e.g. of an ambiguous name), which its equality includes:
  compare `id`, `type` and `size`.
- A parameter typed `Sequence` that the library reads twice raises TypeError for a generator
  or other iterator: pass `list(...)`. One typed `Iterable` takes any iterable.

### Added

The README describes each.

- Revisions and history: the revision objects, `Name`, `parse_revision`, `parse_revisions`;
  `Revisions`' `no_walk`, `merges`, `first_parent`, `cherry_pick`, `since`, `author` and
  `paths`; `rev_list` (`Commit`, `Signature` with `raw_date`), `reflog` (`ReflogEntry`),
  `merge_base` and its modes, `format_patch`, `blame` (`BlameRequest`, `BlameLine`).
- Names, refs and config: `rev_parse`'s modes; `for_each_ref`'s filters (`contains`,
  `no_contains`, `merged`, `no_merged`, `points_at`), `sort` (`SortKey`), `count` and typed
  attributes (`Track`, `push_track`, `remotes`, `dates`, `ahead_behind`, `short_names`);
  `config_get` (`ConfigType`), `config_get_colorbool`; `write_configs`' `ConfigAdd`,
  `ConfigRenameSection`, `file=` and `scope=`; `check_ref_format`, `symbolic_ref`,
  `ref_transaction` (`RefTransaction`).
- Diffs, trees and objects: `diff_tree` (of commits, pairs, `MergeBase`s or a walk's
  commits; `TreeChange`, `LineChange`, `FilePatch`), `ls_tree` (`TreeEntry`), `mktree`,
  `commit_tree`, `hash_object`, `merge_tree` of any revisions (it took full ids only; names
  are resolved by one CatFile first) and its `Merge` (with a merge base), `replace`,
  `replace_delete`, `apply`.
- Index and worktrees: `add`, `mv`, `ls_files`, `read_tree`, `write_tree`, `update_index`
  (`IndexEntry`), `TemporaryIndex`, `snapshot_tree`; `status` (a `ReadOnlyGit`'s runs no
  filter driver), `worktree_list`, `worktree_add`, `worktree_remove`, `worktree_prune`,
  `worktree_lock`.
- Branches and porcelain: `branch` (`CreateBranch`, `DeleteBranches` and `DeletedBranches`,
  `MoveBranch`, `SetUpstream`); `switch`, `reset`, `merge` (`MergeResult`, `MergeKind`),
  `cherry_pick`, `revert`, `rebase` (`RebaseResult`), `commit` (`Message`, `Amend`),
  `restore`, `pull` and `am`, each returning what it did, read from the repository, and
  raising `ConflictError` for a conflict; `sequence`, `continue_`, `abort`, `skip`;
  `inherit_output=` to leave git's input and output the tool's.
- Operations in progress: `in_progress` (git's, from `git status`), `repository_state`
  (libgit2's `RepositoryState`), and `rebase_in_progress`, `merge_in_progress`,
  `cherry_pick_in_progress`, `revert_in_progress`, `am_in_progress` and
  `bisect_in_progress`, giving a `StoppedRebase`, `StoppedMerge`, `StoppedCherryPick`,
  `StoppedRevert`, `StoppedAm` or `Bisect` to go on with, abort or skip; `bisect_start`,
  `bisect_good`, `bisect_bad`, `bisect_skip`, `bisect_reset` (`BisectStep`).
- Repositories and remotes: `init`, `clone`, `tag`, `stash_push`, `stash_pop`,
  `stash_create`, `submodule_add`, `pack_refs`, `repack`, `verify_pack`; `fetch`
  (`FetchRefspec`, `FetchResult`; `dry_run=`), `ls_remote`, `remote`, `remote_add`,
  `remote_set_head`; `hook_run` (`HookResult`), `stripspace`.
- Plans (`git_client.plan`, the README's "Plans"): a `Plan` runs typed operations, added as
  nodes, as if one at a time in order, in as few git processes as git's batch forms allow
  (reads hoisted, a round's nodes of one kind batched, independent gits in threads). Nodes
  are futures that take other nodes as arguments (`Map`), ordered by `after=` or
  `plan.sequence`, in families for config, refs, history, trees and objects, ref writes,
  remotes, porcelain and worktrees. A failed read fails alone, leaving only what needs it; a
  failed write halts the plan; either raises `ExecutionException` (its `PlanState`) as the
  run ends, and `execute()` resumes; `report()` estimates its costs, `str(plan)` prints
  its schedule and outcomes, and `execute(dry_run=True)` runs only its pure reads, showing
  each write with its arguments resolved. A `Map`'s function may return nodes, which the plan
  adds in its place (conditions and loops): only reads, unless `adds_writes=True`.
  A `Push` takes a branch or a `PushUpdate` (any revision to any ref, or a delete),
  `set_upstream=` and `no_verify=`, and gives a `PushReport`: its ref at each push URL, and
  the whole push's `PushResult`.
- Clients: the settings above; `Git.read_only()`, `FakeGit().read_only()`,
  `ReadOnlyGit.cdup()`, `object_id_length=`, `process_groups=`, `performance=`
  (`PerformanceRecorder`); a client is a context manager that stops its gits in flight when
  the block ends, and `stop_running()` stops them from any thread.
- Errors: `NoAnswerError`, `WrongTypeError` (`expected`, `found`), `CorruptObjectError`,
  `MissingObjectError`, `OperationInProgressError`, `UnmergedPathsError`,
  `EmptyCherryPickError`, `PatchFailedError`, `FetchRejectedError`, `NeedsGitError`;
  `UnknownRevisionError.reason`; `ObjectType` exported.
- Testing: `FakeGit.respond(..., once=True)`; a tool's tests can build the
  `ExecutionException` a plan raises (`ExecutionException(node, [node], PlanState(...))`,
  chained from the node's error as it's made).

### Changed

- A `ReadOnlyGit`'s reads run no `core.fsmonitor` hook, and starting git costs less.
- `Git.write_configs`' sets and unsets of the repository's own config are libgit2's, in-process,
  under `Backend.SMART` (`git config` where it would write otherwise; `Backend.LIBGIT2` raises
  `NeedsGitError` there), and a Plan's WriteConfigs of a round are one `write_configs`: a test
  counting their `git config` processes finds none.

### Fixed

- `update_ref` raises ValueError for a ref that's empty or holds a NUL, which git read as
  more commands; `Git.var` for a name starting with "-" (`var("-l")` listed every variable);
  and `Git.write_configs` gives git each key after `--end-of-options`.
- Config writes recognize a busy lock on paths containing newlines, and with git's
  performance or Trace2 logging on.
- A `CatFile` request interrupted once sent (e.g. by Ctrl-C) left its answer to the next
  request, which could get another name's id; `CatFile.close()` could wait forever for a
  process that doesn't exit; on Windows, `CatFile.read` of a large object could hold about
  twice its size.
- On Windows, an interrupt gives git time to remove its lock files before it's killed; a
  second interrupt kills git and its group at once.
- The testing plugin's `repo_templates` repoints every remote URL as git reads it, where its
  own reading of the config file missed some.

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
