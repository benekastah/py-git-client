"""rev_parse through libgit2: the syntax and repositories it answers in-process, as git does,
and its detection of the rest, which Backend.SMART asks git and Backend.LIBGIT2 refuses."""

import os
import sys
from pathlib import Path
from typing import NoReturn

import pytest
from conftest import rev
from oracle import git_output

from git_client import (
    Ancestor,
    Backend,
    CreateBranch,
    Git,
    GitError,
    Head,
    NeedsGitError,
    Parent,
    ReadOnlyGit,
    Reflog,
    RefUpdate,
    Rev,
    SetUpstream,
    TreeEntry,
    Upstream,
    batch,
    branch,
    commit,
    hash_object,
    init,
    mktree,
    pack_refs,
    parse_revision,
    replace,
    rev_parse,
    switch,
    tag,
    update_ref,
    worktree_add,
)
from git_client.config_file import ConfigSet
from git_client.testing import GitCall

# The syntax libgit2 answers as git does (see native._REVISION), each naming something in the
# `history` repository below, or nothing (the last few), as objects (written back as that
# syntax, "@" as "HEAD").
IN_PROCESS: list[Rev] = [
    parse_revision(text)
    for text in [
        "HEAD",
        "main",
        "refs/heads/main",
        "heads/main~1",
        "@",
        "@~1",
        "HEAD^",
        "HEAD^1~0",
        "HEAD^0~",
        "HEAD^{tree}",
        "HEAD^{commit}",
        "HEAD^{}",
        "v1^{}",
        "tags/v1^{}",
        "refs/tags/v1^{tag}",
        "HEAD:a",
        "HEAD~1:a",
        "HEAD:",
        "topic@{u}",
        "topic@{upstream}^{tree}",
        "@{1}",
        "HEAD@{1}",
        "heads/no-such-branch",
        "HEAD:no-such-file",
        "HEAD^3",
        "HEAD~9",
        "no-such-branch",
        "1" * 40,
    ]
]

# What only git answers as git does: per name, each Backend.LIBGIT2 refuses. (A message
# search, a reflog date, a range and a relative path have no object, and Upstream refuses a
# full ref name itself.)
GIT_ALONE: list[Rev] = [
    parse_revision(text)
    for text in [
        "@{push}",
        "@{-1}",
        "HEAD@{0}",
        "main@{1}",
        ":a",
        ":2:a",
        "ORIG_HEAD",
        "v1-1-gabcdef0",
        # @{u} of a name git doesn't take for a branch's, where libgit2 expands it.
        "heads/topic@{upstream}",
    ]
]


@pytest.fixture
def history(repo: Git) -> Git:
    """repo, with two commits on main, an annotated tag v1 of the first, topic (whose upstream
    is main), and a switch from topic back to main."""
    tag(repo, "v1", Head(), annotate="the first")
    commit(repo, "second", quiet=True, allow_empty=True)
    branch(repo, create=CreateBranch("topic", Head()))
    branch(repo, set_upstream=SetUpstream("topic", "main"))
    switch(repo, "topic", quiet=True)
    switch(repo, "main", quiet=True)
    return repo


def test_libgit2_answers_its_syntax_as_git_does_without_a_process(
    history: Git, git_calls: list[GitCall]
) -> None:
    expected = rev_parse(Git(history.directory, backend=Backend.GIT), *IN_PROCESS)
    assert expected[-6:] == [None] * 6, expected
    assert [n for n, e in zip(IN_PROCESS[:-6], expected, strict=False) if e is None] == []
    git_calls.clear()

    assert rev_parse(Git(history.directory, backend=Backend.LIBGIT2), *IN_PROCESS) == expected
    assert rev_parse(history.read_only(), *IN_PROCESS) == expected
    assert not git_calls


@pytest.mark.parametrize("name", GIT_ALONE)
def test_syntax_only_git_answers_is_gits(history: Git, git_calls: list[GitCall], name: Rev) -> None:
    [expected] = rev_parse(Git(history.directory, backend=Backend.GIT), name)
    with pytest.raises(NeedsGitError, match="doesn't read|for a branch's name"):
        rev_parse(Git(history.directory, backend=Backend.LIBGIT2), "HEAD", name)
    git_calls.clear()

    assert rev_parse(history, "HEAD", name) == [rev(history, "HEAD"), expected]
    assert [call[:2] for call in git_calls] == [["cat-file", "--batch-check"]]


def test_a_reflog_entry_libgit2_lacks_is_gits(history: Git) -> None:
    with pytest.raises(NeedsGitError, match="found nothing"):
        rev_parse(Git(history.directory, backend=Backend.LIBGIT2), Reflog("HEAD", 99))
    assert rev_parse(history, Reflog("HEAD", 99)) == [None]


def test_an_ambiguous_short_id_is_gits(repo: Git) -> None:
    with pytest.raises(NeedsGitError):
        rev_parse(Git(repo.directory, backend=Backend.LIBGIT2), "abc")  # too short to be one
    assert rev_parse(repo, "abc") == [None]


