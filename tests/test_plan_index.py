"""ApplyPatches: patches replayed in a temporary index of the node's own, as git-stack tells a
rebased copy of a branch's commits, against real git."""

import tempfile
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import rev

import git_client.plan.index
from git_client import (
    Backend,
    Commit,
    ConflictError,
    FilePatch,
    Git,
    GitCache,
    Head,
    IndexEntry,
    Patch,
    PatchFailedError,
    Peel,
    RefUpdate,
    Rev,
    Revisions,
    TemporaryIndex,
    UnknownRevisionError,
    commit_tree,
    hash_object,
    parse_revision,
    read_tree,
    rev_parse,
    update_index,
    update_ref,
    write_tree,
)
from git_client.plan import (
    AppliedPatches,
    ApplyPatches,
    CompareReplayedTrees,
    DiffTree,
    ErrorBoundary,
    ExecutionException,
    Map,
    Node,
    Plan,
    Reset,
    RevList,
    RevParse,
    Value,
)
from git_client.plan import cost as plan_cost
from git_client.plan.head import ReadHead
from git_client.plan.resources import CONFIG, OBJECTS, WORKTREE, LocalRef
from git_client.testing import GitCall
from tests.plan_helpers import outcome
from tests.test_plan_history import commands

RepoFrom = Callable[[str, Callable[[Git], None]], Git]


def _commit(git: Git, parent: str, message: str, files: dict[str, bytes]) -> str:
    """A commit on `parent` with `files` written over its tree, made without the worktree."""
    blobs = hash_object(git, list(files.values()), write=True)
    entries = [IndexEntry("100644", blob, path) for path, blob in zip(files, blobs, strict=True)]
    with TemporaryIndex(git) as index:
        read_tree(git, parent, index=index)
        update_index(git, entries, index=index)
        tree = write_tree(git, index=index)
    return commit_tree(git, tree, [parent], f"{message}\n")


def make_replays(git: Git) -> None:
    """On make_repo's first commit (main, file `a`), refs (under refs/r/) of: `topic`, t1
    (adds `c`) then t2 (changes it); `onto`, a new base (adds `b`), with `copy`, topic's
    commits made again on it, and `changed`, two commits whose first adds `c` otherwise;
    `clashing`, a base where `c` is there already, and `clash`, two commits on it; `mine`, a
    commit that changes `a`, and `theirs`, a base that changes it otherwise."""
    first = rev(git, "main")
    t1 = _commit(git, first, "t1", {"c": b"c\n"})
    t2 = _commit(git, t1, "t2", {"c": b"c2\n"})
    onto = _commit(git, first, "onto", {"b": b"b\n"})
    copy1 = _commit(git, onto, "t1", {"c": b"c\n"})
    copy2 = _commit(git, copy1, "t2", {"c": b"c2\n"})
    changed1 = _commit(git, onto, "t1", {"c": b"other\n"})
    changed2 = _commit(git, changed1, "t2", {"c": b"c2\n"})
    clashing = _commit(git, first, "clashing", {"c": b"x\n"})
    clash1 = _commit(git, clashing, "t1", {"c": b"c\n"})
    clash2 = _commit(git, clash1, "t2", {"c": b"c2\n"})
    mine = _commit(git, first, "mine", {"a": b"mine\n"})
    theirs = _commit(git, first, "theirs", {"a": b"theirs\n"})
    refs = {
        "topic": t2,
        "onto": onto,
        "copy": copy2,
        "changed": changed2,
        "clashing": clashing,
        "clash": clash2,
        "mine": mine,
        "theirs": theirs,
    }
    update_ref(git, [RefUpdate(f"refs/r/{name}", id) for name, id in refs.items()])


@pytest.fixture
def replays(repo_from: RepoFrom) -> Git:
    return repo_from("replays", make_replays)


@pytest.fixture(params=[Backend.SMART, Backend.GIT])
def client(request: pytest.FixtureRequest, replays: Git) -> Git:
    backend: Backend = request.param
    return Git(replays.directory, backend=backend)


def r(name: str) -> Rev:
    """refs/r/<name>, read as git's syntax (`topic~1`)."""
    return parse_revision(f"refs/r/{name}")


def tree(git: Git, name: Rev) -> str:
    """The id of the tree of the commit `name` names."""
    [found] = rev_parse(git, Peel(name, "tree"))
    assert found is not None
    return found


