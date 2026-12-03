import contextlib
import random
import shutil
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any, Literal, Self, cast, override

import pytest
from conftest import git_version_of_tests, rev

from git_client import (
    AllParents,
    Ancestor,
    ArgumentListTooLongError,
    Backend,
    CommitPatches,
    ConfigAdd,
    ConfigSet,
    DiffPatch,
    Git,
    IndexEntry,
    IndexPath,
    Merge,
    MergeBase,
    MergeTreeResult,
    Parent,
    Patch,
    Peel,
    RefUpdate,
    Rev,
    Revisions,
    SymmetricDifference,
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
    DiffTree,
    ExecutionException,
    ForkPoint,
    Independent,
    IsAncestor,
    LsTree,
    MergeBases,
    MergeTree,
    Node,
    PatchId,
    Plan,
    ReadObject,
    Reflog,
    RevCount,
    RevList,
    Value,
    WriteConfig,
)
from git_client.plan.history import history_reads
from git_client.plan.resources import CONFIG, OBJECTS, LocalRef, RemoteRef, Resource, overlap
from git_client.testing import GitCall
from tests.plan_helpers import MoveRef, outcome

# The repo_from fixture's type (see conftest.py).
RepoFrom = Callable[[str, Callable[[Git], None]], Git]


def make_history(git: Git) -> None:
    """On make_repo's first commit (main, file `a`): main's second (file `b`); `topic`, from
    the first, t1 (file `c`) then t2 (file `d`), whose upstream is main; `other`, a commit on
    the first that changes `a`, and `rival`, one that changes it otherwise; `orphan`, a root
    commit; `old`, at the first, then moved to main; and the tag `v`, which has no reflog."""
    first = rev(git, "main")
    (Path(git.directory) / "b").write_bytes(b"b\n")
    add(git, ["b"])
    commit(git, "second", quiet=True)
    t1 = _commit(git, first, "t1", {"c": b"c\n"})
    t2 = _commit(git, t1, "t2", {"d": b"d\n"})
    other = _commit(git, first, "other", {"a": b"changed\n"})
    rival = _commit(git, first, "rival", {"a": b"rival\n"})
    orphan = commit_tree(git, Peel(first, "tree"), [], "orphan\n")
    branches = [("topic", t1), ("topic", t2), ("other", other), ("rival", rival)]
    for ref, target in [*branches, ("orphan", orphan)]:
        update_ref(git, [RefUpdate(f"refs/heads/{ref}", target)])
    for target in (first, rev(git, "main")):
        update_ref(git, [RefUpdate("refs/heads/old", target)])
    update_ref(git, [RefUpdate("refs/tags/v", first)])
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
    # The counts libgit2's, in-process, but under Backend.GIT.
    assert ran == ["rev-list"] * (1 + 2 * by_git(client))


def test_a_rounds_rev_lists_libgit2_walks_are_one_git(
    client: Git, git_calls: list[GitCall]
) -> None:
    walks: list[tuple[Revisions, dict[str, Any]]] = [
        (Revisions("topic", exclude="main"), {"messages": True}),
        (Revisions("main"), {"reverse": True, "max_count": 2}),
        (Revisions("other", Ancestor("main", 1), first_parent=True), {"short_ids": True}),
        (Revisions("topic", exclude="main"), {}),  # the same walk, without messages
        (Revisions("main", exclude="main"), {}),  # none
    ]
    gits: list[tuple[Revisions, dict[str, Any]]] = [
        (Revisions("topic"), {"topo_order": True})
    ]  # git's whatever the backend
    plan = Plan(client)
    lists = [plan.add(RevList(walk, **options)) for walk, options in [*walks, *gits]]
    missing = plan.add(RevList(Revisions("topic", exclude="nothing")))
    git_calls.clear()

    with pytest.raises(ExecutionException):
        plan.execute()
    ran = commands(git_calls)

    expected = [
        rev_list(
            client,
            node.revisions.get(),
            max_count=node.max_count,
            reverse=node.reverse,
            topo_order=node.topo_order,
            messages=node.messages,
            short_ids=node.short_ids,
        )
        for node in lists
    ]
    assert [found.get() for found in lists] == expected
    assert expected[0][0].message and expected[3][0].message is None
    assert expected[2][0].short_id and expected[4] == []
    assert outcome(missing) == "failed: UnknownRevisionError"
    # Under Backend.GIT, one each; else one for all libgit2 walks, one for the topological
    # order, one for the name libgit2 finds nothing for (where git fails alone).
    assert ran == ["rev-list"] * (7 if by_git(client) else 3)


