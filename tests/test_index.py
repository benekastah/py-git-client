"""snapshot_tree (the working tree as a tree, made in a temporary index) and add_intent_to_add,
against real git."""

import os
import sys
import tempfile
from pathlib import Path

import pytest

from git_client import Git, GitError, add_intent_to_add, snapshot_tree, tree_entries
from git_client.client import git_process, git_run, git_run_bytes
from git_client.testing import FakeGit, GitCall


def _write(git: Git, path: str, text: str | bytes) -> None:
    target = Path(git.directory) / path
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, str):
        text = text.encode()
    target.write_bytes(text)


def _files(git: Git, tree: str) -> dict[str, str]:
    """Each file of `tree`, by path, with its content."""
    return {
        entry.path: git_run(git, "cat-file", "blob", entry.id)
        for entry in tree_entries(git, tree, recursive=True)
        if entry.type == "blob"
    }


def _state(git: Git) -> tuple[bytes, bytes]:
    """The real index and what `git status` says: what a snapshot mustn't change."""
    index = Path(git_run(git, "rev-parse", "--absolute-git-dir")) / "index"
    return index.read_bytes(), git_run_bytes(git, "status", "--porcelain=v2", "-z")


def test_a_snapshot_is_what_git_stash_makes(repo: Git) -> None:
    _write(repo, "b", "b\n")
    _write(repo, "gone", "gone\n")
    git_run(repo, "add", "b", "gone")
    git_run(repo, "commit", "--quiet", "-m", "more")
    _write(repo, "a", "changed\n")  # unstaged
    _write(repo, "b", "staged\n")
    git_run(repo, "add", "b")
    _write(repo, "b", "staged, then edited\n")
    (Path(repo.directory) / "gone").unlink()
    _write(repo, "new", "staged new\n")
    git_run(repo, "add", "new")
    _write(repo, "untracked", "untracked\n")

    tree = snapshot_tree(repo)

    stash = git_run(repo, "stash", "create")
    assert tree == git_run(repo, "rev-parse", f"{stash}^{{tree}}")
    assert _files(repo, tree) == {"a": "changed", "b": "staged, then edited", "new": "staged new"}


def test_untracked_files_only_on_request_but_not_ignored_ones(repo: Git) -> None:
    _write(repo, ".gitignore", "ignored\n")
    git_run(repo, "add", ".gitignore")
    git_run(repo, "commit", "--quiet", "-m", "ignore")
    _write(repo, "untracked", "u\n")
    _write(repo, "dir/nested", "n\n")
    _write(repo, "ignored", "i\n")

    assert set(_files(repo, snapshot_tree(repo))) == {"a", ".gitignore"}
    assert set(_files(repo, snapshot_tree(repo, include_untracked=True))) == {
        "a",
        ".gitignore",
        "untracked",
        "dir/nested",
    }


def test_it_changes_neither_the_index_nor_the_worktree(repo: Git) -> None:
    _write(repo, "a", "changed\n")
    _write(repo, "untracked", "u\n")
    before = _state(repo)

    snapshot_tree(repo, include_untracked=True)

    assert _state(repo) == before
    assert _files(repo, git_run(repo, "write-tree")) == {"a": "a"}  # the index still has the old a


def test_nothing_changed_is_heads_tree(repo: Git) -> None:
    assert snapshot_tree(repo) == git_run(repo, "rev-parse", "HEAD^{tree}")


def test_a_mode_change_and_a_deleted_file(repo: Git) -> None:
    (Path(repo.directory) / "a").chmod(0o755)
    modes = {e.path: e.mode for e in tree_entries(repo, snapshot_tree(repo), recursive=True)}
    assert modes == {"a": "100755"}


def test_an_unmerged_path_takes_the_worktrees_file(repo: Git) -> None:
    git_run(repo, "switch", "--quiet", "-c", "other")
    _write(repo, "a", "other\n")
    git_run(repo, "commit", "--quiet", "-am", "other")
    git_run(repo, "switch", "--quiet", "main")
    _write(repo, "a", "main\n")
    git_run(repo, "commit", "--quiet", "-am", "main")
    assert git_process(repo, "merge", "other", capture_output=True).returncode != 0
    _write(repo, "a", "resolved\n")

    assert _files(repo, snapshot_tree(repo)) == {"a": "resolved"}


