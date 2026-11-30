import contextlib
import random
import shutil
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Literal, cast

import pytest
from conftest import rev

from git_client import (
    Ancestor,
    Backend,
    CommitPatches,
    ConfigSet,
    DiffPatch,
    Git,
    IndexEntry,
    IndexPath,
    Merge,
    MergeBase,
    Patch,
    Peel,
    RefUpdate,
    Rev,
    Revisions,
    TemporaryIndex,
    TreePath,
    Upstream,
    WrongTypeError,
    add,
    commit,
    commit_tree,
    diff_tree,
    hash_object,
    ls_tree,
    merge_base,
    merge_tree,
    patch_id,
    read_tree,
    reflog,
    rev_list,
    update_index,
    update_ref,
    write_tree,
)
from git_client import ForkPoint as ForkPointQuestion
from git_client.plan import (
    ALL_REFS,
    CONFIG,
    REPLACE_REFS,
    DiffTree,
    ExecutionException,
    ForkPoint,
    Independent,
    IsAncestor,
    LocalRef,
    LsTree,
    MergeBases,
    MergeTree,
    Node,
    PatchId,
    Plan,
    ReadObject,
    Reflog,
    RefsUnder,
    RevCount,
    RevList,
    TrackingRef,
    Value,
    WriteConfig,
    revision_reads,
)
from git_client.plan.resources import overlap
from git_client.testing import GitCall
from tests.plan_helpers import MoveRef, outcome

# The repo_from fixture's type (see conftest.py).
RepoFrom = Callable[[str, Callable[[Git], None]], Git]


def make_history(git: Git) -> None:
    """On make_repo's first commit (main, file `a`): main's second (file `b`); `topic`, from
    the first, t1 (file `c`) then t2 (file `d`), whose upstream is main; `other`, a commit on
    the first that changes `a`; and `old`, at the first, then moved to main."""
    first = rev(git, "main")
    (Path(git.directory) / "b").write_bytes(b"b\n")
    add(git, ["b"])
    commit(git, "second", quiet=True)
    t1 = _commit(git, first, "t1", {"c": b"c\n"})
    t2 = _commit(git, t1, "t2", {"d": b"d\n"})
    other = _commit(git, first, "other", {"a": b"changed\n"})
    for ref, target in [("topic", t1), ("topic", t2), ("other", other)]:
        update_ref(git, [RefUpdate(f"refs/heads/{ref}", target)])
    for target in (first, rev(git, "main")):
        update_ref(git, [RefUpdate("refs/heads/old", target)])
    git.write_configs(
        ConfigSet("branch.topic.remote", "."), ConfigSet("branch.topic.merge", "refs/heads/main")
    )


def _commit(git: Git, parent: str, message: str, files: dict[str, bytes]) -> str:
    """A commit on `parent` with `files` written over its tree, made without the worktree."""
    blobs = hash_object(git, list(files.values()), write=True)
    entries = [IndexEntry("100644", blob, path) for path, blob in zip(files, blobs, strict=True)]
    with TemporaryIndex(git) as index:
        read_tree(git, parent, index=index)
        update_index(git, entries, index=index)
        tree = write_tree(git, index=index)
    return commit_tree(git, tree, [parent], f"{message}\n")


@pytest.fixture
def history(repo_from: RepoFrom) -> Git:
    return repo_from("history", make_history)


@pytest.fixture(params=[Backend.SMART, Backend.GIT])
def client(request: pytest.FixtureRequest, history: Git) -> Git:
    """`history`'s client under each backend: libgit2's reads in-process, or git's."""
    backend: Backend = request.param
    return Git(history.directory, backend=backend)


def commands(calls: Sequence[GitCall]) -> list[str]:
    """The git command each call ran (its first argument after any `-c`s)."""
    found: list[str] = []
    for call in calls:
        args = list(call)
        while args[0] == "-c":
            args = args[2:]
        found.append(args[0])
    return found


def by_git(git: Git) -> int:
    """1 under Backend.GIT, 0 where libgit2 answers in-process."""
    return int(git.backend is Backend.GIT)


