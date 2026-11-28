"""repository_state (libgit2's), operations_in_progress (git status's) and
no_operation_in_progress, against real git: each stopped state in a linked worktree of its
own, of one repository built once, read by both."""

import os
import pickle
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import make_repo

from git_client import (
    Git,
    GitError,
    InProgress,
    NotARepositoryError,
    OperationInProgressError,
    ReadOnlyGit,
    RepositoryState,
    no_operation_in_progress,
    operations_in_progress,
    rebase,
    repository_state,
)
from git_client.client import git_process, git_run, git_run_bytes
from git_client.testing import FakeGit, GitCall, RepoTemplates

State = RepositoryState


def _commit(git: Git, path: str, text: str, message: str) -> None:
    (Path(git.directory) / path).write_text(text, encoding="utf-8")
    git_run(git, "add", path)
    git_run(git, "commit", "--quiet", "-m", message)


def _fails(git: Git, *args: str) -> None:
    """Run a git that stops for the user (a conflict, say) or refuses."""
    assert git_process(git, *args, capture_output=True).returncode != 0


def make_stopped(directory: Path) -> None:
    """make_repo's repository (main: a = "a"), then: b changes a to "b"; c adds c, then d; t
    changes a to "t" and merges b, resolving a to "tb"; n adds n to main; main changes a to
    "m". Then a linked worktree beside it (detached) for each state in STATES, by its name."""
    make_repo(directory)
    git = Git(directory / "repo")
    git_run(git, "switch", "--quiet", "-c", "b")
    _commit(git, "a", "b\n", "b")
    git_run(git, "switch", "--quiet", "-c", "c", "main")
    _commit(git, "c", "c\n", "c")
    _commit(git, "d", "d\n", "d")
    git_run(git, "switch", "--quiet", "-c", "t", "main")
    _commit(git, "a", "t\n", "t")
    _fails(git, "merge", "--no-edit", "b")
    _commit(git, "a", "tb\n", "merge b")
    git_run(git, "switch", "--quiet", "-c", "n", "main")
    _commit(git, "n", "n\n", "n")
    git_run(git, "switch", "--quiet", "main")
    _commit(git, "a", "m\n", "m")
    patch = directory / "b.patch"
    patch.write_bytes(git_run_bytes(git, "format-patch", "-1", "--stdout", "b"))

    def worktree(name: str, commit: str = "main") -> Git:
        git_run(git, "worktree", "add", "--quiet", "--detach", f"../{name}", commit)
        return Git(directory / name)

    def write(at: Git, path: str, text: str) -> None:
        (Path(at.directory) / path).write_text(text, encoding="utf-8")

    _fails(worktree("merging"), "merge", "b")
    git_run(worktree("merged"), "merge", "--quiet", "--no-commit", "--no-ff", "c")
    _fails(worktree("squashing"), "merge", "--squash", "b")
    _fails(worktree("picking"), "cherry-pick", "b")
    _fails(worktree("picking-no-commit"), "cherry-pick", "-n", "b")
    _fails(worktree("picks"), "cherry-pick", "b", "c~1")
    committed = worktree("picks-committed")
    _fails(committed, "cherry-pick", "b", "c~1")
    write(committed, "a", "resolved\n")
    git_run(committed, "commit", "--quiet", "--no-edit", "-a")
    blocked = worktree("picks-blocked")
    write(blocked, "c", "untracked\n")
    _fails(blocked, "cherry-pick", "c~1", "c")
    one_blocked = worktree("pick-blocked")
    write(one_blocked, "c", "untracked\n")
    _fails(one_blocked, "cherry-pick", "c~1")
    _fails(worktree("reverting"), "revert", "--no-edit", "b")
    _fails(worktree("reverts"), "revert", "--no-edit", "b", "c~1")
    reverts_blocked = worktree("reverts-blocked", "c")
    write(reverts_blocked, "d", "changed\n")
    _fails(reverts_blocked, "revert", "--no-edit", "c", "c~1")
    _fails(worktree("rebasing", "b"), "rebase", "main")
    _fails(worktree("rebasing-apply", "b"), "rebase", "--apply", "main")
    rebase(worktree("editing", "c"), "main", stop_at=[git_run(git, "rev-parse", "c~1")])
    splitting = worktree("splitting", "c")
    rebase(splitting, "main", stop_at=[git_run(git, "rev-parse", "c~1")])
    git_run(splitting, "reset", "--quiet", "HEAD^")
    _fails(worktree("executing", "c"), "rebase", "--exec", "exit 1", "main")
    _fails(worktree("merging-in-rebase", "t"), "rebase", "--rebase-merges", "n")
    _fails(worktree("applying"), "am", str(patch))
    git_run(worktree("bisecting"), "bisect", "start")
    bisecting_merge = worktree("bisecting-merge")
    git_run(bisecting_merge, "bisect", "start")
    _fails(bisecting_merge, "merge", "b")


