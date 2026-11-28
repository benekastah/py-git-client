"""operation_heads, a function per operation's head, and no_operation_in_progress, against real
git: each operation stopped in a linked worktree of its own, of one repository built once."""

import functools
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import make_repo

from git_client import (
    Arg,
    Git,
    GitError,
    NotARepositoryError,
    OperationInProgressError,
    ReadOnlyGit,
    cherry_pick_head,
    merge_head,
    no_operation_in_progress,
    operation_heads,
    rebase,
    rebase_head,
    revert_head,
)
from git_client.testing import FakeGit, GitCall, RepoTemplates


def _stops(git: Git, *args: str) -> None:
    """Run a git that stops (exit status 1) for the user, as a conflict does."""
    assert git.process(*args, capture_output=True).returncode == 1


def _commit(git: Git, path: str, text: str, message: str) -> None:
    (Path(git.directory) / path).write_text(text, encoding="utf-8")
    git.run("add", path)
    git.run("commit", "--quiet", "-m", message)


def make_stopped(directory: Path) -> None:
    """make_repo's repository (main: a = "a"), then: b changes a to "b"; c adds c, then d; t
    changes a to "t" and merges b, resolving a to "tb"; n adds n to main; main changes a to
    "m". Each linked worktree beside it is detached (merging detached, too) and stopped:
    `merging` merging b, `picking` cherry-picking b, `reverting` reverting b (each conflicting
    on a), `rebasing` rebasing b onto main (a conflict), `editing` rebasing c onto main
    stopped to edit c's first commit, `merging-in-rebase` rebasing t onto n with its merges
    (`-r`), stopped on the merge's conflict, and `sequencer-only` cherry-picking c's two
    commits, stopped before changing anything by an untracked c in the way."""
    make_repo(directory)
    git = Git(directory / "repo")
    git.run("switch", "--quiet", "-c", "b")
    _commit(git, "a", "b\n", "b")
    git.run("switch", "--quiet", "-c", "c", "main")
    _commit(git, "c", "c\n", "c")
    _commit(git, "d", "d\n", "d")
    git.run("switch", "--quiet", "-c", "t", "main")
    _commit(git, "a", "t\n", "t")
    _stops(git, "merge", "--no-edit", "b")
    _commit(git, "a", "tb\n", "merge b")
    git.run("switch", "--quiet", "-c", "n", "main")
    _commit(git, "n", "n\n", "n")
    git.run("switch", "--quiet", "main")
    _commit(git, "a", "m\n", "m")

    def worktree(name: str, commit: str) -> Git:
        git.run("worktree", "add", "--quiet", "--detach", f"../{name}", commit)
        return Git(directory / name)

    _stops(worktree("merging", "main"), "merge", "b")
    _stops(worktree("picking", "main"), "cherry-pick", "b")
    _stops(worktree("reverting", "main"), "revert", "--no-edit", "b")
    _stops(worktree("rebasing", "b"), "rebase", "main")
    rebase(worktree("editing", "c"), "main", stop_at=[git.run("rev-parse", "c~1")])
    _stops(worktree("merging-in-rebase", "t"), "rebase", "--rebase-merges", "n")
    sequencer_only = worktree("sequencer-only", "main")
    (Path(sequencer_only.directory) / "c").write_text("untracked\n", encoding="utf-8")
    assert sequencer_only.process("cherry-pick", "c~1", "c", capture_output=True).returncode


@pytest.fixture
def stopped(repo_templates: RepoTemplates) -> Callable[[str], ReadOnlyGit]:
    """A reader of one of make_stopped's worktrees, by name ("repo" for the main one). The
    template itself, not a copy: the tests only read it."""
    directory = repo_templates.build("stopped", make_stopped)
    return lambda name: ReadOnlyGit(directory / name)


@functools.cache
def _id(directory: Path, name: str) -> str:
    return Git(directory).run("rev-parse", name)


def commit_id(git: ReadOnlyGit, name: str) -> str:
    return _id(Path(git.directory), name)


@pytest.mark.parametrize(
    ("worktree", "kind", "head_of"),
    [
        ("merging", "merge", merge_head),
        ("picking", "cherry-pick", cherry_pick_head),
        ("reverting", "revert", revert_head),
        ("rebasing", "rebase", rebase_head),
    ],
)
def test_each_stopped_operation_names_its_commit(
    stopped: Callable[[str], ReadOnlyGit],
    worktree: str,
    kind: str,
    head_of: Callable[[ReadOnlyGit], str | None],
) -> None:
    git = stopped(worktree)
    b = commit_id(git, "b")
    assert operation_heads(git) == {
        "rebase": b if kind == "rebase" else None,
        "cherry-pick": b if kind == "cherry-pick" else None,
        "revert": b if kind == "revert" else None,
        "merge": b if kind == "merge" else None,
    }
    assert head_of(git) == b
    with pytest.raises(OperationInProgressError) as raised:
        no_operation_in_progress(git)
    assert raised.value.operation == kind


