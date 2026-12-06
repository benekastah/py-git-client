"""Every collection parameter of the public API, and what an iterator does to it.

A parameter typed `Sequence` that the library reads more than once (to check it, then to give
it to git) is emptied by the first read if it's an iterator, and the call then quietly does
less than it was asked: these refuse one, with a TypeError naming the parameter. One read
once, and every parameter typed `Iterable`, takes any iterable and must give what a list
gives. The table below says which each parameter is, and `test_every_collection_parameter_is_covered`
fails if a parameter is added, renamed or removed without it, so the rule can't be documented
more completely than it's kept.

The Plan's public nodes (`git_client.plan.__all__`) count too, by their constructors (and
`Plan`'s methods): a node copies a collection it's given as it's made (a tuple, or a list for
`after`), and builds its command from that copy as the plan runs, so its case checks what it
keeps. `Node`'s hooks (`check`, `settle`, ...) are the library's own, not public, so they
aren't cases.

These run no git: what's asserted is that the library builds the same command, stdin and
environment from an iterator as from a list, which is its own doing, not git's (the behavior
each parameter's own tests check against real git, e.g.
`test_rebase_refuses_a_stop_at_that_isnt_a_sequence`). A FakeGit records every command, so a
parameter lost on a second read shows as a command built without it.
"""

import annotationlib
import enum
import inspect
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast, override

import pytest

import git_client
import git_client.plan
from git_client import (
    ArgumentListTooLongError,
    Bisect,
    BlameRequest,
    ConfigLockedError,
    ConfigSet,
    ConflictError,
    CorruptObjectError,
    CreateBranch,
    DeleteBranches,
    DetachedHeadError,
    Diff,
    DiffPatch,
    EmptyCherryPickError,
    ErrorBoundary,
    FetchRefspec,
    FetchRejectedError,
    Git,
    GitError,
    GitTimeoutError,
    IndexEntry,
    MissingObjectError,
    MoveBranch,
    NoAnswerError,
    NotARepositoryError,
    NotStartedError,
    OperationInProgressError,
    PatchFailedError,
    PushRejectedError,
    PushUpdate,
    ReadOnlyGit,
    RefUpdate,
    RemoteError,
    Retry,
    Revisions,
    SetUpstream,
    TemporaryIndex,
    TreeEntry,
    UnknownRevisionError,
    UnmergedPathsError,
    WrongTypeError,
    add,
    bisect_good,
    bisect_skip,
    bisect_start,
    blame,
    branch,
    cherry_pick,
    commit_tree,
    config_get,
    diff_tree,
    fetch,
    for_each_ref,
    hash_object,
    hook_run,
    ls_files,
    ls_remote,
    ls_tree,
    merge_base,
    merge_tree,
    mktree,
    mv,
    parse_revisions,
    patch_id,
    pull,
    push,
    rebase,
    reflog,
    remote,
    replace_delete,
    restore,
    rev_parse,
    revert,
    update_index,
    update_ref,
    verify_pack,
)
from git_client.plan import (
    ApplyPatches,
    BranchCreate,
    BranchDelete,
    BranchMove,
    BranchSetUpstream,
    CherryPick,
    Commit,
    CompareReplayedTrees,
    DiffTree,
    ExecutionException,
    Fetch,
    ForEachRef,
    Independent,
    LsRemote,
    LsTree,
    Map,
    Merge,
    MergeBases,
    Node,
    Plan,
    PlanState,
    Push,
    Rebase,
    RefTransaction,
    Remote,
    Reset,
    Revert,
    Switch,
    SymbolicRefWrite,
    UpdateRef,
    Value,
    VerifyRefs,
    WithGit,
    WorktreeAdd,
    WorktreeRemove,
    WriteConfig,
)
from git_client.plan.nodes import Effect
from git_client.testing import Call, FakeGit

ZEROS = "0" * 40

# What a parameter's annotation says it takes, in the signature's own words.
COLLECTIONS = ("Sequence[", "Iterable[")