def same_as_gits(git: Git, *names: str) -> list[str | None]:
    """rev_parse's answer for `names` from `git`'s client (Backend.SMART), checked against
    Backend.GIT's."""
    found = rev_parse(git, *names)
    assert found == rev_parse(Git(git.directory, backend=Backend.GIT), *names)
    return found


def ambiguous_blobs(git: Git) -> tuple[str, str]:
    """Two blobs written to `git` whose ids share their first 4 hex digits."""
    seen: dict[str, tuple[str, bytes]] = {}
    contents = [b"%d\n" % n for n in range(2000)]
    for content, found in zip(contents, hash_object(git, contents), strict=True):
        other, other_content = seen.setdefault(found[:4], (found, content))
        if other != found:
            hash_object(git, [other_content, content], write=True)
            return other, found
    raise AssertionError("no two of 2000 blobs share 4 hex digits")


def test_a_short_id_two_objects_share_is_answered_as_git_does(repo: Git) -> None:
    first, second = ambiguous_blobs(repo)
    assert same_as_gits(repo, first[:4]) == [None]
    assert same_as_gits(repo, first[:12], second[:12]) == [first, second]


def test_core_disambiguate_is_answered_as_git_does(repo: Git) -> None:
    file = rev(repo, "HEAD:a")
    trees = mktree(repo, [[TreeEntry("100644", "blob", file, f"f{n}")] for n in range(2000)])
    contents = [b"%d\n" % n for n in range(2000)]
    by_prefix = {tree[:4]: tree for tree in trees}
    for content, blob in zip(contents, hash_object(repo, contents), strict=True):
        if (tree := by_prefix.get(blob[:4])) is not None:
            hash_object(repo, [content], write=True)
            break
    else:
        raise AssertionError("no blob of 2000 shares 4 hex digits with a tree of 2000")
    assert same_as_gits(repo, tree[:4]) == [None]
    repo.write_configs(ConfigSet("core.disambiguate", "tree"))
    assert same_as_gits(repo, tree[:4]) == [tree]


def test_a_branch_and_tag_of_one_name_are_answered_as_git_does(repo: Git) -> None:
    commit(repo, "second", quiet=True, allow_empty=True)
    branch(repo, create=CreateBranch("dup", Ancestor("HEAD", 1)))
    tag(repo, "dup", Head())
    found = same_as_gits(repo, "dup", "heads/dup", "tags/dup", "refs/heads/dup")
    assert found == [rev(repo, "HEAD"), rev(repo, "HEAD~1"), rev(repo, "HEAD"), rev(repo, "HEAD~1")]


def test_a_branch_named_like_a_short_id_is_answered_as_git_does(repo: Git) -> None:
    commit(repo, "second", quiet=True, allow_empty=True)
    first = rev(repo, "HEAD~1")
    branch(repo, create=CreateBranch(first[:7], "HEAD"))
    assert same_as_gits(repo, first[:7], f"heads/{first[:7]}") == [rev(repo, "HEAD")] * 2


def test_a_lowercase_file_in_the_git_directory_is_an_accepted_difference(
    repo: Git, git_calls: list[GitCall]
) -> None:
    # git reads `.git/main` for "main" first; libgit2 reads the branch, as the library
    # accepts (see native._REVISION).
    commit(repo, "second", quiet=True, allow_empty=True)
    (Path(repo.directory) / ".git" / "main").write_text(
        rev(repo, "HEAD~1") + "\n", encoding="utf-8"
    )
    git_calls.clear()
    assert rev_parse(repo, "main") == [rev(repo, "refs/heads/main")]
    assert not git_calls


@pytest.mark.parametrize("backend", [Backend.SMART, Backend.LIBGIT2])
@pytest.mark.parametrize("symbolic", [False, True])
def test_what_libgit2_fails_at_is_gits(repo: Git, backend: Backend, symbolic: bool) -> None:
    pack_refs(repo, all=True)
    with (Path(repo.directory) / ".git" / "packed-refs").open("a", encoding="utf-8") as file:
        file.write("not a ref\n")
    client = Git(repo.directory, backend=backend)
    expected = (
        pytest.raises(NeedsGitError, match="corrupted packed references")
        if backend is Backend.LIBGIT2
        else pytest.raises(GitError, match="packed-refs")
    )
    with expected:
        if symbolic:
            rev_parse(client, "refs/heads/main", symbolic_full_name=True)
        else:
            rev_parse(client, "refs/heads/main")


def test_a_read_sees_what_git_wrote_before_it(repo: Git) -> None:
    before = rev_parse(repo, "HEAD")
    commit(repo, "next", quiet=True, allow_empty=True)
    assert rev_parse(repo, "HEAD") != before
    assert rev_parse(repo, "HEAD") == [git_output(repo.directory, "rev-parse", "HEAD")]


def test_symbolic_full_name_is_answered_in_process(history: Git, git_calls: list[GitCall]) -> None:
    names = (
        "HEAD",
        "heads/main",
        "refs/heads/topic",
        "tags/v1",
        "heads/no-such",
        rev(history, "HEAD"),
    )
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