def patch_of(commit: Rev) -> DiffTree[FilePatch]:
    """The commit's patch, every file's, as git-stack replays it."""
    return DiffTree(commit, output=Patch(binary=True))


def is_rebased_copy(plan: Plan, base: Rev, tip: Rev, new_base: Rev, new_tip: Rev) -> Node[bool]:
    """git-stack's is_rebased_copy as nodes: whether replaying base..tip's patches onto
    new_base gives, after each, the tree of new_base..new_tip's commit in its place."""
    ours = RevList(Revisions(tip, exclude=base), reverse=True)
    theirs = RevList(Revisions(new_tip, exclude=new_base), reverse=True)

    def replay(ours: list[Commit], theirs: list[Commit]) -> Node[bool]:
        if len(ours) != len(theirs):
            return Value(False)
        patches = [patch_of(c.id) for c in ours]
        trees = [RevParse(Peel(c.id, "tree")) for c in theirs]

        def same(applied: AppliedPatches, *expected: str) -> bool:
            return applied.applied and list(applied.trees) == list(expected)

        return Map(same, ApplyPatches(new_base, patches, three_way=True), *trees)

    return plan.add(Map(replay, ours, theirs))


def test_it_gives_the_tree_after_each_patch(client: Git) -> None:
    plan = Plan(client)
    applied = plan.add(ApplyPatches(r("onto"), [patch_of(r("topic~1")), patch_of(r("topic"))]))

    plan.execute()

    copy = [tree(client, r("copy~1")), tree(client, r("copy"))]
    assert applied.get() == AppliedPatches(tuple(copy))
    assert applied.get().applied


def test_comparison_stops_at_the_first_mismatch(client: Git, git_calls: list[GitCall]) -> None:
    plan = Plan(client)
    comparison = plan.add(
        CompareReplayedTrees(
            r("onto"), [(r("topic~1"), r("changed~1")), ("missing-source", r("copy"))]
        )
    )

    plan.execute()

    assert comparison.get() is False
    assert commands(git_calls).count("diff-tree") == 1


def test_comparison_reports_an_invalid_source_after_a_match(client: Git) -> None:
    plan = Plan(client)
    comparison = plan.add(
        CompareReplayedTrees(
            r("onto"), [(r("topic~1"), r("copy~1")), ("missing-source", r("copy"))]
        )
    )

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert isinstance(raised.value.state.failed[comparison], UnknownRevisionError)


def test_comparison_reports_matches_and_replays_that_cannot_apply(client: Git) -> None:
    plan = Plan(client)
    matching = plan.add(
        CompareReplayedTrees(r("onto"), [(r("topic~1"), r("copy~1")), (r("topic"), r("copy"))])
    )
    unapplicable = plan.add(CompareReplayedTrees("main", [(r("topic"), r("copy"))]))

    plan.execute()

    assert matching.get() is True
    assert unapplicable.get() is False


@pytest.mark.parametrize(("optimize", "diffs"), [(True, 1), (False, 2)])
def test_ready_comparisons_share_binary_patch_reads(
    client: Git, git_calls: list[GitCall], optimize: bool, diffs: int
) -> None:
    plan = Plan(client, optimize=optimize)
    first = plan.add(CompareReplayedTrees(r("onto"), [(r("topic~1"), r("copy~1"))]))
    second = plan.add(CompareReplayedTrees(r("copy~1"), [(r("topic"), r("copy"))]))

    plan.execute()

    assert first.get() is True
    assert second.get() is True
    assert commands(git_calls).count("diff-tree") == diffs


def test_a_failed_patch_read_in_a_batch_leaves_other_replays_to_finish(client: Git) -> None:
    matching = CompareReplayedTrees(
        r("onto"), [(r("topic~1"), r("copy~1")), (r("topic"), r("copy"))]
    )
    different = CompareReplayedTrees(
        r("onto"), [(r("topic~1"), r("changed~1")), ("missing-after-mismatch", r("copy"))]
    )
    invalid = CompareReplayedTrees(r("onto"), [("missing-at-first-step", r("copy~1"))])
    plan = Plan(client)
    boundary = plan.add(ErrorBoundary([matching, different, invalid]))

    plan.execute()

    assert matching.get() is True
    assert different.get() is False
    assert isinstance(boundary.get().failed[invalid], UnknownRevisionError)