@dataclass(frozen=True)
class Case:
    """One collection parameter: `call` runs its function with `items` for it, and `refused`
    says the library reads it more than once, so an iterator raises TypeError. `responses` are
    the commands FakeGit answers (`(arguments, stdout)`) for the call to reach the one under
    test."""

    call: Callable[[FakeGit, Any], object]
    items: list[Any]
    refused: bool = False
    responses: Sequence[tuple[list[str], str]] = ()


ERRORS = (
    ConfigLockedError,
    ConflictError,
    CorruptObjectError,
    DetachedHeadError,
    EmptyCherryPickError,
    FetchRejectedError,
    GitError,
    GitTimeoutError,
    MissingObjectError,
    ArgumentListTooLongError,
    NoAnswerError,
    NotARepositoryError,
    NotStartedError,
    OperationInProgressError,
    PatchFailedError,
    PushRejectedError,
    RemoteError,
    UnknownRevisionError,
    UnmergedPathsError,
    WrongTypeError,
)


def _error_case(error: type[GitError | NoAnswerError]) -> Case:
    """An error's `args` is git's command line, which it reads once, into `command`."""
    return Case(lambda fake, items: error(items, 1, "no").command, ["log"])


# `cat-file --batch-check` answering the probe line of zeros, then one name: enough for a
# write's read of HEAD before it, and anything else answered with nothing.
RESOLVES_HEAD: list[tuple[list[str], str]] = [
    (["cat-file"], f"{ZEROS} missing\n{'1' * 40} commit 123\n"),
    ([], ""),
]


def _temporary_index(fake: FakeGit, call: Callable[[TemporaryIndex], object]) -> object:
    # A path of its own, as the one TemporaryIndex makes is a new scratch directory each time,
    # which would put a different GIT_INDEX_FILE in every call's environment. No file is made:
    # only git reads one, and FakeGit starts none.
    with TemporaryIndex(fake, "index") as index:
        return call(index)


# An input to order an effect after, for `after`.
EARLIER = Value("earlier")

# What makes each of the plan's effects, but for `after`.
EFFECTS: dict[str, Callable[[list[Node[object]]], Effect[object]]] = {
    "BranchCreate": lambda after: BranchCreate(CreateBranch("topic", "main"), after=after),
    "BranchDelete": lambda after: BranchDelete("topic", after=after),
    "BranchMove": lambda after: BranchMove(MoveBranch("old", "new"), after=after),
    "BranchSetUpstream": lambda after: BranchSetUpstream(
        SetUpstream("topic", "origin/main"), after=after
    ),
    "CherryPick": lambda after: CherryPick("main", after=after),
    "Commit": lambda after: Commit("message", after=after),
    "Fetch": lambda after: Fetch("origin", after=after),
    "Merge": lambda after: Merge("main", after=after),
    "Push": lambda after: Push("origin", "main", after=after),
    "Rebase": lambda after: Rebase("main", "b", after=after),
    "RefTransaction": lambda after: RefTransaction({"refs/heads/main": "main"}, after=after),
    "Reset": lambda after: Reset("main", after=after),
    "Revert": lambda after: Revert("main", after=after),
    "Sequence": lambda after: git_client.plan.Sequence("rebase", "abort", after=after),
    "Switch": lambda after: Switch("main", after=after),
    "SymbolicRefWrite": lambda after: SymbolicRefWrite("HEAD", "refs/heads/main", after=after),
    "UpdateRef": lambda after: UpdateRef(RefUpdate("refs/heads/main", "main"), after=after),
    "VerifyRefs": lambda after: VerifyRefs({"refs/heads/main": "main"}, after=after),
    "WorktreeAdd": lambda after: WorktreeAdd("path", after=after),
    "WorktreeRemove": lambda after: WorktreeRemove("path", after=after),
    "WriteConfig": lambda after: WriteConfig(ConfigSet("a.b", "c"), after=after),
}