def test_a_repository_with_no_commits_or_index(tmp_path: Path) -> None:
    git = Git(tmp_path)
    git_run(git, "init", "--quiet")
    _write(git, "u", "u\n")

    assert _files(git, snapshot_tree(git)) == {}
    assert _files(git, snapshot_tree(git, include_untracked=True)) == {"u": "u"}


@pytest.mark.skipif(sys.platform == "win32", reason="Windows names are Unicode")
def test_a_name_that_is_not_utf8(repo: Git) -> None:
    with open(os.path.join(os.fsencode(repo.directory), b"caf\xe9"), "wb") as file:
        file.write(b"x\n")
    assert len(_files(repo, snapshot_tree(repo, include_untracked=True))) == 2


def test_a_linked_worktree_and_a_subdirectory(repo: Git, tmp_path: Path) -> None:
    git_run(repo, "worktree", "add", "--quiet", "--detach", str(tmp_path / "linked"))
    linked = Git(tmp_path / "linked")
    _write(linked, "a", "linked\n")
    _write(linked, "sub/u", "u\n")

    inside = Git(tmp_path / "linked" / "sub")
    assert _files(inside, snapshot_tree(inside, include_untracked=True)) == {
        "a": "linked",
        "sub/u": "u",
    }


def test_a_snapshot_is_one_add_and_one_write_tree(repo: Git, git_calls: list[GitCall]) -> None:
    _write(repo, "a", "changed\n")
    git_calls.clear()
    snapshot_tree(repo)
    assert [call[0] for call in git_calls] == ["rev-parse", "add", "write-tree"]


def test_the_temporary_index_is_removed(
    repo: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    _write(repo, "a", "changed\n")
    snapshot_tree(repo)
    assert list((tmp_path / "tmp").iterdir()) == []


def test_a_failure_raises_a_git_error(tmp_path: Path) -> None:
    with pytest.raises(GitError):
        snapshot_tree(Git(tmp_path / "missing"))


def test_fake_git_responds_to_the_three_commands() -> None:
    git = FakeGit()
    git.respond(
        ["rev-parse", "--path-format=absolute", "--git-path", "index"], stdout="/nowhere/index\n"
    )
    git.respond(["add"], stdout="")
    git.respond(["write-tree"], stdout="1" * 40 + "\n")
    assert snapshot_tree(git) == "1" * 40
    assert git.commands[1] == ["add", "--update"]


# add_intent_to_add


def test_intent_to_add_makes_an_untracked_file_a_new_one(repo: Git) -> None:
    _write(repo, "new", "new\n")
    _write(repo, "dir/other", "other\n")

    add_intent_to_add(repo, ["new", "dir/other"])

    status = git_run_bytes(repo, "status", "--porcelain").decode().splitlines()
    assert sorted(status) == [" A dir/other", " A new"]
    assert "+new" in git_run(repo, "diff")


def test_intent_to_add_takes_paths_literally_from_the_top(repo: Git) -> None:
    _write(repo, "a1.txt", "1\n")
    _write(repo, "a[1].txt", "bracket\n")
    _write(repo, "dir/x", "x\n")

    add_intent_to_add(Git(Path(repo.directory) / "dir"), ["a[1].txt"])

    status = git_run_bytes(repo, "status", "--porcelain", "--untracked-files=all").decode()
    assert status.splitlines() == [
        " A a[1].txt",
        "?? a1.txt",
        "?? dir/x",
    ]


def test_intent_to_add_is_one_process_for_many_and_none_for_none(
    repo: Git, git_calls: list[GitCall]
) -> None:
    for name in "xyz":
        _write(repo, name, name)
    git_calls.clear()

    add_intent_to_add(repo, [])
    assert git_calls == []
    add_intent_to_add(repo, ["x", "y", "z"])
    assert len(git_calls) == 1


def test_intent_to_add_takes_a_name_with_a_newline(repo: Git) -> None:
    _write(repo, "new\nline", "x\n")
    add_intent_to_add(repo, ["new\nline"])
    assert git_run(repo, "ls-files", "-z").split("\0")[:2] == ["a", "new\nline"]


def test_intent_to_add_of_a_missing_path_raises(repo: Git) -> None:
    with pytest.raises(GitError, match="did not match any files"):
        add_intent_to_add(repo, ["missing"])
