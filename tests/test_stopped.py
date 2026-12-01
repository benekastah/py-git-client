"""StoppedRebase, StoppedCherryPick, StoppedRevert, StoppedMerge and StoppedAm, against real
git: each goes on with, aborts or skips its operation once git stops it."""

import io
import os
import subprocess
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

import pytest
from conftest import rev

from git_client import (
    CLIENT_TIMEOUT,
    Arg,
    Bisect,
    ConflictError,
    CreateBranch,
    EnvValue,
    Git,
    GitError,
    Head,
    MergeKind,
    MergeResult,
    RebaseResult,
    Revisions,
    Signature,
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
    in_progress,
    merge,
    merge_in_progress,
    rebase,
    rebase_in_progress,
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

    assert StoppedRebase(repo).continue_() == RebaseResult(rev(repo, "b"))

    assert in_progress(repo) == frozenset()
    assert _subjects(repo) == ["b", "m", "first"]


def test_a_stopped_rebase_is_aborted(repo: Git) -> None:
    before = rev(repo, "b")
    with pytest.raises(ConflictError):
        rebase(repo, "main", "b")

    assert StoppedRebase(repo).abort() is None

    assert in_progress(repo) == frozenset()
    assert rev(repo, "b") == before


def test_a_stopped_rebase_skips_the_commit_it_stopped_at(repo: Git) -> None:
    with pytest.raises(ConflictError):
        rebase(repo, "main", "b")

    assert StoppedRebase(repo).skip() == RebaseResult(rev(repo, "main"))

    assert in_progress(repo) == frozenset()
    assert rev(repo, "b") == rev(repo, "main")


@pytest.mark.parametrize("apply", [False, True], ids=["merge backend", "apply backend"])
def test_a_stopped_rebase_names_the_branch_it_rebases(repo: Git, apply: bool) -> None:
    with pytest.raises(ConflictError):
        rebase(repo, "main", "b", apply=apply)

    assert StoppedRebase(repo.read_only()).branch() == "b"


def test_a_stopped_rebase_of_a_detached_head_names_no_branch(repo: Git) -> None:
    switch(repo, "b", detach=True, quiet=True)
    with pytest.raises(ConflictError):
        rebase(repo, "main", Head())

    assert StoppedRebase(repo).branch() is None


def test_a_rebase_branch_where_none_is_in_progress_raises(repo: Git) -> None:
    with pytest.raises(GitError, match="no rebase in progress"):
        StoppedRebase(repo).branch()
    switch(repo, "b", detach=True, quiet=True)
    with pytest.raises(GitError, match="no rebase in progress"):
        StoppedRebase(repo).branch()


def test_a_stopped_cherry_pick_skips_and_goes_on(repo: Git) -> None:
    with pytest.raises(ConflictError):
        cherry_pick(repo, "b", "c")

    assert StoppedCherryPick(repo).skip() == [rev(repo, "HEAD")]

    assert _subjects(repo) == ["c", "m", "first"]


def test_a_stopped_revert_goes_on_once_resolved(repo: Git) -> None:
    with pytest.raises(ConflictError):
        revert(repo, "b")
    _resolve(repo)

    assert StoppedRevert(repo).continue_() == [rev(repo, "HEAD")]

    assert _subjects(repo) == ['Revert "b"', "m", "first"]


def test_a_stopped_merge_goes_on_once_resolved(repo: Git) -> None:
    with pytest.raises(ConflictError):
        merge(repo, "b")
    _resolve(repo)

    assert StoppedMerge(repo).continue_() == MergeResult(rev(repo, "HEAD"), MergeKind.MERGE)

    [merged] = rev_list(repo, Revisions("HEAD"), max_count=1)
    assert merged.parents == (rev(repo, "HEAD~1"), rev(repo, "b"))


def test_a_stopped_am_is_aborted(repo: Git) -> None:
    before = rev(repo, "HEAD")
    with pytest.raises(GitError):
        am(repo, format_patch(repo, Revisions("b", exclude="main")))

    StoppedAm(repo).abort()

    assert in_progress(repo) == frozenset()
    assert rev(repo, "HEAD") == before


def test_the_stopped_merge_a_git_reads_goes_on(repo: Git) -> None:
    with pytest.raises(ConflictError):
        merge(repo, "b")
    _resolve(repo)

    stopped = merge_in_progress(repo)

    assert stopped == StoppedMerge(repo)
    assert stopped is not None
    assert stopped.continue_() == MergeResult(rev(repo, "HEAD"), MergeKind.MERGE)
    assert merge_in_progress(repo) is None


def test_with_nothing_stopped_it_raises(repo: Git) -> None:
    with pytest.raises(GitError):
        StoppedRebase(repo).continue_()


class _Recording(FakeGit):
    """A FakeGit that records the timeout and stdout each command was given, and answers what
    a write reads (no branches, and HEAD the same before and after)."""

    def __init__(self) -> None:
        super().__init__()
        self.given: list[tuple[list[str], Timeout, object]] = []
        self.respond(["for-each-ref"])
        self.respond(["cat-file", "--batch-check"], f"{'0' * 40} missing\n{'1' * 40} commit 1\n")

    def _process(
        self,
        *args: Arg,
        capture_output: bool = False,
        input: bytes | None = None,
        stdout: int | IO[bytes] | IO[str] | None = None,
        env: Mapping[str, EnvValue] | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> subprocess.CompletedProcess[bytes]:
        self.given.append(([os.fsdecode(arg) for arg in args], timeout, stdout))
        return super()._process(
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
    method: Callable[..., object] = getattr(stopped(git), _METHODS.get(action, action))

    method(inherit_output=True, stdout=out, timeout=7)

    assert [given for given in git.given if given[0][0] == operation] == [
        ([operation, f"--{action}"], 7, out)
    ]


@pytest.mark.parametrize("stopped", [StoppedMerge, StoppedRevert])
def test_continue_passes_edit_on(repo: Git, stopped: Callable[[Git], StoppedMerge[Git]]) -> None:
    with pytest.raises(ValueError, match="inherit_output"):
        stopped(repo).continue_(edit=True)


AUTHOR = Signature("Ann Author", "ann@example.com", datetime(2021, 3, 4, 5, 6, 7, tzinfo=UTC))
COMMITTER = Signature("Cam Committer", "cam@example.com", datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC))


def test_a_stopped_merge_goes_on_as_the_author_and_committer_given(repo: Git) -> None:
    with pytest.raises(ConflictError):
        merge(repo, "b")
    _resolve(repo)

    StoppedMerge(repo).continue_(author=AUTHOR, committer=COMMITTER)

    [merged] = rev_list(repo, Revisions("HEAD"), max_count=1)
    assert (merged.author, merged.committer) == (AUTHOR, COMMITTER)


def test_a_stopped_rebase_goes_on_as_the_committer_given(repo: Git) -> None:
    [b] = rev_list(repo, Revisions("b"), max_count=1)
    with pytest.raises(ConflictError):
        rebase(repo, "main", "b")
    _resolve(repo)

    StoppedRebase(repo).continue_(committer=COMMITTER)

    [rebased] = rev_list(repo, Revisions("HEAD"), max_count=1)
    assert (rebased.author, rebased.committer) == (b.author, COMMITTER)


@pytest.mark.parametrize(
    ("stopped", "operation", "action", "author"),
    [
        (StoppedRebase, "rebase", "continue", False),
        (StoppedRebase, "rebase", "skip", False),
        (StoppedCherryPick, "cherry-pick", "continue", False),
        (StoppedCherryPick, "cherry-pick", "skip", False),
        (StoppedRevert, "revert", "continue", True),
        (StoppedRevert, "revert", "skip", True),
        (StoppedMerge, "merge", "continue", True),
        (StoppedAm, "am", "continue", False),
        (StoppedAm, "am", "skip", False),
    ],
)
def test_each_method_that_commits_passes_who_on(
    stopped: Callable[[Git], object], operation: str, action: str, author: bool
) -> None:
    git = _Recording()
    git.respond([operation])
    method: Callable[..., object] = getattr(stopped(git), _METHODS.get(action, action))

    method(committer=COMMITTER, **({"author": AUTHOR} if author else {}))

    [env] = [call.env for call in git.calls if call.args[0] == operation]
    assert env["GIT_COMMITTER_NAME"] == COMMITTER.name
    assert env.get("GIT_AUTHOR_NAME") == (AUTHOR.name if author else None)


class _MyGit(Git):
    """A tool's own Git subclass."""


def test_an_object_holding_a_git_subclass_writes(repo: Git) -> None:
    mine = _MyGit(repo.directory)
    before = rev(repo, "b")
    with pytest.raises(ConflictError):
        rebase(mine, "main", "b")

    stopped = rebase_in_progress(mine)  # a StoppedRebase[_MyGit], which writes: no ignore
    assert stopped is not None
    stopped.abort()

    assert rev(repo, "b") == before


def test_a_fake_gits_bisect_writes() -> None:
    git = FakeGit()
    git.respond(["bisect", "good"])

    Bisect(git).good("a")  # a Bisect[FakeGit], which writes: no ignore

    assert git.commands == [["bisect", "good", "a"]]
