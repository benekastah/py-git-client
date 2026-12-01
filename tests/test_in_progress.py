"""repository_state (libgit2's), in_progress (git status's) and the *_in_progress reads,
against real git: each stopped state in a linked worktree of its own, of one repository built
once, read by both."""

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import make_repo, reads_git_in_german, rev

from git_client import (
    Ancestor,
    Backend,
    Bisect,
    CreateBranch,
    Git,
    GitError,
    Head,
    InProgress,
    NeedsGitError,
    NotARepositoryError,
    Parent,
    ReadOnlyGit,
    RepositoryState,
    Revisions,
    StoppedAm,
    StoppedCherryPick,
    StoppedMerge,
    StoppedRebase,
    StoppedRevert,
    add,
    am,
    am_in_progress,
    bisect_in_progress,
    bisect_start,
    cherry_pick_in_progress,
    commit,
    format_patch,
    in_progress,
    init,
    merge,
    merge_in_progress,
    rebase,
    rebase_in_progress,
    repository_state,
    reset,
    revert_in_progress,
    switch,
    worktree_add,
)
from git_client.client import git_process
from git_client.testing import FakeGit, GitCall, RepoTemplates

State = RepositoryState


def _commit(git: Git, path: str, text: str, message: str) -> None:
    (Path(git.directory) / path).write_text(text, encoding="utf-8")
    add(git, [path])
    commit(git, message, quiet=True)


def _fails(git: Git, *args: str) -> None:
    """Run a git that stops for the user (a conflict, say) or refuses."""
    assert git_process(git, *args, capture_output=True).returncode != 0


def make_stopped(directory: Path) -> None:
    """make_repo's repository (main: a = "a"), then: b changes a to "b"; c adds c, then d; t
    changes a to "t" and merges b, resolving a to "tb"; n adds n to main; main changes a to
    "m". Then a linked worktree beside it (detached) for each state in STATES, by its name."""
    make_repo(directory)
    git = Git(directory / "repo")
    switch(git, create=CreateBranch("b", Head()), quiet=True)
    _commit(git, "a", "b\n", "b")
    switch(git, create=CreateBranch("c", "main"), quiet=True)
    _commit(git, "c", "c\n", "c")
    _commit(git, "d", "d\n", "d")
    switch(git, create=CreateBranch("t", "main"), quiet=True)
    _commit(git, "a", "t\n", "t")
    _fails(git, "merge", "--no-edit", "b")
    _commit(git, "a", "tb\n", "merge b")
    switch(git, create=CreateBranch("n", "main"), quiet=True)
    _commit(git, "n", "n\n", "n")
    switch(git, "main", quiet=True)
    _commit(git, "a", "m\n", "m")
    mailbox = format_patch(git, Revisions("b", Ancestor("b", 1)))

    def worktree(name: str, commit: str = "main") -> Git:
        worktree_add(git, f"../{name}", commit, detach=True)
        return Git(directory / name)

    def write(at: Git, path: str, text: str) -> None:
        (Path(at.directory) / path).write_text(text, encoding="utf-8")

    _fails(worktree("merging"), "merge", "b")
    merge(worktree("merged"), "c", no_commit=True, ff="no", quiet=True)
    _fails(worktree("squashing"), "merge", "--squash", "b")
    _fails(worktree("picking"), "cherry-pick", "b")
    _fails(worktree("picking-no-commit"), "cherry-pick", "-n", "b")
    _fails(worktree("picks"), "cherry-pick", "b", "c~1")
    committed = worktree("picks-committed")
    _fails(committed, "cherry-pick", "b", "c~1")
    write(committed, "a", "resolved\n")
    commit(committed, "b", all=True, quiet=True)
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
    rebase(worktree("editing", "c"), "main", Head(), stop_at=[rev(git, "c~1")])
    splitting = worktree("splitting", "c")
    rebase(splitting, "main", Head(), stop_at=[rev(git, "c~1")])
    reset(splitting, Parent("HEAD"), quiet=True)
    _fails(worktree("executing", "c"), "rebase", "--exec", "exit 1", "main")
    _fails(worktree("merging-in-rebase", "t"), "rebase", "--rebase-merges", "n")
    with pytest.raises(GitError):
        am(worktree("applying"), mailbox)
    bisect_start(worktree("bisecting"))
    bisecting_merge = worktree("bisecting-merge")
    bisect_start(bisecting_merge)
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
    assert in_progress(git) == operations


