from collections.abc import Callable
from functools import partial

import pytest
from conftest import rev

from git_client import (
    Git,
    GitError,
    ReadOnlyGit,
    RefUpdate,
    Revisions,
    UnknownRevisionError,
    WrongTypeError,
    commits,
    create_tag,
    encode,
    fork_point,
    hash_blobs,
    independent,
    is_ancestor,
    merge_bases,
    update_refs,
    write_commit,
)
from git_client.testing import FakeGit, GitCall

# The repo_from fixture's type (see conftest.py).
RepoFrom = Callable[[str, Callable[[Git], None]], Git]


def make_graph(git: Git) -> None:
    """On make_repo's first commit (main): `a` (a1, a2) and `b` (b1); `p` and `q`, merges of
    a1 and b1 each way (a criss-cross, so they have two merge bases); `o`, with no history in
    common; `up`, moved from u1 to u2, each on main, and `topic`, t1, made on u1."""
    commits: dict[str, str] = {}
    for name, parents in [
        ("a1", ["main"]),
        ("a2", ["a1"]),
        ("b1", ["main"]),
        ("p", ["a1", "b1"]),
        ("q", ["b1", "a1"]),
        ("o", []),
        ("u1", ["main"]),
        ("t1", ["u1"]),
        ("u2", ["main"]),
    ]:
        ids = [commits.get(parent, parent) for parent in parents]
        commits[name] = write_commit(git, "main^{tree}", ids, f"{name}\n")
    refs = {"a": "a2", "b": "b1", "p": "p", "q": "q", "o": "o", "up": "u1", "topic": "t1"}
    for ref, commit in refs.items():
        update_refs(git, [RefUpdate(f"refs/heads/{ref}", commits[commit])])
    update_refs(git, [RefUpdate("refs/heads/up", commits["u2"])])


@pytest.fixture
def graph(repo_from: RepoFrom) -> Git:
    return repo_from("graph", make_graph)


def message(git: Git, name: str) -> str:
    """The subject of the commit `name` names."""
    return commits(git, Revisions(name), max_count=1)[0].subject


def test_is_ancestor_asks_one_merge_base_per_pair(graph: Git, git_calls: list[GitCall]) -> None:
    reader = graph.read_only()

    assert is_ancestor(reader, "main", "a")
    assert not is_ancestor(reader, "a", "main")  # asymmetric
    assert is_ancestor(graph, "a", "a")  # a commit is its own ancestor
    assert not is_ancestor(graph, "a", "o")  # nothing in common
    assert [call[:2] for call in git_calls] == [["merge-base", "--is-ancestor"]] * 4


def messages(git: Git, commits: list[str]) -> list[str]:
    """The subjects of `commits`, sorted."""
    return sorted(message(git, commit) for commit in commits)


def test_merge_bases_gives_one_best_common_ancestor_or_all(graph: Git) -> None:
    assert messages(graph, merge_bases(graph.read_only(), "a", "b")) == ["first"]
    assert messages(graph, merge_bases(graph, "a", "p", all=True)) == ["a1"]
    assert merge_bases(graph, "a", "o") == []  # nothing in common
    assert merge_bases(graph, "a", "o", all=True) == []
    # A criss-cross: git picks one of the two, or gives both.
    assert messages(graph, merge_bases(graph, "p", "q")) in (["a1"], ["b1"])
    assert messages(graph, merge_bases(graph, "p", "q", all=True)) == ["a1", "b1"]


def test_merge_bases_of_more_commits_is_one_answer_from_one_process(
    graph: Git, git_calls: list[GitCall]
) -> None:
    # The first against a merge of the others, as git merge-base takes them...
    assert messages(graph, merge_bases(graph, "a", "b", "p")) == ["a1"]
    assert messages(graph, merge_bases(graph, "b", "a", "p")) == ["b1"]
    # ...or what all of them have in common.
    assert messages(graph, merge_bases(graph, "a", "b", "p", octopus=True)) == ["first"]
    assert messages(graph, merge_bases(graph, "p", "q", "p", octopus=True, all=True)) == [
        "a1",
        "b1",
    ]
    assert [call[:2] for call in git_calls if call[0] == "merge-base"] == [
        ["merge-base", "--end-of-options"],
        ["merge-base", "--end-of-options"],
        ["merge-base", "--octopus"],
        ["merge-base", "--all"],
    ]