@pytest.mark.parametrize("optimize", [True, False])
def test_comparison_reads_a_head_in_its_pairs_where_its_given(client: Git, optimize: bool) -> None:
    plan = Plan(client, optimize=optimize)
    plan.add(Reset(r("copy"), mode="hard"))
    # HEAD's commit after the reset, the copy, not main's before it (no implicit arguments).
    comparison = plan.add(
        CompareReplayedTrees(r("onto"), [(r("topic~1"), r("copy~1")), (r("topic"), Head())])
    )

    # A read of HEAD in the plan's graph, as for any node's Head() (see plan.head).
    assert any(isinstance(read, ReadHead) for read in comparison.inputs())

    plan.execute()

    assert comparison.get() is True


def test_comparison_propagates_a_three_way_conflict(client: Git) -> None:
    plan = Plan(client)
    conflict = plan.add(CompareReplayedTrees(r("theirs"), [(r("mine"), r("mine"))]))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert isinstance(raised.value.state.failed[conflict], ConflictError)


def test_git_stacks_rebased_copies_of_three_branches(
    replays: Git, git_calls: list[GitCall]
) -> None:
    plan = Plan(replays)
    copy = is_rebased_copy(plan, "main", r("topic"), r("onto"), r("copy"))
    changed = is_rebased_copy(plan, "main", r("topic"), r("onto"), r("changed"))
    clash = is_rebased_copy(plan, "main", r("topic"), r("clashing"), r("clash"))

    plan.execute()

    assert [copy.get(), changed.get(), clash.get()] == [True, False, False]
    ran = commands(git_calls)
    # Every branch's patches in one diff-tree; a read-tree each; an apply each patch but those
    # after clash's first, which doesn't apply; a write-tree after each that did.
    assert ran.count("diff-tree") == 1
    assert ran.count("read-tree") == 3
    assert ran.count("apply") == 5
    assert ran.count("write-tree") == 4
    # The replays, each with its own index, ran at once.
    assert "Parallel" in str(plan)


def test_replays_in_threads_give_what_they_give_one_at_a_time(replays: Git) -> None:
    def run(optimize: bool) -> list[str]:
        plan = Plan(replays, optimize=optimize)
        nodes = [
            plan.add(ApplyPatches(r(base), [patch_of(r("topic~1")), patch_of(r("topic"))]))
            for base in ("onto", "clashing", "theirs", "onto")
        ]
        plan.execute()
        return [outcome(node) for node in nodes]

    assert run(optimize=True) == run(optimize=False)


def test_a_patch_that_doesnt_apply_is_the_result(replays: Git, git_calls: list[GitCall]) -> None:
    plan = Plan(replays)
    clash = plan.add(ApplyPatches(r("clashing"), [patch_of(r("topic~1")), patch_of(r("topic"))]))

    plan.execute()

    assert clash.get().trees == ()
    assert isinstance(clash.get().failed, PatchFailedError)
    assert not clash.get().applied
    assert commands(git_calls).count("apply") == 1  # the patch after it isn't tried


def test_a_three_way_conflict_is_the_result(replays: Git) -> None:
    plan = Plan(replays)
    conflict = plan.add(
        ApplyPatches(r("theirs"), [patch_of(r("topic~1")), patch_of(r("mine"))], three_way=True)
    )

    plan.execute()

    assert len(conflict.get().trees) == 1
    assert isinstance(conflict.get().failed, ConflictError)


def test_empty_patches_take_the_tree_before(replays: Git, git_calls: list[GitCall]) -> None:
    plan = Plan(replays)
    applied = plan.add(ApplyPatches(r("onto"), [b"", Value(b""), patch_of(r("topic~1")), b""]))

    plan.execute()

    onto, copy = tree(replays, r("onto")), tree(replays, r("copy~1"))
    assert applied.get().trees == (onto, onto, copy, copy)
    assert commands(git_calls).count("write-tree") == 2


def test_none_is_an_empty_tree(replays: Git) -> None:
    plan = Plan(replays)
    applied = plan.add(ApplyPatches(None, [patch_of("main")]))

    plan.execute()

    assert applied.get().trees == (tree(replays, "main"),)


def test_a_tree_that_names_nothing_fails_alone(replays: Git) -> None:
    plan = Plan(replays)
    missing = plan.add(ApplyPatches("nothing", [patch_of(r("topic~1"))]))
    found = plan.add(ApplyPatches(r("onto"), [patch_of(r("topic~1"))]))

    def trees(applied: AppliedPatches) -> tuple[str, ...]:
        return applied.trees

    after = plan.add(Map(trees, missing))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is missing
    assert found.get().trees == (tree(replays, r("copy~1")),)
    assert after in raised.value.state.not_run