@pytest.mark.parametrize("name", [Upstream("main"), Ancestor("HEAD", 1)])
def test_symbolic_full_name_of_more_than_a_ref_is_gits(history: Git, name: Rev) -> None:
    with pytest.raises(NeedsGitError):
        rev_parse(Git(history.directory, backend=Backend.LIBGIT2), name, symbolic_full_name=True)
    git = Git(history.directory, backend=Backend.GIT)
    expected = rev_parse(git, name, symbolic_full_name=True)
    assert rev_parse(history, name, symbolic_full_name=True) == expected


def test_symbolic_full_name_of_an_ambiguous_name_is_gits(repo: Git) -> None:
    update_ref(repo, [RefUpdate("refs/tags/a/b", "HEAD"), RefUpdate("refs/heads/a/b", "HEAD")])
    with pytest.raises(NeedsGitError, match="several refs"):
        rev_parse(Git(repo.directory, backend=Backend.LIBGIT2), "a/b", symbolic_full_name=True)
    assert rev_parse(repo, "a/b", symbolic_full_name=True) == [None]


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


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="libgit2 resolves a symbolic link elsewhere, as git does (see"
    " test_directories_are_answered_in_process_as_git_gives_them)",
)
def test_directories_through_a_symbolic_link_are_gits_on_windows(repo: Git, tmp_path: Path) -> None:
    link = tmp_path / "link"
    try:
        link.symlink_to(repo.directory, target_is_directory=True)
    except OSError:  # without the privilege
        pytest.skip("this system can't make a symbolic link")
    strict = Git(link, backend=Backend.LIBGIT2)
    with pytest.raises(NeedsGitError, match="symbolic link"):
        rev_parse(strict, git_dir=True)
    with pytest.raises(NeedsGitError, match="symbolic link"):
        rev_parse(strict, git_common_dir=True)
    with pytest.raises(NeedsGitError, match="symbolic link"):
        rev_parse(strict, show_toplevel=True)
    assert rev_parse(Git(link), show_toplevel=True) == Path(os.path.realpath(repo.directory))


def test_a_linked_worktrees_common_directory_is_gits(repo: Git, tmp_path: Path) -> None:
    worktree_add(repo, str(tmp_path / "linked"), "HEAD")
    with pytest.raises(NeedsGitError, match="linked worktrees"):
        rev_parse(Git(tmp_path / "linked", backend=Backend.LIBGIT2), git_common_dir=True)
    assert rev_parse(Git(tmp_path / "linked"), git_common_dir=True) == real(repo.directory) / ".git"
    assert rev_parse(Git(tmp_path / "linked", backend=Backend.LIBGIT2), git_dir=True) == real(
        git_output(tmp_path / "linked", "rev-parse", "--path-format=absolute", "--git-dir")
    )


@pytest.mark.parametrize("linked", [True, False], ids=["linked", "main"])
def test_the_top_a_worktrees_own_config_moves_is_gits(
    repo: Git, tmp_path: Path, linked: bool
) -> None:
    """core.worktree in a worktree's own config (config.worktree) moves its top, for git; libgit2
    reads it for the main worktree only, but pygit2 can't tell a linked worktree from the main
    one, so both are git's."""
    worktree_add(repo, str(tmp_path / "linked"), "HEAD")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    repo.write_configs(ConfigSet("extensions.worktreeConfig", "true"))
    place = tmp_path / "linked" if linked else Path(repo.directory)
    Git(place).write_configs(ConfigSet("core.worktree", str(elsewhere)), scope="worktree")
    with pytest.raises(NeedsGitError, match="core.worktree"):
        rev_parse(Git(place, backend=Backend.LIBGIT2), show_toplevel=True)
    expected = Path(git_output(place, "rev-parse", "--show-toplevel"))
    assert expected == real(elsewhere)
    assert rev_parse(Git(place), show_toplevel=True) == expected
    assert rev_parse(Git(place, backend=Backend.LIBGIT2), git_dir=True) == real(
        git_output(place, "rev-parse", "--path-format=absolute", "--git-dir")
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
    replace(history, "HEAD", Ancestor("HEAD", 1))  # HEAD^ is now the first commit's parent: none
    with pytest.raises(NeedsGitError, match="replace refs"):
        rev_parse(Git(history.directory, backend=Backend.LIBGIT2), Parent("HEAD"))
    head = rev(history, "HEAD")
    git_calls.clear()
    assert rev_parse(history, "HEAD", Parent("HEAD")) == [head, None]
    assert len(git_calls) == 1


def test_the_git_backend_asks_nothing_of_libgit2(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(git: object) -> NoReturn:
        raise AssertionError("added_environment called")

    head = rev(repo, "HEAD")
    monkeypatch.setattr(batch, "added_environment", refused)
    git = Git(repo.directory, backend=Backend.GIT)
    assert rev_parse(git, "HEAD") == [head]
    assert rev_parse(git, git_dir=True) == real(Path(repo.directory) / ".git")
    assert rev_parse(git, "HEAD", symbolic_full_name=True) == ["refs/heads/main"]