def test_ancestry_reads_answer_as_merge_base(client: Git, git_calls: list[GitCall]) -> None:
    plan = Plan(client)
    yes = plan.add(IsAncestor(Ancestor("main", 1), "topic"))
    no = plan.add(IsAncestor("topic", "main"))
    by_id = plan.add(IsAncestor(Value(rev(client, "topic~1")), rev(client, "topic")))
    bases = plan.add(MergeBases("main", "topic"))
    every = plan.add(MergeBases("main", "topic", "other", all=True))
    tips = plan.add(Independent("main", "topic", Ancestor("topic", 1), "other"))
    fork = plan.add(ForkPoint("refs/heads/main", "topic"))
    git_calls.clear()

    plan.execute()
    ran = commands(git_calls)

    assert (yes.get(), no.get(), by_id.get()) == (True, False, True)
    expected = Git(client.directory)  # the typed functions' answers, outside a plan
    assert bases.get() == merge_base(expected, "main", "topic")
    assert every.get() == merge_base(expected, "main", "topic", "other", all=True)
    assert tips.get() == merge_base(
        expected, "main", "topic", Ancestor("topic", 1), "other", independent=True
    )
    question = ForkPointQuestion("refs/heads/main", "topic")
    assert fork.get() == merge_base(expected, fork_point=question) == rev(client, "main~1")
    # One git each, as git has no form for many questions; libgit2's in-process, but for the
    # merge base of main and topic, which is neither (there may be several), three commits'
    # and the fork point.
    assert ran == ["merge-base"] * (3 + 4 * by_git(client))


def test_rev_lists_answer_as_rev_list_one_git_each(client: Git, git_calls: list[GitCall]) -> None:
    plan = Plan(client)
    walk = Revisions("topic", exclude="main")
    listed = plan.add(RevList(walk, reverse=True, messages=True))
    merges = plan.add(RevCount(Revisions("topic", exclude="main", merges=True), max_count=1))
    counted = plan.add(RevCount(Value(walk)))
    git_calls.clear()

    plan.execute()
    ran = commands(git_calls)

    assert listed.get() == rev_list(client, walk, reverse=True, messages=True)
    assert [c.subject for c in listed.get()] == ["t1", "t2"]
    assert (merges.get(), counted.get()) == (0, 2)
    assert ran == ["rev-list"] * 3


def test_a_rounds_reflogs_are_one_git(client: Git, git_calls: list[GitCall]) -> None:
    plan = Plan(client)
    refs = ["refs/heads/old", "refs/heads/topic", "HEAD", "refs/heads/old"]
    logs = [plan.add(Reflog(ref)) for ref in refs]
    git_calls.clear()

    plan.execute()
    ran = commands(git_calls)

    assert ran == ["log"]
    expected = reflog(client, *refs)
    assert [log.get() for log in logs] == [expected[ref] for ref in refs]
    assert [entry.id for entry in logs[0].get()] == [rev(client, "main"), rev(client, "main~1")]


def test_a_reflog_that_names_nothing_fails_its_group(history: Git) -> None:
    plan = Plan(history)
    good, bad = plan.add(Reflog("refs/heads/old")), plan.add(Reflog("refs/heads/nothing"))

    with pytest.raises(ExecutionException):
        plan.execute()

    assert (outcome(good), outcome(bad)) == ("failed: UnknownRevisionError",) * 2


def test_a_rounds_patch_ids_are_one_patch_id(client: Git, git_calls: list[GitCall]) -> None:
    specs = [
        CommitPatches(Revisions("topic", exclude="main")),
        DiffPatch("other"),
        DiffPatch(("main", "topic")),
        DiffPatch("topic", reverse=True),
        CommitPatches(Revisions("other", exclude=Ancestor("main", 1)), context=1),
    ]
    plan = Plan(client)
    ids = [plan.add(PatchId(spec)) for spec in specs]
    git_calls.clear()

    plan.execute()
    ran = commands(git_calls)

    calls = ran
    assert calls.count("patch-id") == 1
    assert calls.count("log") == 2  # one each walk
    assert calls.count("diff-tree") == 2  # one each kind of diff: reversed or not
    assert [i.get() for i in ids] == patch_id(client, specs)
    assert ids[3].get()[0][1] == rev(client, "topic")


def test_a_rounds_merge_trees_are_one_merge_tree(client: Git, git_calls: list[GitCall]) -> None:
    main, topic, other = (rev(client, name) for name in ("main", "topic", "other"))
    pairs: list[tuple[str, str] | Merge] = [
        (main, topic),
        (main, other),
        Merge(main, topic, base=rev(client, "topic~1")),
    ]
    plan = Plan(client)
    merges = [plan.add(MergeTree(pair)) for pair in pairs]
    git_calls.clear()

    plan.execute()
    ran = commands(git_calls)

    assert ran == ["merge-tree"]
    assert [m.get() for m in merges] == merge_tree(client, pairs)
    assert [m.get().clean for m in merges] == [True, True, True]


