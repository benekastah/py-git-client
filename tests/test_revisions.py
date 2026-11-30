from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest
from conftest import rev

from git_client import (
    Ancestor,
    BlameRequest,
    CreateBranch,
    Git,
    IndexPath,
    MergeBase,
    Parent,
    Peel,
    PreviousBranch,
    Push,
    PushUpdate,
    Reflog,
    RefUpdate,
    Rev,
    Revisions,
    SetUpstream,
    SymmetricDifference,
    TreePath,
    Upstream,
    add,
    bisect_start,
    blame,
    branch,
    cherry_pick,
    commit,
    commit_tree,
    for_each_ref,
    hash_object,
    merge,
    read_tree,
    rebase,
    ref_transaction,
    replace,
    replace_delete,
    reset,
    restore,
    rev_list,
    revert,
    switch,
    tag,
    update_ref,
    worktree_add,
    worktree_list,
)
from git_client.client import git_run
from git_client.revisions import AllParents, revision_arg, walk_arg
from git_client.testing import GitCall

# The repo_from fixture's type (see conftest.py).
RepoFrom = Callable[[str, Callable[[Git], None]], Git]


def make_revisions(git: Git) -> None:
    """On make_repo's first commit: main's `second` (adding src/b), then a merge of `side`
    (its one commit, s1, from first); an annotated tag, `v1`, of the merge; `feat`, at
    second, whose upstream is main and which pushes to origin/feat; HEAD switched from feat
    back to main."""
    switch(git, create="side", quiet=True)
    commit(git, "s1", allow_empty=True, quiet=True)
    switch(git, "main", quiet=True)
    (Path(git.directory) / "src").mkdir()
    (Path(git.directory) / "src" / "b").write_bytes(b"b\n")
    add(git, ["src"])
    commit(git, "second", quiet=True)
    branch(git, create=CreateBranch("feat"))
    merge(git, "side", quiet=True)
    tag(git, "v1", annotate="v1")
    git_run(git, "remote", "add", "origin", "https://example.com/never-reached.git")
    git_run(git, "update-ref", "refs/remotes/origin/feat", "main~1")
    git_run(git, "config", "push.default", "current")
    git_run(git, "config", "branch.feat.pushRemote", "origin")
    branch(git, set_upstream=SetUpstream("feat", "main"))
    switch(git, "feat", quiet=True)
    switch(git, "main", quiet=True)


@pytest.fixture
def revs(repo_from: RepoFrom) -> Git:
    return repo_from("revisions", make_revisions)


# Each object, and the syntax git reads as it.
SYNTAX: list[tuple[Rev, str]] = [
    ("main", "main"),
    (Parent("main"), "main^1"),
    (Parent("main", 2), "main^2"),
    (Parent("main", 0), "main^0"),
    (Ancestor("main", 2), "main~2"),
    (Peel("v1", "commit"), "v1^{commit}"),
    (Peel("v1"), "v1^{}"),
    (Peel(Ancestor("main", 1), "tree"), "main~1^{tree}"),
    (TreePath("main", "src/b"), "main:src/b"),
    (TreePath(Parent(Upstream("feat")), "src"), "feat@{upstream}^1:src"),
    (IndexPath("src/b"), ":0:src/b"),
    (IndexPath("a", 3), ":3:a"),
    (Upstream(), "@{upstream}"),
    (Upstream("feat"), "feat@{upstream}"),
    (Push("feat"), "feat@{push}"),
    (Push(), "@{push}"),
    (Reflog("main", 1), "main@{1}"),
    (Reflog(None, 0), "@{0}"),
    (Ancestor(PreviousBranch(), 1), "@{-1}~1"),
]


@pytest.mark.parametrize(("rev", "syntax"), SYNTAX)
def test_each_object_is_written_as_git_syntax(rev: Rev, syntax: str) -> None:
    assert revision_arg(rev) == syntax
    if not isinstance(rev, TreePath | IndexPath):  # which no walk takes (see below)
        assert walk_arg(rev) == syntax


