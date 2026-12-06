# Roadmap

What's left to build in py-git-client. Only what's still to do lives here: when something
is done, remove it in the same change. What's wrong with what's built is in
[issues.md](issues.md).

- **More writes saying what a dry run's reads would see** (see `docs/plan.md`, Dry runs: "As
  if the writes had run"): the branch writes (`BranchCreate`, `BranchDelete`,
  `BranchMove`), `RefTransaction` and `SymbolicRefWrite` say exactly what they'd leave, but
  give no `Node.would_be` yet, so the reads after them stay unknown.
- **The writes' own dry runs, in a plan's dry run** (the maintainer, 2026-11-30): after the
  dry run (`Plan.execute(dry_run=True)`, where a `Fetch` runs `fetch --dry-run` already: see
  `docs/plan.md`, Dry runs), each a branch of its own, each node class's `dry_runs` with its
  report as its dry run's result, and each, as every dry run, implying no_verify (no hook):
  - `Push` through `push --dry-run --porcelain` (the typed `push(dry_run=True)`): checked, it
    reports each ref's outcome against the remote's real state and changes nothing, but runs
    the pre-push hook unless `--no-verify`, so it passes that.
  - `Merge`, `CherryPick` and `Revert` predicting their conflicts through `merge-tree`.
  - `Rebase` through `git replay` (2.44+): a prediction, as it runs no hooks, autosquash or
    exec.
  - `UpdateRef` and the branch writes (and `VerifyRefs`, a dry run skips today) through a ref
    transaction prepared, then aborted (`ref_transaction`, as `VerifyRefs` checks): the
    reference-transaction hook runs in it unless hooks are off, so that process runs with
    `core.hooksPath` naming an empty directory, as the dry run's fetch does (`fetch`'s
    `--config-env=core.hooksPath=...`).