def _effect_case(make: Callable[[list[Node[object]]], Effect[object]]) -> Case:
    return Case(lambda fake, items: make(items).after, [EARLIER])


class _Expanding(Map[object]):
    """A Map that gives the plan `items` to add, as they are (see the Plan.expand case)."""

    def __init__(self, items: object) -> None:
        super().__init__(object)
        self.items = items

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Any], plan: Plan) -> None:
        for node in nodes:
            plan.expand(node, node.items)


def _expanded(fake: FakeGit, items: object) -> object:
    """What a Map gets of the nodes `items` it adds (Plan.expand)."""
    plan = Plan(fake)
    node = plan.add(_Expanding(items))
    plan.execute()
    return node.get()


def _failed_state() -> PlanState:
    return PlanState(ran=(), failed={EARLIER: ValueError("failed")}, not_run=())


CASES: dict[str, Case] = {
    "Git.ceiling_directories": Case(
        lambda fake, items: Git(ceiling_directories=items), [Path.cwd()], refused=True
    ),
    "ReadOnlyGit.ceiling_directories": Case(
        lambda fake, items: ReadOnlyGit(ceiling_directories=items), [Path.cwd()], refused=True
    ),
    "Revisions.include": Case(lambda fake, items: Revisions(items), ["main"], refused=True),
    "Revisions.exclude": Case(
        lambda fake, items: Revisions("main", exclude=items), ["old"], refused=True
    ),
    "Revisions.paths": Case(
        lambda fake, items: Revisions("main", paths=items), ["src"], refused=True
    ),
    "DeleteBranches.names": Case(
        lambda fake, items: branch(fake, delete=DeleteBranches(items)), ["topic"]
    ),
    "TemporaryIndex.add.paths": Case(
        lambda fake, items: _temporary_index(fake, lambda index: index.add(items)), ["a"]
    ),
    "TemporaryIndex.update_index.entries": Case(
        lambda fake, items: _temporary_index(fake, lambda index: index.update_index(items)),
        [IndexEntry("100644", ZEROS, "a")],
    ),
    "add.paths": Case(lambda fake, items: add(fake, items), ["a"]),
    "bisect_start.good": Case(lambda fake, items: bisect_start(fake, "bad", items), ["good"]),
    "blame.requests": Case(
        lambda fake, items: blame(fake, items), [BlameRequest("a", "main")], refused=True
    ),
    "branch.delete": Case(lambda fake, items: branch(fake, delete=items), ["topic"]),
    "commit_tree.parents": Case(
        lambda fake, items: commit_tree(fake, "tree", items, "m"), ["parent"]
    ),
    # Any matches a walk (Revisions) too, which isn't a sequence.
    "diff_tree.diffs": Case(
        lambda fake, items: diff_tree(fake, cast("Sequence[Diff]", items)), ["p0"], refused=True
    ),
    "diff_tree.paths": Case(
        lambda fake, items: diff_tree(fake, ["p0"], paths=items), ["src"], refused=True
    ),
    "diff_tree.pathspecs": Case(
        lambda fake, items: diff_tree(fake, ["p0"], pathspecs=items), ["src"], refused=True
    ),
    "fetch.refspecs": Case(
        lambda fake, items: fetch(fake, ["origin"], items), [FetchRefspec("refs/heads/main")]
    ),
    "fetch.remotes": Case(lambda fake, items: fetch(fake, items), ["origin"], refused=True),
    "for_each_ref.contains": Case(
        lambda fake, items: for_each_ref(fake, contains=items), ["main"], refused=True
    ),
    "for_each_ref.no_contains": Case(
        lambda fake, items: for_each_ref(fake, no_contains=items), ["main"], refused=True
    ),
    "for_each_ref.merged": Case(
        lambda fake, items: for_each_ref(fake, merged=items), ["main"], refused=True
    ),
    "for_each_ref.no_merged": Case(
        lambda fake, items: for_each_ref(fake, no_merged=items), ["main"], refused=True
    ),
    "for_each_ref.points_at": Case(
        lambda fake, items: for_each_ref(fake, points_at=items), ["main"], refused=True
    ),
    "for_each_ref.sort": Case(
        lambda fake, items: for_each_ref(fake, sort=items), ["refname"], refused=True
    ),
    "hash_object.contents": Case(
        lambda fake, items: hash_object(fake, items), [b"a\n"], refused=True
    ),
    "ls_files.paths": Case(lambda fake, items: ls_files(fake, items), ["a"]),
    "ls_remote.patterns": Case(
        lambda fake, items: ls_remote(fake, "origin", items), ["refs/heads/main"]
    ),
    "ls_tree.paths": Case(lambda fake, items: ls_tree(fake, "tree", items), ["a"]),
    "merge_tree.pairs": Case(lambda fake, items: merge_tree(fake, items), [(ZEROS, ZEROS)]),
    "mktree.trees": Case(
        lambda fake, items: mktree(fake, items),
        [[TreeEntry("100644", "blob", ZEROS, "a")]],
        refused=True,
    ),
    "mv.sources": Case(lambda fake, items: mv(fake, items, "to"), ["a"], refused=True),
    "parse_revisions.texts": Case(lambda fake, items: parse_revisions(items), ["main"]),
    "patch_id.specs": Case(
        lambda fake, items: patch_id(fake, items), [DiffPatch((ZEROS, ZEROS))], refused=True
    ),
    "pull.branches": Case(
        lambda fake, items: pull(fake, "origin", items), ["main"], responses=RESOLVES_HEAD
    ),
    "push.updates": Case(
        lambda fake, items: push(fake, "origin", items), [PushUpdate("refs/heads/main", "main")]
    ),
    "rebase.stop_at": Case(
        lambda fake, items: rebase(fake, "main", "b", stop_at=items), [ZEROS], refused=True
    ),
    "remote.names": Case(lambda fake, items: remote(fake, items), ["origin"]),
    "replace_delete.originals": Case(lambda fake, items: replace_delete(fake, items), ["old"]),
    "restore.paths": Case(lambda fake, items: restore(fake, items), ["a"]),
    "rev_parse.git_path": Case(
        lambda fake, items: rev_parse(fake, git_path=items), ["HEAD"], refused=True
    ),
    "update_index.entries": Case(
        lambda fake, items: update_index(fake, items), [IndexEntry("100644", ZEROS, "a")]
    ),
    "update_ref.updates": Case(
        lambda fake, items: update_ref(fake, items), [RefUpdate("refs/heads/main", "main")]
    ),
    "verify_pack.indexes": Case(
        lambda fake, items: verify_pack(fake, items), ["pack.idx"], refused=True
    ),
    **{f"{error.__name__}.args": _error_case(error) for error in ERRORS},
    **{f"plan.{name}.after": _effect_case(make) for name, make in EFFECTS.items()},
    "Plan.expand.added": Case(_expanded, [EARLIER]),
    # Both copied as it's made: the body to a tuple, `after` as every effect's is.
    "ErrorBoundary.body": Case(lambda fake, items: ErrorBoundary(items).body, [EARLIER]),
    "ErrorBoundary.after": _effect_case(lambda after: ErrorBoundary([], after=after)),
    "Retry.body": Case(lambda fake, items: Retry(items, on=ValueError).body, [EARLIER]),
    "Retry.after": _effect_case(lambda after: Retry([], on=ValueError, after=after)),
    "ExecutionException.group": Case(
        lambda fake, items: ExecutionException(EARLIER, items, _failed_state()).group, [EARLIER]
    ),
    "plan.WithGit.nodes": Case(lambda fake, items: WithGit(fake, items).nodes, [EARLIER]),
    "plan.ApplyPatches.patches": Case(
        lambda fake, items: [p.get() for p in ApplyPatches(None, items).patches], [b"patch"]
    ),
    "plan.CompareReplayedTrees.pairs": Case(
        lambda fake, items: CompareReplayedTrees(ZEROS, items).pairs.get(), [(ZEROS, ZEROS)]
    ),
    "plan.DiffTree.paths": Case(
        lambda fake, items: DiffTree((ZEROS, ZEROS), paths=items).paths, ["src"]
    ),
    "plan.DiffTree.pathspecs": Case(
        lambda fake, items: DiffTree((ZEROS, ZEROS), pathspecs=items).pathspecs, ["src"]
    ),
    "plan.Fetch.refspecs": Case(
        lambda fake, items: Fetch("origin", items).refspecs, [FetchRefspec("refs/heads/main")]
    ),
    "plan.ForEachRef.sort": Case(lambda fake, items: ForEachRef(sort=items).sort, ["refname"]),
    "plan.LsRemote.patterns": Case(
        lambda fake, items: LsRemote("origin", items).patterns, ["refs/heads/main"]
    ),
    "plan.LsTree.paths": Case(lambda fake, items: LsTree("tree", items).paths, ["a"]),
    # rebase reads it twice, so the node refuses an iterator as it's made.
    "plan.Rebase.stop_at": Case(
        lambda fake, items: Rebase("main", "b", stop_at=items).stop_at.get(), [ZEROS], refused=True
    ),
}