@pytest.mark.parametrize(
    ("rev", "syntax"),
    [
        (AllParents("main"), "main^@"),
        (SymmetricDifference("main", Ancestor("side", 0)), "main...side~0"),
    ],
)
def test_a_walk_writes_its_own_ranges(rev: AllParents | SymmetricDifference, syntax: str) -> None:
    assert walk_arg(rev) == syntax


# Only a walk or a diff takes a range: anywhere else git would read one where a single
# revision was meant (reset to a...b, blame up to x^@), so every other function refuses it.
@pytest.mark.parametrize(
    "rng",
    [AllParents("main"), SymmetricDifference("main", "side"), MergeBase("main", "side")],
)
def test_one_revision_is_not_a_range(rng: object) -> None:
    with pytest.raises(TypeError, match="a range where one revision was meant"):
        revision_arg(rng)  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize(
    ("given", "syntax"),
    [
        (Parent("main", 2), "main^2"),
        (Ancestor("main", 1), "main~1"),
        (Peel("v1", "commit"), "v1^{commit}"),
        (Upstream("feat"), "feat@{upstream}"),
        (Push("feat"), "feat@{push}"),
        (Reflog("main", 1), "main@{1}"),
        (PreviousBranch(), "@{-1}"),
        (Ancestor(Upstream("feat"), 1), "feat@{upstream}~1"),
    ],
)
def test_rev_list_reads_each_object_as_git_reads_its_syntax(
    revs: Git, given: Rev, syntax: str
) -> None:
    [found] = rev_list(revs, Revisions(given, no_walk=True))

    assert found.id == rev(revs, syntax)


def test_upstream_of_the_current_branch(revs: Git) -> None:
    switch(revs, "feat", quiet=True)

    [found] = rev_list(revs, Revisions(Upstream(), no_walk=True))

    assert found.id == rev(revs, "main")


def test_tree_path_and_peel_name_what_git_does(revs: Git) -> None:
    [blob] = hash_object(revs, [b"b\n"])

    assert rev(revs, revision_arg(TreePath("main", "src/b"))) == blob
    assert rev(revs, revision_arg(IndexPath("src/b"))) == blob
    # The tag object, then the commit it tags.
    assert rev(revs, revision_arg(Peel("v1", "tag"))) == rev(revs, "refs/tags/v1")
    assert rev(revs, revision_arg(Peel("v1"))) == rev(revs, "main")


def test_a_walk_takes_all_parents_and_a_symmetric_difference(revs: Git) -> None:
    def subjects(revisions: Revisions) -> list[str]:
        return sorted(found.subject for found in rev_list(revs, revisions))

    assert subjects(Revisions(AllParents("main"), no_walk=True)) == ["s1", "second"]
    assert subjects(Revisions("main", exclude=AllParents("main"))) == ["Merge branch 'side'"]
    assert subjects(Revisions(SymmetricDifference("side", "feat"))) == ["s1", "second"]


@pytest.mark.parametrize(
    "name", ["main~1", "main^", "main^{tree}", "main:a", "a..b", "a...b", "main@{1}", "@{-1}"]
)
def test_a_str_with_an_operator_raises_and_starts_no_git(
    revs: Git, name: str, git_calls: list[GitCall]
) -> None:
    with pytest.raises(ValueError, match="isn't a name: give revision syntax as objects"):
        rev_list(revs, Revisions(name))
    with pytest.raises(ValueError, match="isn't a name"):
        Revisions("main", exclude=name)
    assert git_calls == []


# None of which git takes as a name: "@" is HEAD's alias, "-x" an option (a ref named so is
# given in full, "refs/heads/-x"), and a line break would end the line git reads it on.
@pytest.mark.parametrize("name", ["", "@", "-x", "--not", "main\n--all", "main\0x", "main\r"])
def test_a_str_that_isnt_a_name_raises(name: str) -> None:
    with pytest.raises(ValueError, match="isn't a name"):
        revision_arg(name)
    with pytest.raises(ValueError, match="isn't a name"):
        Parent(name)