def test_a_count_libgit2_walks_weighs_no_process(history: Git) -> None:
    in_process = RevCount(Revisions("topic", exclude="main"))
    by_author = RevCount(Revisions("topic", exclude="main", author="x"))  # git's alone
    smart, by_git_alone = Plan(history), Plan(Git(history.directory, backend=Backend.GIT))

    assert in_process.weight(smart) < by_author.weight(smart)
    assert by_author.weight(smart) == by_author.weight(by_git_alone)
    assert in_process.weight(by_git_alone) == by_author.weight(by_git_alone)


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


def test_a_reflog_that_names_nothing_fails_alone(history: Git) -> None:
    plan = Plan(history)
    good = plan.add(Reflog("refs/heads/old"))
    missing = plan.add(Reflog("refs/heads/nothing"))
    short = plan.add(Reflog("old"))  # not a full name, which reflog refuses
    none = plan.add(Reflog("refs/tags/v"))

    with pytest.raises(ExecutionException):
        plan.execute()

    assert (outcome(missing), outcome(short)) == (
        "failed: UnknownRevisionError",
        "failed: ValueError",
    )
    assert len(good.get()) == 2
    assert none.get() == []  # a ref with no reflog


def test_a_reflog_of_head_waits_for_a_write_of_its_branch(history: Git) -> None:
    # HEAD is main: a write of main adds to HEAD's reflog, which names no branch.
    topic = rev(history, "topic")
    plan = Plan(history)
    plan.add(MoveRef("refs/heads/main", topic))
    head = plan.add(Reflog("HEAD"))

    plan.execute()

    assert head.get()[0].id == topic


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
    # Under Backend.GIT, a log each walk, and a diff-tree each kind of diff (reversed or not);
    # else libgit2 walks them, and their commits are diffs too, of a third kind (context=1).
    assert calls.count("log") == 2 * by_git(client)
    assert calls.count("diff-tree") == 3 - by_git(client)
    assert [i.get() for i in ids] == patch_id(client, specs)
    assert ids[3].get()[0][1] == rev(client, "topic")


def test_a_patch_id_round_shares_full_patches_of_filtered_walks(
    client: Git, git_calls: list[GitCall]
) -> None:
    specs = [
        CommitPatches(Revisions("topic", merges=False, paths=paths), full_diff=True)
        for paths in (["c"], ["c", "d"])
    ]
    expected = [patch_id(client, [spec])[0] for spec in specs]
    assert [len(patches) for patches in expected] == [1, 2]
    assert commands(git_calls).count("diff-tree") == 0  # an isolated walk uses log -p

    plan = Plan(client)
    nodes = [plan.add(PatchId(spec)) for spec in specs]
    git_calls.clear()
    plan.execute()

    assert [node.get() for node in nodes] == expected
    assert commands(git_calls) == ["rev-parse"] * by_git(client) + [
        "log",
        "log",
        "diff-tree",
        "patch-id",
    ]
    assert sum("--no-patch" in call for call in git_calls) == 2