@pytest.mark.parametrize("output", ["raw", "numstat", Patch()], ids=["raw", "numstat", "patch"])
def test_a_rounds_diff_trees_of_one_kind_are_one_diff_tree(
    client: Git, git_calls: list[GitCall], output: str | Patch
) -> None:
    diffs = ["topic", ("main", "other"), MergeBase("main", "topic")]
    plan = Plan(client)
    found = [plan.add(DiffTree(d, output=output)) for d in diffs]  # pyright: ignore[reportCallIssue, reportArgumentType]
    git_calls.clear()

    plan.execute()
    ran = commands(git_calls)

    # A rev-parse finds the merge base (libgit2 can't tell whether it's the only one), then a
    # CatFile resolves the names, in-process but under Backend.GIT.
    assert ran == ["rev-parse", *["cat-file"] * by_git(client), "diff-tree"]
    expected = diff_tree(client, diffs, output=cast(Literal["raw"], output))
    assert [f.get() for f in found] == expected


def test_diff_trees_of_other_options_are_other_groups(
    history: Git, git_calls: list[GitCall]
) -> None:
    plan = Plan(history)
    raw = plan.add(DiffTree("topic"))
    numstat = plan.add(DiffTree("topic", output="numstat"))
    some = plan.add(DiffTree("topic", paths=["c"]))
    git_calls.clear()

    plan.execute()
    ran = commands(git_calls)

    assert ran == ["diff-tree"] * 3
    assert [c.path for c in raw.get()] == ["d"]
    assert [(c.path, c.added) for c in numstat.get()] == [("d", 1)]
    assert some.get() == []


def test_ls_trees_answer_as_ls_tree(client: Git, git_calls: list[GitCall]) -> None:
    plan = Plan(client)
    top = plan.add(LsTree("topic"))
    some = plan.add(LsTree("topic", ["c"]))
    git_calls.clear()

    plan.execute()
    ran = commands(git_calls)

    assert top.get() == ls_tree(client, "topic")
    assert [e.path for e in top.get()] == ["a", "c", "d"]
    assert [e.path for e in some.get()] == ["c"]
    # Paths are git's pathspecs: a git, whatever the backend.
    assert ran == ["ls-tree"] * (1 + by_git(client))


def test_a_rounds_object_reads_are_one_cat_file(client: Git, git_calls: list[GitCall]) -> None:
    plan = Plan(client)
    blob = plan.add(ReadObject(TreePath(rev(client, "topic"), "c")))
    named = plan.add(ReadObject(TreePath("topic", "d"), "blob"))
    missing = plan.add(ReadObject(TreePath("topic", "nothing")))
    tree = plan.add(ReadObject(Peel("main", "tree")))
    git_calls.clear()

    plan.execute()
    ran = commands(git_calls)

    assert blob.get() == ("blob", b"c\n")
    assert named.get() == ("blob", b"d\n")
    assert missing.get() is None
    assert tree.get() is not None and tree.get()[0] == "tree"  # pyright: ignore[reportOptionalSubscript]
    # One for them all: under Backend.SMART, libgit2 answers until a name it finds nothing for,
    # which is git's to answer (it says why), and then git answers the rest.
    assert ran == ["cat-file"]