def test_independent_keeps_what_no_other_reaches_with_one_process(
    graph: Git, git_calls: list[GitCall]
) -> None:
    found = independent(graph.read_only(), "main", "a", "p", "b", "o")

    assert [call[:2] for call in git_calls] == [["merge-base", "--independent"]]
    assert sorted(message(graph, commit) for commit in found) == ["a2", "o", "p"]


def test_independent_of_none_starts_no_git(git_calls: list[GitCall]) -> None:
    assert independent(FakeGit()) == []
    assert git_calls == []


def test_fork_point_reads_the_upstreams_reflog(graph: Git) -> None:
    # Where topic forked from up, before up moved, not their merge base.
    assert message(graph, fork_point(graph.read_only(), "up", "topic") or "") == "u1"
    assert messages(graph, merge_bases(graph, "up", "topic")) == ["first"]
    assert fork_point(graph, "refs/heads/up", "o") is None  # nothing in common


# Each function, given a client and two revisions.
type Ask = Callable[[ReadOnlyGit, str, str], object]
ASKS: list[Ask] = [is_ancestor, merge_bases, independent, fork_point]


@pytest.mark.parametrize(
    ("ask", "first", "second"),
    [
        (is_ancestor, "nothing", "a"),
        (is_ancestor, "a", "nothing"),
        (merge_bases, "a", "nothing"),
        (merge_bases, "nothing", "a"),
        (independent, "a", "nothing"),
        (fork_point, "nothing", "a"),  # No such ref
        (fork_point, "up", "nothing"),
    ],
)
def test_a_revision_that_names_nothing_raises(
    graph: Git, ask: Ask, first: str, second: str
) -> None:
    with pytest.raises(UnknownRevisionError):
        ask(graph, first, second)


def test_a_tree_is_no_commit(graph: Git) -> None:
    with pytest.raises(WrongTypeError):
        is_ancestor(graph, "main^{tree}", "a")


def test_fork_point_raises_where_git_says_it_failed_though_it_exits_1(graph: Git) -> None:
    # Where --fork-point exits 1, its no, but prints an error: a commit that's a tree or a
    # blob, and an upstream that's an annotated tag with no reflog (no commit, as it reads it).
    blob = hash_blobs(graph, [encode("x\n")])[0]
    create_tag(graph, "tg", "main", message="t")
    for commit in ("main^{tree}", blob):
        with pytest.raises(WrongTypeError):
            fork_point(graph, "up", commit)
    with pytest.raises(GitError, match="not a commit"):
        fork_point(graph, "tg", "a")


def test_a_name_starting_with_a_dash_is_a_revision(graph: Git) -> None:
    update_refs(graph, [RefUpdate("refs/heads/-x", "a")])

    assert is_ancestor(graph, "main", "-x")
    assert messages(graph, merge_bases(graph, "-x", "b")) == ["first"]
    assert len(independent(graph, "-x", "main")) == 1
    assert fork_point(graph, "-x", "a") == rev(graph, "a")


@pytest.mark.parametrize("ask", ASKS)
def test_a_nul_is_refused(ask: Ask) -> None:
    with pytest.raises(ValueError, match="not a revision"):
        ask(FakeGit(), "a", "a\0b")
    with pytest.raises(ValueError, match="not a revision"):
        ask(FakeGit(), "a\0b", "a")


# Any exit status but 0 (yes, or found) and 1 (no, or none found: which --independent never
# says) is a failure, even with nothing on stderr.
@pytest.mark.parametrize(("ask", "returncode"), [*((ask, 2) for ask in ASKS), (independent, 1)])
def test_another_exit_status_raises(ask: Ask, returncode: int) -> None:
    git = FakeGit()
    git.respond(["merge-base"], returncode=returncode)

    with pytest.raises(GitError):
        ask(git, "a", "b")


TWO = b"1" * 40 + b"\n" + b"2" * 40 + b"\n"


@pytest.mark.parametrize(
    ("ask", "output"),
    [
        (merge_bases, b""),
        (merge_bases, TWO),  # one, unless asked for all
        (partial(merge_bases, all=True), b""),
        (fork_point, b""),
        (fork_point, TWO),
        (independent, b""),
    ],
)
def test_output_git_doesnt_document_raises(ask: Ask, output: bytes) -> None:
    git = FakeGit()
    git.respond(["merge-base"], output)

    with pytest.raises(GitError, match="merge-base printed"):
        ask(git, "a", "b")