- **`quiet` becomes the client's, and never reaches git** (the maintainer, 2026-11-30).
  `Git(..., quiet=True)`, the default, with each typed function's `quiet` defaulting to its
  client's, and **the `--quiet` flag never passed to git at all**. It says one thing only:
  whether the library writes git's output to the tool's stdout and stderr. That inverts
  today's five `quiet` parameters (`switch`, `reset`, `merge`, `commit`, `pull`, all in
  `porcelain.py`), which ask git to print less — pointless by itself, since the library
  captures git's output and reads or discards it, so there is nothing for the flag to spare
  the caller. Not passing the flag is also what keeps parsed output trustworthy: `push`
  already refuses a `quiet` because `--quiet` would make a `PushResult` wrong rather than
  merely terser, and that reasoning holds for any command whose output is read.

  It replaces a lot: `inherit_output` is on about 52 functions (40 in `porcelain.py`, 10 in
  `stopped.py`, and one each in `remotes.py` and `pushing.py`), and `quiet=False` is what it
  means. One client-level default with per-call overrides would take that parameter out of
  all of them, which is most of the value.

  Four things to settle when doing it, none of them assumed here:
  - **It governs stderr freely, stdout only where the library doesn't consume it.** Where
    stdout is parsed (`push --porcelain`) or is the protocol (`CatFile`'s batch stream), it
    can't simply be handed to the terminal. `inherit_output` already splits the streams for
    exactly this reason. Its cost, which git-stack noticed: a push's ref lines go to the
    parsed stdout in `--porcelain`'s form, so with `inherit_output` the user sees none (not
    git's `! [rejected] x -> x (stale info)`), and `result.stderr` is None. Decide what
    `quiet=False` shows for them (the forwarded porcelain lines, or git's form from the report).
  - **Progress must stay live; capture-then-print isn't good enough**, and doesn't have to be.
    Git writes progress to **stderr** and results to **stdout**: measured here, `git clone
    --progress` wrote 0 bytes to stdout and every byte of "Counting objects"/"Receiving
    objects" to stderr, and `git push --porcelain --progress` put the report (`To <remote>`,
    the ref line, `Done`) on stdout while "Enumerating objects"/"Counting objects" went to
    stderr. So inheriting stderr gives real live progress for every command, including the
    ones whose stdout we parse, and nothing needs buffering to get it. What
    capture-then-print on stdout costs is only the ordering of a *result* against that
    progress, not the progress itself.
    Where a caller does want stdout live as well — a long `git log` or `diff` whose text they
    also want parsed — **give git's stdout and stderr a file each and forward them as they
    fill** (the maintainer's design): a thread reads from where it last got to and writes the
    new bytes to the tool's real streams, and when git exits the library reads the files for
    the results and returns them exactly as it does today. The caller never sees a file; the
    return types don't change. No `tee` process, and none is needed — the alternative,
    reading the pipes in a loop, starts nothing either. What files buy over pipes is that a
    file never fills, so git is never blocked by a reader that hasn't drained it and there is
    no deadlock to avoid between two streams, which is the whole reason `communicate()`
    exists. Cost: two temporary files to make and clean up, outside any git directory.
  - **Plain output is wanted, not a loss; only progress has to be asked for.** git asks
    whether its output is a terminal, and to a file or a pipe it writes no colour and no
    progress: measured, `git clone` printed 0 "Counting"/"Receiving" lines without
    `--progress` (12 with it), and `git log --oneline --decorate` 0 escape sequences (1 under
    `color.ui=always`). The colour half is the behavior we want — escapes in output the
    library parses would only make it harder, and forwarding it is for the user to read, not
    for us to re-parse. So **don't force colour on**, and when forwarding, **pass
    `--progress` ourselves**, for the commands that take it. `--progress` stays out of the
    public API (the maintainer): a caller asks for output with `quiet=False`, and which flags
    make that work is the library's business, as the rest of a command line already is.
    Checked while writing this: nothing leaks escapes into a parsed read even with
    `color.ui`, `color.diff`, `color.status` and `color.branch` all set to `always` —
    `rev_list`, `reflog`, `for_each_ref`, `status`, `ls_tree`, `diff_tree` and `config_list`
    all gave byte-identical results to a client without them. `for_each_ref` passes
    `--no-color` outright (`batch.py`); the others ask for formats git doesn't colour. Worth
    keeping a test on that, since it's config-dependent and currently holds by construction
    rather than by anything that would fail if it stopped.
  - **Don't colour what we parse, and don't strip colour to parse it.** Stripping is
    unsound, not merely ugly: a commit message may itself hold ANSI escapes, and they
    round-trip correctly today — a subject of `fix \x1b[31mred\x1b[0m thing` comes back
    exactly, where a stripper leaves `fix red thing` and the loss is silent, since nothing
    distinguishes git's colouring from escapes that are the data. It would also make every
    parse depend on the user's colour config, which the library otherwise pins down.
    Nor is anything lost by refusing: the library's answers are typed, so a tool colours its
    own rendering of a `Commit` or a `Ref` rather than wanting git's escapes, and where the
    user sees git's own output it comes through an inherited terminal, which git colours
    natively with no help from us. A client-level `color` option would earn its place only
    for the narrow case of forcing colour *through* to an inherited stream git thinks isn't a
    terminal (a CI log, say) — never for the captured side.
  - **It does not cover stdin, and `inherit_output` does.** `git_passthrough` gives git the
    tool's input as well as its output, which is what lets a user answer a password prompt or
    use an editor. Quietness and interactivity are different questions, so either a separate
    option keeps the stdin half, or `quiet=False` implies inheriting stdin too — decide
    deliberately, because collapsing them silently would take away prompts.
  - **A client-level `quiet=False` reaches the library's own reads too** (`rev-parse`,
    `cat-file`, `for-each-ref`, ...), which is either exactly what a tool debugging git wants
    or far too noisy. Decide whether it applies to every command a client runs or only to the
    operations a caller named.
  - Taking `quiet` and `inherit_output` out of that many public functions is breaking, so it
    goes in a breaking release.
  - A plan's nodes take `inherit_output` already (0.1.1: `docs/plan.md`, Live output), each
    such node a git of its own in the calling thread, its round threadless; with the
    client's `quiet`, they'd take the client's default as the typed functions would.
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
- **Nodes for the other typed functions, as tools need them.** The plan's nodes cover every
  git operation git-stack runs; the rest of the typed functions (`blame`, `mktree`,
  `commit_tree`, `hash_object`, `apply`, `add`, `tag`, the stash, ...) get a node family when
  git-recommit, move-forward or another tool plans them, each with its resources, its batch
  key where git batches it, and a cost scenario ([plan.md](plan.md), Testing).
- **Node classes of a tool's own.** Not supported in 0.1.0: the hooks a node class implements
  and the `Plan` methods it calls are the library's own. Supporting them means settling those
  as API (and what a class must promise: that it keeps to `plan.git`, declares what git
  touches, gives every member an outcome), then documenting and testing them as such.
- **A plan's rounds in O(n · r) in the typical case** (low priority until a large plan is
  seen; [plan.md](plan.md), Complexity): index the waiting nodes by resource, so a node is
  compared only with earlier waiting nodes sharing a resource, keeping undeclared nodes
  (which conflict with everything) in a list of their own; hooks (`commute_class`) keep
  today's semantics. The randomized soundness tests are the oracle, comparing the indexed
  rounds with today's. First, benchmark the per-check cost, with in-process fake nodes in
  chains of 50, 100, 200 and 400 of both shapes: each node conflicting with every other
  (about n²/2 checks), and each conflicting only with the one before it (about n³/6), to
  replace the 1 µs estimate. Also: in `execute()`, a push probe's group cost
  (`RemoteRefspecs._pays`) orders the whole plan again each round, O(n) a round for a plan of
  many pushes; the prediction keeps its answer (`Plan.kept`), and a run could too.