def test_a_patch_id_and_a_diff_tree_cost_what_their_functions_do(
    client: Git, git_calls: list[GitCall]
) -> None:
    spec = DiffPatch("other")
    plan = Plan(client)
    ids = plan.add(PatchId(spec))
    changes = plan.add(DiffTree("topic"))
    git_calls.clear()

    plan.execute()
    planned = sorted(git_calls)
    git_calls.clear()
    assert [ids.get(), changes.get()] == [
        patch_id(client, [spec])[0],
        diff_tree(client, ["topic"])[0],
    ]

    assert planned == sorted(git_calls)
    # The object format (patch_id's), and the CatFile resolving names, are libgit2's in-process
    # but under Backend.GIT.
    assert sorted(commands(planned)) == sorted(
        [
            "patch-id",
            "diff-tree",
            "diff-tree",
            *["cat-file", "cat-file", "rev-parse"] * by_git(client),
        ]
    )


@pytest.mark.needs_git(2, 40, reason="for merge-tree --merge-base")
def test_a_rounds_merge_trees_are_one_merge_tree(client: Git, git_calls: list[GitCall]) -> None:
    main, topic, other = (rev(client, name) for name in ("main", "topic", "other"))
    rival, orphan = rev(client, "rival"), rev(client, "orphan")
    pairs: list[tuple[str, str] | Merge] = [
        (main, topic),
        (other, rival),
        (main, orphan),
        Merge(main, topic, base=rev(client, "topic~1")),
    ]
    plan = Plan(client)
    merges = [plan.add(MergeTree(pair)) for pair in pairs]
    git_calls.clear()

    plan.execute()
    ran = commands(git_calls)

    # One, and one more for the pairs after one git can't merge (unrelated histories).
    assert ran == ["merge-tree"] * 2

    def fields(result: MergeTreeResult) -> tuple[object, ...]:
        return result.clean, result.tree, result.conflicts, str(result.error)

    assert [fields(m.get()) for m in merges] == [fields(r) for r in merge_tree(client, pairs)]
    assert [m.get().clean for m in merges] == [True, False, None, True]
    assert merges[1].get().conflicts == ("a",)


@pytest.mark.needs_git(2, 39, reason="for merge-tree --stdin")
def test_a_rounds_merge_trees_of_names_resolve_them_in_one_read(
    client: Git, git_calls: list[GitCall]
) -> None:
    main, topic = rev(client, "main"), rev(client, "topic")
    plan = Plan(client)
    named = [plan.add(MergeTree(("main", "topic"))), plan.add(MergeTree((main, Parent("topic"))))]
    git_calls.clear()

    plan.execute()

    # A CatFile resolves the names: in-process under Backend.SMART, a git under Backend.GIT.
    resolving = ["cat-file"] if client.backend is Backend.GIT else []
    assert commands(git_calls) == [*resolving, "merge-tree"]
    by_id = merge_tree(client, [(main, topic), (main, rev(client, "topic^"))])
    assert [node.get() for node in named] == by_id


@pytest.mark.needs_git(2, 38, reason="for merge-tree --write-tree")
def test_a_merge_tree_of_what_isnt_a_name_fails_alone(history: Git) -> None:
    main, topic = rev(history, "main"), rev(history, "topic")
    plan = Plan(history)
    refused = plan.add(MergeTree(("main~1", topic)))
    merged = plan.add(MergeTree((main, "topic")))

    with pytest.raises(ExecutionException):
        plan.execute()

    assert outcome(refused) == "failed: ValueError"
    assert merged.get().clean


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


def test_a_diff_tree_git_fails_fails_alone(history: Git, git_calls: list[GitCall]) -> None:
    plan = Plan(history)
    found = plan.add(DiffTree("topic"))
    missing = plan.add(DiffTree("nothing"))
    git_calls.clear()

    with pytest.raises(ExecutionException):
        plan.execute()

    assert outcome(missing) == "failed: UnknownRevisionError"
    assert [c.path for c in found.get()] == ["d"]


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