# Each worktree's state, as libgit2 and as git status say it.
STATES: list[tuple[str, State, set[InProgress]]] = [
    ("repo", State.NONE, set()),
    ("merging", State.MERGE, {"merge"}),
    ("merged", State.MERGE, {"merge"}),
    ("squashing", State.NONE, set()),
    ("picking", State.CHERRYPICK, {"cherry-pick"}),
    ("picking-no-commit", State.NONE, set()),
    ("picks", State.CHERRYPICK_SEQUENCE, {"cherry-pick"}),
    ("picks-committed", State.NONE, {"cherry-pick"}),
    ("picks-blocked", State.NONE, {"cherry-pick"}),
    ("pick-blocked", State.NONE, set()),
    ("reverting", State.REVERT, {"revert"}),
    ("reverts", State.REVERT_SEQUENCE, {"revert"}),
    ("reverts-blocked", State.NONE, {"revert"}),
    ("rebasing", State.REBASE_INTERACTIVE, {"rebase"}),
    ("rebasing-apply", State.REBASE, {"rebase"}),
    ("editing", State.REBASE_INTERACTIVE, {"rebase"}),
    ("splitting", State.REBASE_INTERACTIVE, {"rebase"}),
    ("executing", State.REBASE_INTERACTIVE, {"rebase"}),
    ("merging-in-rebase", State.REBASE_INTERACTIVE, {"rebase", "merge"}),
    ("applying", State.APPLY_MAILBOX, {"am"}),
    ("bisecting", State.BISECT, {"bisect"}),
    ("bisecting-merge", State.MERGE, {"bisect", "merge"}),
]

# What git status says of the operation each state libgit2 reports is.
SAYS: dict[State, InProgress] = {
    State.MERGE: "merge",
    State.CHERRYPICK: "cherry-pick",
    State.CHERRYPICK_SEQUENCE: "cherry-pick",
    State.REVERT: "revert",
    State.REVERT_SEQUENCE: "revert",
    State.REBASE: "rebase",
    State.REBASE_INTERACTIVE: "rebase",
    State.APPLY_MAILBOX: "am",
    State.BISECT: "bisect",
}

# Where libgit2 sees nothing: git's sequencer state alone.
SEQUENCER_ONLY = {"picks-committed", "picks-blocked", "reverts-blocked"}


@pytest.fixture
def stopped(repo_templates: RepoTemplates) -> Callable[[str], ReadOnlyGit]:
    """A reader of one of make_stopped's worktrees, by name ("repo" for the main one). The
    template itself, not a copy: the tests only read it."""
    directory = repo_templates.build("stopped", make_stopped)
    return lambda name: ReadOnlyGit(directory / name)


@pytest.mark.parametrize(("worktree", "state", "operations"), STATES)
def test_each_state_as_libgit2_and_git_status_say_it(
    stopped: Callable[[str], ReadOnlyGit],
    worktree: str,
    state: State,
    operations: set[InProgress],
) -> None:
    git = stopped(worktree)
    assert repository_state(git) == state
    assert operations_in_progress(git) == operations


def test_libgit2_and_git_status_agree_but_for_the_sequencer_alone(
    stopped: Callable[[str], ReadOnlyGit],
) -> None:
    for worktree, _, _ in STATES:
        git = stopped(worktree)
        state, operations = repository_state(git), operations_in_progress(git)
        if worktree in SEQUENCER_ONLY:
            assert state == State.NONE, worktree
            assert operations & {"cherry-pick", "revert"}, worktree
        elif state == State.NONE:
            assert not operations, worktree
        else:
            assert SAYS[state] in operations, worktree


