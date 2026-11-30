"""A plan: typed git operations collected as a graph of nodes, then run in as few git
processes as git's own batch forms allow. Not exported from `git_client`: import it as
`git_client.plan`.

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

from git_client.plan.config import ConfigRead, ConfigValue, TypedConfig, WriteConfig
from git_client.plan.history import (
    ForkPoint,
    HistoryRead,
    Independent,
    InProcessRead,
    IsAncestor,
    MergeBases,
    PatchId,
    Reflog,
    RevCount,
    RevList,
)
from git_client.plan.nodes import (
    Effect,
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
    InWorktree,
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
    WorktreeRead,
    WorktreeRemove,
    WorktreeWrite,
)
from git_client.plan.pushing import ConflictingPushes, Push, RemoteRefspecs
from git_client.plan.refs import (
    CheckRefFormat,
    ForEachRef,
    RepositoryPath,
    RevParse,
    SymbolicRef,
    Var,
    rev_reads,
)
from git_client.plan.resources import (
    CONFIG,
    OBJECTS,
    REPLACE_REFS,
    WORKTREE,
    WORKTREES,
    Access,
    Config,
    LocalRef,
    Objects,
    RefPattern,
    RemoteRef,
    Resource,
    TrackingRef,
    WorkingTree,
    Worktrees,
)
from git_client.plan.running import CostReport, Plan, PlanCostWarning
from git_client.plan.trees import DiffTree, LsTree, MergeTree, ReadObject

__all__ = [
    "CONFIG",
    "OBJECTS",
    "REPLACE_REFS",
    "WORKTREE",
    "WORKTREES",
    "Access",
    "AmInProgress",
    "BisectInProgress",
    "CheckRefFormat",
    "CherryPick",
    "CherryPickInProgress",
    "Commit",
    "Config",
    "ConfigRead",
    "ConfigValue",
    "ConflictingPushes",
    "CostReport",
    "DiffTree",
    "Effect",
    "ExecutionException",
    "ForEachRef",
    "ForkPoint",
    "HistoryRead",
    "InProcessRead",
    "InProgress",
    "InWorktree",
    "Independent",
    "IsAncestor",
    "LocalRef",
    "LsTree",
    "Map",
    "Merge",
    "MergeBases",
    "MergeInProgress",
    "MergeTree",
    "Node",
    "NotExecuted",
    "Objects",
    "OperationStopped",
    "PatchId",
    "Plan",
    "PlanCostWarning",
    "PlanError",
    "PlanState",
    "Push",
    "ReadObject",
    "Rebase",
    "RebaseInProgress",
    "RefPattern",
    "Reflog",
    "RemoteRef",
    "RemoteRefspecs",
    "RepositoryPath",
    "RepositoryState",
    "Reset",
    "Resource",
    "RevCount",
    "RevList",
    "RevParse",
    "Revert",
    "RevertInProgress",
    "Sequence",
    "Status",
    "Switch",
    "SymbolicRef",
    "TrackingRef",
    "TypedConfig",
    "Value",
    "Var",
    "WorkingTree",
    "WorktreeAdd",
    "WorktreeList",
    "WorktreeRead",
    "WorktreeRemove",
    "WorktreeWrite",
    "Worktrees",
    "WriteConfig",
    "lift",
    "rev_reads",
]
