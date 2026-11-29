import os
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import ALLOW_FILE_PROTOCOL

from git_client import (
    Backend,
    Git,
    GitCache,
    NotARepositoryError,
    ReadOnlyGit,
    clone,
    commit,
    init,
    rev_parse,
    submodule_add,
    worktree_add,
)
from git_client.testing import GitCall

# The repo_from fixture's type (see conftest.py).
RepoFrom = Callable[[str, Callable[[Git], None]], Git]


def own_dir(git: ReadOnlyGit) -> Path:
    return rev_parse(git, git_dir=True)


def common_dir(git: ReadOnlyGit) -> Path:
    return rev_parse(git, git_common_dir=True)


def git_says(git: ReadOnlyGit, option: str) -> Path:
    """What git prints for one rev-parse option, asked on its own, as a path."""
    # A Git as it is; a ReadOnlyGit's settings, which these tests give none, are a Git's.
    oracle = git if isinstance(git, Git) else Git(git.directory)
    output = oracle.run_bytes("rev-parse", "--path-format=absolute", option)
    # Not run's, which would strip a trailing space from the path.
    return Path(os.fsdecode(output.removesuffix(b"\n")))


def assert_as_git_says(git: ReadOnlyGit) -> None:
    """git_dir and git_common_dir give what git gives, each asked on its own."""
    assert rev_parse(git, git_dir=True) == git_says(git, "--absolute-git-dir")
    assert rev_parse(git, git_common_dir=True) == git_says(git, "--git-common-dir")


def test_a_checkout(repo: Git) -> None:
    assert_as_git_says(repo)
    assert rev_parse(repo, git_dir=True) == rev_parse(repo, git_common_dir=True)


def test_a_git_directory(repo: Git) -> None:
    assert_as_git_says(Git(Path(repo.directory) / ".git"))


def test_a_subdirectory_of_a_checkout(repo: Git) -> None:
    (Path(repo.directory) / "sub").mkdir()
    sub = Git(Path(repo.directory) / "sub")

    assert_as_git_says(sub)
    assert rev_parse(sub, git_dir=True) == rev_parse(repo, git_dir=True)


def test_a_linked_worktree_has_its_own_and_the_main_ones(repo: Git, tmp_path: Path) -> None:
    worktree_add(repo, str(tmp_path / "linked"), "HEAD")
    linked = Git(tmp_path / "linked")

    assert_as_git_says(linked)
    assert (
        rev_parse(linked, git_dir=True)
        != rev_parse(linked, git_common_dir=True)
        == rev_parse(repo, git_common_dir=True)
    )


def test_a_read_only_client_runs_the_command_itself(repo: Git, tmp_path: Path) -> None:
    worktree_add(repo, str(tmp_path / "linked"), "HEAD")

    assert_as_git_says(ReadOnlyGit(tmp_path / "linked"))


def test_the_clients_git_dir_wins_as_for_git(repo: Git, tmp_path: Path) -> None:
    other = Git(tmp_path, git_dir=Path(repo.directory) / ".git")

    assert_as_git_says(other)
    assert rev_parse(other, git_dir=True) == rev_parse(repo, git_dir=True)


def test_a_bare_repository(repo: Git, tmp_path: Path) -> None:
    bare = tmp_path / "bare.git"
    clone(repo, repo.directory, str(bare), bare=True)

    assert_as_git_says(Git(bare))


def add_submodule(repo: Git) -> None:
    """Make a repository beside repo, and add it to repo as a submodule, `mod`."""
    module = Path(repo.directory).parent / "module"
    clone(repo, repo.directory, str(module))
    submodule_add(Git(repo.directory, config=ALLOW_FILE_PROTOCOL), str(module), "mod")
    commit(repo, "add mod", quiet=True)


def test_a_submodule(repo_from: RepoFrom) -> None:
    assert_as_git_says(Git(Path(repo_from("submodule", add_submodule).directory) / "mod"))


# With a trailing space, which the path git prints keeps, where the system allows one.
SEPARATE = "separate" if sys.platform == "win32" else "separate "


