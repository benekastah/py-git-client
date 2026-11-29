"""rev_parse through libgit2: the syntax and repositories it answers in-process, as git does,
and its detection of the rest, which Backend.SMART asks git and Backend.LIBGIT2 refuses."""

import os
import sys
from pathlib import Path

import pytest
from conftest import rev
from oracle import git_output

from git_client import (
    Backend,
    Git,
    NeedsGitError,
    ReadOnlyGit,
    RefUpdate,
    SetUpstream,
    branch,
    commit,
    init,
    replace,
    rev_parse,
    switch,
    tag,
    update_ref,
    worktree_add,
)
from git_client.testing import GitCall

# The syntax libgit2 answers as git does (see native._REVISION), each naming something in the
# `history` repository below, or nothing (the last few).
IN_PROCESS = [
    "HEAD",
    "main",
    "refs/heads/main",
    "@",
    "@~1",
    "HEAD^",
    "HEAD^1~0",
    "HEAD^0~",
    "HEAD^{tree}",
    "HEAD^{commit}",
    "HEAD^{}",
    "v1^{}",
    "v1^{tag}",
    "HEAD:a",
    "HEAD~1:a",
    "HEAD:",
    "topic@{u}",
    "topic@{upstream}^{tree}",
    "@{1}",
    "HEAD@{1}",
    "no-such-branch",
    "HEAD:no-such-file",
    "HEAD^3",
    "HEAD~9",
    "1" * 40,
]

# What only git answers as git does: per name, each Backend.LIBGIT2 refuses.
GIT_ALONE = [
    "@{push}",
    "@{-1}",
    "HEAD@{0}",
    "main@{1}",
    "HEAD@{yesterday}",
    ":a",
    ":0:a",
    ":/first",
    "HEAD^{/first}",
    "HEAD:./a",
    "HEAD^@",
    "ORIG_HEAD",
    "main..topic",
    "v1-1-gabcdef0",
]


@pytest.fixture
def history(repo: Git) -> Git:
    """repo, with two commits on main, an annotated tag v1 of the first, topic (whose upstream
    is main), and a switch from topic back to main."""
    tag(repo, "v1", annotate="the first")
    commit(repo, "second", quiet=True, allow_empty=True)
    branch(repo, create="topic")
    branch(repo, set_upstream=SetUpstream("topic", "main"))
    switch(repo, "topic", quiet=True)
    switch(repo, "main", quiet=True)
    return repo


def test_libgit2_answers_its_syntax_as_git_does_without_a_process(
    history: Git, git_calls: list[GitCall]
) -> None:
    expected = rev_parse(Git(history.directory, backend=Backend.GIT), *IN_PROCESS)
    assert expected[-5:] == [None] * 5, expected
    assert [n for n, e in zip(IN_PROCESS[:-5], expected, strict=False) if e is None] == []
    git_calls.clear()

    assert rev_parse(Git(history.directory, backend=Backend.LIBGIT2), *IN_PROCESS) == expected
    assert rev_parse(history.read_only(), *IN_PROCESS) == expected
    assert not git_calls


@pytest.mark.parametrize("name", GIT_ALONE)
def test_syntax_only_git_answers_is_gits(history: Git, git_calls: list[GitCall], name: str) -> None:
    [expected] = rev_parse(Git(history.directory, backend=Backend.GIT), name)
    with pytest.raises(NeedsGitError, match="doesn't read"):
        rev_parse(Git(history.directory, backend=Backend.LIBGIT2), "HEAD", name)
    git_calls.clear()

    assert rev_parse(history, "HEAD", name) == [rev(history, "HEAD"), expected]
    assert [call[:2] for call in git_calls] == [["cat-file", "--batch-check"]]


def test_a_reflog_entry_libgit2_lacks_is_gits(history: Git) -> None:
    with pytest.raises(NeedsGitError, match="found nothing"):
        rev_parse(Git(history.directory, backend=Backend.LIBGIT2), "HEAD@{99}")
    assert rev_parse(history, "HEAD@{99}") == [None]


def test_an_ambiguous_short_id_is_gits(repo: Git) -> None:
    with pytest.raises(NeedsGitError):
        rev_parse(Git(repo.directory, backend=Backend.LIBGIT2), "abc")  # too short to be one
    assert rev_parse(repo, "abc") == [None]


def test_a_read_sees_what_git_wrote_before_it(repo: Git) -> None:
    before = rev_parse(repo, "HEAD")
    commit(repo, "next", quiet=True, allow_empty=True)
    assert rev_parse(repo, "HEAD") != before
    assert rev_parse(repo, "HEAD") == [git_output(repo.directory, "rev-parse", "HEAD")]


