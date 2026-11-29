"""snapshot_tree (the working tree as a tree, made in a temporary index), add, and
TemporaryIndex, against real git."""

import os
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import IO

import pytest
from conftest import rev

from git_client import (
    CatFile,
    Changed,
    ConfigSet,
    ConflictError,
    EnvValue,
    Git,
    GitError,
    IndexEntry,
    NotARepositoryError,
    Status,
    TemporaryIndex,
    Timeout,
    Untracked,
    add,
    clone,
    commit,
    decode,
    hash_object,
    init,
    ls_tree,
    merge,
    read_tree,
    rev_parse,
    snapshot_tree,
    stash_create,
    status,
    switch,
    update_index,
    worktree_add,
    write_tree,
)
from git_client.client import CLIENT_TIMEOUT, Arg
from git_client.testing import FakeGit, GitCall


def _write(git: Git, path: str, text: str | bytes) -> None:
    target = Path(git.directory) / path
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, str):
        text = text.encode()
    target.write_bytes(text)


def _files(git: Git, tree: str) -> dict[str, str]:
    """Each file of `tree`, by path, with its content."""
    with CatFile(git) as cat_file:
        return {
            entry.path: decode(cat_file.read(entry.id, "blob")[1]).strip()
            for entry in ls_tree(git, tree, recursive=True)
            if entry.type == "blob"
        }


def _state(git: Git) -> tuple[bytes, Status]:
    """The real index and what `git status` says: what a snapshot mustn't change."""
    return (rev_parse(git, git_dir=True) / "index").read_bytes(), status(git)


def test_a_snapshot_is_what_git_stash_makes(repo: Git) -> None:
    _write(repo, "b", "b\n")
    _write(repo, "gone", "gone\n")
    add(repo, ["b", "gone"])
    commit(repo, "more", quiet=True)
    _write(repo, "a", "changed\n")  # unstaged
    _write(repo, "b", "staged\n")
    add(repo, ["b"])
    _write(repo, "b", "staged, then edited\n")
    (Path(repo.directory) / "gone").unlink()
    _write(repo, "new", "staged new\n")
    add(repo, ["new"])
    _write(repo, "untracked", "untracked\n")

    tree = snapshot_tree(repo)

    stash = stash_create(repo)
    assert tree == rev(repo, f"{stash}^{{tree}}")
    assert _files(repo, tree) == {"a": "changed", "b": "staged, then edited", "new": "staged new"}


def test_untracked_files_only_on_request_but_not_ignored_ones(repo: Git) -> None:
    _write(repo, ".gitignore", "ignored\n")
    add(repo, [".gitignore"])
    commit(repo, "ignore", quiet=True)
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
    assert _files(repo, write_tree(repo)) == {"a": "a"}  # the index still has the old a


def test_nothing_changed_is_heads_tree(repo: Git) -> None:
    assert snapshot_tree(repo) == rev(repo, "HEAD^{tree}")


@pytest.mark.skipif(
    sys.platform == "win32", reason="Windows files have no executable bit for git to see"
)
def test_a_mode_change(repo: Git) -> None:
    (Path(repo.directory) / "a").chmod(0o755)
    modes = {e.path: e.mode for e in ls_tree(repo, snapshot_tree(repo), recursive=True)}
    assert modes == {"a": "100755"}


def test_a_file_deleted_from_the_disk_is_gone(repo: Git) -> None:
    _write(repo, "b", "b\n")
    add(repo, ["b"])
    (Path(repo.directory) / "a").unlink()

    assert _files(repo, snapshot_tree(repo)) == {"b": "b"}


def test_a_file_changed_in_the_index_files_last_tick_is_read_again(repo: Git) -> None:
    # git takes a file whose size and mtime are as its index entry says as unchanged, but
    # where that mtime isn't older than the index file's (racily clean), it reads it again.
    # The snapshot's index must keep the real index's mtime for that: a newer one would
    # take this changed file as the old one. Not ctime, which a rewrite changes.
    repo.write_configs(ConfigSet("core.trustctime", "false"))
    a = Path(repo.directory) / "a"
    then = a.stat().st_mtime_ns - 10**9
    os.utime(a, ns=(then, then))
    add(repo, ["a"])  # its entry has `then`
    [index] = rev_parse(repo, git_path=["index"])
    os.utime(index, ns=(then, then))  # as if the index were written in that same tick
    a.write_bytes(b"b\n")  # the same size
    os.utime(a, ns=(then, then))

    assert _files(repo, snapshot_tree(repo)) == {"a": "b"}


def test_an_unmerged_path_takes_the_worktrees_file(repo: Git) -> None:
    switch(repo, create="other", quiet=True)
    _write(repo, "a", "other\n")
    commit(repo, "other", all=True, quiet=True)
    switch(repo, "main", quiet=True)
    _write(repo, "a", "main\n")
    commit(repo, "main", all=True, quiet=True)
    with pytest.raises(ConflictError):
        merge(repo, "other")
    _write(repo, "a", "resolved\n")

    assert _files(repo, snapshot_tree(repo)) == {"a": "resolved"}


