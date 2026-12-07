# The plan: design and rules

`git_client.plan` (public: its `__all__`; `git_client` exports `Plan`, its errors and state)
runs a tool's typed git operations in as few git processes as git's batch forms allow, with the
result running them one at a time would give.

A node is a value or an operation: `Map` and `Value`; the config nodes (`ConfigValue`,
`TypedConfig`, `ConfigColorbool`, `WriteConfig`; see Config); `Push` (see Pushes); the ref
reads (`RevParse`, `RepositoryPath`, `ForEachRef`, `SymbolicRef`, `CheckRefFormat`, `Var`; see
Refs); the history and tree reads (`IsAncestor`, `MergeBases`, `Independent`, `ForkPoint`,
`RevList`, `RevCount`, `Reflog`, `PatchId`, `MergeTree`, `DiffTree`, `LsTree`, `ReadObject`;
see History and trees); `ApplyPatches` (see Replaying patches); the porcelain and worktree
writes and the reads of a worktree (`Switch`, `Reset`, `Merge`, `CherryPick`, `Revert`,
`Rebase`, `Commit`, `Sequence`, `WorktreeAdd`, `WorktreeRemove`; `Status`, `InProgress`,
`RebaseInProgress` and the other `*InProgress`, `RepositoryState`, `WorktreeList`; see
Porcelain and worktrees); the ref writes (`UpdateRef`, `BranchCreate`, `BranchDelete`,
`BranchMove`, `BranchSetUpstream`, `SymbolicRefWrite`, `RefTransaction`) and `VerifyRefs`
(see Ref writes); the
remotes' (`Fetch`, `LsRemote`, `Remote`; see Remotes); and `ReadHead`, what `CurrentBranch()`
and `Head()` are in a plan (see HEAD as it is then). The other typed functions get nodes as
tools need them (`roadmap.md`). Node classes outside the library aren't supported yet: what a
node class implements, and the `Plan` methods it calls, are the library's own. Its fields are
nodes too (`lift` wraps a plain value), read with `get()` once they've run. `plan.add()` adds
an op, and `plan.execute()` runs every node not done yet. A node's operation is the library's
typed functions, called with the plan's client (`Plan.git`; a worktree node, with another
worktree's, if given one: see Porcelain and worktrees): never a command line (the raw runners
are private), and never `env=`.

## Semantics

- **Sequential.** A plan gives what running its nodes one at a time in program order gives:
  the ops in `add()` order, each after the nodes it reads (its inputs, and `after=`)
  (`Plan.order()`).
- **The optimizer only hoists.** A node runs earlier than program order says only where that
  can't change a result.
- **Results don't depend on batching or reordering, for plans that succeed.** With failures,
  they may: a batched group fails as a whole (see below).
- **A read that fails fails alone** (the maintainer's decision for 0.1.0, at git-stack's
  request: its merge checks of many branches lost every branch's answer where one branch's
  read failed): what needs its result is left, and the rest runs. A write that fails halts
  the plan. See Failures in the rules.
- `Plan(git, optimize=False)` runs one node at a time, in program order. The rules that
  change the program itself (`Node.settle`, `Node.check`) hold in both modes.

## Resources and conflicts

Each node declares what it reads and writes (`Node.reads`, `Node.writes`, asked once its inputs
are done), as typed resources. Two nodes conflict when one writes what the other reads or
writes. A node that declares nothing (`None`) conflicts with everything, and so does one whose
inputs haven't run (its resources aren't known yet): those its questions read
(`Node.asked_after`, every input but where a class says otherwise, as `ApplyPatches` does of
its patches; it still runs only once every input has).