def test_symbolic_full_name_is_answered_in_process(history: Git, git_calls: list[GitCall]) -> None:
    names = ("HEAD", "main", "topic", "v1", "no-such", rev(history, "HEAD"))
    expected = rev_parse(
        Git(history.directory, backend=Backend.GIT), *names, symbolic_full_name=True
    )
    git_calls.clear()
    found = rev_parse(
        Git(history.directory, backend=Backend.LIBGIT2), *names, symbolic_full_name=True
    )
    assert (
        found
        == expected
        == ["refs/heads/main", "refs/heads/main", "refs/heads/topic", "refs/tags/v1", None, None]
    )
    assert not git_calls
    switch(history, "HEAD", detach=True, quiet=True)
    assert rev_parse(history, "HEAD", symbolic_full_name=True) == ["HEAD"]


@pytest.mark.parametrize("name", ["main@{u}", "HEAD~1", "@"])
def test_symbolic_full_name_of_more_than_a_ref_is_gits(history: Git, name: str) -> None:
    with pytest.raises(NeedsGitError):
        rev_parse(Git(history.directory, backend=Backend.LIBGIT2), name, symbolic_full_name=True)
    git = Git(history.directory, backend=Backend.GIT)
    expected = rev_parse(git, name, symbolic_full_name=True)
    assert rev_parse(history, name, symbolic_full_name=True) == expected


def test_symbolic_full_name_of_an_ambiguous_name_is_gits(repo: Git) -> None:
    update_ref(repo, [RefUpdate("refs/tags/main", "HEAD")])
    with pytest.raises(NeedsGitError, match="several refs"):
        rev_parse(Git(repo.directory, backend=Backend.LIBGIT2), "main", symbolic_full_name=True)
    assert rev_parse(repo, "main", symbolic_full_name=True) == [None]


def real(path: str | os.PathLike[str]) -> Path:
    return Path(os.path.realpath(path))


def test_directories_are_answered_in_process_as_git_gives_them(
    repo: Git, tmp_path: Path, git_calls: list[GitCall]
) -> None:
    init(repo, tmp_path / "bare.git", bare=True)
    (Path(repo.directory) / "sub").mkdir()
    places = [Path(repo.directory), Path(repo.directory) / "sub", tmp_path / "bare.git"]
    if sys.platform != "win32":  # symlinks need privileges there
        (tmp_path / "link").symlink_to(repo.directory)
        places.append(tmp_path / "link" / "sub")
    for place in places:
        git_calls.clear()
        strict = Git(place, backend=Backend.LIBGIT2)
        assert rev_parse(strict, git_dir=True) == real(
            git_output(place, "rev-parse", "--path-format=absolute", "--git-dir")
        )
        assert rev_parse(strict, git_common_dir=True) == rev_parse(strict, git_dir=True)
        top = rev_parse(strict, show_toplevel=True)
        bare = place == tmp_path / "bare.git"
        assert top == (None if bare else Path(git_output(place, "rev-parse", "--show-toplevel")))
        assert not git_calls


def test_a_linked_worktrees_common_directory_is_gits(repo: Git, tmp_path: Path) -> None:
    worktree_add(repo, str(tmp_path / "linked"), "HEAD")
    with pytest.raises(NeedsGitError, match="linked worktrees"):
        rev_parse(Git(tmp_path / "linked", backend=Backend.LIBGIT2), git_common_dir=True)
    assert rev_parse(Git(tmp_path / "linked"), git_common_dir=True) == real(repo.directory) / ".git"
    assert rev_parse(Git(tmp_path / "linked", backend=Backend.LIBGIT2), git_dir=True) == real(
        git_output(tmp_path / "linked", "rev-parse", "--path-format=absolute", "--git-dir")
    )


def test_the_top_from_a_git_directory_is_gits(repo: Git) -> None:
    inside = Path(repo.directory) / ".git"
    with pytest.raises(NeedsGitError, match="in the git directory"):
        rev_parse(ReadOnlyGit(inside, backend=Backend.LIBGIT2), show_toplevel=True)
    assert rev_parse(ReadOnlyGit(inside), show_toplevel=True) is None


def test_git_path_is_always_gits(repo: Git, git_calls: list[GitCall]) -> None:
    git_calls.clear()
    assert rev_parse(Git(repo.directory, backend=Backend.LIBGIT2), git_path=["HEAD"]) == [
        Path(repo.directory) / ".git" / "HEAD"
    ]
    assert len(git_calls) == 1


def test_a_repository_with_replace_refs_is_gits(history: Git, git_calls: list[GitCall]) -> None:
    replace(history, "HEAD", "HEAD~1")  # HEAD^ is now the first commit's parent: none
    with pytest.raises(NeedsGitError, match="replace refs"):
        rev_parse(Git(history.directory, backend=Backend.LIBGIT2), "HEAD^")
    head = rev(history, "HEAD")
    git_calls.clear()
    assert rev_parse(history, "HEAD", "HEAD^") == [head, None]
    assert len(git_calls) == 1