def test_what_is_not_a_name_fails_alone_before_git(replays: Git, git_calls: list[GitCall]) -> None:
    plan = Plan(replays)
    bad = plan.add(ApplyPatches("a..b", [b""]))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert isinstance(raised.value.state.failed[bad], ValueError)
    assert git_calls == []


@pytest.fixture
def scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Where temporary directories are made during the test, so it can see none is left."""
    found = tmp_path / "scratch"
    found.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(found))
    return found


def test_the_index_is_removed_after_a_replay(replays: Git, scratch: Path) -> None:
    plan = Plan(replays)
    plan.add(ApplyPatches(r("onto"), [patch_of(r("topic~1"))]))
    plan.add(ApplyPatches(r("theirs"), [patch_of(r("mine"))], three_way=True))

    plan.execute()

    assert list(scratch.iterdir()) == []


def test_the_index_is_removed_after_a_failure(replays: Git, scratch: Path) -> None:
    plan = Plan(replays)
    plan.add(ApplyPatches(r("onto"), [b"not a patch\n"]))

    with pytest.raises(ExecutionException):
        plan.execute()

    assert list(scratch.iterdir()) == []


def test_the_index_is_removed_after_an_interrupt(
    replays: Git, scratch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(*args: object, **kwargs: object) -> str:
        assert len(list(scratch.iterdir())) == 1  # the index's directory, as it runs
        raise KeyboardInterrupt

    monkeypatch.setattr(git_client.plan.index, "write_tree", interrupted)
    plan = Plan(replays)
    node = plan.add(ApplyPatches(r("onto"), [patch_of(r("topic~1"))]))

    with pytest.raises(KeyboardInterrupt):
        plan.execute()

    assert node in plan.state().interrupted
    assert list(scratch.iterdir()) == []


def test_a_dry_run_replays(replays: Git) -> None:
    index = Path(replays.directory, ".git", "index")
    before = index.read_bytes()
    plan = Plan(replays)
    copy = is_rebased_copy(plan, "main", r("topic"), r("onto"), r("copy"))

    plan.execute(dry_run=True)

    assert copy.get() is True
    assert plan.state().would_run == ()
    assert index.read_bytes() == before


def test_what_it_reads_and_writes(replays: Git) -> None:
    plan = Plan(replays)
    node = ApplyPatches(r("onto"), [b""])

    reads = set(node.reads(plan) or ())

    assert {CONFIG, OBJECTS, WORKTREE, LocalRef("refs/r/onto")} <= reads
    assert list(node.writes(plan)) == []


@pytest.mark.parametrize("cache", [False, True])
def test_its_cost_counts_the_gits_it_starts(
    client: Git, git_calls: list[GitCall], cache: bool
) -> None:
    git = Git(client.directory, backend=client.backend, cache=GitCache() if cache else None)
    plan0 = Plan(git)
    found = [plan0.add(patch_of(r(name))) for name in ("topic~1", "topic")]
    plan0.execute()
    patches = [b"".join(part.patch for part in node.get()) for node in found]
    git_calls.clear()
    plan = Plan(git)
    node = plan.add(ApplyPatches(r("onto"), patches))
    weight = node.weight(plan)

    plan.execute()

    assert weight == plan_cost.process_start() * len(git_calls) + plan_cost.node_base_cost


def test_it_asks_where_the_top_of_the_worktree_is_once(
    replays: Git, git_calls: list[GitCall]
) -> None:
    patches = [patch_of(r(name)) for name in ("topic~1", "topic")]
    plan = Plan(replays)  # no cache: apply alone would ask it each time
    plan.add(ApplyPatches(r("onto"), [*patches, b""]))

    plan.execute()

    assert commands(git_calls).count("rev-parse") == 1
    assert commands(git_calls).count("apply") == 2


def test_empty_patches_alone_dont_ask_where_the_top_is(
    replays: Git, git_calls: list[GitCall]
) -> None:
    plan = Plan(replays)
    plan.add(ApplyPatches(r("onto"), [b""]))

    plan.execute()

    assert commands(git_calls) == ["read-tree", "write-tree"]