def test_libgit2_and_git_status_agree_but_for_the_sequencer_alone(
    stopped: Callable[[str], ReadOnlyGit],
) -> None:
    for worktree, _, _ in STATES:
        git = stopped(worktree)
        state, operations = repository_state(git), in_progress(git)
        if worktree in SEQUENCER_ONLY:
            assert state == State.NONE, worktree
            assert operations & {"cherry-pick", "revert"}, worktree
        elif state == State.NONE:
            assert not operations, worktree
        else:
            assert SAYS[state] in operations, worktree


def test_git_status_is_one_process_and_libgit2_none(
    stopped: Callable[[str], ReadOnlyGit], git_calls: list[GitCall]
) -> None:
    git = stopped("picks-blocked")
    assert repository_state(git) == State.NONE
    assert git_calls == []
    assert in_progress(git) == {"cherry-pick"}
    assert [call[:2] for call in git_calls] == [["-c", "status.displayCommentPrefix=false"]]


def test_git_status_is_in_english_whatever_the_users_language(
    stopped: Callable[[str], ReadOnlyGit], monkeypatch: pytest.MonkeyPatch
) -> None:
    git = stopped("picking")
    reads_git_in_german(git, monkeypatch, "status", english=b"cherry-picking")

    assert in_progress(git) == {"cherry-pick"}


def test_a_bare_repository(tmp_path: Path) -> None:
    init(Git(tmp_path), "bare.git", bare=True)
    git = ReadOnlyGit(tmp_path / "bare.git")
    assert repository_state(git) == State.NONE
    # git status needs a worktree.
    with pytest.raises(GitError, match="must be run in a work tree") as raised:
        in_progress(git)
    assert raised.value.returncode == 128


@pytest.mark.parametrize("place", ["bare.git", "work/.git", "work/.git/refs"])
def test_no_worktree_is_gits_to_refuse(tmp_path: Path, place: str) -> None:
    init(Git(tmp_path), "bare.git", bare=True)
    init(Git(tmp_path), "work")
    with pytest.raises(GitError, match="must be run in a work tree"):
        rebase_in_progress(ReadOnlyGit(tmp_path / place))
    with pytest.raises(NeedsGitError, match="knows no worktree"):
        rebase_in_progress(ReadOnlyGit(tmp_path / place, backend=Backend.LIBGIT2))


def test_outside_a_repository(outside_any_repository: Path) -> None:
    git = ReadOnlyGit(outside_any_repository)
    with pytest.raises(NotARepositoryError, match="^not a git repository: "):
        repository_state(git)
    with pytest.raises(NotARepositoryError):
        in_progress(git)


@pytest.mark.parametrize("name", ["a", "missing"])
def test_a_file_or_a_missing_directory_is_no_repository(
    stopped: Callable[[str], ReadOnlyGit], name: str
) -> None:
    # git -C refuses both, where libgit2 would discover the repository from a file's path.
    git = ReadOnlyGit(Path(stopped("merging").directory) / name)
    with pytest.raises(NotARepositoryError):
        repository_state(git)
    with pytest.raises(NotARepositoryError, match="cannot change to"):
        in_progress(git)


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
        git = ReadOnlyGit(repo, git_dir=value)
    else:
        monkeypatch.setenv("GIT_DIR", value)
        git = stopped("repo")
    assert in_progress(git) == {"merge"}
    assert repository_state(git) == State.MERGE