@pytest.mark.parametrize(
    ("worktree", "operation"),
    [
        ("merging", "merge"),
        ("picks-blocked", "cherry-pick"),
        ("reverts-blocked", "revert"),
        ("executing", "rebase"),
        ("merging-in-rebase", "rebase"),
        ("applying", "am"),
        ("bisecting-merge", "merge"),
    ],
)
def test_no_operation_in_progress_names_the_first(
    stopped: Callable[[str], ReadOnlyGit], worktree: str, operation: str
) -> None:
    with pytest.raises(OperationInProgressError) as raised:
        no_operation_in_progress(stopped(worktree))
    assert raised.value.operation == operation
    article = "an" if operation == "am" else "a"
    assert str(raised.value) == f"{article} {operation} is in progress"
    copied = pickle.loads(pickle.dumps(raised.value))  # as from a worker process
    assert (copied.operation, str(copied)) == (operation, str(raised.value))


@pytest.mark.parametrize("worktree", ["repo", "bisecting", "pick-blocked", "squashing"])
def test_no_operation_in_progress_returns_without_one(
    stopped: Callable[[str], ReadOnlyGit], worktree: str
) -> None:
    no_operation_in_progress(stopped(worktree))


def test_git_status_is_one_process_and_libgit2_none(
    stopped: Callable[[str], ReadOnlyGit], git_calls: list[GitCall]
) -> None:
    git = stopped("picks-blocked")
    assert repository_state(git) == State.NONE
    assert git_calls == []
    with pytest.raises(OperationInProgressError):
        no_operation_in_progress(git)
    assert [call[:2] for call in git_calls] == [["-c", "status.displayCommentPrefix=false"]]