- `LocalRef(ref)`: a ref of the repository, by its full name, or `HEAD`. It overlaps the same
  ref and the refs its name is a directory of or under (`refs/heads/a` and `refs/heads/a/b`,
  which git can't have at once), so writes of both are ordered, never in one transaction.
- `CONFIG`: git's config, whole: every file git reads, included ones too, since which file a
  key is read from is git's to say.
- `BranchConfig(branch)`: one branch's section of it, the keys `branch.<branch>.*`, and
  `CONFIG_BESIDES_BRANCHES`: every key but those; each part of `CONFIG`, which overlaps both,
  and neither overlaps the other, nor one branch's section another's. A key is in one or the
  other by its name alone, wherever git reads it from. What `git branch`'s writes declare
  (they write only their branches' sections), and what a command that reads config but no
  branch's section declares (a ref write: `core.hooksPath`, `core.logAllRefUpdates`), so
  that writes of different branches' config don't conflict.
- `RemoteRef(remote, ref)`: a ref at a remote, as a push names it (a name or a URL). It
  overlaps the same ref at any remote: a name and a URL, or two URLs, may be one repository.
- `TrackingRef(remote, ref, source)`: the remote-tracking ref a push updates, somewhere under
  the remote's fetch refspecs' destinations (`prefixes`), known once the push's probe
  (`source`) has read them in this run; unknown before, for a push by URL (git matches it to
  remotes after `insteadOf` rewriting, which the plan doesn't reimplement), or if the probe
  didn't read. Unknown, it may be any local ref under refs/ but a branch or tag, and overlaps
  every other remote's. Pushes to one remote never conflict through it.
- `RefPattern(prefix)`: every ref whose full name starts with `prefix` (`refs/` every ref):
  what a list of refs reads, or a read of a ref it can't name before it runs (a symbolic
  ref's target, an upstream). It overlaps a `LocalRef` under it, a pattern either starts, and
  a `TrackingRef` that may be under it. `REPLACE_REFS` (`RefPattern("refs/replace/")`): the
  replace refs, which a read past a name (a parent, a peel, a path, a walk, a diff) declares.
- `OBJECTS`: which objects the repository has, read by a name that may be an id (full or
  abbreviated), and by a fetch that follows tags; written by what adds objects whose ids a
  caller may know beforehand (a fetch; see Assumptions for `MergeTree`).
- `WORKTREE`: the plan's client's worktree: its files (its `.gitattributes`, which diffs, patch
  ids and merges read), its index, and the state of an operation stopped in it.
- `WORKTREES`: the repository's record of its other worktrees: where each is, whether it's
  locked, and its HEAD (which branch it has checked out, which git refuses to check out in
  another). The plan's own worktree's HEAD is `LocalRef("HEAD")`.
- `RemoteRepository(remote)`: every ref at a remote (a name, a URL or a path), which a read of
  what it has declares (`LsRemote`, `Fetch`). It overlaps every `RemoteRef` and
  `RemoteRepository`, at any remote (a name and a URL, or two names, may be one repository):
  so a push to any remote orders it, and nothing else writes it.
- `Map` and `Value` read and write nothing. A Map that hasn't run may add nodes, which
  conflict with what comes after it (see Maps that add nodes).

## History and trees

- **What a read of history reads (`history_reads`).** `CONFIG` and `HEAD` (git's config,
  which changes what these commands answer, e.g. `diff.renameLimit`; includeIf "onbranch:"),
  `REPLACE_REFS` (it reads objects and history past its names), and what `rev_reads` says of
  each revision in it (see Refs), walks' and diffs' too: a name, the refs gitrevisions' rules
  may find it as (and what HEAD, or a remote's HEAD, points at); a name that may be an
  object's id, full or abbreviated (4 hex digits or more), `OBJECTS`, as one a later node
  adds (a fetch's) names nothing before it. A full object id is read as an id, never a ref's
  name, so it reads `OBJECTS` alone: a read of ids (and operators on them, e.g. `Ancestor(<id>,
  2)`, `TreePath(<id>, "a")`) hoists past every ref write. An `IndexPath` declares nothing (no
  resource names the index). Diffs, patch ids and merges (`DiffTree`, `PatchId`, `MergeTree`:
  `HistoryRead.reads_attributes`) read `WORKTREE` too, for the repository's attributes (the
  worktree's `.gitattributes`).
- **Ancestry** (`merge_base`'s modes): `IsAncestor(ancestor, descendant)`,
  `MergeBases(*commits, all=, octopus=)` (a list of ids, of one without `all`, [] for none),
  `Independent(*commits)` and `ForkPoint(upstream,
  commit=None)` (git only: it reads the upstream's reflog). Each is a group of its own: git has
  no form for many questions, and libgit2, which answers in-process under `Backend.SMART`
  (where it answers as git does; a merge base that is neither commit, three commits or
  `octopus` take git), opens the repository for each, so grouping would save nothing.
  `for_each_ref(merged=...)` would answer many refs against one commit in one git, but isn't
  the same question, so the plan doesn't rewrite into it.
- **Walks:** `RevList(revisions, ...)` and `RevCount(revisions, max_count=)`. git takes one
  walk a process, so under `Backend.GIT` each is one `git rev-list`. Under `Backend.SMART`,
  libgit2 walks in-process those it walks as git does (`history.walks_in_process`: one
  include, any excludes, git's default order): a RevCount is then in-process, and a round's
  RevLists are one group, whose walks libgit2 makes, and whose commits one `rev_list` of them
  all (`no_walk`, each once) reads as git formats them; each other is a `git rev-list` of its
  own, failing alone.
- **`Reflog(ref)`:** a round's Reflogs are one `reflog`, one `git log --walk-reflogs` ([] for
  a ref with no reflog). It reads what `rev_reads` says of its ref: for HEAD every ref too,
  as HEAD's reflog grows as its branch moves.
- **`PatchId(spec)`:** a round's are one `patch_id` call and one `git patch-id` process.
  `git diff-tree` generates each distinct diff once per `reverse` and `context`. This includes
  explicit diffs, commits walked by libgit2, and the whole patches of commits selected by
  compatible path-filtered walks. Git selects each walk's commits separately, so the result
  keeps each walk's own membership and order. Other Git walks use `git log -p`. A CatFile
  resolves explicit diff names and the client resolves the object format, generally in-process.
- **`MergeTree(pair)`:** a round's are one `merge_tree`: a CatFile for the names that aren't
  full ids (in-process under `Backend.SMART`), and one `git merge-tree --stdin`; a pair git
  can't merge (unrelated histories, a name that names nothing) is a result that says why, not
  a failure. It reads what its revisions read (`OBJECTS` for an id, which may be a fetch's;
  a name's refs), and writes objects it doesn't declare (see
  Assumptions), so it runs among the reads.
- **`DiffTree(diff, output=, ...)`:** a round's with the same options are one `diff_tree`: a
  CatFile (in-process under `Backend.SMART`), and one `git diff-tree --stdin` (and a `git
  rev-parse` for merge bases libgit2 can't be sure of).
- **`LsTree(tree, paths=, recursive=)`:** one `ls_tree` each (in-process without paths).
- **`ReadObject(rev, type=None)`:** the type and content of what `rev` names (e.g. a file at a
  commit, `TreePath(commit, path)`), or None if it names nothing: a round's are one CatFile, a
  process under `Backend.GIT`, in-process under `Backend.SMART` up to a name libgit2 leaves to
  git. Each fails alone, with its request's error.
- **Failures, one member at a time.** `Reflog`, `PatchId`, `MergeTree` and `DiffTree` check
  each member first, as their typed function would before any git starts (a full ref name, a
  spec, revisions), and fail only one that doesn't pass; where git then fails the
  group's call (a ref or name that names nothing), each member runs again alone
  (`run_isolated`), so only the culprit fails, at the cost of a git each, only on failure.
  `ReadObject` fails alone already; the others are groups of one.
- **Costs:** the in-process ones weigh `IN_PROCESS_READS` disk reads each (the repository's
  config files, then refs and objects; unmeasured); a group that runs several gits
  (`PatchId`, `DiffTree` under `Backend.GIT`, `MergeBases` of three commits) weighs each.

## Replaying patches

- **`ApplyPatches(tree, patches, three_way=False)`**: `read_tree(tree, index=)` into a
  `TemporaryIndex` of the node's own, then for each patch (bytes, or a `DiffTree`'s
  `FilePatch`es, joined) `apply(patch, cached=True, three_way=, index=)` and
  `write_tree(index=)`; its result, `AppliedPatches`, the tree after each patch that applied,
  and `failed`, the `PatchFailedError` (or with `three_way` the `ConflictError`) of the first
  that didn't, after which none is applied.
- **`CompareReplayedTrees(tree, pairs)`**: for git-stack's `is_rebased_copy`. A `Map` of
  the two walks can check commit identities and pass ordered source and expected commit pairs
  to this node. The node reads a full binary diff, applies it three-way to its temporary index,
  and checks the expected commit's tree before reading the next diff. It returns False for a
  mismatch or `PatchFailedError`. A `ConflictError` or other Git error fails the node.
  Replays in the same group share a binary diff batch at each step. A failed batch retries
  the source reads separately. Each replay's next pair is read only after its current pair
  matches. A `Head()` or `CurrentBranch()` in the pairs is a `ReadHead` input, read where
  it's given, like the tree's.
- **One node for the `with` block, not a node a typed function** (the maintainer's rule is one
  node a typed function; this is the justified exception). With a node each (a TemporaryIndex
  handle, `ReadTree`, `Apply`, `WriteTree`, the index a resource), the index would outlive the
  nodes: the engine would need to remove it as a run ends, on a failure or an interrupt too
  (it has no such hook); its writes would be writes, so a dry run wouldn't make them and a Map
  adding only reads couldn't add them (an `adds_writes` Map bars every read after it); and a
  conflicted apply leaves an index `write_tree` refuses, so each step would need a Map
  deciding whether to go on: three rounds a commit, against one for every branch's replay.
  As one node, the index lives in its `execute_group`'s `with` block, removed however the
  block ends (a Ctrl-C in a thread too, as the plan stops its git and the block unwinds), and
  no other node can name it, so it declares no resource of it.
- **Patch failures.** `ApplyPatches` returns the error for a patch that fails to apply or
  conflicts. `CompareReplayedTrees` returns False for a patch that fails to apply and raises
  on a conflict. A missing initial tree or unreadable patch fails either node.
- **A read.** It changes no ref, index or worktree of the repository: it writes objects,
  declared no more than `MergeTree`'s (their ids are known only from its result), and its own
  index. So it's pure: a dry run runs it (as a dry run of the replay git-stack would make),
  a Map that adds only reads may add it, and running it again (a retry) does what it did, in a
  new index. It reads what `tree` names (`history_reads`), `WORKTREE` (a three-way merge reads
  `.gitattributes`) and `OBJECTS` (the blobs the patches name by id). One caveat: with
  `core.splitIndex=true` git writes the shared part of any index it writes, a temporary one's
  too, into the git directory (`sharedindex.<id>` files, expired by
  `splitIndex.sharedIndexExpire`), as `snapshot_tree`'s does: git's own files, named by no ref,
  index or worktree.
- **Alone, and in threads.** No git command applies patches to several indexes, so each node
  is a group of its own (never batched). Its groups start gits, so the threads engine runs a
  round's at once where that pays: independent, as each git writes only its own index (in a
  directory of its own, locked as `<index>.lock` beside it: git's lockfile.c) and objects,
  each written to a temporary file then linked or renamed into place, an existing object no
  error (object-file.c's `finalize_object_file`); `tests/test_plan_index.py` checks threads
  give what `optimize=False` gives. What `ApplyPatches` declares doesn't depend on its patches
  (`asked_after` is its tree), so while they're read it keeps nothing after it from a round:
  every branch's `DiffTree`s of a round are one `git diff-tree --stdin`.
- **Costs:** a `git read-tree`, for each patch a `git apply` and a `git write-tree`, and one
  `git rev-parse` for the top of the worktree, which the applies need, asked once for them all
  (`index.apply_from_top`; none where the client's cache knows it, which the estimate takes it
  not to): every patch counted as one that applies and isn't empty (an empty one after a tree
  writes none, but whether a patch is empty isn't known until its DiffTree has run, and a
  node's weight doesn't change as the plan runs). `CompareReplayedTrees` counts the diff,
  tree lookup and worktree location for each pair, with name resolution and tree lookups
  in-process where the backend permits.

## Config

- **`ConfigValue(key)`**: a key's value as git reads it (the last, `""` for a key with no
  value, None if unset). Every ConfigValue of a round is one `config_list`: in-process under
  `Backend.SMART` (one git where libgit2 would read the config unlike git, e.g. with includes),
  one `git config --list -z` under `Backend.GIT`. It reads `CONFIG` and `HEAD` (includeIf
  "onbranch:"). `as_bool`, `as_int`, `as_type` and `or_default` derive nodes of it. A key is
  found as `git config --get` finds it: section and name in any case, the subsection as
  written (`batch.config_key`, git's documented rule for a key's case, which `config_get`
  applies too, applied before the lookup).
- **`TypedConfig`** (from `as_bool`, `as_int`, `as_type`): read by git as a type, through
  `config_get(type=...)`, one git process for each type of a round, whatever the backend:
  libgit2 doesn't read values as git does. A value git can't type fails its group.
- **`ConfigColorbool(key, stdout_is_tty=)`**: whether to color output, as
  `config_get_colorbool` (`git config --get-colorbool`) decides from `key` (or color.ui) and
  `stdout_is_tty`: a node of its own, not a mode of `ConfigValue`, as it's another typed
  function and git command, with its own answer (git's decision, a bool) and key matching
  (lower case only, as git matches it). git takes one key a process, so a round's of one key
  and `stdout_is_tty` share one git, and each other pair is a git of its own, whatever the
  backend (libgit2 doesn't decide color). It reads what the other config reads read.
- **`WriteConfig(change, scope=None)`**: one `write_configs` change, writing `CONFIG`. A
  round's WriteConfigs of one scope are one `write_configs`, in program order
  (`batches_in_order`, though they conflict): under `Backend.SMART`, libgit2 makes each set
  and unset of the repository's own config in-process (git where it would write it
  otherwise), and git config the rest, a process each. The first that fails leaves the rest of
  its group unmade (`Plan.leave`). Its cost takes libgit2 to make what it may (the config
  files' reads and the write, in-process), a process each for the rest; a fallback isn't
  foreseen. A read never moves past it: no
  config read is known from the plan's own write, since an include may override it. It takes
  no `file=` (write_configs' `--file`), on purpose: no node needs one yet, and a file outside
  the repository's config may still be one git reads (an include), so a node that took one
  would declare `CONFIG` written too.
- **`ConfigRead`** is their base. Every config read is pure (`Node.pure`, the class's). Groups
  are keyed by class, so a ConfigValue, a TypedConfig and a ConfigColorbool never share a
  group.

## Pushes

- **`Push(remote, update, force=, lease=, atomic=False, set_upstream=False,
  no_verify=False)`**: `update` is `push`'s `PushUpdate` (any revision, or an id, to any ref
  named in full, `refs/...`, which the plan refuses otherwise: git would guess its full name
  from the source's; a delete with `source` None; its own `force` and `lease`), or a branch's
  name, pushed to the remote's same branch, forced or leased as `force=` and `lease=` say
  (which a PushUpdate refuses). `set_upstream` and `no_verify` are `push`'s. The pushes to one
  remote with one `atomic`, `set_upstream` and `no_verify` (git applies them to every ref of a
  push) that run in a round are one typed `push`, an update each, whose pre-push hook runs once
  for them all. Each node's result is a `PushReport`: the remote's ref it left holding
  what it sent (`pushed`, None where it deleted it), rather than git's account of the delta,
  which is the plan's to merge and no answer for a tool to read; what git reported of its ref
  at each destination (each push URL, so a tool sees which took it); and the whole push's
  `PushResult`,
  every node of its group at every URL (also on a node that succeeded where git rejected
  another). Where git rejects some (`PushRejectedError`), each node is done or not from its
  `result`: done where every destination finished its report and pushed the ref, else failed
  with that error, so a retry pushes only the rest. Any other failure of git's (a remote it
  can't reach, the pre-push hook) fails the whole group.
- **What it declares.** It reads `CONFIG_BESIDES_BRANCHES` (a push of refspecs to a remote it's
  given reads no branch's section), `HEAD` and what its source names (`rev_reads`, but a full
  ref name is that ref alone: see Assumptions), and writes the target's `RemoteRef` and
  `TrackingRef` (a delete deletes both), and with remote `.` (this repository) the local ref,
  and with `set_upstream` the `BranchConfig` of the branch its source may be (`CONFIG` for
  HEAD, which git follows to its branch, or a revision other than a name; none for an id,
  another full ref, a delete, or a target that isn't a branch). So pushes with `set_upstream`
  still batch, and a read of a branch's upstream waits for the push that sets it. A source
  given by a short name may be a remote-tracking ref, which a push to another remote may write:
  such a push waits for the pushes before it unless their probe has read the refspecs. It runs
  hooks (pre-push, reference-transaction) but commutes with other pushes (`commute_class`), and
  can't be undone (`irreversible`).
- **`inherit_output`.** Its output is captured, but with `inherit_output` (see Live output):
  then its stderr and input are the tool's, and its stdout, `--porcelain`'s report, still
  captured and parsed, so the terminal shows no ref lines (as `push` documents). Such a push
  is a git push of its own: batched with others, the pre-push hook would run once for all
  their refs, and its refusal of one would fail them all, where alone the others succeed; and
  the terminal would show their output as one. Its dry run (`push --dry-run`) is the
  roadmap's.
- **Repeats.** A push of one ref of one remote with nothing between it and an earlier one that
  may change what it pushes, where, or what git leaves in its tracking ref (`Push.settle`) is
  settled with the earlier one's outcome if they're alike, and fails with `ConflictingPushes`
  if they differ (source, force, lease, `atomic`, `set_upstream`, `no_verify`): raised before
  anything runs (`Push.check`) where the pushes' inputs are known then. It judges as if no
  tracking refs were known, so its answer doesn't depend on whether the probe read them, and
  leaves out another push's tracking-ref write (a refspec maps a remote's ref to a tracking ref
  by name, so one shared is of a push of the same ref, whose `RemoteRef` write still counts),
  but not its own: git sets it even when the remote is up to date, so a push after a move of
  its tracking ref isn't a repeat. Nothing done in an earlier run counts (`Plan.ran_before`): a
  push retried, or added, after a run that made the same push isn't settled from it, but runs
  again (an up-to-date push, if nothing moved).
- **The probe, `RemoteRefspecs`.** Each push has one (`Node.probes`): placed just before it in
  program order, so it reads the config the push would (the remotes' sections, which a push's
  `set_upstream` doesn't write), but not an input, so the push is asked, and judged against its
  neighbours, without waiting for it; its `TrackingRef` reads the probe's result lazily. A
  round's probes are one `config_list` (in-process under `Backend.SMART`), made only where it
  may pay: where the pushes left, in program order, run in more groups than they have batch
  keys, by more process starts than the read weighs. So under `Backend.SMART` nearly any saving
  pays for it; under `Backend.GIT` it must save two processes. A read that fails leaves the
  tracking refs unknown, which costs only order. A probe done in an earlier run tells nothing
  (the caller may have changed the refspecs). With `safe_hooks=False` it commutes with pushes,
  as they do among themselves.
- **`Node.probes`** is the engine's: `order()` places a node's probes after its inputs, just
  before it, and `ran_before` covers them (Values aside).

## Remotes

- **`Fetch(remote, refspecs=(), prune=, tags=, write_fetch_head=False)`**: `fetch` from one
  remote (a name, URL, path or group). A round's fetches with no refspecs and the same options
  (`prune`, `tags`) are one `fetch` of all their remotes (`--multiple`, which fetches them one
  after another, in the order given: program order); a remote fetched again right after
  itself is fetched once (the second would bring nothing new), and one fetched again after
  another starts another `fetch` after it, so it follows the tags the other's fetch made
  reachable (`_runs`: git's `--multiple` fetches a remote named twice twice, but the library
  doesn't rely on it of every git it supports), a git each such run. Once a run's fetch
  fails, the runs after it don't start: their fetches are left (`Plan.leave`), not run, as a
  halt in program order would leave them, and a retry runs them. Each
  fetch may change what a later one does: it follows a remote's tags whose objects are here
  once it has fetched (so a tag of one remote at a commit only another remote's branch
  brings is followed only after that fetch), it prunes, and it writes refs another fetch's
  refspecs may write too, which the plan doesn't read. So fetches conflict among themselves,
  and keep program order; fetches alike still share a git, as the class `batches_in_order`
  (see the rules), and fetches with other options are other groups, in turn. A fetch with
  refspecs is a git of its own (git takes refspecs for one remote only), as is one that
  writes FETCH_HEAD, and one of a remote that may be a URL or a path (`.`, or holding `/`,
  `:` or `\`), which `--multiple` refuses; a name that's no remote or group fails the
  group's git, then fetches alone. Where the group's git fails (a ref rejected, a remote it
  can't reach), each member fetches again alone, in program order (`run_isolated`: a second
  fetch brings only what's left), so only the remote that fails fails, with its own error (a
  `FetchRejectedError` with its own report), at a git each, only on failure. Its result is
  None (see `docs/issues.md`); a tool reads what a fetch left with the reads. It reads
  `CONFIG`, HEAD, `RemoteRepository(remote)` (so it waits for an earlier push to any remote),
  every ref under refs/ (git reads a ref it writes, to tell a fast-forward), and `OBJECTS`
  unless `tags=False`; it writes every ref under refs/ (where its configured refspecs map the
  remote's refs, its tags, what it prunes), each refspec's destination (any ref for one that
  isn't a full name, which git expands), `OBJECTS`, and with `write_fetch_head`,
  `LocalRef("FETCH_HEAD")`. A read of FETCH_HEAD needs a fetch with `write_fetch_head=True`
  before it. **FETCH_HEAD is off by default**, unlike the typed `fetch`: a `--multiple`
  leaves every remote's entries in it, where fetches one after another leave the last's. It
  runs the reference-transaction hook, and commutes with other fetches (`commute_class`), as
  a batched fetch runs it for each remote's transaction as fetches one at a time would. In a
  dry run (see Dry runs) it runs `fetch(dry_run=True)` (`fetch --dry-run --porcelain`,
  git 2.41+), in the same groups: no ref written, no FETCH_HEAD, no maintenance
  (`--no-auto-maintenance`: git would start `git maintenance run --auto`, which may gc), no
  hook (git runs the
  reference-transaction hook even then, for a transaction with nothing in it, so `fetch` gives
  that git `core.hooksPath` naming an empty directory), and no remote's HEAD (git 2.48+ would
  create `refs/remotes/<remote>/HEAD` even then, so `fetch` sets every remote's
  `followRemoteHEAD` to never, from a `git remote` first, as a name may be a group), but the
  objects it would bring, so reads of their ids work. Its result is git's report, its
  `--multiple`'s for every remote of the run; a run that isn't dry fetches again. A
  remote that is this repository by name (`.`) reads every local ref besides. Where the
  remotes' refspecs would tell what a fetch writes (as `RemoteRefspecs` does for pushes),
  fetches would still conflict through their tags, and the reads they'd let hoist past a
  fetch would batch with those after it anyway; so no fetch has a probe.
- **`LsRemote(remote, patterns=(), heads=, symrefs=)`**: `ls_remote`, a git each remote, as
  git asks one remote a process; a round's of one remote and the same arguments share it. It
  reads `CONFIG`, HEAD and `RemoteRepository(remote)`: it waits for an earlier push to any
  remote, but hoists past fetches, which change nothing at a remote. A finer bound (a
  pattern's refs, `heads`) would port ls-remote's matching.
- **`Remote(*names, fetch_urls=, push_urls=)`**: `remote`, the named remotes' URLs (or every
  remote's, with no names). A round's with names and the same kinds of URL are one `remote`
  of all their names, each asked once (git asks a remote a process, for each kind), each node
  given its own; those with no names share one. A name git doesn't know fails its node alone
  (`run_isolated`). It reads `CONFIG` and HEAD.

## Refs

- **`RevParse(name, symbolic_full_name=False)`**: what a `Rev` names (its id, or its full ref
  name), as `rev_parse` finds it. A round's RevParses of one mode are one `rev_parse`:
  in-process under `Backend.SMART`, one git under `Backend.GIT` (with `symbolic_full_name`, git
  takes a name a process). It reads what `rev_reads(rev)` says: each ref gitrevisions' rules may
  find a name as (`<name>`, `refs/<name>`, `refs/tags/`, `refs/heads/`, `refs/remotes/`,
  `refs/remotes/<name>/HEAD`), what a symbolic ref among them points at, `OBJECTS` for a name
  that may be an id (a full id reads it alone, as git reads it as an id, not a ref); for an
  upstream or push destination, its branch (or HEAD), `CONFIG` and every ref (remote "." makes
  it a local one); `refs/replace/` for a parent, ancestor, peel or path; HEAD and every ref for
  a reflog or previous branch of HEAD. An `IndexPath` declares nothing (no resource is the
  index). For HEAD's branch (`branch --show-current`),
  `RevParse("HEAD", symbolic_full_name=True)`: None on an unborn branch, "HEAD" detached.
- **`RepositoryPath(which)`**: `git_dir`, `git_common_dir` or `show_toplevel`, one `rev_parse`
  for a round's of one kind; it reads nothing a node writes. **`RepositoryPath("git_path",
  name)`**: where git keeps `name` (`rev_parse(git_path=...)`, `git rev-parse --git-path`): a
  round's are one `git rev-parse` of all their names, under every backend (libgit2 has no
  path for a name in a git directory, and joining one in Python would port git's rule). git
  answers each `--git-path` alone, in order, failing none (builtin/rev-parse.c), so each gets
  what it would alone; a name rev_parse refuses (a line ending) fails alone. Only a name under
  `hooks` reads `CONFIG` (and HEAD): `core.hooksPath` moves the hooks, and nothing else is
  moved by config (path.c's `adjust_git_path`; the others by the environment, which a plan
  doesn't change). rev_parse takes one mode a call, so each `which` is a call of its own.
- **`ForEachRef(*patterns, ...)`**: `for_each_ref` with its filters and fields (all but
  `count`). A round's ForEachRefs with the same patterns, filters and fields are one
  `for_each_ref`, each given the whole answer: splitting one git's answer among different
  patterns would port git's pattern rule. It reads its patterns' refs (a glob's, those under
  its literal start), HEAD (the marker), `CONFIG` (upstreams), its filters' revisions
  (`rev_reads`), `refs/replace/` where it reads commits (a filter, `track`, `push_track`,
  `dates`, `ahead_behind`), and every ref with `track`, `push_track`, `ahead_behind` or
  `short_names` (git shortens a name only while no other ref makes it ambiguous).
- **`SymbolicRef(ref, short=False)`**: what a symbolic ref points at, as `symbolic_ref` reads
  it (`git symbolic-ref`), a target that doesn't exist too; None for a ref that isn't
  symbolic. A git each ref, as git takes one; a round's of one ref and `short` share it. It
  reads the ref, and with `short` every ref.
- **`CheckRefFormat(name)`** (`check_ref_format`, reading nothing) and **`Var(name)`** (the
  client's `var`, reading `CONFIG` and HEAD): a git each name, as git takes one; a round's of
  one name share it.

## HEAD as it is then

`CurrentBranch()` (the branch HEAD points at) and `Head()` (HEAD's commit) name HEAD as it is
when the node given one runs: a dependency on the plan's state, so on its writes of HEAD
(`Switch` above all). So each is a node, `ReadHead` (`plan/head.py`), which `lift` makes of a
node's argument holding one at any depth (`Upstream(CurrentBranch())`, `Reset`'s default
`Head()`, a `PushUpdate` from `CurrentBranch()`): an input of the node given it, so placed just
before it in program order. It's a pure read of HEAD (`rev_reads("HEAD")`: `LocalRef("HEAD")`
and every ref it may point at), so ordered after every earlier write of HEAD (`Switch`, `Reset`,
`Rebase`, `Commit`, an `UpdateRef` of HEAD's branch, ...) and never hoisted past one, and its
result is the argument resolved, which the node takes, as running the plan line by line would
give it: a write of HEAD after it changes nothing it resolved.

- `CurrentBranch()` resolves to the branch's full ref (`refs/heads/feat`, which no tag of that
  name shadows), its bare name in an `Upstream` or `Push` (`feat@{upstream}`, git's form) and
  where the node takes a bare name (`short_branch`: `Push`'s str update, `Rebase`'s branch,
  which git would detach at given a full ref). Where HEAD is detached (or on no branch), it
  fails with `DetachedHeadError`, a read failing alone, what needs it left.
- `Head()` resolves to HEAD's commit id (`UnknownRevisionError` on an unborn branch) where git
  takes what it's given as a commit, so the id means the same: `Reset`'s commit, `ForkPoint`'s,
  a `PushUpdate`'s source, a revision a read is given, ...
- But not where git reads "HEAD" symbolically: a `CreateBranch`'s start point (`BranchCreate`,
  `Switch(create=)`, `WorktreeAdd(create=)`), from which git sets the new branch's upstream to
  HEAD's branch where `branch.autoSetupMerge` says (`always`), as for no start point, and from
  an id it would set none. There `Head()` stays, git is given "HEAD", and no ReadHead is made:
  those nodes read HEAD themselves (`rev_reads` of their start point, HEAD's refs), so they're
  ordered after the writes of HEAD before them as a ReadHead is, and git reads HEAD as they
  run, which nothing between could have changed. (`track=True` or `"inherit"` with `Head()`
  raises ValueError anyway: `CurrentBranch()` says a branch to track.)
- `Rebase(Upstream(CurrentBranch()), CurrentBranch())` is git's own form (`git rebase`, with its
  `--fork-point`): its ReadHeads still order and check it, and it runs as `rebase` does given
  that form, the typed function checking HEAD again in-process.
- A round's ReadHeads of one client are one group, one read of HEAD (in-process under
  `Backend.SMART`; `git symbolic-ref` and a `rev-parse` under `Backend.GIT`): exact, as two run
  in one round only if no write of HEAD is between them (it would conflict with both). A node
  whose inputs haven't run conflicts with everything, so the ReadHeads of nodes one after
  another run each in turn; those of one node share a round.
- ReadHead inherits its node's Git client, so a node in a WithGit scope reads that client's
  HEAD. In a dry run, a ReadHead after a skipped write that could affect it answers as if that
  write had run, where it says how (`Switch`, `Reset`, the commits' branch: see Dry runs), and
  is unknown otherwise ("not run, after ...").

Outside a plan, the typed functions take them as revisions, written as git's syntax after one
check of HEAD (`current.check_on_branch`, `DetachedHeadError` before git runs).

## Porcelain and worktrees

- **The writes** (`plan/porcelain.py`): `Switch(target, create=, orphan=, detach=, force=,
  warn_ambiguous_refs=)`, `Reset(commit=Head(), mode=)`, `Merge(commit, ff=, message=, no_commit=, quiet=, ...)`,
  `CherryPick(*commits, ...)`, `Revert(*commits, ...)`, `Rebase(upstream, branch, root=, onto=,
  update_refs=, stop_at=, apply=, ...)`, `Commit(message, all=, amend=, allow_empty=,
  no_verify=, ...)`, `WorktreeAdd(path, commit, create=, detach=)` and `WorktreeRemove(path,
  force=)`: each one call of its typed function (quiet, its output captured), giving what it
  gives, a group of its own (git makes one a process), never reordered past a node it may
  conflict with. All but `WorktreeRemove` run hooks (`runs_hooks`), which the plan takes to be
  well behaved (see Assumptions). Each weighs its git and the typed function's reads of what
  it did (`reads_around`: a git each under `Backend.GIT`, in-process otherwise).
  `Merge` defaults to `--quiet` when captured and omits it with `inherit_output=True`.
  Pass `quiet=True` or `quiet=False` to control `--quiet` independently of capture.
- **What they declare.** One that moves HEAD's branch (`Reset`, `Merge`, `CherryPick`, `Revert`,
  `Rebase`, `Commit`) writes every ref (`RefPattern("")`: HEAD's branch may be any ref, a
  rebase's `update_refs` may move any branch, and they write ORIG_HEAD, MERGE_HEAD and the other
  pseudo-refs), `OBJECTS` (a commit's blobs and trees may have ids a caller knows, e.g. a blob
  it hashed) and `WORKTREE`, and reads those and `CONFIG` (a rebase `WORKTREES` too: git won't
  move a branch checked out elsewhere). `Switch` reads `CONFIG`, HEAD, what names its target
  (or `create`'s start point), `WORKTREE` and `WORKTREES`, and writes HEAD and `WORKTREE`, and
  where it may make a branch (`create`, or a target name git may make of a remote's,
  `checkout.guess`, whose remote-tracking branches HEAD's reads of every ref cover) that branch
  and `CONFIG` (its upstream). `WorktreeAdd` writes `WORKTREES` and `WORKTREE` (its path may be
  under the plan's worktree), and for a branch it checks out (git refuses one checked out
  elsewhere) the branch and `CONFIG`; `WorktreeRemove` writes `WORKTREES`, `WORKTREE` and every
  branch (it frees the one checked out there, whichever it is). What can't be undone says so
  (`Node.irreversible`, a node's own): `WorktreeRemove` (the files go), `Reset(mode="hard")`,
  `Switch(force=True)` and an abort's `Sequence` (the changes they throw away).
- **The reads**: `Status(...)` (`status`'s options; a round's alike are one git), reading
  `WORKTREE`, `CONFIG`, HEAD and the ref it may point at, and the replace refs; `InProgress()`
  (one git status), `WORKTREE` and `CONFIG`; `RebaseInProgress()`, `CherryPickInProgress()`,
  `RevertInProgress()`, `MergeInProgress()`, `AmInProgress()` and `BisectInProgress()`
  (in-process under `Backend.SMART`, the object they give holding the node's client) and
  `RepositoryState()` (libgit2's, always in-process), `WORKTREE`; `WorktreeList()` (one git),
  `WORKTREES` and every ref (each worktree's HEAD and branch). A round's of one class (and
  options) are one call, each given its answer.
- **A stopped operation is a failure.** A rebase, cherry-pick, revert or merge that git stops
  part-way, or going on with one (`Sequence`), fails its node with `OperationStopped` where
  git's error says the command stopped it (`ConflictError`, `EmptyCherryPickError`): `stopped`,
  the `StoppedRebase` (...) holding the node's client, as the operation's `*_in_progress` read
  gives it after git fails, to go on with or abort, and `error`, git's, also its cause. Any
  other failure is git's error alone: an operation stopped then is an earlier one's (git refused
  to start beside it, e.g. for local changes in the way, and its stop isn't the node's to go on
  with), or one a hook's refusal left, which the caller reads (`RebaseInProgress`, ...). Where
  the read itself fails, git's error is raised, from it. The plan halts as at any write's
  failure:
  `ExecutionException` (whose cause it is) says what ran (reads hoisted before it too) and what
  didn't. A retry runs the node again: a caller aborts the operation first, or, having gone on
  with it (`stopped.continue_()`), makes a new plan of what's left. A `Rebase` with `stop_at`
  succeeds where git stops, as `rebase` does, and the nodes after it run with the rebase in
  progress, as program order would.
- **Going on with a stopped operation**: `Sequence(operation, action, author=, committer=)`,
  `sequence`'s ("continue", "abort" or "skip" of a merge, cherry-pick, revert, rebase or am),
  declared as the writes that move HEAD's branch (and reading `WORKTREES`, as a rebase does).
  Going on can stop again, at the next commit: `OperationStopped` again.
- **Not built**, as git-stack uses none of them: nodes for `am`, `bisect_*` and `pull`.
- **Another worktree.** Use `WithGit` to run porcelain and other nodes with the client for
  that worktree. Nodes using the same client declare that worktree's resources, including
  its HEAD and index. Operations on different clients stay in program order, so a linked
  worktree sees preceding writes to shared refs and objects.

## Ref writes

Each but `BranchSetUpstream` (which writes config alone) runs the reference-transaction hook
(`RefWrite.runs_hooks`, and `VerifyRefs`'), and each reads
`CONFIG_BESIDES_BRANCHES` (`core.hooksPath`, `core.logAllRefUpdates`) and HEAD (includeIf
"onbranch:"). A ref write through a ref named HEAD writes where it may point too (`ref_reads`: any
ref for HEAD, a remote's refs for `refs/remotes/<remote>/HEAD`), as git writes through it.

- **`UpdateRef(*updates, message=None)`**: `RefUpdate`s, made as `update_ref` makes them, all or
  none: one node is one transaction. A round's UpdateRefs with one `message` are one
  `update_ref`, one transaction; where git fails it (an `old` not met, a lock, the hook
  refusing), it made none of it, and each node runs again alone, in program order, up to the
  first that fails (`run_isolated(halt=True)`), so only the culprit fails, each node is still
  all or nothing alone, and the members after it are left without an outcome (`Plan.leave`),
  as a halt would leave them: a retry runs them. So there's no `atomic=`: a caller that wants
  updates made together puts them in one node, and one that wants each to succeed or fail
  alone gives each its own. No two nodes of a group write one ref, nor a ref and one under it
  (they'd conflict: see `LocalRef`). It writes each ref
  (and its reflog, which `Reflog` reads through the ref), and reads what `rev_reads` says of
  its `new` and `old` values.
- **`BranchCreate(create)`, `BranchMove(move)`, `BranchSetUpstream(set_upstream)`**:
  `branch`'s modes, a git each, as git makes one change a process. A create writes the branch,
  and its section unless `track=False`, reading its start point and config (all of it where
  the upstream may be the start point's own: `track="inherit"`, or None, as
  `branch.autoSetupMerge` may say "inherit"). A move writes both names' refs and sections, and
  HEAD (moved where it was on the old name, which the plan can't know beforehand). Setting an
  upstream writes the branch's section, reading the branch and the upstream's ref.
- **`BranchDelete(name, force=False)`**: a round's with one `force` are one
  `branch(delete=...)`, each giving what its branch pointed at. Those git didn't say it
  deleted (where it went on past them: exit status 1) run alone, in program order, each
  failing with its own `GitError` (git says why of each only in prose), up to the first that
  fails, leaving the rest as a halt would. Where git fails the call (exit status 128, e.g.
  the reference-transaction hook refusing), it deleted none of them, as one transaction: the
  branches are read once more, and those that exist run alone, likewise; one gone all the same
  (deleted by a git that deletes one at a time, failing part way: what it pointed at is
  unknown) fails with the call's error. A branch after the first refused, in program order,
  that git deleted keeps its result, though program order would have halted before it:
  inherent to running them in one git. It writes the branch and its section, and reads HEAD
  and `WORKTREES`. Without `force` it reads every ref and the replace refs (whether the branch
  is merged into its upstream, which may be any ref, or HEAD), so such deletes wait for each
  other: git checks every branch before deleting any, so they could share a git, but nodes
  can't declare that.
- **Other worktrees' HEADs:** git refuses to delete, move over, or force-create a branch
  checked out in any worktree, so `BranchDelete`, `BranchMove` and a `BranchCreate` with
  `force` read `WORKTREES` (and this worktree's HEAD); `BranchMove` writes it too, as git moves
  every worktree's HEAD that was on the old name.
- **A failed write batch** runs, after the batch, its members alone, in program order, up to
  the first that fails, leaving the rest without an outcome (`Plan.leave`), as a halt would;
  a read batch (history and trees, `VerifyRefs`) runs every member alone, as reads have no
  effect to hold back.
- **`SymbolicRefWrite(ref, target, message=None)`**: `symbolic_ref`'s write, a git each. It
  keeps the plan's assumption that only refs named HEAD are symbolic (see Assumptions): a
  `ref` not named HEAD, or a remote's HEAD pointing outside its remote's refs, fails it before
  git runs. It writes the ref, which every read of it, or through it, declares.
- **`VerifyRefs(refs)`**: refs at the values given (None: absent) and lockable, checked by a
  `ref_transaction` that verifies them, prepares, then aborts: a round's in one transaction,
  isolated as UpdateRef's. It reads the refs and writes nothing, so it runs among the reads,
  and it's never logged as a read nothing used. A guard: a node that must run only once it
  passed takes it as an input or `after=`. Use `RefTransaction` to keep the locks through an
  update. A `FakeGit` can't run it (it can't start a ref transaction).
- **`RefTransaction(refs, update=...)`**: verify expectations and make one leased
  `RefUpdate` in a single no-deref transaction. `refs` maps each full refname to its
  expected revision. The update has its own lease in `old` and its ref must be omitted
  from `refs`. None in `refs` or an all-zero `old` requires the ref to resolve to no
  object ID: a dangling symbolic ref does for git older than 2.52, and git 2.52 and newer
  refuse it, as the symbolic ref itself exists. Git prepares and
  commits the update. Without an update it prepares and aborts. Each node uses a separate
  transaction and declares the refs locked as writes for scheduling, so their locks cannot
  contend within the plan. It declares the resolution of each compared value as a read,
  including the target of a symbolic ref where the plan expects one. Git locks only the
  named refs and makes an update to a symbolic ref itself.
- **Names git would expand** (`@{-1}`) fail a branch node before git runs (`revision_arg`
  refuses them), as the plan couldn't name the ref it writes.
- **`ref_transaction` held open** (prepare, then do something else, then commit or abort)
  stays outside a plan: a node is one call that runs to its end, and holding locks across
  other nodes' processes, or rounds, isn't something the engine models.

## The rules, as implemented

- **Reads hoist.** A node may run once its inputs are done, if no node before it in program
  order that hasn't run may conflict with it. So a read runs as early as it can, up to the
  last earlier write that may affect it.
- **Rounds.** Each round runs every node that may run, but for those that write while a read
  may run: the reads that may run go first, so the writes left wait only for each other.
  Nodes of one class and batch key that run in a round are one group, run by one call
  (`execute_group`): one call of a typed function, so one git process where git has a batch
  form, and none where libgit2 answers a read in-process.
- **Groups in program order.** Where a class's group runs its members one after another in
  program order, as running them each alone would (`Node.batches_in_order`: `Fetch`'s
  `--multiple`), a node joins an earlier one of its class and batch key that may run in its
  round though they conflict: it's judged against every other earlier node as before. Else
  it waits for it, as for any conflict, so it never passes it.
- **Failures.** A batched group fails as a whole, unless its class isolates its members'
  failures (the history and tree reads and the batched ref writes do: see History and trees,
  and Ref writes). A write group that isolates them stops at its first failure, in program
  order, leaving its later members without an outcome (`Plan.leave`), as a halt would. That
  differs from running its nodes one at a time, and is accepted by design.
- **A failed read fails alone.** A pure node (`Node.pure`, the dry run's notion: the reads,
  `Map`s and probes) that fails leaves only the nodes that need its result: as an input,
  `after` it, or through a node left so (a `Map` of it, and so what that Map would add),
  transitively (`Plan._leave`); each is `not run, needs <the node>` in `str(plan)` (a Map
  so left without `(it may add reads)`: it adds nothing this run), and in `not_run`. Every other node runs as it would without the failed read and the nodes it
  leaves, as if they were taken out of the program. That differs from running the nodes one
  at a time, on purpose: there a raising read stops the program, and the writes after it don't
  run; here they do, unless they need its result, as a read's failure is an answer (a branch
  that doesn't exist, say), not a reason to stop what doesn't depend on it. A node that only
  conflicts with a failed read (a later write of what it would have read) isn't left: a retry
  runs the read, and what it left, after it (see Retries). Not an option: the plan always does
  so (no `keep_going=`), as a caller that wants a write to wait for a read to pass says so
  with `after=` (a guard; a failed `VerifyRefs`, an Effect, halts the plan).
- **A failed write halts the plan.** A node that isn't pure (an Effect, a
  a node that isn't pure) that fails halts it, as does any node that fails with a
  `PlanError` (the maintainer's decision): a bug in the caller's plan (a Map that may add only
  reads adding a write, a cycle, a node settled without an outcome), not an answer: no later round starts, and of the round's
  groups that haven't started, only those with a node before its first such failure in
  program order run, as program order would have run them, in program order of their first
  nodes; the rest don't. So which groups ran in threads, or took turns, doesn't change the
  outcome, but for a group in a thread that had started before the failure came, which
  finishes, and a group that takes the config lock (see Threads) before the failing group
  finishes, which runs. A write whose `batch_key`, `reads` or `writes` raises, or that `settle`
  fails, is found as a round is chosen, often before the nodes before it have run: it waits,
  nothing after it in program order is chosen, and the rounds go on until every node before it
  has finished, as program order would run them; then it fails, and the plan halts. Such a
  read fails at once, alone: what it reads isn't known, but it never runs, so it keeps nothing
  from running but what needs it.
- **What `execute()` raises.** Either way, as the run ends, `execute()` raises
  `ExecutionException`, for the first failure in program order, with a `PlanState` (also
  `Plan.state()`): the nodes that ran (with readable results), those that failed (with their
  errors), those that didn't run (after a failed write, or needing a failed read), and which of
  the ones that ran can't be undone (`Node.irreversible`), so a tool can tell its user how to
  recover. A caller that doesn't check still sees the failure; one that does reads the answers
  of the reads that didn't fail.
- **A plan runs for real once** (the maintainer, 2026-12-06: "build the plan you want, execute
  it, and build a new plan if you need another execution"). A second `execute()` raises a
  `PlanError`, and a dry run after a real one does too. Dry runs don't count: a plan may be
  dry-run as often as the caller likes, with nodes added between, before its one real run.
  Resuming was what assumed nobody else had written the repository between a failure and the
  retry, and it ran what was left as if nothing had changed since — the same assumption that
  let a node another plan had answered pass for one this plan had run (below). What a run left
  is `state()`'s to report and the caller's to act on, with a fresh plan of fresh nodes.

  The machinery that resumes is still there, for the one thing that still does: a `Retry`'s
  body plan, which runs again the nodes that failed and those that didn't run, never what
  succeeded (a failed group only the members its run didn't report done, from its typed
  result's per-member reports; members with no report run again whole), and for which a node
  done in an earlier attempt is a barrier (`Plan.ran_before`). The library's own plans say so
  with `Plan._reruns`: a retry's body, which is the one plan that runs its nodes again, and
  the driver that restores a checkout. An error boundary's body plan runs once, as the plan
  around it does.
- **A node belongs to one plan.** `plan.add(node)` claims it, and what it reads, and so on
  down (`Node._plan`, `Plan._claim`), and raises a `PlanError` for one another plan has
  claimed. Because a plan resumes its own nodes within a run (above), it would otherwise take a node
  another plan answered for a barrier of its own and never ask it again, giving that plan's
  answer for this one's; and it can't tell a node another plan failed from one of its own, so
  it would simply run it a second time, which is what git-stack met. Claiming as the node
  enters, rather than refusing a foreign outcome as a run starts, also catches the node given
  to two plans before either has run, which has no outcome yet to refuse. A `Value` runs in
  no plan, so it passes freely between them: `Value(node.get())` is how a caller gives one
  plan's answer to the next.

  What a node brings with it is what program order places before it (its inputs, the nodes it
  added, its probes) and what it holds that takes no place there, which the node itself says
  (`Node.enclosed`: an `ErrorBoundary`'s body, which never joins the order around it but
  enters with the boundary all the same). The walk (`_reached`) asks each node rather than
  knowing one class from another, so a class that keeps nodes somewhere new declares them
  there instead of quietly escaping the claim. `Plan.sequence` claims before it touches
  any `after`, so a node it refuses isn't left ordered after this plan's, which the plan it
  belongs to would then refuse for good.

  `add` isn't the only way in, so the claim is made wherever nodes enter. A run claims its
  whole order again, since an `after` may be added to a node that is in the plan already.
  `expand` claims what a node adds as it runs, so a `Map` returning another plan's node fails
  that Map, halting the plan as any `PlanError` of a node's does. And each round, once it has
  run, claims what joined the order while it did, which catches the node a `Map` neither
  returns nor reads but puts in another node's `after`; at the end of the round rather than
  the start, so the last round's are caught too. Nothing else can reach a plan while it runs.
  That last refusal belongs to no node, so it leaves the run as a `PlanError` rather than an
  `ExecutionException` (`plan.state()` still says what ran), as the checks made between rounds
  do; and a `Map` that makes a cycle that way raises `graphlib.CycleError` there, after what
  had run, rather than before the next run as it used to.

  Two plans the library builds of a caller's nodes claim as the plan they stand in for
  (`Plan._owner`): an `ErrorBoundary`'s body plan, made afresh for each of the boundary's
  runs, so a boundary left unfinished runs its body again rather than refusing what the last
  body plan answered; and the plan that drives `restore_checkout`, which runs the caller's
  plan as a `_CheckoutBody`. The plan `_check_boundary_scopes` makes only to order a body for
  checking claims nothing at all (`_place`, not `add`), as it isn't the plan the body is for.
- **Per-node failure callbacks.** `node.on_failure(callback)` calls the callback in
  the calling thread after an ordinary failure and before later work can start. A callback
  returning `True` accepts the error, records it in `PlanState.handled` and prevents a retry
  of that node. Dependents still lack its result. Returning anything else preserves the
  usual failure policy. If the callback raises, both exceptions are reported. Plan errors
  and dry-run failures bypass callbacks.
- **Error boundaries.** `plan.add(ErrorBoundary(body).on_failure(callback))` runs the
  body with the enclosing plan's reordering and batching settings. No work may
  reorder or batch across a boundary. An unhandled error stops the body under the
  scheduler's failure rules for writes, including when the failing node is a read.
  The enclosing Plan then proceeds. The optional callback receives the body's
  `ExecutionException` before the next outer node runs. If that callback raises,
  its error and the original error are reported together. Invalid plans and interrupts
  propagate. A boundary returns the body's `PlanState`, so failures and skipped nodes
  remain available without retrying the body on the next execution. Use `after` to
  supply completed inputs from the enclosing Plan. Each body owns its nodes, including
  nested bodies. Reuse a completed enclosing input as a dependency of a body node. A dry run lists the body without
  running it. Put restoration or other unconditional work after the boundary.
- **Retries, where the caller says which errors may be retried.** `plan.add(Retry(body,
  on=ConfigLockedError))` runs the body as a plan of its own and runs it again while every
  failure is one of `on`, up to `attempts` runs in all (2 by default). The body plan resumes,
  so an attempt runs the nodes that failed and those that didn't run, never what succeeded.
  Errors to retry are required, by `on` or by a `policy`, and there are no retries without a
  `Retry`: the library judges nothing about which errors are safe to run again, since only the
  caller knows what its nodes leave behind when they fail (the maintainer, 2026-12-05,
  reversing a planned `retry_safe(error)` predicate on the nodes themselves). `wait` says how
  long to leave between attempts, given the attempts made so far: `linear_backoff(seconds)`,
  `exponential_backoff(seconds, factor=..., maximum=...)`, or a callable of the caller's (whose
  type is `Wait`), and the plan sleeps that long in the thread running the retry; a wait that
  isn't a number, or is longer than `LONGEST_WAIT`, is refused, and one that raises is reported
  beside the failure it was waiting to retry rather than in its place. A `RetryPolicy(on, attempts,
  wait)` is the three as one object, which a tool settles once and shares, as git's option
  groups are (`CreateBranch`, `Message`).

  The library ships no policy, and no node declares one. The case that would justify it, lock
  contention, is answered below a plan: git waits `core.configLockTimeout` for the config lock
  itself, and `Git.write_configs` retries each change with its own backoff before raising
  `ConfigLockedError` at all, so a plan retrying such a write would re-run a command that had
  already retried (see `git_client.plan.retrying`). Naming an error says a node of this body failing with
  it changed nothing a second run would repeat. An interrupt (Ctrl-C) ends the body's run as
  the `KeyboardInterrupt` or `SystemExit` itself, which `Retry` doesn't catch, so nothing is
  retried then; nor is a `PlanError`, which says the plan is wrong rather than that git
  refused. A dry run skips a `Retry` and reports that it would run, as it does an
  `ErrorBoundary`, leaving its body untouched. `Retry` doesn't contain what it gives up on: the body's
  `ExecutionException` then fails the node, halting the plan around it, and
  `ErrorBoundary([Retry(body, on=...)])` both retries and contains. `Retry` and
  `ErrorBoundary` share a private base (`_Wrapping`: the body, `Node.enclosed`, and the body
  plan the enclosing plan builds), neither inheriting the other, and nothing inherits from
  `Retry`.
- **Oversized command lines.** Executors that can safely split a batch check the
  launch budget against the encoded command. If the estimate or OS rejects it,
  they bisect the group at node boundaries and execute smaller chunks in order.
  An oversized singleton gives its launch error. Pure reads can continue, and a
  failed write leaves later chunks pending. Git runs the normal hooks for each
  invocation. Explicit atomic push groups stay intact, as does each node's own
  transaction. A path-filtered history walk keeps its full filter set in one command.
- **Independent groups overlap, in threads.** Each group is a call of a typed function, which
  starts its git process, waits for it and parses its answer as it would outside a plan. A
  round's groups never conflict, so where overlapping them pays, each group that starts a
  process (`Node.starts_process`) but the first runs in a thread of its own, all at once, and
  the calling thread runs the rest, one after another. It pays where the saving beats
  `thread_start_cost` for each thread: run at once, the round weighs its longest part (the
  calling thread's groups, or one thread's group), so the saving is what all its groups weigh
  less that. A round with one group that starts a process, or none, stays in the calling thread,
  as does one whose threads would overlap little of the calling thread's work. Groups that
  write any of the config (a `BranchConfig` too) take turns, by a lock of the round's: the
  config is one file, whatever keys each writes, and git before 2.56 fails a write at once
  while another git has it locked (2.56 retries for `core.configLockTimeout`, a second by
  default; libgit2 fails at once, and git then makes the change). On Windows, every group of a
  round with such a writer takes turns with it: every git reads the config as it starts, and
  there a read fails while another git renames config.lock over the config (`unable to access
  '.git/config': Permission denied`), where elsewhere the rename is atomic. libgit2's in-process
  write renames its config.lock over the config just as git does, so it takes turns too. Groups that take turns are weighed one after another, so a
  round of them starts no threads that would buy nothing. The round ends with its groups: no
  process is left running between rounds. Costs are added per group and in group order, so
  they don't depend on which thread finished first. A write's failure halts the plan as
  above, whichever thread runs each group: a group that starts after it (in the calling
  thread, or a thread's after its turn) runs only if one of its nodes comes before the
  round's first failed write in program order; a read's failure keeps no group from starting.
  `ExecutionException` names the first failure in program order, whichever thread failed
  first. A round with a node whose git takes the terminal starts no thread (see Live output).
- **Interrupts.** On Ctrl-C (or SIGTERM turned into `SystemExit`, as `Git` advises), which
  reach the calling thread alone, the typed function running there stops its git as it
  always does; no group of the round starts that hadn't, `Plan.aborting` says so (as it does
  after an error that isn't an `Exception`, a bug's, for the rest of the run), and the
  plan stops the gits the threads wait on with `git.stop_running()`, again every 0.05 s until
  they have finished. So an `execute_group` stops at its first `GitError`, or, if it goes on
  to start another git (one per node, say), checks `plan.aborting` before each and gives up
  once it says so: else a git it starts between two stops may run, a write that truly lands
  after Ctrl-C. A group running pure Python can't be stopped, so Ctrl-C waits for it; Ctrl-C
  again abandons it: what its thread gives from then on is dropped, and `plan.aborting` stays
  True for it, there being no round of this plan left to clear the flag (an interrupt ends the
  run it reached, and a plan runs once). The groups
  running then, or the node being settled, are `interrupted` in `Plan.state()`, but for a
  member they had given an outcome before: a node whose git the plan stopped is interrupted,
  not failed, as what it did is unknown (a push may have updated the remote, wholly or in
  part), so its irreversible nodes count in `irreversible`; a retry runs them again.
- **Live output** (`Node.inherit_output`). The nodes whose typed functions take
  `inherit_output` take it too (`Switch`, `Reset`, `Merge`, `CherryPick`, `Revert`, `Rebase`,
  `Commit`, `Sequence`, `Fetch`, `Push`), passed to the typed function: git's output, and its
  input for prompts and editors, are the tool's terminal as it runs (the porcelain's normally
  without `--quiet`), so a tool shows git's progress and hooks' output live, and a hook can ask the
  user (on /dev/tty: git gives a hook no terminal on stdin). `CherryPick` and `Rebase` pass
  `stdout=` through to git with `inherit_output=True`. Two gits can't share a terminal
  (their output mixed, two prompts at once), and Ctrl-C must reach the git that has it:
  - Such a node is a group of its own, its batch key its own (`Plan._declared`), so it never
    shares a git with a node that captures, nor with another that shows its output: their
    output would be one, and a batch's hooks run once for all (a pre-push hook refusing one
    push's ref would fail the others, which alone succeed).
  - Its round starts no thread (`Plan._workers`): every group of it runs in the calling thread,
    one after another, so nothing runs beside it, and Ctrl-C reaches its git (from the
    terminal) and the calling thread, whose typed function stops it as outside a plan. The
    plan has no thread's git to stop, so it calls no `stop_running`: git gets no second
    signal from it. The node is `interrupted`, and the round's groups after it don't start.
    Groups that write the config still take their lock, uncontested.
  - Its result is its typed function's, read from the repository (a push's report from its
    captured `--porcelain` stdout); its failure too, so where git's message went to the
    terminal it's a plain `GitError` (a conflict still `OperationStopped`, from the unmerged
    paths; an empty cherry-pick not).
  - `Fetch` accepts `stdout=` with `inherit_output=True` to route git's live stdout.
    A dry run captures its output, so its round may start threads and `str(plan)` shows
    no mark on it.
  - It gives up batching: N such pushes to one remote are N `git push`es, where batched they
    would be one (`Plan.report` counts them, a group each); and the overlap of its round's
    other groups, which it doesn't weigh, as costs never count threads.
  - `str(plan)` marks it `(output shown)` after the node.
- **Reads nothing used are logged.** A read has no global side effect, so a result nobody
  reads is pure waste: the process or disk read that got it, and the memory the plan holds it
  in. The plan can't *elide* it: a result is observable through another node's `inputs()`,
  which the plan sees, and through the caller's `get()` after `execute()`, which it can't.
  Eliding on "no node consumes it" would make `get()` raise `NotExecuted` where the caller
  added the read to read it, and deferring it to `get()` would read the repository after the
  plan's later writes. So `Node.get()` records that a result was read (a `settle` copying
  it with `copy_outcome` doesn't), and `with Plan(git) as
  plan:` logs at debug level (`git_client.plan.running`'s logger), as the block ends, the nodes
  that ran, declared no writes, and that neither another node consumed nor the caller read;
  not when the block raises, and only a node whose `Node.logged_if_unused` says so: by
  default a reported one (never one of the plan's own, `Node.reported` False); a read kept
  whether or not anything uses it would override it to say False. Only
  then is the caller done with the plan: at `execute()`, an unwanted read looks exactly like
  one about to be read. Once a caller can say a value isn't wanted, dropping that read would
  be trivially correct.
- **Observing.** Every process starts through the plan's client, by the typed functions: its
  `PerformanceRecorder` records each, `git_calls` counts them, and a `FakeGit` answers them
  from its responses (it uses `Backend.GIT`, so its reads are processes), so a project can
  unit-test its plans.
- **Scheduling.** Finding the order with the fewest git processes is a combinatorial
  optimization, NP-hard in general. The rounds are a greedy heuristic: they get the large
  wins (reads hoisted into one batch, writes of one batch key in one), not a promised
  minimum. A round costs O(n²) for n nodes, a plan O(n³) at worst.

## What 0.1.0 changed

The prototype (PR #74) was built on the API before 0.1.0. Ported onto it:

- **Nodes call typed functions only.** The prototype started each group's git with its own
  command line (`Plan.start`, the private `Started`), so a round's groups ran at once: start
  every process, then collect each in turn, stopping them together on Ctrl-C. With the raw
  runners private and every operation typed, a node calls the typed function, which runs its
  process to the end. The process count, and so the costs, are the same. The overlap of
  independent groups' processes (e.g. pushes to two remotes) came back with threads (see the
  rules), rather than typed functions that start a process and return before it ends, which
  would tie the plan's timing to the backend.
- **Reads are libgit2's.** Under the client's default `Backend.SMART`, libgit2 answers many
  reads in-process, starting no process, and falls back to one git process where it would
  answer unlike git; under `Backend.GIT`, every read is a process. So whether a group starts
  a process depends on its class and the client's backend (`Node.starts_process(plan)`), and
  a group answered in-process weighs its disk reads instead (`Node.disk_reads`). A fallback
  isn't foreseen: the estimate takes libgit2 to answer. Batching in-process reads still pays
  (one read of the files for the group, not one per node), but much less: what was worth an
  optional read to find out (a probe; see Costs) is decided by the costs, as before, and
  comes out differently.
- **Pushes' probes are nodes.** The prototype's plan read the remotes' refspecs itself (and
  took them from any ConfigValue's `config --list`), forgetting them after a config write, and
  asked the pushes again; now each push has a probe (`Node.probes`), which the rules order
  like any read, and whose result its `TrackingRef` reads lazily, so the engine knows no node
  class. `Plan(atomic_pushes=)` is gone: `Push(atomic=)` says, False by default.
- **Tests set repositories up with typed functions**, not command lines.

## Costs

Costs are for reports and tests, in nanoseconds. A group weighs one process start (if its
class starts one under the client's backend: `Node.starts_process(plan)`), plus its
in-process disk reads (`Node.disk_reads(nodes, plan)`), plus a base for each member; a node
alone weighs its group of one (`Node.weight(plan)`, `Node.group_cost(nodes, plan)`). The
weights, by system, are named in `plan/cost.py`:

- `process_spawn_cost`, starting one ordinary git process: 1,000,000 on Linux (measured here:
  `git rev-parse HEAD` 1.0 ms, `for-each-ref` 2 ms), 5,000,000 on macOS (4-7 ms), 24,000,000 on
  Windows (about 24 ms on GitHub's runners);
- `disk_io_cost`, one small ordinary disk read in-process (libgit2's): 20,000 on Linux,
  50,000 on macOS, 100,000 on Windows, all unmeasured;
- `node_base_cost`, a node's own Python-level work: 100;
- `thread_start_cost`, starting one Python thread: 60,000 on Linux, 80,000 on macOS, 120,000
  on Windows, all unmeasured; it decides only whether a round's groups run in threads.

They are placeholders, to calibrate from measured durations of each kind of node
(`PerformanceRecorder`). A plan's cost is a sum. `Plan.report()` (and `PlanState`) gives:

- `initial`: the nodes each alone, in program order (no batching, hoisting or settling);
- `optimized`: the groups the plan ran (a settled node weighs the base), and an estimate for
  the nodes not run yet: the rounds and groups the plan would run them in, chosen by the
  code that chooses them as it runs (`Plan._round`, given a simulation of what has finished:
  `Plan._predict`), where a node whose inputs haven't run yet runs alone, after every node
  before it, and a node that would settle runs; so it's exact for a plan whose inputs are
  known and that settles nothing; a retry adds what it runs again;
- `probes`: reads made only to find out whether an optimization applies, kept apart, as they
  may not pay off: a node class that isn't `reported` (`Node.reported` False), run as a
  group: today `RemoteRefspecs`, the pushes' probe (see Pushes), which weighs its read only
  where it makes it;
- `ratio` (optimized / initial) and `saved`, and `suspicious`: a plan of a process start or
  more, with nodes that could share a group that starts a process, optimized to more than
  9/10ths of its cost.

They catch bugs: `optimized <= initial` always holds for a plan that didn't fail (else a
`PlanCostWarning`, the plan's bug); `suspicious` is logged (debug) for a human to look at.
The plan's rules stay rule-based (fewest processes); the costs decide only whether an
optional read pays for itself.

### What each node costs

The README's Plans has this table, which `tests/test_plan_docs.py` keeps the same here, and
true of each class's `starts_process` (in-process or not) under each backend. † marks a
libgit2 read that falls back to git where libgit2 would read unlike git (see the README's
"Backends"); the costs (`starts_process`, `group_cost`) take libgit2 to answer.

| Node | `Backend.SMART` (the default) | `Backend.GIT` |
| --- | --- | --- |
| `Map`, `Value` | in-process | in-process |
| `ErrorBoundary` | its body's nodes, each as this table says, optimized within their own plan using the enclosing plan's setting; it starts no git itself, but the enclosing plan weighs it as one git start, not its body | the same |
| `Retry` | its body's nodes, as `ErrorBoundary`'s, once for the first attempt and again for each retry: what failed and what didn't run, never what succeeded | the same |
| `ConfigList` | in-process; † one `git config --list` per node | one `git config --list` per node |
| `ConfigValue` | in-process, a round's in one `config_list`; † one `git config --list` for the round (also for a config with includes or `extensions.worktreeConfig`) | one `git config --list` a round |
| `TypedConfig` (`.as_bool()`, ...) | git: one `git config --get` a round's of one type | the same |
| `ConfigColorbool` | git: one `git config --get-colorbool` a round's of one key and `stdout_is_tty` (git takes one key) | the same |
| `WriteConfig` | in-process for a set or unset of the repository's own config, a round's of one scope in one `write_configs`, in order († one `git config`; in a linked worktree, one `git rev-parse` for where the config is); any other change one `git config` each (again while the file is locked) | one `git config` each (again while the file is locked) |
| `RevParse` | in-process, a round's of one `symbolic_full_name` together; † one `git cat-file --batch-check` for all their names (one more after each name git exits on), or with `symbolic_full_name`, one `git rev-parse` a name | one `git cat-file --batch-check` a round (as †); with `symbolic_full_name`, one `git rev-parse` a name (each name once, as the plan weighs it) |
| `RepositoryPath` | in-process; † one `git rev-parse` a round's of one `which` (also `git_common_dir` with linked worktrees, `show_toplevel` where a worktree's config sets `core.worktree`); `git_path`, git: one `git rev-parse --git-path` a round's | one `git rev-parse` a round's of one `which` |
| `ForEachRef` | git: one `git for-each-ref` a round's of the same patterns and options (`merged=` and the other filters too) | the same |
| `SymbolicRef` | git: one `git symbolic-ref` a round's of one ref and `short` | the same |
| `CheckRefFormat` | git: one `git check-ref-format` a round's of one name | the same |
| `Var` | git: one `git var` a round's of one name | the same |
| `IsAncestor` | in-process, each alone; † one `git merge-base --is-ancestor` | one `git merge-base` each |
| `MergeBases` | in-process for two commits, each alone; † one `git merge-base` (also where their merge base is neither commit), as always for three or more, or `octopus` | one `git merge-base` each |
| `Independent` | in-process, each alone; † one `git merge-base --independent` | one `git merge-base` each |
| `ForkPoint` | git: one `git merge-base --fork-point` each | the same |
| `RevList` | git: a round's in one group: in-process walks where libgit2 walks as git does (one include, any excludes, git's default order), and one `git rev-list` for all their commits; one `git rev-list` each other (also where libgit2 can't answer exactly) | one `git rev-list` each |
| `RevCount` | in-process where libgit2 walks as git does (one include, any excludes, git's default order), each alone; † one `git rev-list --count` (as always for other walks) | one `git rev-list --count` each |
| `Reflog` | git: one `git log --walk-reflogs` a round | the same |
| `PatchId` | one `git patch-id` per round, one `git diff-tree` per patch setting for distinct diffs and commits from libgit2 or batched full-diff walks, a `git log` per distinct batched walk, and `git log -p` per remaining Git walk. Explicit diff names and the object format are usually in-process | the same, with Git walking every spec and one `git cat-file` for explicit diff names and `git rev-parse` for the object format when needed |
| `DiffTree` | git: one `git diff-tree --stdin` a round's of the same options, whose names a CatFile resolves in-process († one `git cat-file`), and their `MergeBase`s' merge bases († one `git rev-parse`) | one `git diff-tree`, one `git cat-file`, and one `git rev-parse` for `MergeBase`s |
| `MergeTree` | git: one `git merge-tree --stdin` a round (one more after each pair git can't merge; one each on git 2.38), whose names (not full ids) a CatFile resolves in-process († one `git cat-file`) | the same, and one `git cat-file` where there are names |
| `LsTree` | in-process without paths, each alone († one `git ls-tree`); with paths, one `git ls-tree` each | one `git ls-tree` each |
| `ReadObject` | in-process, a round's through one CatFile; † one `git cat-file --batch-command` from the first name libgit2 leaves to git | one `git cat-file --batch-command` a round |
| `ApplyPatches` | git: one `git read-tree` each, then for each patch a `git apply` and a `git write-tree`, and one `git rev-parse` for where the top of the worktree is (none where the client's cache knows it); each alone, several in threads | the same |
| `CompareReplayedTrees` | git: one `git read-tree` per replay, one shared `git diff-tree` per replay step, then an apply and tree comparison for each pair reached | the same, with revision and tree lookups through git |
| `UpdateRef` | git: one `git update-ref --stdin` a round's of one `message` (where git refuses it, one more each) | the same |
| `VerifyRefs` | git: one `git update-ref --stdin` a round (where git refuses it, one more each) | the same |
| `RefTransaction` | git: one `git update-ref --no-deref --stdin` per node | the same |
| `BranchCreate`, `BranchMove`, `BranchSetUpstream`, `SymbolicRefWrite` | git: one `git branch` (or `git symbolic-ref`) each | the same |
| `BranchDelete` | git: one `git branch -d` (or `-D`) a round's of one `force` (where git deletes not all, one more each, after a read of their branches, in-process) | the same, the read a `git cat-file` |
| `Fetch` | git: one `git fetch --multiple` a round's run of fetches with the same options (one each with refspecs, `write_fetch_head` or a URL); a dry run one `git remote` more each | the same |
| `LsRemote` | git: one `git ls-remote` a round's of one remote and arguments | the same |
| `Remote` | git: one `git remote` for each name and kind of URL, or one to list them | the same |
| `Push` | git: one `git push` a round's to one remote with one `atomic`; and, where it may let pushes to two remotes run together, a read of the remotes' refspecs, in-process († one `git config --list`) | the same, the read a `git config --list` where it pays |
| `Switch`, `Reset`, `Commit` | git: one each, and its function's read of what it did, in-process (†) | one each, and one `git` for that read |
| `Merge`, `CherryPick`, `Revert`, `Rebase`, `Sequence` | git: one each, and its function's reads of what it did, before and after, in-process (†) | one each, and about two `git`s for those reads (the function's docstring says which) |
| `WorktreeAdd`, `WorktreeRemove` | git: one `git worktree` each | the same |
| `Status` | git: one `git status` a round's of the same options | the same |
| `InProgress` | git: one `git status` a round | the same |
| `RebaseInProgress`, `MergeInProgress`, `CherryPickInProgress`, `RevertInProgress`, `AmInProgress`, `BisectInProgress` | in-process, a round's of one class together; † one `git status` (also where libgit2's one state can't tell, e.g. a merge during a rebase) | one `git status` a round's of one class |
| `RepositoryState` | in-process (libgit2's own answer) | in-process |
| `WorktreeList` | git: one `git worktree list` a round | the same |

## Describing a plan

`str(plan)` is its schedule, two spaces a level: a group of several nodes is `Batch: <what it
runs>` (`Node.describe_group`: e.g. `git push origin --atomic`, or `in-process`), a group of
one its node alone, and the groups of a round run in threads are under `Parallel`; rounds
aren't shown otherwise. A Map that may add nodes says so till it has run, and then shows
the nodes it added beneath it (see Maps that add nodes). Each node is `str(node)`
(`Node.describe`: its class and main arguments in git's terms; an argument from another
node's result is that result once the node
has run, and a placeholder naming that node till then), and `(output shown)` after it where
its git takes the terminal (see Live output). The plan's probes aren't shown.

There's one scheduler. Before `execute()`, the schedule is `_predict`'s: the rounds `_round`
chooses and the threads `_runs` gives them, as when the plan runs, from a simulation of what
has finished (`_Simulation`) in place of results, asking each node only what it would be
asked, and keeping nothing; the same prediction is `optimized_cost`'s estimate. Where it can't
know, it's conservative, as the run is for a node whose inputs haven't run: such a node runs
alone and conflicts with everything (it says so); a node that would settle runs; and probes
are taken to find nothing (it says when they'd read). So for a plan whose inputs are known
and that settles nothing, it's what runs (a test checks it over random plans). `execute()`
records each round as it runs it (its groups as `_Run`s, which say whether they started, and
the nodes it settled), and each node's outcome as the run ends: after, the schedule is what
ran, each node `ok`, `failed: <error's class>`, `not run` or `interrupted`, then the nodes not
run since, in program order. Describing a plan runs no git.

A prediction of a plan of n nodes, each waiting for the one before it (a read, an update of a
ref to its result, a push of that ref), takes about n rounds, so each round must cost little:
a round stops scanning the nodes left at the first that keeps all after it from the round
(one whose resources aren't known: `_bars`), in the run too, which asks a node no sooner than
it did; `order()` stays the plan's while it predicts, and a node class's question that reads
the whole plan (the push probe's `_pays`) is asked once (`Plan.kept`); and the prediction is
kept while the plan stays as it was (its client, `optimize` and `safe_hooks`, its ops, a
run, its nodes' inputs and outcomes), as `report()`, `optimized_cost` and `str(plan)` each
ask for it. 600 such nodes take about 0.03 s.

## Dry runs

`plan.execute(dry_run=True)` runs what changes nothing, to refine the plan: a tool reads what
the plan's reads answered (e.g. config naming which branches to push), adds the writes they
decide, dry-runs again, and prints the plan, the writes with the branches, refs and ids they'd
act on. Built on the maintainer's request (2026-11-30): "it executes any pure operations ...
any operation that would mutate is not run, but instead skipped".

- **One scheduler.** A dry run is a run: the same rounds, groups, batches, threads and halts
  (`_round`, `_runs`, `_run`), given which nodes it doesn't make (`Plan._skips`). It runs the
  pure nodes (`Node.pure`: every node but an `Effect`), so the
  reads, `Map`s and the pushes' probes. A node it doesn't make is chosen as one that runs, in
  the round a real run would run it (once its inputs are done, or won't be: it settles
  nothing), and recorded as what `would run` (`PlanState.would_run`, apart from `not_run`),
  with its group: so a batch shows as one (`Batch: git push origin`).
- **No wrong answers.** A pure node that needs the result of a node the run doesn't run, or
  that comes after a write the run doesn't make that may change what it reads (they conflict,
  as `Plan.conflicts` judges them: a write whose resources aren't known, its inputs unrun,
  conflicts with every node after it), would answer for the repository before the write: it's
  left unknown (`Plan._unknowable`), not run, `not run, after <the write>` or `not run, needs
  <the node>` in `str(plan)`, in `not_run`, unless it can answer as if the write had run
  (below). So every answer a dry run gives is the one the real run would give, where its
  writes succeed: such a read waits for no write in a real run either, and could have run
  first, or reads what the writes would leave.
- **As if the writes had run** (`plan/would_be.py`; the maintainer's decision, 2026-12-02, for
  git-stack's `sync`, one plan whose dry run reaches its decision and lists its writes). A
  write the run doesn't make, or makes only as its git's dry run, may say exactly what it
  would do (`Node.would_be`, a `WouldBe`): the refs it would leave at an id, or delete; where
  HEAD would point (a branch, or detached at a commit; or where it did, at another commit:
  `KEEP`); and what else it would write that the dry run can't say (`besides`). Asked lazily,
  once a read needs it, given what the writes before it would leave (`State`); taking the
  write to succeed (where it would fail, a real run halts there, and nothing after it runs):
  - `Fetch`: its dry run's report, each local ref it names (the tags it follows, the refs it
    prunes) at its new id, or gone; besides, every configured remote's
    `refs/remotes/<remote>/HEAD`, which a fetch may set (`followRemoteHEAD`, git 2.48) and
    its dry run doesn't (see Remotes), and FETCH_HEAD with `write_fetch_head`. The objects
    are there already. Before git 2.41, no report: nothing said.
  - `Switch`: HEAD on the branch it names, where that branch exists (else git would make it
    of a remote's, `checkout.guess`, or fail: nothing said); `create`: that branch at its start
    point's commit, where it doesn't exist (or `force`), HEAD on it, the config besides (the
    upstream git may set); `detach`: HEAD detached at the target's commit; an orphan: nothing
    said. The worktree besides, as the dry run doesn't switch it.
  - `Reset`: HEAD's branch (or HEAD itself, where detached) at the commit; ORIG_HEAD and the
    worktree besides. For a create, detach or reset, the start point or target must
    resolve to a commit before the dry run can predict the new HEAD.
  - `UpdateRef`: direct fully qualified refs at their new ids, or gone, once each target and
    lease can be resolved against earlier predicted writes. A failed or unknown lease leaves
    the whole transaction unknown. Symbolic destinations, pseudo-refs and replace refs stay
    unknown. A checked-out branch's tip moves in the prediction, without moving the worktree.
  - `Merge(ff="only")`: HEAD's branch (or detached HEAD) at the target commit if it is a
    fast-forward, or at its current commit if it already contains the target. The worktree
    and merge bookkeeping remain unknown. If either tip or their ancestry cannot be used
    to predict a successful merge, the tip stays unknown.
  - `Commit`, other `Merge`, `CherryPick`, `Revert`: HEAD where it was (`KEEP`), at a commit no dry
    run can know; `Rebase`: HEAD on its branch, where that is a branch, at such a commit. Every
    ref under refs/ besides (the branches they move, `update_refs`' too, and the pseudo-refs,
    ORIG_HEAD, ..., which a read by such a name reads under refs/ too, as gitrevisions' rules
    look there), the objects and the worktree.

  Other writes say nothing yet (`roadmap.md`).
  A pure read after writes, each of the plan's client, that may change what it reads, all of
  which have entered the dry-run schedule, answers as if they had run where its replacement
  read avoids their unknown effects (`Node.as_if`), through a twin run in its place (in its
  group: `Plan._as_if_answers`, `_run_group_now`), its outcome copied to it:
  - The reads of history and objects (`IsAncestor`, `MergeBases`, `Independent`, `RevList`,
    `RevCount`, `PatchId`, `MergeTree`, `DiffTree`, `LsTree`, `ReadObject`) and `RevParse` read
    by ids (`by_ids`): a copy whose inputs are Values with each name in a revision that is the
    full name of a ref the writes would leave at an id replaced by that id, and "HEAD" by its
    branch's name, or commit if detached (`State.name`, `substitute`). That's what git reads:
    a ref's full name is the first of gitrevisions' rules, so where the ref exists git reads
    it as that ref; their answers are of the objects, not of the names (merge-tree and
    diff-tree are given ids anyway: a CatFile resolves names first). A name the writes would
    delete or move to an unknown id leaves it unknown (git would look for a deleted name under
    its other names); a short name (`origin/main`) stays as it is, and as its rules may find
    it as such a ref, the twin conflicts (below): unknown. `RevParse(symbolic_full_name=True)`
    answers with the name itself where the writes would leave its ref (HEAD's branch is
    `CurrentBranch()`'s to say). `ForkPoint` and `Reflog` read reflogs, which a write adds
    to: unknown.
  - `ForEachRef` runs as it is (a copy), where its patterns can't keep a ref the writes would
    write (judged by `RefPattern`'s prefix overlap, as every conflict is), nor HEAD where they
    move it (its HEAD marker): else it's unknown. Which refs its patterns keep is git's to say
    (porting its pattern rule was rejected in the review of the ref reads, 2026-11-30), so
    the writes' refs aren't put in its answer.
  - `ReadHead` (`CurrentBranch()`, `Head()`): the branch HEAD would be on (detached:
    `DetachedHeadError`, failing alone, as for real), and its commit, the id the writes would
    leave the branch at, else the branch's now (read as it runs), or the detached commit.
    HEAD where no write moves it is read once a dry run (`Plan._head_now`).

  The twin declares what it reads, which must not conflict with what the writes would write
  besides, nor, but for a twin that puts their refs and HEAD in its answer itself
  (`Node.handles_refs`: `ReadHead`'s), read a ref they'd write or HEAD where they'd move it
  (`State.conflicts`): else the read is unknown as before. A read of history declares HEAD for
  git's config, which `includeIf "onbranch:"` makes HEAD's branch's: where it reads HEAD only
  so (`Node.reads_head_for_config_only`: no revision of it reads HEAD), and the config, as
  `config_list` reads it, has no `includeif.onbranch:` key (in any case), HEAD moving changes
  nothing it reads, and it's answered; else it's unknown (the maintainer's decision,
  2026-12-02). So a read after a `Switch` that reads the worktree (a status, a diff's or
  merge's attributes) is unknown, and a list of `refs/remotes/<remote>/` after a fetch is
  unknown, as the remote's HEAD may change (the dry run doesn't act on `followRemoteHEAD`'s
  meaning: the maintainer's decision, 2026-12-02). It shows `ok (as after <the writes>)`
  (or `failed: ... (as after ...)`), and the next run that isn't dry runs it again, and what
  needed its result (a Map that added nodes from it adds them again: `_redo_dry_made`), as it
  describes a repository that doesn't exist yet. A write after it shows the values it would be
  given; one whose own would-be asks a read (`Reset`'s commit, `Switch`'s branch) asks it with
  `rev_parse`, in-process where libgit2 answers, outside the plan's rounds and costs.
- **Reads nothing consumes still run.** The plan can't know which results the caller will
  `get()` to decide what to add (see "Reads nothing used are logged"), and the maintainer asked
  to skip a read only where it's sure it won't be used, which it never is.
- **No hooks**, by the maintainer's decision (2026-11-30): "if we pass in dry_run, it implies
  no_verify where applicable". The nodes a dry run runs run none.
- **A write's own dry run** (`Node.dry_runs`, the maintainer's request, 2026-11-30): a class
  whose git has one runs it in a dry run, in the groups a real run would, its result what it
  would do (`Plan.dry_run` tells its `execute_group`), shown after it
  (`Node.describe_dry_run`). It's a write all the same: a read after it that may read what it
  writes stays unknown but where its report says what it would leave (see "As if the writes
  had run"), and one before it that it
  conflicts with waits for it no more than for any write the dry run doesn't make. A node
  needing its result runs; the next run that isn't dry takes both back and runs them for
  real (`_redo_dry_made`). A dry run after it takes it as not made either, as it isn't: a read
  added since that it may change stays unknown too. Where its git can't report (an old git), its execute_group gives
  it no outcome (`Plan.skip`), and it would run. Today `Fetch`'s (see Remotes); the others are
  in `roadmap.md`. The reads after it that its report covers answer as if it had run (below).
- **Describing.** After a dry run `str(plan)` is `Plan (dry run)`: the rounds that ran, each
  node `ok` or `failed`, the writes that `would run` where the run chose them, then the
  unknown nodes. A node's description shows an argument that's another node's result as that
  result once it has run (`Node.describe`, `shown`): so a write whose inputs ran shows the
  branch, the remote and the id it would write. The writes an earlier dry run didn't make
  aren't shown again.
- **Failures** are a run's: a failed read fails alone, and a failed write (a `Fetch`'s dry
  run, say) halts it. A node it leaves as it needs a failed read isn't taken for a `Map` whose
  additions may change what follows it (`after` it), as a real run leaves it too, adding
  nothing.
- **Then for real.** The caller may add nodes and dry-run again, or run for real: neither runs again what a dry run answered. That
  takes the repository to be as the dry run read it, the plan's assumption of no other writer
  (see Assumptions) stretched across the runs, so what a dry run since the last real run
  answered isn't a barrier (`ran_before`) to the next; a caller that waits in between, or
  lets its user change things, makes a fresh plan. A dry run's costs are what it ran, with
  `optimized` estimating the rest; the next run's add up (a plan that dry-ran gives no
  `PlanCostWarning`, as a retried one gives none).

## Maps that add nodes

The maintainer's request (2026-11-30), in place of conditional nodes: "allowing a Map node to
map to 0 or more nodes? then whatever conditional or loop logic we need could be accomplished
in a Map node."

- **What it returns.** A `Map`'s `fn` returns a value, which is its result, as before; or a
  node, or a list or tuple of nodes, which its execute_group gives the plan (`Plan.expand`, for
  any class whose `Node.adds` says it may add nodes) in place of a result. The Map's result is
  then that node's result, or a list (a tuple) of theirs, in order. An empty list or tuple is a
  value: the same either way. A list mixing nodes and values is a value. Typed by overloads on
  `Map.__init__`: `fn` returning `Node[T]` makes a `Map[T]`, `Node[T] | None` a `Map[T | None]`,
  a tuple of `Node[T]` a `Map[tuple[T, ...]]`, another sequence a `Map[list[T]]`, anything else
  a `Map` of it. A function that returns a node at times and another value at others (but None)
  is typed as its value: a condition returns a list (`[]` or `[node]`), and a loop ends with a
  `Value`.
- **Where they go.** In the Map's place in program order: `order()` places the nodes a node
  added (`Node.added`) after its inputs and before it, with the nodes they read that aren't
  placed yet, so before every node after the Map. One already in the plan is used where it is,
  not added again; one after the Map moves before it (with what it reads that was after the
  Map), as running the plan one node at a time would run it then. A node that reads the Map (a
  cycle) fails it with a PlanError. They're asked, checked (`Node.check`), scheduled, batched,
  threaded, settled and conflict-checked like any others, in the same `execute()`: the round
  after the Map's, the plan re-orders (`_grow`). They may be Maps that add nodes: a loop is a
  Map returning a Map, till one returns a `Value`.
- **The Map's outcome.** It runs no group of its own once it has expanded: as each round ends,
  an expanded Map whose added nodes are done gets their results (`_complete`), in program order,
  so a nested one first; once one of them fails, it fails with that error, and the plan goes on
  as at any failure of the added node: what needs the Map is left, if it's a read; the plan
  halts, if it's a write (`ExecutionException.node` is the added node, the first failure in
  program order). One whose added node is left (it needs a read that failed) is left too,
  needing it; one whose input failed is left, adding nothing. A retry runs what failed, the added nodes too, and doesn't call
  `fn` again: the expansion is kept, its inputs having succeeded. `fn` raising fails the Map,
  which adds nothing; a retry calls it again.
- **Until it has run** (the barrier), what it adds isn't known. Each Map says what it may add
  (`Node.adds`): only reads by default ("reads"), or anything with `adds_writes=True` ("nodes").
  Until it has expanded, it conflicts with each node after it in program order that what it may
  add could conflict with (`Plan._may_affect`): one that writes, or declares nothing, or
  (without `safe_hooks`) runs hooks; with `adds_writes`, also one that reads. A node that reads
  and writes nothing (another Map, a Value) never conflicts with it: its own run is pure, and
  what each adds is judged against the other's once placed. As it reads and writes nothing
  itself, a Map's questions are asked without its inputs (`_asked_after`), so one whose inputs
  haven't run no longer keeps every node after it from a round (`_bars`): the reads after it run
  before it. A node a "reads" Map places (one it adds, or moves from after it, and what they
  read that wasn't before it) that may write (declares writes or nothing, may add writes, or
  runs hooks without `safe_hooks`) fails with a PlanError, before it runs, in both modes: one
  the plan has asked already fails the Map as it expands, which then places nothing
  (`Plan.expand`); one it hasn't, as it's asked (`_declared`), failing the Map with it. A read
  after the Map may already have run, taking it to add only reads. A push isn't settled as a
  repeat of one before such a Map, nor refused as conflicting with it (`Push._may_change`), as
  what the Map adds may move its branch.
- **Why "reads" by default, with no flag for a Map that adds nothing.** Measured over the plan's
  randomized and cost tests (at 4da935fb, before dry runs: 193 tests; the groups started, those
  that start a process, and their summed cost): before this change (a Map read and wrote
  nothing, but barred everything while its inputs hadn't run) 42,008 / 34,732 / 142.22e9; every
  Map a barrier to every node that reads or writes until it has run ("nodes" for all) 42,000 /
  34,726 / 142.18e9; "reads" by default 41,914 / 34,642 / 141.72e9. So the default costs
  nothing, and saves a little (reads hoist past Maps waiting for their inputs), with no flag for
  a Map that adds no nodes; and git-stack's conditions (per branch, a read, then a Map adding a
  read where it says so) batch the added reads of every branch into one round: with "nodes",
  each branch's reads would wait for the Map before them. A Map that adds writes says so, or
  fails loudly.
- **Describing.** Before a Map has run, it's shown with `(it may add reads)` or `(it may add
  nodes)` after it, what follows it predicted as if it added none: the prediction counts what it
  can know (as for a node whose inputs haven't run, which it shows alone). Once it has expanded,
  it's `Map f(...): N nodes`, each node it gave beneath it (where they ran is in their own
  rounds), one that was in the plan already as a placeholder (`<Put x 20>`). `initial_cost` and
  `optimized_cost` count the added nodes from then on.
- **Dry runs.** A Map is pure: a dry run runs one whose inputs it knows, and what it adds joins
  the run (reads run, writes would run); one whose added nodes won't run is left unknown,
  `needs` the first of them, as is one whose inputs won't run (`not run, needs <the node> (it
  may add reads)`). A node after an unknown Map that what it may add could conflict with is
  unknown too (`after` it), as it is after a write the run doesn't make.
- **Not done:** a class other than Map that adds nodes (the engine's `Plan.expand` and
  `Node.adds` are general, but no other class uses them).

## Complexity

For a plan of n nodes, each declaring r resources (few):

- **A round is O(n² · r) at worst:** each node left is checked against the earlier nodes
  still waiting (`Plan.conflicts`, comparing their resources), up to the first that
  conflicts.
- **Rounds are usually few**, about one per write barrier, since most nodes batch. A chain
  of nodes that each conflict with every other takes a round per node, but each node stops
  at its first check: about n²/2 checks in all. The worst case is a chain where each node
  conflicts only with the one before it (A writes x, B reads x and writes y, C reads y and
  writes z...): a round per node, each node checking every one before it, about n³/6
  checks against n processes, O(n³ · r).
- `order()` is O(n + e) (e the inputs and `after=` edges); `state()` and `report()` are
  O(n); running a round adds O(n) Python work, and claims what has joined the order since the
  last round (`Plan._claim`, O(n + e) to derive the order).
- **`add` is O(what the node newly reaches)**: it claims the node and what it reads, stopping
  where the plan holds a node already (`Plan._claim_entering`), since what was under that one
  was claimed with it. So building a plan is linear in its nodes and edges however deep it is
  — a chain of 800 nodes added one at a time takes 0.0015 seconds, measured, where walking the
  whole chain each time took 0.17. What that leaves at `add` is everything a caller builds
  fresh; a node hung under a claimed one afterwards (an `after`) is caught by the run's own
  claim over the whole order instead.

At about 1 µs per check (an estimate, not measured), the checks of that worst-case chain
cost more than its process starts on Linux (about 1 ms each) from n ≈ 80, and more than the
starts plus git's own run time (2 ms or more each) from n ≈ 110. On macOS and Windows, where a
start costs 5 to 24 times more, that break-even is far higher; where libgit2 answers the
reads in-process, far lower. Typical plans (tens of nodes, most of them batching, so few
rounds) are far below it. See the roadmap for indexing the waiting nodes by resource, and
measuring the per-check cost.

## Testing

The randomized tests compare `optimize=True` with `optimize=False` on random plans (of fake
nodes, and of real pushes, config reads and writes and ref moves against real remotes, with
`Push.settle` and `check` off for program order, so git answers each push), run and then
retried with more nodes: among them a barrier that declares nothing but reads and writes
cells, and reads and writes whose questions (or `settle`) fail once, so a read failing alone
(and what needs it left), a write's halt, and their retries are compared too (the oracle,
`optimize=False`, follows the same rule: a failed read fails alone in both; a failure found as
a round is chosen; groups never fail there, since a failed group differs from program order
by design), and of history and tree reads, by name and by
id, among branch moves, merges and writes of objects some of them read by id, under each
backend; of porcelain writes (switches, commits, resets, cherry-picks, merges, rebases,
some stopping on a conflict) among reads of HEAD, branches, ids, the status, config, diffs and
the worktrees, with hooks that log each run: the logs, the refs and each node's outcome must
agree, but for a read program order didn't reach after a failure, which may have run before
the failing write; of ref and branch writes (each made to succeed, from a model of what
program order has made so far) among reads of refs, reflogs, config and ancestry, comparing
each node's outcome and the refs, the branches' config and the symbolic refs after; and of
fetches (of either remote, with refspecs, prune, tags or FETCH_HEAD at times), ls-remotes and
remote reads among pushes, moves of the remotes' branches and refspec changes, under each
backend, with reads of the refs fetches write. They check `optimized <= initial` for each, on
every cost profile, running the plans once more per profile. `tests/plan_helpers.py` names the
profiles (`COST_PROFILES`: each system's weights, and two extremes of a process start against
a disk read, 10:1 and 10000:1), set by patching the weights, never by the system CI runs on;
and the representative scenarios with the least share of their initial cost the optimizer
must save (`COST_REDUCTIONS`, with `COST_REDUCTIONS_BY_PROFILE` where a profile differs, e.g.
a plan of in-process reads saves less where a disk read is as cheap as a node's base),
checked by `assert_cost_reduced`. Each threshold is what the optimizer saves now less a
margin of about a tenth. One scenario saves nothing (threshold 0, ratio exactly 1), so a false
optimization fails too. Each new node family adds a scenario at least; a change that lowers a
threshold says why.

## Assumptions

- **Hooks are well behaved** (`Plan(safe_hooks=True)`, the default). A batched command runs
  each hook as the commands one by one would. A hook may change the worktree or index (a
  formatter in pre-commit whose changes go in the commit) or fail its operation (tests in
  pre-push), but makes no surprise commit and touches no unrelated ref or config: a node
  declares what git itself touches. A tool that wants hooks out of the way passes
  `no_verify` to the operations that take it (commit, push). With `safe_hooks=False`, every
  node whose operation can run a hook (`Node.runs_hooks`) is a barrier, conflicting with
  every node but those of its own commute class (`Node.commute_class`). As githooks lists
  them and git 2.56 runs them: commit, merge, cherry-pick, revert, rebase, switch, reset,
  worktree add, push, fetch and every ref write (`update_ref`, `ref_transaction`, branch
  writes, through the reference-transaction hook) run hooks, all nodes now. A batched ref
  write runs the reference-transaction hook once for the group's transaction (and once a node
  where that failed): the same updates committed, in fewer transactions; a batched fetch, once
  for each remote's, as fetches one at a time would.
- **No concurrent writers.** The caller holds a lock (git-stack does) and retries promptly,
  so nobody else writes during `execute()` or between a failure and its retry: hoisted
  reads, a known answer, and a retry that skips what its run reported done all presume it.
  Between two runs, the caller may change anything (`Plan.ran_before`).
- **Only refs named HEAD are symbolic**, as git makes them: HEAD (pointing at any ref) and a
  remote's `refs/remotes/<remote>/HEAD`, pointing under `refs/remotes/<remote>/` (as `git
  clone` and `git remote set-head` make it). A `RevParse`, `ForEachRef` or history read of
  another ref doesn't declare what it might point at. (`SymbolicRef` relies on none of it: it
  reads the ref's own content.) `SymbolicRefWrite` keeps it, refusing any other ref (see Ref
  writes); a node that writes a symbolic ref otherwise must declare a write wide enough for
  the reads of every ref it could make point elsewhere.
- **Server side effects aren't modelled** (a server's hooks, CI started by a push).
- **What a merge writes is read only through its result.** A node that adds objects whose ids
  a caller may know beforehand (planned: fetch, `hash_object`, `mktree`, `commit_tree`)
  writes `OBJECTS`, which every read of a name that may be an id reads. `MergeTree` doesn't
  declare its writes: a merge's trees and blobs are known only from its result, so a read of
  them takes it as an input and waits anyway; declared, every MergeTree (which reads
  `OBJECTS`) would wait for the one before it, and none would share a process. A caller that
  works out a merge's tree id itself, and reads it after the merge in program order, isn't
  supported. Nor is a ref named as a full object id (git reads such a name as the id): 40 hex
  digits in a SHA-1 repository, 64 in a SHA-256 one, though the plan takes either length as an
  id in both.
- **Object writes among themselves.** Two writes of `OBJECTS` conflict, as any two writes of
  a resource do, though adding objects commutes. Fetches don't need them to commute: they
  conflict among themselves anyway (see Remotes) and batch in program order
  (`batches_in_order`). A family of object writers that should batch (`mktree`,
  `hash_object`) can do the same, or a resource whose writes commute while reads wait.
- **Fetches' tags.** No two remotes a plan fetches from have a tag of one name at different
  objects (git keeps the first a fetch brings). Fetches keep program order, so the plan gives
  what program order does even then; the assumption is kept so a later relaxation (fetches of
  other options reordered) stays sound.
- **A full ref name is that ref.** A push's source written in full (`refs/heads/a`) is that
  ref. git matches a refspec's source among the local refs (`match_explicit_lhs`), where
  `refs/<name>` (`refs/refs/heads/a`) is a strong match too: with both, git refuses the push
  ("src refspec matches more than one"); with only `refs/refs/heads/a`, it pushes that, where
  the plan declared `refs/heads/a`. No tool makes such a ref.
- **Remotes are other repositories**, but `.`: a remote configured, or a URL or path given,
  that is this repository isn't seen as one, so a fetch or ls-remote of it doesn't declare
  that it reads the local refs, nor a push to it that it writes them. A push to `.` itself
  does (see Pushes).

## The public API

Decided by the maintainer (2026-11-30), for 0.1.0:

- **`git_client.plan` is public**: its `__all__` is `Plan`, its errors and state, `Node`,
  `Value`, `Map` and `lift`, and the nodes, each named after its typed function, names kept
  where they're `git_client`'s for something else (`git_client.ConfigValue` is a type,
  `git_client.Push` and `git_client.Reflog` revisions, `git_client.IsAncestor` and
  `git_client.ForkPoint` `merge_base`'s questions, `git_client.Merge` `merge_tree`'s pair,
  `git_client.Commit` `rev_list`'s commits, `git_client.Status`, `git_client.InProgress` and
  `git_client.RepositoryState` what the reads of the same names give): a caller imports them
  from `git_client.plan`. `git_client` exports only `Plan` and what a caller catches or reads
  of it (`PlanError`, `ExecutionException`, `NotExecuted`, `PlanState`, `OperationStopped`,
  `ConflictingPushes`, `CostReport`), imported on first use so that `import git_client`
  doesn't load the plan's modules. `PlanCostWarning`, the warning a plan that optimized to
  more than its initial cost gives, is `git_client.plan`'s alone.
- **Node classes outside the library aren't supported yet.** The hooks a node class
  implements (`batch_key`, `reads`, `writes`, `asked_after`, `check`, `settle`, `probes`,
  `execute_group`, `group_cost`, ...), the `Plan` methods they call (`set_result`, `fail`, `expand`, `leave`,
  `copy_outcome`, `access`, `conflicts`, `ran_before`, `aborting`, `kept`), the base classes
  (`Effect`, `HistoryRead`, `WorktreeWrite`, ...) and the resources stay the library's own,
  documented as such in `Node`'s and `Plan`'s docstrings rather than renamed private.
- **The nodes are those git-stack's git operations need** (every family above). The other
  typed functions get nodes as tools need them (`roadmap.md`).
- **The assumptions above** are in `docs/issues.md`, each with what breaks and its fix.

## Planned rules (not implemented yet)

- **Pure reads by full object id** dedupe plan-wide. They hoist already (see History and
  trees), up to a config, HEAD, replace-ref or object write. Most are libgit2's in-process: what
  deduping would save is a disk read, not a process.
- **Read-read dedupe** between writes: equal reads with no write between them that may affect
  them run once.
- Not decided: **ref-id-only elision**, a read of a ref's id after a write of that ref with a
  known new value, valid only if the write succeeded (a reference-transaction hook may refuse
  it), never for symrefs (`HEAD`) or replace refs, nor for fields the write doesn't set
  (upstream, track, dates). Under `Backend.SMART` the read is in-process: it would save a
  disk read, not a process, and so likely isn't worth its rules.
- **The cost estimate in the performance record**, next to the plan's wall time, and weights
  calibrated from measured per-node-type durations (`PerformanceRecorder`), which would also
  show a group libgit2 couldn't answer, which the estimate takes to be in-process.
- Not needed: choosing a backend per node by cost: the client's backend decides, and
  `Backend.SMART` takes libgit2 wherever it answers as git does.
- **Purity is a class's, not an instance's** (the maintainer, 2026-12-05), reversing
  `ConfigRead(pure=False)` (2026-11-29). The flag let a caller ask for a config read the plan
  never drops, and won over a class of its own because a group is keyed by `(type(node),
  batch_key)` and nodes of different classes never share one, so two classes could not collapse
  into the single `config_list` a config group already reads every key with. It's gone
  regardless: one node can't be pure and impure, `Node.pure` is the class's, and nothing used
  `pure=False` outside the tests and these docs. A read that must be made for its own sake
  would be a class whose `pure` is False, and would be its own group — the process the flag
  saved, payable if such a read is ever wanted. The rule it carried has nothing to act on
  until the plan drops reads.
- Not planned: **config-read elision** beyond the rule above (reads are cheap, under
  `Backend.SMART` in-process; includes and other scopes would make a finer rule unsound),
  **dead-write elimination** (a write has global side effects, so the plan may never drop one
  however little its result is read; git performs both writes anyway), and cancelling writes.

## Git clients within a plan

`plan.add(WithGit(git, nodes))` adds the body's nodes in program order. The scope
selects the Git client for those nodes, implicit inputs and probes, and new nodes a
Map adds. An explicitly added input keeps its own scope. A shared implicit input
must have one unambiguous client. Use a nested scope to select a different client.

Batch keys include Git object identity. Two scopes selecting the same object have
no ordering barrier of their own. The scheduler orders work using distinct
clients conservatively, even across linked worktrees or across clients that differ
only in configuration. This preserves shared-ref ordering and lets every HEAD,
index and worktree operation run in the right context. An error boundary still
runs as its own schedule. A boundary inside a scope uses that scope as its default.

## Restoring the checkout

`Plan(git, restore_checkout=True)` uses a boundary around the original execution and
schedules restoration nodes after it. The original plan keeps its scheduling and failure policy.
It records the plan client's checkout before each real
execution. After the scheduler finishes, it attempts a quiet switch to the starting
branch at its current tip, or detaches at the saved commit. If already at the saved
checkout, it does nothing. A branch that disappeared is a restoration error. If the
run also failed, both errors are reported in an exception group.

The switch runs outside the node graph, so node outcomes still describe the execution.
On retry, completed nodes retain their outcomes. A caller whose remaining nodes
depend on the checkout left by a completed switch must return to that checkout before
retrying. Dry runs leave the checkout alone.

## Planned: undo (design only, not implemented)

Undo is optional, and costs extra reads, so it's opt-in (`Plan(undo=...)`, or per node). A
node can be undone only if the plan has the state before it, read before it runs:

- a config write: the key's value before (a config read);
- a ref write (`update_ref`, `ref_transaction`, create, rename or delete a branch, set an
  upstream): the refs before (a refs read; a deleted branch's tip);
- a push: the remote's branch before (`ls_remote`), undone by a push back with a lease,
  which a server or its hooks may refuse, and after which CI may already have run;
- a working-tree operation (reset, merge, rebase, cherry-pick, commit, switch): the HEAD
  before, restored at best effort (`reset --hard` or a checkout can destroy uncommitted
  changes, and hooks have side effects);
- object writes (`mktree`, `commit_tree`, `hash_object`) need none: they leave only
  unreferenced objects.

What can't be undone is an implicit commit point: a push without the remote's branch read
before, removing a dirty worktree, what hooks did. On a failure with undo on, the plan
rolls back to the last commit point (one of those, or an explicit marker), and reports
where it stands. Under `Backend.SMART` the reads before each write are mostly in-process, so
undo costs far less than it would have.