def _methods(label: str, public: type) -> list[tuple[str, Callable[..., object]]]:
    return [
        (f"{label}.{attribute}", member)
        for attribute in vars(public)
        if not attribute.startswith("_")
        and inspect.isfunction(member := getattr(public, attribute))
    ]


def collection_parameters() -> set[str]:
    """Every parameter of the public API whose annotation says it takes a collection, as
    `<function>.<parameter>` or `<class>[.<method>].<parameter>`."""
    found: set[str] = set()
    targets: list[tuple[str, Callable[..., object]]] = []
    for name in git_client.__all__:
        public = getattr(git_client, name)
        if inspect.isfunction(public):
            targets.append((name, public))
        # An enum's signature is EnumType.__call__'s `*values`, the machinery's, not ours.
        if inspect.isclass(public) and not issubclass(public, enum.Enum):
            targets += [(name, public), *_methods(name, public)]
    for name in git_client.plan.__all__:
        public = getattr(git_client.plan, name)
        if getattr(git_client, name, None) is public:
            continue  # git_client's too (Plan, its errors and state): a case of that name
        if inspect.isclass(public) and not issubclass(public, enum.Enum):
            # A node's own methods are its class's hooks (see the module's docstring).
            targets.append((f"plan.{name}", public))
            if public is git_client.plan.Plan:
                targets += _methods(f"plan.{name}", public)
        elif inspect.isfunction(public):
            targets.append((f"plan.{name}", public))
    for label, target in targets:
        if target.__init__ is BaseException.__init__:  # its *args: no collection, no signature
            continue
        # Annotations as written: evaluating them raises for a class defined before a type
        # it names (errors.py's PushResult), and the words are what the API promises.
        signature = inspect.signature(target, annotation_format=annotationlib.Format.STRING)
        found |= {
            f"{label}.{parameter.name}"
            for parameter in signature.parameters.values()
            # A variadic takes a collection of its items however its annotation reads, since
            # that names one item (`*commits: Rev`), so asking the annotation alone misses it.
            if parameter.kind is inspect.Parameter.VAR_POSITIONAL
            or any(kind in str(parameter.annotation) for kind in COLLECTIONS)
        }
    return found


