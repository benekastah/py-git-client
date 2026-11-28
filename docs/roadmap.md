# Roadmap

What's left to build in py-git-client. Only what's still to do lives here: when something
is done, remove it in the same change. What's wrong with what's built is in
[issues.md](issues.md).

- **A template that stands in for an existing repository.** `RepoTemplates.copy` copies only
  what `build` made, so a test module that wants its own template on top of a `repo` already
  made (e.g. a per-module fixture) needs extra plumbing; git-recommit's tests hit this.
- **Batched ahead/behind counts of pairs.** `refs(ahead_behind=)` counts many refs against one
  base, and `push_track` against where git would push each; move-forward still runs one `git
  rev-list --left-right --count` per branch that tracks a local branch (rare), each against
  its own base (`<remote>/<branch>`, which git's `%(push)` names only under some
  `push.default`s); one process for several pairs would replace them.
- **A plan's rounds in O(n · r) in the typical case** (low priority until a large plan is
  seen; [plan.md](plan.md), Complexity): index the waiting nodes by resource, so a node is
  compared only with earlier waiting nodes sharing a resource, keeping undeclared nodes
  (which conflict with everything) in a list of their own; hooks (`commute_class`) and
  tracking refs keep today's semantics. The randomized soundness tests are the oracle,
  comparing the indexed rounds with today's. First, benchmark the per-check cost, with
  in-process fake nodes in chains of 50, 100, 200 and 400 of both shapes: each node
  conflicting with every other (about n²/2 checks), and each conflicting only with the one
  before it (about n³/6), to replace the 1 µs estimate.
- **Whether a plan should use threads.** Decide by the costs ([plan.md](plan.md), Planned:
  threads): a thread pays only where the blocking in-process work it overlaps (pygit2 calls
  that release the GIL, large disk reads: measure them first) weighs more than starting it;
  never for waiting on a git process, which already runs at once.