def test_a_ref_starting_with_a_dash_is_named_in_full(revs: Git) -> None:
    git_run(revs, "update-ref", "refs/heads/-x", "side")

    [found] = rev_list(revs, Revisions("refs/heads/-x", no_walk=True))

    assert found.subject == "s1"


@pytest.mark.parametrize(
    "make",
    [
        lambda: Parent(TreePath("main", "a")),
        lambda: Ancestor(TreePath("main", "a"), 1),
        lambda: Peel(TreePath("main", "a"), "blob"),
        lambda: TreePath(TreePath("main", "src"), "b"),
        lambda: AllParents(TreePath("main", "a")),
        lambda: Parent(IndexPath("a")),
        lambda: TreePath(IndexPath("a"), "b"),
    ],
)
def test_a_path_takes_no_operator_after_it(make: Callable[[], object]) -> None:
    # git would read the rest as part of the path.
    with pytest.raises(TypeError, match="names no commit"):
        make()


@pytest.mark.parametrize("path", ["", "/a", ".", "..", "./a", "../a", "a\nb"])
def test_a_path_is_from_the_top(path: str) -> None:
    with pytest.raises(ValueError, match="from the top"):
        TreePath("main", path)
    with pytest.raises(ValueError, match="from the top"):
        IndexPath(path)


@pytest.mark.parametrize("name", ["refs/heads/feat", "HEAD", "feat~1", ""])
def test_upstream_and_push_take_a_bare_branch_name(name: str) -> None:
    with pytest.raises(ValueError, match="name"):
        Upstream(name)
    with pytest.raises(ValueError, match="name"):
        Push(name)


@pytest.mark.parametrize(
    "make",
    [
        lambda: Parent("main", -1),
        lambda: Ancestor("main", -1),
        lambda: Reflog("main", -1),
        lambda: PreviousBranch(0),
        lambda: IndexPath("a", 4),
        lambda: Peel("main", "commits"),  # pyright: ignore[reportArgumentType]
    ],
)
def test_counts_and_types_git_doesnt_take_raise(make: Callable[[], object]) -> None:
    with pytest.raises(ValueError):
        make()


def test_writes_take_revision_objects(revs: Git) -> None:
    second = Ancestor("main", 1)  # main is the merge of side

    tag(revs, "t", Parent(Upstream("feat"), 2))
    branch(revs, create=CreateBranch("b", second))
    update_ref(revs, [RefUpdate("refs/heads/u", Parent("main", 2), old="0" * 40)])
    with ref_transaction(revs) as transaction:
        transaction.update("refs/heads/v", Peel("v1", "commit"), old="0" * 40)
        transaction.verify("refs/heads/u", Parent("main", 2))
        transaction.commit()
    replace(revs, Parent("main", 2), second)
    replace_delete(revs, [Parent("main", 2)])
    worktree_add(revs, "../w", Parent("main", 2), detach=True)

    assert [rev(revs, name) for name in ("t", "b", "u", "v")] == [
        rev(revs, name) for name in ("side", "main~1", "side", "main")
    ]
    assert for_each_ref(revs, "refs/heads/", points_at=Parent("main", 2)).keys() == {
        "refs/heads/side",
        "refs/heads/u",
    }
    [w] = [tree for tree in worktree_list(revs) if Path(tree.path).name == "w"]
    assert w.head == rev(revs, "side")


def test_porcelain_writes_take_revision_objects(revs: Git) -> None:
    switch(revs, "feat", quiet=True)
    switch(revs, PreviousBranch(), quiet=True)  # back to main
    reset(revs, Ancestor("main", 1), mode="hard", quiet=True)
    merge(revs, Peel("v1", "commit"), ff="only", quiet=True)

    assert rev(revs, "HEAD") == rev(revs, "v1^{commit}")
    assert rev(revs, "refs/heads/main") == rev(revs, "HEAD")
    rebase(revs, Ancestor("main", 1), "side", onto=Upstream("feat"))
    assert rev(revs, "side~1") == rev(revs, "main")