def test_what_a_read_of_history_reads() -> None:
    def reads(*given: object) -> list[bool]:
        found = history_reads(*given)
        assert found is not None
        return [overlap(found, [resource]) for resource in RESOURCES]

    commit = "1" * 40
    # Config, HEAD and replace refs always; a full id, the objects alone, and no ref.
    by_id = [True, True, True, True, False, False, False]
    assert reads(commit, Ancestor(Peel(commit, "commit"), 2)) == by_id
    assert reads(Revisions(commit, exclude=AllParents(commit)), (commit, commit), None) == by_id
    assert reads(TreePath(commit, "a"), MergeBase(commit, commit)) == by_id
    assert reads(SymmetricDifference(commit, commit), DiffPatch(commit)) == by_id
    # A short name, the refs git's rules may find it as (not another branch), and no objects.
    assert reads("main") == [True, True, True, False, True, False, False]
    # HEAD, every ref (it may point at any); an abbreviated id, the objects too.
    assert reads("HEAD", "beef") == [True, True, True, True, True, True, False]
    # An upstream, every ref its config may name; a walk of a name as the name.
    assert reads(Upstream("a")) == [True, True, True, False, True, True, False]
    assert reads(CommitPatches(Revisions("main", exclude=commit))) == [True] * 5 + [False] * 2
    assert history_reads(IndexPath("a")) is None
    assert history_reads(Revisions(commit), DiffPatch(IndexPath("a"))) is None


# What test_what_a_read_of_history_reads asks of each read, in order: config, HEAD, a replace
# ref, the objects, main, another branch, and a remote's push destination.
RESOURCES = [
    CONFIG,
    LocalRef("HEAD"),
    LocalRef("refs/replace/" + "2" * 40),
    OBJECTS,
    LocalRef("refs/heads/main"),
    LocalRef("refs/heads/other"),
    RemoteRef("origin", "refs/heads/main"),
]


def test_reads_of_other_refs_and_ids_run_before_a_ref_write_one_of_its_name_waits_for(
    history: Git, git_calls: list[GitCall]
) -> None:
    main, first = rev(history, "main"), rev(history, "main~1")
    plan = Plan(Git(history.directory, backend=Backend.GIT))  # so its counts are gits too
    plan.add(Reflog("refs/heads/topic"))
    plan.add(MoveRef("refs/heads/topic", "main"))
    other = plan.add(Reflog("refs/heads/old"))  # another ref's: it runs before, with the first
    count_by_id = plan.add(RevCount(Revisions(main, exclude=first)))
    count_by_name = plan.add(RevCount(Revisions("topic", exclude=first)))  # it waits
    git_calls.clear()

    plan.execute()
    ran = commands(git_calls)

    # The reflogs (one git) and the count by ids before the write, at once, in threads, in
    # either order; the count by the written ref's name after it.
    assert (sorted(ran[:2]), ran[2:]) == (["log", "rev-list"], ["update-ref", "rev-list"])
    assert (count_by_id.get(), count_by_name.get()) == (1, 1)
    assert other.get()[0].id == main


def test_a_replace_ref_write_orders_a_read_by_id(history: Git) -> None:
    t2, t1, other = (rev(history, name) for name in ("topic", "topic~1", "other"))
    plan = Plan(history)
    before = plan.add(RevList(Revisions(t2)))
    plan.add(MoveRef(f"refs/replace/{t1}", other))
    after = plan.add(RevList(Revisions(t2)))

    plan.execute()

    assert [c.subject for c in before.get()] == ["t2", "t1", "first"]
    assert [c.subject for c in after.get()] == ["t2", "other", "first"]


def test_a_read_by_id_waits_for_a_write_of_objects(history: Git) -> None:
    [blob] = hash_object(history, [b"new\n"])  # its id, not written yet
    plan = Plan(history)
    plan.add(WriteBlob(b"new\n"))
    read = plan.add(ReadObject(blob))

    plan.execute()

    assert read.get() == ("blob", b"new\n")