- **Branch deletes without `force` in one git.** A plan runs each `BranchDelete` without
  `force` alone: it reads every ref (its upstream may be any), which the next one writes,
  though git checks every branch of one `git branch --delete` before deleting any, so a
  round of them could share one. It needs a node to declare that its group reads before it
  writes, or a read of each branch's upstream first ([plan.md](plan.md), Ref writes).
- **Which nodes are safe to run again.** A plan can't say, so `execute()`'s resume runs
  everything without an outcome, interrupted nodes included, and the caller decides whether
  that's safe from `PlanState`'s `failed`, `interrupted` and `irreversible`. With the
  knowledge, a retry could be automatic and tunable (on by default, a per-node override,
  how many times), which it can't be safely now: re-running an interrupted `commit` that
  in fact landed would make a second commit.

  `irreversible` isn't the answer: it says an operation can't be undone, not that running it
  again does harm. A push of the same refs is irreversible and yet effectively idempotent; an
  interrupted `commit` is irreversible and must not be repeated; `write_configs` is a write
  that is safe, being "made whole or not at all"; every read is safe.

  **Two states, not three** (the maintainer, 2026-11-29): T, we know the node can be run
  again, and F, we don't. Uncertainty is as good as knowing it can't be: both lead to the same
  decision, so there's nothing to gain by telling them apart. F is the default, and only
  positive knowledge gives T, so no one has to enumerate failure modes correctly to be safe,
  and a node, an error or a backend nobody thought about is F on its own.

  What raises a node to T is its class, the error it raised, or both: a read is T whatever the
  error; a write is T only for errors that are known to leave nothing changed (a
  `ConfigLockedError`, a `PushRejectedError`, any refusal raised before git ran). A
  `GitTimeoutError`, an interrupt, or a git the plan stopped itself is F. So the shape is a
  predicate, `retry_safe(error) -> bool`, defaulting to False — not a classification of
  failures.

  This is only about the automatic decision. `PlanState` should still report `failed`,
  `interrupted` and `irreversible` separately, since a tool (or a person) recovering by hand
  wants to know which of them it's looking at.
- **A `Rebase` that declares the refs it writes, not every ref** (git-stack's Plan port: its
  reads of other stacks' branches waited behind each rebase, though no rebase moves them).
  `Rebase` writes `_EVERY_REF` (as each `_Moving` write does), so no read of a ref hoists past
  it. What it moves is HEAD's branch (or `branch`), HEAD, ORIG_HEAD and the pseudo-refs, and
  with `update_refs` the branches git's `--update-refs` moves: those pointing into the
  rebased range, which git decides as it runs. Narrowing needs those named before it runs
  (e.g. `update_refs` taking the branches the tool expects it to move, checked against
  `RebaseResult`), or a resource for "branches pointing into this range".
- **A node for a replay onto a commit** (git-stack replays a commit onto another without the
  worktree): its patches replayed in a temporary index are `ApplyPatches`; the commit made of
  the tree after it (`commit_tree`) has no node yet.
- **Reads as if refs were already elsewhere** (git-stack: "as if the parent were already at
  X", to plan a restack's later reads before its writes run): an overlay of ref values for a
  plan's reads, given as revisions resolved to ids before git sees them, never by Python
  deciding what git would answer. Until then a tool passes the ids itself (`Map`).
- **Seeding a plan with known answers, and answers kept across plans** (git-stack makes a
  fresh plan per step, and reads again what the last one read): `plan.known(node, value)`, a
  node done from the start as a `Value` is but standing for its read (so `str(plan)` and a
  dry run show it), and a plan that uses a client's `GitCache` for its reads where the
  typed functions do.
- **Equal nodes group whatever their identity** (the maintainer, 2026-12-05; git-stack asked for
  it). Two nodes of one class with equal arguments become one group, so a plan answers them
  together, and a caller never has to share a node object to get one read. `Node` owns it and
  `Effect` overrides it back, so it's reads by default and writes keep one git each (but for
  what "Two nodes asking for the same thing may be done once" allows, PROJECT_AGENTS.md).
  - `Node.batch_key` from the node's own fields (`vars(self)`, less the result and `after`),
    with a lifted argument unwrapped to its value: `lift` wraps a plain argument in a `Value`,
    which is frozen but compares by identity (`eq=False`, as every node does), so without
    unwrapping no two nodes ever match. Checked: unwrapped, two `ConfigValue("user.name")`
    match, and one built on a real upstream node (a `Map`, another read) still doesn't — right,
    since its result isn't known yet and needn't be the same.
  - **`id(self)` wherever a field won't hash** (an `after` list, a `RefTransaction`'s dict), so
    anything the key can't account for simply doesn't group, which is today's behaviour. Fail
    closed: a wrong group gives one node another's answer.
  - Then the default `execute_group` is unambiguous — every member is equal by construction, so
    it reads once and shares the answer out. Combining *different* arguments into one call
    (`rev_parse`'s names, `for_each_ref`'s patterns) stays opt-in, a class overriding
    `batch_key` to something coarser, as `ConfigValue` does.
  - `ConfigList` falls out for free (no fields, so every instance keys alike): see issues.md.
  - **Ordering needs nothing new.** Equal reads merge only where nothing between them
    conflicts, because `_round` admits a node only if it conflicts with no earlier un-run node
    and a group never spans rounds. Checked: `RevParse("topic")`, `UpdateRef` of topic,
    `RevParse("topic")` in one plan answer the old id then the new.
  - For git-stack: this removes the reason to carry a node from one plan into another (its
    `Evidence` shared node objects only so two checks caused one read), so each check can build
    fresh nodes and keep a memo of answers, which is plain data. A node arriving from another
    plan should then be **refused with a clear error** rather than settled from its outcome:
    settling it would sanction the sharing this removes.