SYNTAX_STR = "main~1"


# Each write given SYNTAX_STR as a revision.
WRITES: list[Callable[[Git], object]] = [
    lambda git: switch(git, SYNTAX_STR),
    lambda git: switch(git, create=CreateBranch("x", SYNTAX_STR)),
    lambda git: reset(git, SYNTAX_STR),
    lambda git: merge(git, SYNTAX_STR),
    lambda git: cherry_pick(git, "main", SYNTAX_STR),
    lambda git: revert(git, SYNTAX_STR),
    lambda git: rebase(git, SYNTAX_STR),
    lambda git: rebase(git, "main", onto=SYNTAX_STR),
    lambda git: bisect_start(git, "main", [SYNTAX_STR]),
    lambda git: restore(git, ["a"], source=SYNTAX_STR),
    lambda git: tag(git, "t", SYNTAX_STR),
    lambda git: branch(git, create=CreateBranch("x", SYNTAX_STR)),
    lambda git: worktree_add(git, "../w", SYNTAX_STR),
    lambda git: read_tree(git, SYNTAX_STR),
    lambda git: commit_tree(git, "main", [SYNTAX_STR], "m"),
    lambda git: replace(git, "main", SYNTAX_STR),
    lambda git: replace_delete(git, [SYNTAX_STR]),
    lambda git: update_ref(git, [RefUpdate("refs/heads/x", SYNTAX_STR)]),
    lambda git: update_ref(git, [RefUpdate("refs/heads/x", "main", old=SYNTAX_STR)]),
    lambda git: for_each_ref(git, merged=SYNTAX_STR),
    lambda git: for_each_ref(git, ahead_behind=SYNTAX_STR),
    lambda git: PushUpdate("refs/heads/x", SYNTAX_STR),
]


@pytest.mark.parametrize("write", WRITES)
def test_writes_refuse_a_str_with_an_operator_starting_no_git(
    revs: Git, write: Callable[[Git], object], git_calls: list[GitCall]
) -> None:
    with pytest.raises(ValueError, match="isn't a name"):
        write(revs)
    assert git_calls == []


# A range where one revision is meant: git would act on it (reset to a...b, blame up to x^@).
ONE_REVISION: list[Callable[[Git], object]] = [
    # Cast, as a range isn't a Rev: a caller can give one all the same.
    lambda git: reset(git, cast(Rev, SymmetricDifference("main", "feat"))),
    lambda git: blame(git, [BlameRequest("src/b", cast(Rev, AllParents("main")))]),
]


@pytest.mark.parametrize("call", ONE_REVISION)
def test_one_revision_refuses_a_range_starting_no_git(
    revs: Git, call: Callable[[Git], object], git_calls: list[GitCall]
) -> None:
    with pytest.raises(TypeError, match="a range where one revision was meant"):
        call(revs)
    assert git_calls == []


# A path where a walk's commit is meant: git would read `..` in it as a range (rev-list of
# HEAD:x..main listing main's commits), and a path names no commit anyway.
WALKED_PATH: list[Callable[[Git], object]] = [
    lambda git: rev_list(git, Revisions(TreePath("HEAD", "x..main"))),
    lambda git: rev_list(git, Revisions("main", exclude=TreePath("HEAD", "x..main"))),
    lambda git: rev_list(git, Revisions(IndexPath("x..main"))),
    lambda git: blame(git, [BlameRequest("src/b", TreePath("HEAD", "x..main"))]),
    lambda git: blame(git, [BlameRequest("src/b", "main", start=IndexPath("x..main"))]),
    lambda git: cherry_pick(git, TreePath("HEAD", "x..main")),
    lambda git: revert(git, TreePath("HEAD", "x..main")),
]


@pytest.mark.parametrize("call", WALKED_PATH)
def test_a_walk_refuses_a_path_starting_no_git(
    revs: Git, call: Callable[[Git], object], git_calls: list[GitCall]
) -> None:
    with pytest.raises(TypeError, match="names no commit"):
        call(revs)
    assert git_calls == []