def test_a_config_write_orders_every_history_read(history: Git, git_calls: list[GitCall]) -> None:
    main = rev(history, "main")
    plan = Plan(Git(history.directory, backend=Backend.GIT))  # so its count is a git too
    # An add, git's whatever the backend (a set is libgit2's, in-process): its git shows the order.
    plan.add(WriteConfig(ConfigAdd("example.key", "v")))
    count = plan.add(RevCount(Revisions(main)))
    git_calls.clear()

    plan.execute()
    ran = commands(git_calls)

    assert ran == ["config", "rev-list"]
    assert count.get() == 2


class WriteBlob(Node[str]):
    """Writes a blob of `content` (`hash_object`): declares that it writes the objects."""

    def __init__(self, content: bytes) -> None:
        self.content = content

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return (OBJECTS,)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            [blob] = hash_object(plan.git, [node.content], write=True)
            plan.set_result(node, blob)


# What the random plans' blobs hold, which they write, and read by id, in either order.
BLOBS = [b"x\n", b"y\n"]


def random_history_node(rng: random.Random, ids: dict[str, str], blobs: list[str]) -> Node[object]:
    """A random move of a branch, write of a blob, or read of history by name or by id (of
    objects that may be written later too)."""
    name = rng.choice(["topic", "old", "other"])
    target = rng.choice(["main", "main~1", "topic", "other"])
    by_name = rng.random() < 0.5

    def rev_of(name: str) -> Rev:
        if not by_name:
            return ids[name]
        return Ancestor("main", 1) if name == "main~1" else name

    kind = rng.random()
    if kind < 0.07:
        return WriteBlob(rng.choice(BLOBS))
    if kind < 0.14:
        return ReadObject(rng.choice(blobs))
    if kind < 0.2 and git_version_of_tests() >= (2, 38):  # merge-tree --write-tree's
        return MergeTree((ids[rng.choice(["main", "other"])], ids[rng.choice(["topic", "rival"])]))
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


# Seeds in parts, which the test runners share out: each a few seconds where processes are slow.
@pytest.mark.parametrize("seeds", [range(20), range(20, 40), range(40, 60)], ids=str)
@pytest.mark.parametrize("backend", [Backend.SMART, Backend.GIT])
def test_reordering_history_reads_gives_what_program_order_gives(
    history: Git, tmp_path: Path, backend: Backend, seeds: range
) -> None:
    # The same in every copy: asked once.
    ids = {n: rev(history, n) for n in ("main", "main~1", "topic", "other", "rival")}
    blobs = hash_object(history, BLOBS)  # their ids, not written yet
    merged = 0
    for seed in seeds:
        results: list[list[str]] = []
        for optimize in (False, True):
            copy = tmp_path / f"{seed}-{optimize}"
            shutil.copytree(history.directory, copy)
            git = Git(copy, backend=backend)
            rng = random.Random(seed)
            plan = Plan(git, optimize=optimize)
            nodes = [plan.add(random_history_node(rng, ids, blobs)) for _ in range(12)]
            with contextlib.suppress(ExecutionException):
                plan.execute()
            results.append([outcome(node) for node in nodes])
        assert results[0] == results[1], seed
        assert plan.optimized_cost <= plan.initial_cost, seed
        merged += plan.optimized_cost < plan.initial_cost
    assert merged  # reordering merged groups in some


def test_an_oversized_patch_id_walk_fails_alone(
    history: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    oversized = CommitPatches(Revisions("main", paths=["src/c"]))
    small = DiffPatch("main")
    expected = patch_id(history, [small])[0]

    def bounded(
        git: Git, specs: Sequence[CommitPatches | DiffPatch]
    ) -> list[list[tuple[str, str]]]:
        if oversized in specs:
            raise ArgumentListTooLongError(("log",), None, "argument list too long")
        return patch_id(git, specs)

    monkeypatch.setattr("git_client.plan.history.patch_id", bounded)
    plan = Plan(history)
    failed = plan.add(PatchId(oversized))
    independent = plan.add(PatchId(small))

    with pytest.raises(ExecutionException) as caught:
        plan.execute()

    assert set(caught.value.failures) == {failed}
    assert independent.get() == expected