def test_git_status_is_in_english_whatever_the_users_language(
    stopped: Callable[[str], ReadOnlyGit], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LANGUAGE", "de")
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    git = stopped("picking")
    said = subprocess.run(
        [git.program, "-C", git.directory, "status"], capture_output=True, check=False
    ).stdout
    if b"cherry-picking" in said:
        pytest.skip("git's German translation isn't installed")
    assert operations_in_progress(git) == {"cherry-pick"}


def test_a_bare_repository(tmp_path: Path) -> None:
    git_run(Git(tmp_path), "init", "--quiet", "--bare", "bare.git")
    git = ReadOnlyGit(tmp_path / "bare.git")
    assert repository_state(git) == State.NONE
    # git status needs a worktree.
    with pytest.raises(GitError, match="must be run in a work tree") as raised:
        operations_in_progress(git)
    assert raised.value.returncode == 128
    with pytest.raises(GitError, match="must be run in a work tree"):
        no_operation_in_progress(git)


def test_outside_a_repository(outside_any_repository: Path) -> None:
    git = ReadOnlyGit(outside_any_repository)
    with pytest.raises(NotARepositoryError, match="^not a git repository: "):
        repository_state(git)
    with pytest.raises(NotARepositoryError):
        operations_in_progress(git)
    with pytest.raises(NotARepositoryError):
        no_operation_in_progress(git)


@pytest.mark.parametrize("name", ["a", "missing"])
def test_a_file_or_a_missing_directory_is_no_repository(
    stopped: Callable[[str], ReadOnlyGit], name: str
) -> None:
    # git -C refuses both, where libgit2 would discover the repository from a file's path.
    git = ReadOnlyGit(Path(stopped("merging").directory) / name)
    with pytest.raises(NotARepositoryError):
        repository_state(git)
    with pytest.raises(NotARepositoryError, match="cannot change to"):
        operations_in_progress(git)


@pytest.mark.parametrize("in_client", [False, True])
@pytest.mark.parametrize("relative", [False, True])
def test_repository_state_reads_the_git_dir_the_environment_names(
    stopped: Callable[[str], ReadOnlyGit],
    monkeypatch: pytest.MonkeyPatch,
    in_client: bool,
    relative: bool,
) -> None:
    # As in a hook or a `!` alias run from a linked worktree: git exports GIT_DIR, and a
    # relative one is relative to the directory git -C changed to.
    repo = Path(stopped("repo").directory)
    other = repo / ".git" / "worktrees" / "merging"
    value = os.path.relpath(other, repo) if relative else str(other)
    if in_client:
        git = ReadOnlyGit(repo, env={"GIT_DIR": value})
    else:
        monkeypatch.setenv("GIT_DIR", value)
        git = stopped("repo")
    assert operations_in_progress(git) == {"merge"}
    assert repository_state(git) == State.MERGE


@pytest.mark.parametrize("value", ["missing", ""])
def test_a_git_dir_that_is_no_repository_is_not_a_repository(
    stopped: Callable[[str], ReadOnlyGit], value: str
) -> None:
    # As for git status under the same GIT_DIR.
    git = ReadOnlyGit(stopped("repo").directory, env={"GIT_DIR": value})
    with pytest.raises(NotARepositoryError):
        operations_in_progress(git)
    with pytest.raises(NotARepositoryError) as raised:
        repository_state(git)
    assert raised.value.command == []


@pytest.mark.parametrize("name", ["GIT_COMMON_DIR", "GIT_WORK_TREE"])
def test_repository_state_refuses_a_repository_the_environment_otherwise_names(
    stopped: Callable[[str], ReadOnlyGit], name: str
) -> None:
    git = ReadOnlyGit(stopped("repo").directory, env={name: stopped("merging").directory})
    with pytest.raises(ValueError, match=name):
        repository_state(git)


@pytest.mark.parametrize(
    "init",
    [
        pytest.param(["--object-format=sha256"], id="sha256"),
        pytest.param(["--ref-format=reftable"], marks=pytest.mark.needs_git(2, 45), id="reftable"),
    ],
)
def test_a_repository_libgit2_cannot_open_raises_a_git_error(
    tmp_path: Path, init: list[str]
) -> None:
    git_run(Git(tmp_path), "init", "--quiet", *init, "other")
    git = ReadOnlyGit(tmp_path / "other")
    assert operations_in_progress(git) == set()
    with pytest.raises(GitError, match="libgit2 can't read this repository") as raised:
        repository_state(git)
    assert type(raised.value) is GitError
    assert raised.value.command == []


def test_status_short_and_branch_do_not_change_what_git_status_says(
    stopped: Callable[[str], ReadOnlyGit],
) -> None:
    env = {
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "status.short",
        "GIT_CONFIG_VALUE_0": "true",
        "GIT_CONFIG_KEY_1": "status.branch",
        "GIT_CONFIG_VALUE_1": "true",
    }
    for worktree, _, operations in STATES:
        git = ReadOnlyGit(stopped(worktree).directory, env=env)
        assert operations_in_progress(git) == operations, worktree


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        ("HEAD detached at 1234abc\nnothing to commit\n", set[InProgress]()),
        (
            "HEAD detached from 1234abc\nYou are currently splitting a commit during a rebase.\n",
            {"rebase"},
        ),
        (
            "Not currently on any branch.\nYou are currently editing a commit while rebasing.\n",
            {"rebase"},
        ),
    ],
)
def test_git_status_of_a_detached_head_and_a_stopped_rebase(
    stdout: str, expected: set[InProgress]
) -> None:
    git = FakeGit()
    git.respond(["-c", "status.displayCommentPrefix=false"], stdout=stdout)
    assert operations_in_progress(git) == expected


def test_fake_git_answers_with_git_statuss_lines() -> None:
    git = FakeGit()
    git.respond(
        ["-c", "status.displayCommentPrefix=false"],
        stdout="On branch main\nYou are currently bisecting.\nYou have unmerged paths.\n"
        "\tboth modified:   You are currently frobbing\n",
    )
    assert operations_in_progress(git) == {"bisect", "merge"}


@pytest.mark.parametrize(
    "stdout",
    [
        "",
        "# On branch main\n# You have unmerged paths.\n",  # status.displayCommentPrefix
        "Auf Branch main\n",
        "On branch main\nYou are currently frobbing.\n",
        "On branch main\nFrobbing currently in progress.\n",
    ],
)
def test_output_git_status_does_not_give_raises(stdout: str) -> None:
    git = FakeGit()
    git.respond(["-c", "status.displayCommentPrefix=false"], stdout=stdout)
    with pytest.raises(GitError):
        operations_in_progress(git)