def test_a_repository_with_no_commits_or_index(tmp_path: Path) -> None:
    git = Git(tmp_path)
    init(git, ".")
    _write(git, "u", "u\n")

    assert _files(git, snapshot_tree(git)) == {}
    assert _files(git, snapshot_tree(git, include_untracked=True)) == {"u": "u"}


@pytest.mark.skipif(
    sys.platform in ("win32", "darwin"),
    reason="Windows names are Unicode, and macOS refuses a name that isn't UTF-8",
)
def test_a_name_that_is_not_utf8(repo: Git) -> None:
    with open(os.path.join(os.fsencode(repo.directory), b"caf\xe9"), "wb") as file:
        file.write(b"x\n")
    assert len(_files(repo, snapshot_tree(repo, include_untracked=True))) == 2


def test_a_linked_worktree_and_a_subdirectory(repo: Git, tmp_path: Path) -> None:
    worktree_add(repo, tmp_path / "linked", "HEAD", detach=True)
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


def test_outside_any_repository_raises_not_a_repository(outside_any_repository: Path) -> None:
    with pytest.raises(NotARepositoryError):
        snapshot_tree(Git(outside_any_repository))


def test_a_bare_repository_raises_a_git_error(repo: Git, tmp_path: Path) -> None:
    clone(repo, repo.directory, str(tmp_path / "bare.git"), bare=True)

    with pytest.raises(GitError, match="must be run in a work tree") as raised:
        snapshot_tree(Git(tmp_path / "bare.git"))
    assert type(raised.value) is GitError


class TimeoutsGit(Git):
    """A Git that keeps each process's timeout."""

    def __init__(self, directory: str) -> None:
        super().__init__(directory)
        self.timeouts: list[Timeout] = []

    def _process(
        self,
        *args: Arg,
        capture_output: bool = False,
        input: bytes | None = None,
        stdout: int | IO[bytes] | IO[str] | None = None,
        env: Mapping[str, EnvValue] | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> subprocess.CompletedProcess[bytes]:
        self.timeouts.append(timeout)
        return super()._process(
            *args, capture_output=capture_output, input=input, stdout=stdout, env=env,
            timeout=timeout,
        )  # fmt: skip


def test_each_process_gets_the_timeout(repo: Git) -> None:
    git = TimeoutsGit(repo.directory)
    _write(git, "a", "changed\n")

    snapshot_tree(git, timeout=7)

    assert git.timeouts == [7, 7, 7]


def test_fake_git_responds_to_the_three_commands() -> None:
    git = FakeGit()
    git.respond(
        ["rev-parse", "--path-format=absolute", "--git-path", "index"], stdout="/nowhere/index\n"
    )
    git.respond(["add"], stdout="")
    git.respond(["write-tree"], stdout="1" * 40 + "\n")
    assert snapshot_tree(git) == "1" * 40
    assert [command[0] for command in git.commands] == ["rev-parse", "add", "write-tree"]


# add


def _entries(git: Git) -> set[tuple[str, str, str]]:
    """Each path git status lists: (path, index, worktree), "?" for an untracked one."""
    found: set[tuple[str, str, str]] = set()
    for entry in status(git, untracked="all").entries:
        if isinstance(entry, Changed):
            found.add((entry.path, entry.index, entry.worktree))
        elif isinstance(entry, Untracked):
            found.add((entry.path, "?", "?"))
    return found


def test_add_stages_each_path(repo: Git) -> None:
    _write(repo, "a", "changed\n")
    _write(repo, "new", "new\n")
    _write(repo, "left", "left\n")

    add(repo, ["a", "new"])

    assert _entries(repo) == {("a", "M", "."), ("new", "A", "."), ("left", "?", "?")}


def test_add_update_stages_every_tracked_change_but_no_new_file(repo: Git) -> None:
    _write(repo, "b", "b\n")
    add(repo, ["b"])
    commit(repo, "b", quiet=True)
    _write(repo, "a", "changed\n")
    (Path(repo.directory) / "b").unlink()
    _write(repo, "new", "new\n")

    add(repo, update=True)

    assert _entries(repo) == {("a", "M", "."), ("b", "D", "."), ("new", "?", "?")}


def test_add_update_of_paths_stages_only_theirs(repo: Git) -> None:
    _write(repo, "b", "b\n")
    add(repo, ["b"])
    commit(repo, "b", quiet=True)
    _write(repo, "a", "changed\n")
    _write(repo, "b", "changed\n")

    add(repo, ["b"], update=True)

    assert _entries(repo) == {("a", ".", "M"), ("b", "M", ".")}


def test_add_all_of_paths_stages_only_theirs_new_files_too(repo: Git) -> None:
    _write(repo, "a", "changed\n")
    _write(repo, "dir/new", "new\n")
    _write(repo, "other", "other\n")

    add(repo, ["dir"], all=True)

    assert _entries(repo) == {("a", ".", "M"), ("dir/new", "A", "."), ("other", "?", "?")}


def test_add_all_stages_new_files_too_but_not_ignored_ones(repo: Git) -> None:
    _write(repo, ".gitignore", "ignored\n")
    _write(repo, "new", "new\n")
    _write(repo, "ignored", "i\n")

    add(repo, all=True)

    assert _entries(repo) == {(".gitignore", "A", "."), ("new", "A", ".")}


def test_intent_to_add_makes_an_untracked_file_a_new_one(repo: Git) -> None:
    _write(repo, "new", "new\n")
    _write(repo, "dir/other", "other\n")

    add(repo, ["new", "dir/other"], intent_to_add=True)

    # Known to git, with nothing of its content staged.
    assert _entries(repo) == {("new", ".", "A"), ("dir/other", ".", "A")}


def test_add_takes_paths_literally_from_the_top(repo: Git) -> None:
    _write(repo, "a1.txt", "1\n")
    _write(repo, "a[1].txt", "bracket\n")
    _write(repo, "dir/x", "x\n")

    add(Git(Path(repo.directory) / "dir"), ["a[1].txt"], intent_to_add=True)

    assert _entries(repo) == {("a[1].txt", ".", "A"), ("a1.txt", "?", "?"), ("dir/x", "?", "?")}


def test_add_is_one_process_for_many_paths_and_none_for_none(
    repo: Git, git_calls: list[GitCall]
) -> None:
    for name in "xyz":
        _write(repo, name, name)
    git_calls.clear()

    add(repo, [])
    add(repo, [], intent_to_add=True)
    assert git_calls == []
    add(repo, ["x", "y", "z"])
    assert len(git_calls) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="Windows takes no newline in a file's name")