def test_every_collection_parameter_is_covered() -> None:
    assert set(CASES) | set(SPREAD) == collection_parameters()


def outcome(case: Case, items: object) -> tuple[list[Call], object]:
    """What the call did with `items`: every command FakeGit was asked to run (its arguments,
    stdin and environment), and what the call returned or raised."""
    fake = FakeGit()
    for arguments, stdout in case.responses:
        fake.respond(arguments, stdout=stdout)
    answer: object
    try:
        answer = case.call(fake, items)
    except Exception as error:  # noqa: BLE001 (whatever it raises, it must raise the same)
        answer = (type(error), str(error))
    return fake.calls, answer


REFUSED = sorted(key for key, case in CASES.items() if case.refused)
READ_ONCE = sorted(key for key, case in CASES.items() if not case.refused)


@pytest.mark.parametrize("key", REFUSED)
def test_a_parameter_read_twice_refuses_an_iterator(key: str, git_calls: list[object]) -> None:
    case = CASES[key]
    for iterable in ((item for item in case.items), set(map(repr, case.items))):
        with pytest.raises(TypeError, match="sequence"):
            case.call(FakeGit(), iterable)
    assert git_calls == []  # before git starts


@pytest.mark.parametrize("key", READ_ONCE)
def test_a_parameter_read_once_takes_an_iterator(key: str) -> None:
    case = CASES[key]
    given = outcome(case, list(case.items))

    # First that the call shows its items at all, so an emptied iterator couldn't pass as one.
    assert given != outcome(case, []), "this case can't tell its items from none"
    assert outcome(case, iter(case.items)) == given