def test_a_rebase_stopped_to_edit_names_the_commit_it_stopped_at(
    stopped: Callable[[str], ReadOnlyGit],
) -> None:
    git = stopped("editing")
    assert rebase_head(git) == commit_id(git, "c~1")
    assert operation_heads(git, "merge", "cherry-pick") == {"merge": None, "cherry-pick": None}


def test_a_rebase_stopped_on_a_merge_is_named_as_the_rebase(
    stopped: Callable[[str], ReadOnlyGit],
) -> None:
    git = stopped("merging-in-rebase")
    heads = operation_heads(git, "merge", "rebase")
    assert list(heads) == ["merge", "rebase"]  # ordered like the kinds asked for
    assert heads["rebase"] == commit_id(git, "t")
    assert heads["merge"] is not None  # the rebased b, which git is merging
    with pytest.raises(OperationInProgressError) as raised:
        no_operation_in_progress(git)
    assert raised.value.operation == "rebase"


def test_a_pick_of_several_stopped_before_changing_anything_is_not_seen(
    stopped: Callable[[str], ReadOnlyGit],
) -> None:
    # git leaves only its sequencer directory, no CHERRY_PICK_HEAD: the gap the README states.
    git = stopped("sequencer-only")
    assert operation_heads(git) == dict.fromkeys(["rebase", "cherry-pick", "revert", "merge"])
    no_operation_in_progress(git)


def test_an_operation_in_one_worktree_is_not_seen_in_another(
    stopped: Callable[[str], ReadOnlyGit],
) -> None:
    git = stopped("repo")
    heads = operation_heads(git)
    assert list(heads.items()) == [(k, None) for k in ("rebase", "cherry-pick", "revert", "merge")]
    assert merge_head(git) is None
    assert rebase_head(git) is None
    no_operation_in_progress(git)


def test_a_bare_repository_has_no_operation(tmp_path: Path) -> None:
    Git(tmp_path).run("init", "--quiet", "--bare", "bare.git")
    git = ReadOnlyGit(tmp_path / "bare.git")
    assert operation_heads(git, "merge") == {"merge": None}
    no_operation_in_progress(git)


def test_outside_a_repository_raises(outside_any_repository: Path) -> None:
    git = ReadOnlyGit(outside_any_repository)
    with pytest.raises(NotARepositoryError):
        operation_heads(git)
    with pytest.raises(NotARepositoryError):
        no_operation_in_progress(git)


def test_all_four_are_asked_in_one_process_through_the_client(
    stopped: Callable[[str], ReadOnlyGit], git_calls: list[GitCall]
) -> None:
    seen: list[tuple[Arg, ...]] = []

    class Recording(Git):
        def process(self, *args: Arg, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            seen.append(args)
            return super().process(*args, **kwargs)

    git = Recording(stopped("rebasing").directory)
    with pytest.raises(OperationInProgressError):
        no_operation_in_progress(git)
    assert seen == [("cat-file", "--batch-check")]
    assert git_calls == [["cat-file", "--batch-check"]]


def test_fake_git_answers_with_cat_files_lines() -> None:
    git = FakeGit()
    zeros = "0" * 40
    git.respond(
        ["cat-file", "--batch-check"],
        stdout=f"{zeros} missing\nREBASE_HEAD missing\n{'1' * 40} commit 200\n",
    )
    assert operation_heads(git, "rebase", "merge") == {"rebase": None, "merge": "1" * 40}


def test_an_unknown_kind_raises_value_error(stopped: Callable[[str], ReadOnlyGit]) -> None:
    with pytest.raises(ValueError, match="bisect"):
        operation_heads(stopped("repo"), "bisect")  # type: ignore[arg-type]


def test_the_error_names_the_operation_and_its_head(stopped: Callable[[str], ReadOnlyGit]) -> None:
    git = stopped("picking")
    with pytest.raises(OperationInProgressError) as raised:
        no_operation_in_progress(git)
    assert isinstance(raised.value, GitError)
    assert f"CHERRY_PICK_HEAD is {commit_id(git, 'b')}" in str(raised.value)