def test_an_object_read_of_the_wrong_type_fails_alone(history: Git) -> None:
    plan = Plan(history)
    wrong = plan.add(ReadObject(TreePath("topic", "c"), "tree"))
    right = plan.add(ReadObject(TreePath("topic", "c"), "blob"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert isinstance(raised.value.failures[wrong], WrongTypeError)
    assert right.get() == ("blob", b"c\n")


def test_revisions_by_id_read_no_ref() -> None:
    commit = "1" * 40
    by_id = {CONFIG, LocalRef("HEAD"), REPLACE_REFS}
    assert set(revision_reads(commit, Ancestor(Peel(commit, "commit"), 2)) or ()) == by_id
    assert set(revision_reads(Revisions(commit, exclude=commit), (commit, commit)) or ()) == by_id
    assert set(revision_reads(TreePath(commit, "a"), None) or ()) == by_id
    for named in ["main", "1" * 39, "HEAD", Upstream(), MergeBase(commit, "main")]:
        assert set(revision_reads(commit, named) or ()) == by_id | {ALL_REFS}
    assert revision_reads(IndexPath("a")) is None


def test_refs_under_a_prefix_overlap_what_they_hold() -> None:
    replace = REPLACE_REFS
    assert replace.overlaps(LocalRef("refs/replace/" + "1" * 40))
    assert not replace.overlaps(LocalRef("refs/heads/main"))
    assert ALL_REFS.overlaps(LocalRef("HEAD")) and ALL_REFS.overlaps(replace)
    assert replace.overlaps(ALL_REFS) and not replace.overlaps(RefsUnder("refs/heads/"))
    assert not replace.overlaps(CONFIG)
    # A tracking ref whose prefixes aren't known may be any ref under refs/ but a branch's or
    # a tag's.
    unknown = TrackingRef("origin", "refs/heads/a")
    assert overlap([replace], [unknown]) and overlap([ALL_REFS], [unknown])
    assert not overlap([RefsUnder("refs/heads/")], [unknown])
    assert not overlap([RefsUnder("refs/tags/v")], [unknown])


def test_a_read_by_id_runs_before_a_ref_write_a_read_by_name_waits_for(
    history: Git, git_calls: list[GitCall]
) -> None:
    main, first = rev(history, "main"), rev(history, "main~1")
    plan = Plan(history)
    plan.add(Reflog("refs/heads/topic"))
    plan.add(MoveRef("refs/heads/topic", "main"))
    moved = plan.add(Reflog("refs/heads/old"))  # of a name: it waits
    count_by_id = plan.add(RevCount(Revisions(main, exclude=first)))
    count_by_name = plan.add(RevCount(Revisions("topic", exclude=first)))
    git_calls.clear()

    plan.execute()
    ran = commands(git_calls)

    # The count by ids ran with the reflog before the write; the reads by name after it (each
    # round's two groups at once, in threads, in either order).
    assert (sorted(ran[:2]), ran[2], sorted(ran[3:])) == (
        ["log", "rev-list"],
        "update-ref",
        ["log", "rev-list"],
    )
    assert (count_by_id.get(), count_by_name.get()) == (1, 1)
    assert moved.get()[0].id == main


def test_a_config_write_orders_every_history_read(history: Git, git_calls: list[GitCall]) -> None:
    main = rev(history, "main")
    plan = Plan(history)
    plan.add(WriteConfig(ConfigSet("example.key", "v")))
    count = plan.add(RevCount(Revisions(main)))
    git_calls.clear()

    plan.execute()
    ran = commands(git_calls)

    assert ran == ["config", "rev-list"]
    assert count.get() == 2


def random_history_node(rng: random.Random, ids: dict[str, str]) -> Node[object]:
    """A random move of a branch, or read of history by name or by id."""
    name = rng.choice(["topic", "old", "other"])
    target = rng.choice(["main", "main~1", "topic", "other"])
    by_name = rng.random() < 0.5

    def rev_of(name: str) -> Rev:
        if not by_name:
            return ids[name]
        return Ancestor("main", 1) if name == "main~1" else name

    kind = rng.random()
    if kind < 0.3:
        return MoveRef(f"refs/heads/{name}", target)
    if kind < 0.45:
        return IsAncestor(rev_of(target), rev_of(rng.choice(["main", "topic", "other"])))
    if kind < 0.55:
        return Reflog(f"refs/heads/{name}")
    if kind < 0.7:
        return RevCount(Revisions(rev_of(name if by_name else target), exclude=rev_of("main~1")))
    if kind < 0.8:
        return DiffTree((rev_of("main~1"), rev_of(name if by_name else target)))
    if kind < 0.9:
        return ReadObject(TreePath(rev_of(name if by_name else target), "a"))
    return PatchId(DiffPatch(rev_of(name if by_name else target)))


@pytest.mark.parametrize("backend", [Backend.SMART, Backend.GIT])
def test_reordering_history_reads_gives_what_program_order_gives(
    history: Git, tmp_path: Path, backend: Backend
) -> None:
    merged = 0
    for seed in range(40):
        results: list[list[str]] = []
        for reorder in (False, True):
            copy = tmp_path / f"{seed}-{reorder}"
            shutil.copytree(history.directory, copy)
            git = Git(copy, backend=backend)
            ids = {n: rev(git, n) for n in ("main", "main~1", "topic", "other")}
            rng = random.Random(seed)
            plan = Plan(git, reorder=reorder)
            nodes = [plan.add(random_history_node(rng, ids)) for _ in range(12)]
            with contextlib.suppress(ExecutionException):
                plan.execute()
            results.append([outcome(node) for node in nodes])
        assert results[0] == results[1], seed
        assert plan.optimized_cost <= plan.initial_cost, seed
        merged += plan.optimized_cost < plan.initial_cost
    assert merged  # reordering merged groups in some
