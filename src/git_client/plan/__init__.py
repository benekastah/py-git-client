"""A plan: typed git operations collected as a graph of nodes, then run as if one at a time in
the order they were added, but in as few git processes as git's own batch forms allow. See the
README's Plans, and docs/plan.md for its design and rules.

`__all__` is the public API: `Plan`, its errors and state, and the nodes a caller adds, each
named after the typed function it mirrors (some as names of `git_client` that mean something
else: `ConfigValue`, `Push`, `Reflog`, `IsAncestor`, `ForkPoint`, `Merge`, `Commit`, `Status`,
`InProgress`, `RepositoryState`; import them from here). A caller adds nodes, passes nodes as
other nodes' arguments, reads `get()`, `done`, `error` and `irreversible`, orders effects
with `after=` or `Plan.sequence`, and prints a plan (`str(plan)`, its schedule) or a node
(`str(node)`, what it does in git's terms).
External read nodes can subclass Node, declare Resource reads and writes, and implement
`inputs`, `batch_key`, `execute_group` and `describe`. Executors deliver per-node outcomes
with `Plan.set_result` or `Plan.fail`. See docs/plugin-plan-nodes.md for the supported
extension contract and the GitHub example.

Each node's fields are nodes too (`lift` wraps a plain value in a `Value`), and a node reads
them only through `get()` once they've run. A group of nodes (of one class and
`batch_key`) runs once, by its class's `execute_group`, which calls the library's typed
functions (one git process, where git has a batch form; none, where libgit2 answers a read
in-process) and writes each member's result back onto the member.

The semantics are sequential: a plan gives what running its nodes one at a time in program
order gives (`Plan.order`: the ops in add() order, each after the nodes it reads, `after=`
ones too). To run fewer processes, the plan only runs nodes earlier than that, where it
can't change a result (see Plan), given what each node declares it reads and writes (typed
Resources; a node that declares nothing conflicts with everything): a read runs as early as
its inputs allow, but never before an earlier write of what it reads.

A read is always git's (or libgit2's, where it answers as git does): the plan doesn't decide
in Python what git would answer.
"""

from git_client.plan.config import (
    ConfigColorbool,
    ConfigList,
    ConfigValue,
    TypedConfig,
    WriteConfig,
)
from git_client.plan.history import (
    ForkPoint,
    Independent,
    IsAncestor,
    MergeBases,
    PatchId,
    Reflog,
    RevCount,
    RevList,
)
from git_client.plan.index import AppliedPatches, ApplyPatches, CompareReplayedTrees
from git_client.plan.nodes import (
    ExecutionException,
    Map,
    Node,
    NotExecuted,
    PlanError,
    PlanState,
    Value,
    lift,
)
from git_client.plan.porcelain import (
    AmInProgress,
    BisectInProgress,
    CherryPick,
    CherryPickInProgress,
    Commit,
    InProgress,
    Merge,
    MergeInProgress,
    OperationStopped,
    Rebase,
    RebaseInProgress,
    RepositoryState,
    Reset,
    Revert,
    RevertInProgress,
    Sequence,
    Status,
    Switch,
    WorktreeAdd,
    WorktreeList,
    WorktreeRemove,
)
from git_client.plan.pushing import ConflictingPushes, Push, PushReport
from git_client.plan.ref_writes import (
    BranchCreate,
    BranchDelete,
    BranchMove,
    BranchSetUpstream,
    RefTransaction,
    SymbolicRefWrite,
    UpdateRef,
    VerifyRefs,
)
from git_client.plan.refs import (
    CheckRefFormat,
    ForEachRef,
    RepositoryPath,
    RevParse,
    SymbolicRef,
    Var,
)
from git_client.plan.remotes import Fetch, LsRemote, Remote
from git_client.plan.resources import Resource
from git_client.plan.retrying import (
    LONGEST_WAIT,
    RetryPolicy,
    Wait,
    exponential_backoff,
    linear_backoff,
)
from git_client.plan.running import (
    CostReport,
    ErrorBoundary,
    Plan,
    PlanCostWarning,
    Retry,
    WithGit,
)
from git_client.plan.trees import DiffTree, LsTree, MergeTree, ReadObject

__all__ = [
    "LONGEST_WAIT",
    "AmInProgress",
    "AppliedPatches",
    "ApplyPatches",
    "BisectInProgress",
    "BranchCreate",
    "BranchDelete",
    "BranchMove",
    "BranchSetUpstream",
    "CheckRefFormat",
    "CherryPick",
    "CherryPickInProgress",
    "Commit",
    "CompareReplayedTrees",
    "ConfigColorbool",
    "ConfigList",
    "ConfigValue",
    "ConflictingPushes",
    "CostReport",
    "DiffTree",
    "ErrorBoundary",
    "ExecutionException",
    "Fetch",
    "ForEachRef",
    "ForkPoint",
    "InProgress",
    "Independent",
    "IsAncestor",
    "LsRemote",
    "LsTree",
    "Map",
    "Merge",
    "MergeBases",
    "MergeInProgress",
    "MergeTree",
    "Node",
    "NotExecuted",
    "OperationStopped",
    "PatchId",
    "Plan",
    "PlanCostWarning",
    "PlanError",
    "PlanState",
    "Push",
    "PushReport",
    "ReadObject",
    "Rebase",
    "RebaseInProgress",
    "RefTransaction",
    "Reflog",
    "Remote",
    "RepositoryPath",
    "RepositoryState",
    "Reset",
    "Resource",
    "Retry",
    "RetryPolicy",
    "RevCount",
    "RevList",
    "RevParse",
    "Revert",
    "RevertInProgress",
    "Sequence",
    "Status",
    "Switch",
    "SymbolicRef",
    "SymbolicRefWrite",
    "TypedConfig",
    "UpdateRef",
    "Value",
    "Var",
    "VerifyRefs",
    "Wait",
    "WithGit",
    "WorktreeAdd",
    "WorktreeList",
    "WorktreeRemove",
    "WriteConfig",
    "exponential_backoff",
    "lift",
    "linear_backoff",
]