@pytest.mark.parametrize("value", ["missing", ""])
def test_a_git_dir_that_is_no_repository_is_not_a_repository(
    stopped: Callable[[str], ReadOnlyGit], value: str
) -> None:
    # As for git status under the same GIT_DIR.
    git = ReadOnlyGit(stopped("repo").directory, git_dir=value)
    with pytest.raises(NotARepositoryError):
        in_progress(git)
    with pytest.raises(NotARepositoryError) as raised:
        repository_state(git)
    assert raised.value.command == []


@pytest.mark.parametrize("name", ["GIT_COMMON_DIR", "GIT_WORK_TREE"])
def test_repository_state_refuses_a_repository_the_environment_otherwise_names(
    stopped: Callable[[str], ReadOnlyGit], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    other = stopped("merging").directory
    if name == "GIT_WORK_TREE":  # the client's work_tree, which git gets as GIT_WORK_TREE
        git = ReadOnlyGit(stopped("repo").directory, work_tree=other)
    else:
        monkeypatch.setenv(name, other)
        git = ReadOnlyGit(stopped("repo").directory)
    with pytest.raises(ValueError, match=name):
        repository_state(git)


@pytest.mark.parametrize(
    "formats",
    [
        pytest.param({"object_format": "sha256"}, id="sha256"),
        pytest.param({"ref_format": "reftable"}, marks=pytest.mark.needs_git(2, 45), id="reftable"),
    ],
)
def test_a_repository_libgit2_cannot_open_raises_a_git_error(
    tmp_path: Path, formats: dict[str, Any]
) -> None:
    init(Git(tmp_path), "other", **formats)
    git = ReadOnlyGit(tmp_path / "other")
    assert in_progress(git) == set()
    with pytest.raises(GitError, match="libgit2 can't read this repository") as raised:
        repository_state(git)
    assert type(raised.value) is GitError
    assert raised.value.command == []


def test_status_short_and_branch_do_not_change_what_git_status_says(
    stopped: Callable[[str], ReadOnlyGit],
) -> None:
    config = {"status.short": "true", "status.branch": "true"}
    for worktree, _, operations in STATES:
        git = ReadOnlyGit(stopped(worktree).directory, config=config)
        assert in_progress(git) == operations, worktree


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
    git.respond(["config", "--list"], b"")  # no filter driver to turn off
    git.respond(["-c", "status.displayCommentPrefix=false"], stdout=stdout)
    assert in_progress(git) == expected


def test_fake_git_answers_with_git_statuss_lines() -> None:
    git = FakeGit()
    git.respond(["config", "--list"], b"")  # no filter driver to turn off
    git.respond(
        ["-c", "status.displayCommentPrefix=false"],
        stdout="On branch main\nYou are currently bisecting.\nYou have unmerged paths.\n"
        "\tboth modified:   You are currently frobbing\n",
    )
    assert in_progress(git) == {"bisect", "merge"}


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
    git.respond(["config", "--list"], b"")  # no filter driver to turn off
    git.respond(["-c", "status.displayCommentPrefix=false"], stdout=stdout)
    with pytest.raises(GitError):
        in_progress(git)


# Each read, and the object it gives for its operation in progress.
ONE_EACH: dict[
    InProgress, tuple[Callable[[ReadOnlyGit], object], Callable[[ReadOnlyGit], object]]
] = {
    "rebase": (rebase_in_progress, StoppedRebase),
    "am": (am_in_progress, StoppedAm),
    "merge": (merge_in_progress, StoppedMerge),
    "revert": (revert_in_progress, StoppedRevert),
    "cherry-pick": (cherry_pick_in_progress, StoppedCherryPick),
    "bisect": (bisect_in_progress, Bisect),
}

# Where libgit2 can't tell as git would, by worktree: what a git status answers.
NEEDS_GIT: dict[str, frozenset[InProgress]] = {
    # Its state is a rebase or am, which it looks for first.
    **dict.fromkeys(
        ["rebasing", "rebasing-apply", "editing", "splitting", "executing", "merging-in-rebase"],
        frozenset({"am", "merge", "revert", "cherry-pick", "bisect"}),
    ),
    "applying": frozenset({"merge", "revert", "cherry-pick", "bisect"}),
    **dict.fromkeys(
        ["merging", "merged", "bisecting-merge"], frozenset({"revert", "cherry-pick", "bisect"})
    ),
    # It sees a revert stopped, and looks for a cherry-pick after it: the sequencer state, if
    # any, is the revert's.
    **dict.fromkeys(["reverting", "reverts"], frozenset({"cherry-pick", "bisect"})),
    **dict.fromkeys(["picking", "picks"], frozenset({"bisect"})),
    # Neither a revert nor a cherry-pick stopped as libgit2 sees them: git's sequencer state,
    # which libgit2 doesn't read, can say either is (as in the last three).
    **dict.fromkeys(
        [
            "repo",
            "squashing",
            "picking-no-commit",
            "pick-blocked",
            "bisecting",
            "picks-committed",
            "picks-blocked",
            "reverts-blocked",
        ],
        frozenset({"revert", "cherry-pick"}),
    ),
}


@pytest.mark.parametrize(("worktree", "operations"), [(w, o) for w, _, o in STATES])
def test_each_operation_as_git_status_says_it_from_libgit2_where_it_can(
    stopped: Callable[[str], ReadOnlyGit],
    git_calls: list[GitCall],
    worktree: str,
    operations: set[InProgress],
) -> None:
    git = stopped(worktree)
    strict = ReadOnlyGit(git.directory, backend=Backend.LIBGIT2)
    for operation, (read, made) in ONE_EACH.items():
        git_calls.clear()
        # The operation's object, holding the client, or None.
        assert read(git) == (made(git) if operation in operations else None), operation
        needs_git = operation in NEEDS_GIT.get(worktree, frozenset())
        assert len(git_calls) == needs_git, operation
        if needs_git:
            with pytest.raises(NeedsGitError):
                read(strict)
        else:
            assert read(strict) == (made(strict) if operation in operations else None)


def test_a_readers_stopped_operation_says_what_it_is(
    stopped: Callable[[str], ReadOnlyGit],
) -> None:
    reader = stopped("rebasing")
    assert rebase_in_progress(reader) == StoppedRebase(reader)
    bisecting = stopped("bisecting")
    assert bisect_in_progress(bisecting) == Bisect(bisecting)


WRITES = [
    *((StoppedRebase, name) for name in ("continue_", "abort", "skip")),
    *((StoppedCherryPick, name) for name in ("continue_", "abort", "skip")),
    *((StoppedRevert, name) for name in ("continue_", "abort", "skip")),
    *((StoppedMerge, name) for name in ("continue_", "abort")),
    *((StoppedAm, name) for name in ("continue_", "abort", "skip")),
    *((Bisect, name) for name in ("good", "bad", "skip", "reset")),
]


@pytest.mark.parametrize(("held", "method"), WRITES)
def test_an_object_holding_a_reader_cant_write(
    tmp_path: Path, git_calls: list[GitCall], held: Callable[[ReadOnlyGit], object], method: str
) -> None:
    # A type checker refuses these too: each method takes a self holding a Git
    # (e.g. StoppedRebase[Git]), which StoppedRebase[ReadOnlyGit] isn't.
    write: Callable[[], object] = getattr(held(ReadOnlyGit(tmp_path)), method)

    with pytest.raises(TypeError, match="needs a Git, not a ReadOnlyGit"):
        write(*([Head()] if method == "bad" else []))
    assert git_calls == []


def test_an_operation_in_a_repository_libgit2_reads_unlike_git_is_gits(
    tmp_path: Path, git_calls: list[GitCall]
) -> None:
    init(Git(tmp_path), "sha256", object_format="sha256")
    git = Git(tmp_path / "sha256")
    git_calls.clear()
    assert merge_in_progress(git) is None
    # The config, for the filter drivers to turn off (see status), and git status.
    assert len(git_calls) == 2
    with pytest.raises(NeedsGitError):
        merge_in_progress(Git(git.directory, backend=Backend.LIBGIT2))