- **`Push`'s result as the state it reached** (the maintainer, 2026-12-05). `push` is the one
  write that breaks the rule the others keep — "Writes return what they did, read from the
  repository afterwards, never git's printed text" (PROJECT_AGENTS.md) — because a
  `PushResult` *is* git's printed text, parsed from `--porcelain`. That is where `UP_TO_DATE`
  comes from: git's account of the delta, not the state. A successful push should instead say
  what each target ref now is, as `commit` gives the new commit's id and `merge` a
  `MergeResult(head, kind)`.
  **It needs no read.** A successful update leaves the target at whatever the source resolved
  to locally, and a delete leaves it absent, both known without asking the remote. Inference
  is in fact better than the report here: measured, a `[new branch]` push comes back
  `status=CREATED, old_oid=None, new_oid=None`, so git doesn't give the resulting id at all,
  where the local source's is exact.
  Keep the per-ref report beside the state, for the three things inference can't give: refs
  git pushed that the updates didn't name (`push.followTags`), per-destination partial success
  (a remote with several push URLs, where one fails after another succeeded, and a destination
  never reached has no state rather than an inferred one), and a rejection's reason (`[rejected]
  (stale info)`, not a fast-forward), which only git says and which `PushRejectedError.result`
  carries. The entry below, rendering a `PushResult` as git prints it, needs that report too.
  It also settles duplicate pushes: with the state as the answer, two identical `Push` nodes
  give the same answer by construction, so the merging they already get needs no special case.
- **A `PushResult` written as git prints it** (git-stack shows its user git's push report,
  which `push(inherit_output=True)` gives but a plan's `Push`, its output captured, doesn't):
  a function that renders a `PushResult` (each destination's `To <url>` and each ref's line,
  as git's own report), so a tool prints what git would have, from the parsed result.
- **Plugin nodes for services such as GitHub.** Make the node extension API public so a
  tool can add typed GitHub reads and writes to the same plan as its Git operations.
  Nodes declare their inputs and the resources they read or write. A read of PR #43
  can move ahead of an update to PR #42 if their resources are disjoint. A read of
  #42 after the update waits for it. A query listing open PRs overlaps changes to
  that list, and opening a PR can explicitly wait for the Git push that publishes its
  head branch (`after=(push,)`).
  - Expose the existing `batch_key()`, `execute_group()` and `group_cost()` hooks.
    The scheduler selects the compatible nodes that are ready. The plugin can combine
    their field selections into one GraphQL query with aliases and give each node its
    own result or error. Group by client so a request uses one endpoint and credentials,
    and split large groups to respect query limits. Start with reads batched and
    mutations run individually. Since the scheduler groups by class and key, different
    typed reads (e.g. PR metadata and repository settings) can share a GraphQL query
    node internally if combining them pays.
  - Let a node describe blocking I/O independently of whether it starts a Git process.
    The scheduler can then weigh overlapping an HTTP request with independent Git work.
    Document the extension contract for request timeouts, cancellation and partial
    failures before supporting external node classes.