def test_a_checkout_with_a_separate_git_directory(repo: Git, tmp_path: Path) -> None:
    checkout = Git(tmp_path / "checkout")
    init(repo, checkout.directory, separate_git_dir=str(tmp_path / SEPARATE))

    assert_as_git_says(checkout)
    assert rev_parse(checkout, git_dir=True).name == SEPARATE


def test_a_checkout_reached_through_a_symbolic_link(repo: Git, tmp_path: Path) -> None:
    link = tmp_path / "link"
    try:
        link.symlink_to(repo.directory, target_is_directory=True)
    except OSError:  # Windows without the privilege
        pytest.skip("this system can't make a symbolic link")

    assert_as_git_says(Git(link))


@pytest.mark.usefixtures("outside_any_repository")
def test_a_directory_that_isnt_a_repository_raises_gits_error(tmp_path: Path) -> None:
    with pytest.raises(NotARepositoryError):
        rev_parse(Git(tmp_path), git_dir=True)
    with pytest.raises(NotARepositoryError):
        rev_parse(Git(tmp_path), git_common_dir=True)


@pytest.mark.parametrize("first", [own_dir, common_dir])
def test_one_process_answers_both_once(
    repo: Git, git_calls: list[GitCall], first: Callable[[ReadOnlyGit], Path]
) -> None:
    git = Git(repo.directory, cache=GitCache(), backend=Backend.GIT)
    first(git)
    rev_parse(git, git_dir=True)
    rev_parse(git, git_common_dir=True)

    assert len(git_calls) == 1


def head_path(git: Git) -> list[Path]:
    """Where git keeps HEAD (rev_parse's git_path), as a parametrized test's first question."""
    return rev_parse(git, git_path=["HEAD"])


@pytest.mark.parametrize("first", [Git.prefix, head_path])
def test_the_rev_parse_of_where_things_are_tells_both(
    repo: Git, git_calls: list[GitCall], first: Callable[[Git], object]
) -> None:
    git = Git(repo.directory, cache=GitCache())
    first(git)
    started = len(git_calls)

    assert (
        rev_parse(git, git_dir=True)
        == rev_parse(git, git_common_dir=True)
        == Path(git.directory) / ".git"
    )
    assert len(git_calls) == started


def test_git_dir_tells_where_things_are_in_the_same_process(
    repo: Git, git_calls: list[GitCall]
) -> None:
    git = Git(repo.directory, cache=GitCache())
    rev_parse(git, git_dir=True)

    assert (git.prefix(), git.cdup(), git.object_id_length()) == ("", "", 40)
    assert rev_parse(git, git_path=["HEAD"]) == [Path(git.directory) / ".git" / "HEAD"]
    assert len(git_calls) == 2  # and the path, which git_dir doesn't ask


@pytest.mark.skipif(sys.platform == "win32", reason="Windows' file names can't hold a newline")
@pytest.mark.parametrize("first", [own_dir, common_dir])
def test_a_git_directory_whose_path_holds_a_newline(
    repo: Git, tmp_path: Path, first: Callable[[ReadOnlyGit], Path]
) -> None:
    checkout = Git(tmp_path / "checkout")
    separate = tmp_path / "g\ntrue"
    init(repo, checkout.directory, separate_git_dir=str(separate))

    first(checkout)
    assert (rev_parse(checkout, git_dir=True), rev_parse(checkout, git_common_dir=True)) == (
        separate,
        separate,
    )
    assert (checkout.prefix(), checkout.cdup()) == ("", "")


def test_a_client_asks_again_once_it_points_elsewhere(
    repo: Git, tmp_path: Path, git_calls: list[GitCall]
) -> None:
    worktree_add(repo, str(tmp_path / "linked"), "HEAD")
    git = Git(repo.directory, cache=GitCache(), backend=Backend.GIT)
    main = rev_parse(git, git_dir=True)
    git_calls.clear()
    git.directory = str(tmp_path / "linked")

    assert rev_parse(git, git_dir=True) != main
    assert len(git_calls) == 1


def test_a_read_only_copy_shares_the_answers(repo: Git, git_calls: list[GitCall]) -> None:
    git = Git(repo.directory, cache=GitCache(), backend=Backend.GIT)
    common = rev_parse(git, git_common_dir=True)

    assert rev_parse(git.read_only(), git_common_dir=True) == common
    assert len(git_calls) == 1
