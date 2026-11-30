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
    revision_reads,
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
    ALL_REFS,
    CONFIG,
    OBJECTS,
    REPLACE_REFS,
    Access,
    Config,
    LocalRef,
    Objects,
    RefPattern,
    RefsUnder,
    RemoteRef,
    Resource,
    TrackingRef,
)
from git_client.plan.running import CostReport, Plan, PlanCostWarning
from git_client.plan.trees import DiffTree, LsTree, MergeTree, ReadObject

__all__ = [
    "ALL_REFS",
    "CONFIG",
    "OBJECTS",
    "REPLACE_REFS",
    "Access",
    "CheckRefFormat",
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
    "Independent",
    "IsAncestor",
    "LocalRef",
    "LsTree",
    "Map",
    "MergeBases",
    "MergeTree",
    "Node",
    "NotExecuted",
    "Objects",
    "PatchId",
    "Plan",
    "PlanCostWarning",
    "PlanError",
    "PlanState",
    "Push",
    "ReadObject",
    "RefPattern",
    "Reflog",
    "RefsUnder",
    "RemoteRef",
    "RemoteRefspecs",
    "RepositoryPath",
    "Resource",
    "RevCount",
    "RevList",
    "RevParse",
    "SymbolicRef",
    "TrackingRef",
    "TypedConfig",
    "Value",
    "Var",
    "WriteConfig",
    "lift",
    "rev_reads",
    "revision_reads",
]