# A variadic parameter takes its items spread, so the collection itself is the mistake, and
# the one a caller makes who reads `reflog(git, refs)` as taking a list. Each refuses it by
# name, rather than reaching the code that takes each item for one and failing there: an
# assert_never ("Expected code to be unreachable"), a str method missing on a list, or the
# list used as a dict key.
SPREAD: dict[str, Callable[[FakeGit, Any], object]] = {
    "rev_parse.names": lambda fake, items: rev_parse(fake, items),
    "merge_base.commits": lambda fake, items: merge_base(fake, items),
    "reflog.refs": lambda fake, items: reflog(fake, items),
    "config_get.keys": lambda fake, items: config_get(fake, items),
    "for_each_ref.patterns": lambda fake, items: for_each_ref(fake, items),
    "cherry_pick.commits": lambda fake, items: cherry_pick(fake, items),
    "revert.commits": lambda fake, items: revert(fake, items),
    "bisect_good.commits": lambda fake, items: bisect_good(fake, items),
    "bisect_skip.commits": lambda fake, items: bisect_skip(fake, items),
    "hook_run.args": lambda fake, items: hook_run(fake, "pre-commit", items),
    "Bisect.good.commits": lambda fake, items: Bisect(fake).good(items),
    "Bisect.skip.commits": lambda fake, items: Bisect(fake).skip(items),
    "Plan.sequence.ops": lambda fake, items: Plan(fake).sequence(items),
    "plan.CherryPick.commits": lambda fake, items: CherryPick(items),
    "plan.ForEachRef.patterns": lambda fake, items: ForEachRef(items),
    "plan.Independent.commits": lambda fake, items: Independent(items),
    "plan.Map.inputs": lambda fake, items: Map(lambda *values: None, items),
    "plan.MergeBases.commits": lambda fake, items: MergeBases(items),
    "plan.Remote.names": lambda fake, items: Remote(items),
    "plan.Revert.commits": lambda fake, items: Revert(items),
    "plan.UpdateRef.updates": lambda fake, items: UpdateRef(items),
}


# write_configs says what a change is instead: a collection there is more often a change of
# the wrong shape than one to spread (see its own check, and test_client's).
OWN_MESSAGE: dict[str, str] = {"Git.write_configs.changes": "ConfigSet, ConfigUnset"}
SPREAD["Git.write_configs.changes"] = lambda fake, items: fake.write_configs(items)


@pytest.mark.parametrize("key", sorted(SPREAD))
def test_a_variadic_parameter_refuses_the_collection_itself(
    key: str, git_calls: list[object]
) -> None:
    parameter = key.split(".")[-1]
    expected = OWN_MESSAGE.get(key, rf"{parameter}.*\*")
    for collection in (["x"], ("x",), {"x"}, (item for item in ["x"])):
        with pytest.raises(TypeError, match=expected):
            SPREAD[key](FakeGit(), collection)
    assert git_calls == []  # before git starts