def test_add_takes_a_name_with_a_newline(repo: Git) -> None:
    _write(repo, "new\nline", "x\n")
    add(repo, ["new\nline"])
    assert ("new\nline", "A", ".") in _entries(repo)


def test_add_of_a_missing_path_raises(repo: Git) -> None:
    with pytest.raises(GitError, match="did not match any files"):
        add(repo, ["missing"])


@pytest.mark.parametrize(
    ("update", "all", "intent_to_add"),
    [(True, True, False), (True, False, True), (False, True, True)],
)
def test_add_takes_one_of_update_all_and_intent_to_add(
    repo: Git, update: bool, all: bool, intent_to_add: bool
) -> None:
    with pytest.raises(ValueError, match="one of"):
        add(repo, ["a"], update=update, all=all, intent_to_add=intent_to_add)


@pytest.mark.parametrize("path", ["", "a\0b"])
def test_add_refuses_a_path_git_cant_take(repo: Git, path: str) -> None:
    with pytest.raises(ValueError, match="empty or holds a NUL"):
        add(repo, [path])


# TemporaryIndex


def test_a_temporary_index_leaves_the_real_one_alone(repo: Git) -> None:
    head_tree = write_tree(repo)
    [blob] = hash_object(repo, [b"b\n"], write=True)
    _write(repo, "c", "c\n")

    with TemporaryIndex(repo) as index:
        index.read_tree("HEAD")
        index.update_index([IndexEntry("100644", blob, "b")])
        index.add(["c"])
        tree = index.write_tree()

    assert _files(repo, tree) == {"a": "a", "b": "b", "c": "c"}
    assert write_tree(repo) == head_tree
    assert status(repo).entries == (Untracked("c"),)


def test_the_functions_take_a_temporary_index(repo: Git) -> None:
    [blob] = hash_object(repo, [b"b\n"], write=True)

    with TemporaryIndex(repo) as index:
        read_tree(repo, None, index=index)  # --empty
        update_index(repo, [IndexEntry("100644", blob, "b")], index=index)
        _write(repo, "c", "c\n")
        add(repo, ["c"], index=index)

        assert _files(repo, write_tree(repo, index=index)) == {"b": "b", "c": "c"}
    assert status(repo).entries == (Untracked("c"),)


def test_a_temporary_index_is_removed_after_its_block(
    repo: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))

    with TemporaryIndex(repo) as index:
        index.read_tree("HEAD")
        assert index.path.is_file()

    assert list((tmp_path / "tmp").iterdir()) == []


def test_a_temporary_index_is_removed_when_its_block_raises(
    repo: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))

    with pytest.raises(GitError), TemporaryIndex(repo) as index:
        index.read_tree("HEAD")
        index.read_tree("missing")

    assert list((tmp_path / "tmp").iterdir()) == []


def test_a_given_path_is_from_the_clients_directory_and_kept(repo: Git) -> None:
    index = TemporaryIndex(repo, "../kept-index")  # usable without a block

    index.read_tree("HEAD")
    with index:
        pass
    with index:  # and in any number of blocks
        index.read_tree("HEAD")

    assert index.path.is_absolute()
    assert index.path.samefile(Path(repo.directory).parent / "kept-index")


def test_a_temporary_index_has_no_path_outside_its_block(repo: Git) -> None:
    index = TemporaryIndex(repo)
    with pytest.raises(ValueError, match="with block"):
        index.write_tree()
    with index, pytest.raises(ValueError, match="once"):
        index.__enter__()
    with pytest.raises(ValueError, match="with block"):
        index.write_tree()
