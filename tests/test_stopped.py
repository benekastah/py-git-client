"""StoppedRebase, StoppedCherryPick, StoppedRevert, StoppedMerge and StoppedAm, against real
git: each goes on with, aborts or skips its operation once git stops it."""

import io
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import IO

import pytest
from conftest import rev

from git_client import (
    CLIENT_TIMEOUT,
    Arg,
    CommandOutput,
    ConflictError,
    CreateBranch,
    EnvValue,
    Git,
    GitError,
    Revisions,
    StoppedAm,
    StoppedCherryPick,
    StoppedMerge,
    StoppedRebase,
    StoppedRevert,
    Timeout,
    add,
    am,
    cherry_pick,
    commit,
    format_patch,
    merge,
    operations_in_progress,
    rebase,
    rev_list,
    revert,
    switch,
)
from git_client.testing import FakeGit

RepoFrom = Callable[[str, Callable[[Git], None]], Git]


def _conflicting(git: Git) -> None:
    """b changes a to "b", and main to "m", so b conflicts with main; c (on main) adds c."""
    root = Path(git.directory)
    switch(git, create=CreateBranch("b", "main"), quiet=True)
    (root / "a").write_bytes(b"b\n")
    commit(git, "b", all=True, quiet=True)
    switch(git, create=CreateBranch("c", "main"), quiet=True)
    (root / "c").write_bytes(b"c\n")
    add(git, ["c"])
    commit(git, "c", quiet=True)
    switch(git, "main", quiet=True)
    (root / "a").write_bytes(b"m\n")
    commit(git, "m", all=True, quiet=True)


@pytest.fixture
def repo(repo_from: RepoFrom) -> Git:
    return repo_from("conflicting", _conflicting)


def _subjects(git: Git) -> list[str]:
    return [found.subject for found in rev_list(git, Revisions("HEAD"))]


def _resolve(git: Git) -> None:
    (Path(git.directory) / "a").write_bytes(b"resolved\n")
    add(git, ["a"])


def test_a_stopped_rebase_goes_on_once_resolved(repo: Git) -> None:
    with pytest.raises(ConflictError):
        rebase(repo, "main", "b")
    _resolve(repo)

    StoppedRebase(repo).continue_()

    assert operations_in_progress(repo) == frozenset()
    assert _subjects(repo) == ["b", "m", "first"]


def test_a_stopped_rebase_is_aborted(repo: Git) -> None:
    before = rev(repo, "b")
    with pytest.raises(ConflictError):
        rebase(repo, "main", "b")

    StoppedRebase(repo).abort()

    assert operations_in_progress(repo) == frozenset()
    assert rev(repo, "b") == before


def test_a_stopped_rebase_skips_the_commit_it_stopped_at(repo: Git) -> None:
    with pytest.raises(ConflictError):
        rebase(repo, "main", "b")

    StoppedRebase(repo).skip()

    assert operations_in_progress(repo) == frozenset()
    assert rev(repo, "b") == rev(repo, "main")


def test_a_stopped_cherry_pick_skips_and_goes_on(repo: Git) -> None:
    with pytest.raises(ConflictError):
        cherry_pick(repo, "b", "c")

    StoppedCherryPick(repo).skip()

    assert _subjects(repo) == ["c", "m", "first"]


def test_a_stopped_revert_goes_on_once_resolved(repo: Git) -> None:
    with pytest.raises(ConflictError):
        revert(repo, "b")
    _resolve(repo)

    StoppedRevert(repo).continue_()

    assert _subjects(repo) == ['Revert "b"', "m", "first"]


def test_a_stopped_merge_goes_on_once_resolved(repo: Git) -> None:
    with pytest.raises(ConflictError):
        merge(repo, "b")
    _resolve(repo)

    StoppedMerge(repo).continue_()

    [merged] = rev_list(repo, Revisions("HEAD"), max_count=1)
    assert merged.parents == (rev(repo, "HEAD~1"), rev(repo, "b"))


def test_a_stopped_am_is_aborted(repo: Git) -> None:
    before = rev(repo, "HEAD")
    with pytest.raises(GitError):
        am(repo, format_patch(repo, Revisions("b", exclude="main")))

    StoppedAm(repo).abort()

    assert operations_in_progress(repo) == frozenset()
    assert rev(repo, "HEAD") == before


def test_with_nothing_stopped_it_raises(repo: Git) -> None:
    with pytest.raises(GitError):
        StoppedRebase(repo).continue_()


class _Recording(FakeGit):
    """A FakeGit that records the timeout and stdout each command was given."""

    def __init__(self) -> None:
        super().__init__()
        self.given: list[tuple[Timeout, object]] = []

    def process(
        self,
        *args: Arg,
        capture_output: bool = False,
        input: bytes | None = None,
        stdout: int | IO[bytes] | IO[str] | None = None,
        env: Mapping[str, EnvValue] | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> subprocess.CompletedProcess[bytes]:
        self.given.append((timeout, stdout))
        return super().process(
            *args, capture_output=capture_output, input=input, stdout=stdout, env=env,
            timeout=timeout,
        )  # fmt: skip


_METHODS = {"continue": "continue_"}


@pytest.mark.parametrize(
    ("stopped", "operation", "action"),
    [
        (StoppedRebase, "rebase", "continue"),
        (StoppedRebase, "rebase", "abort"),
        (StoppedRebase, "rebase", "skip"),
        (StoppedCherryPick, "cherry-pick", "skip"),
        (StoppedRevert, "revert", "continue"),
        (StoppedRevert, "revert", "skip"),
        (StoppedMerge, "merge", "continue"),
        (StoppedMerge, "merge", "abort"),
        (StoppedAm, "am", "skip"),
    ],
)
def test_each_method_is_its_operations_action_with_the_options_given(
    stopped: Callable[[Git], object], operation: str, action: str
) -> None:
    git = _Recording()
    git.respond([operation])
    out = io.BytesIO()
    method: Callable[..., CommandOutput] = getattr(stopped(git), _METHODS.get(action, action))

    method(inherit_output=True, stdout=out, timeout=7)

    assert git.commands == [[operation, f"--{action}"]]
    assert git.given == [(7, out)]


@pytest.mark.parametrize("stopped", [StoppedMerge, StoppedRevert])
def test_continue_passes_edit_on(repo: Git, stopped: Callable[[Git], StoppedMerge]) -> None:
    with pytest.raises(ValueError, match="inherit_output"):
        stopped(repo).continue_(edit=True)
