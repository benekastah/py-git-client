import os
import re
import shutil
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import rev
from oracle import git_output

from git_client import (
    Changed,
    ConfigSet,
    ConfigUnset,
    ConflictError,
    CreateBranch,
    DeleteBranches,
    Git,
    GitError,
    Head,
    Ignored,
    ReadOnlyGit,
    Renamed,
    SetUpstream,
    StatusBranch,
    SubmoduleState,
    UnknownRevisionError,
    Unmerged,
    Untracked,
    add,
    branch,
    clone,
    commit,
    in_progress,
    init,
    merge,
    mv,
    status,
    switch,
    worktree_add,
    worktree_list,
    worktree_lock,
    worktree_prune,
    worktree_remove,
)
from git_client.testing import FakeGit, GitCall

# The repo_from fixture's type (see conftest.py).
RepoFrom = Callable[[str, Callable[[Git], None]], Git]


def change_each_kind(git: Git) -> None:
    """A staged rename, an unstaged change, a staged new file, untracked and ignored files."""
    top = Path(git.directory)
    (top / "b").write_bytes(b"b\n" * 10)
    add(git, ["b"])
    commit(git, "b", quiet=True)
    mv(git, ["b"], "moved")
    (top / "a").write_bytes(b"changed\n")
    (top / "café").write_bytes(b"new\n")
    add(git, ["café"])
    (top / ".gitignore").write_bytes(b"*.log\n")
    (top / "dir").mkdir()
    (top / "dir" / "x").write_bytes(b"x\n")
    (top / "ig.log").write_bytes(b"ignored\n")


@pytest.fixture
def changed(repo_from: RepoFrom) -> Git:
    return repo_from("each-kind-of-change", change_each_kind)


def test_status_reports_each_kind_of_entry_from_the_top(changed: Git) -> None:
    (Path(changed.directory) / "sub").mkdir()

    found = status(
        ReadOnlyGit(Path(changed.directory) / "sub"), untracked="all", ignored="matching"
    )

    assert sorted(found.entries, key=lambda e: e.path) == [
        Untracked(".gitignore"),
        Changed("a", ".", "M", None),
        Changed("café", "A", ".", None),
        Untracked("dir/x"),
        Ignored("ig.log"),
        Renamed("moved", "R", ".", None, original="b", similarity=100),
    ]
    assert found.branch is None


def test_status_takes_gits_switches(changed: Git) -> None:
    def paths(**switches: object) -> list[tuple[str, str]]:
        found = status(changed, **switches)  # pyright: ignore[reportArgumentType]
        return sorted((type(e).__name__, e.path) for e in found.entries)

    assert paths(untracked="no", renames=False) == [
        ("Changed", "a"),
        ("Changed", "b"),
        ("Changed", "café"),
        ("Changed", "moved"),
    ]
    assert ("Untracked", "dir/") in paths(untracked="normal")
    assert ("Ignored", "ig.log") not in paths()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows' file names can't hold a newline")
def test_status_reads_a_path_with_a_newline(repo: Git) -> None:
    (Path(repo.directory) / "two\nlines").write_bytes(b"")

    assert status(repo).entries == (Untracked("two\nlines"),)


@pytest.mark.skipif(sys.platform != "linux", reason="macOS and Windows names are Unicode")
def test_status_keeps_a_path_that_isnt_utf_8(repo: Git) -> None:
    with open(os.path.join(os.fsencode(repo.directory), b"\xff"), "wb"):
        pass

    (entry,) = status(repo).entries

    assert os.fsencode(entry.path) == b"\xff"


def add_a_submodule(git: Git) -> None:
    """A submodule, `s`, at a commit of its own, committed in the repository."""
    sub = Path(git.directory) / "s"
    init(Git(git.directory), str(sub))
    (sub / "f").write_bytes(b"f\n")
    add(Git(sub), ["f"])
    commit(Git(sub), "s", quiet=True)
    add(git, ["s"])
    commit(git, "submodule", quiet=True)


def test_status_reports_a_submodules_state(repo_from: RepoFrom) -> None:
    repo = repo_from("status-submodule", add_a_submodule)
    sub = Path(repo.directory) / "s"
    (sub / "f").write_bytes(b"changed\n")
    (sub / "u").write_bytes(b"")

    assert status(repo).entries == (Changed("s", ".", "M", SubmoduleState(False, True, True)),)
    assert status(repo, ignore_submodules="untracked").entries == (
        Changed("s", ".", "M", SubmoduleState(False, True, False)),
    )

    commit(Git(sub), "moved", quiet=True, all=True)

    assert status(repo, ignore_submodules="dirty").entries == (
        Changed("s", ".", "M", SubmoduleState(True, False, False)),
    )
    assert status(repo, ignore_submodules="all").entries == ()


def test_status_reports_a_conflict(repo: Git) -> None:
    top = Path(repo.directory)
    switch(repo, create=CreateBranch("other", Head()), quiet=True)
    (top / "a").write_bytes(b"other\n")
    commit(repo, "other", quiet=True, all=True)
    switch(repo, "main", quiet=True)
    (top / "a").write_bytes(b"main\n")
    commit(repo, "main", quiet=True, all=True)
    with pytest.raises(ConflictError):
        merge(repo, "other")

    assert status(repo).entries == (Unmerged("a", "U", "U", None),)


def test_status_reports_the_branch_its_upstream_and_counts(repo: Git) -> None:
    branch(repo, create=CreateBranch("base", Head()))
    commit(repo, "ahead", quiet=True, allow_empty=True)
    branch(repo, set_upstream=SetUpstream("main", "base"))
    head = rev(repo, "HEAD")

    assert status(repo, branch=True).branch == StatusBranch(head, "main", "base", (1, 0))

    branch(repo, delete=DeleteBranches(["base"], force=True))

    assert status(repo, branch=True).branch == StatusBranch(head, "main", "base", None)

    switch(repo, "HEAD", detach=True, quiet=True)

    assert status(repo, branch=True).branch == StatusBranch(head, None, None, None)

    switch(repo, orphan="new", quiet=True)

    assert status(repo, branch=True).branch == StatusBranch(None, "new", None, None)


def test_status_doesnt_refresh_the_index(repo: Git) -> None:
    index = Path(repo.directory) / ".git" / "index"
    os.utime(Path(repo.directory) / "a", (1e9, 1e9))  # stale in the index: git would refresh
    before = index.read_bytes()

    assert status(repo.read_only()).entries == ()
    assert index.read_bytes() == before

    git_output(repo.directory, "status")  # as a plain `git status` does

    assert index.read_bytes() != before


# A filter driver's program: it makes the file it's given, then, as a `clean` command, passes
# its input on, upper case (so that a file it cleans differs from the file on disk); as a
# `process`, it exits (git then says so, and goes on without it).
FILTER = """\
import pathlib, sys
pathlib.Path(sys.argv[1]).touch()
if sys.argv[2] == "clean":
    sys.stdout.buffer.write(sys.stdin.buffer.read().upper())
"""


def filtered(repo: Git, tmp_path: Path, key: str = "clean", driver: str = "evil") -> Path:
    """repo, whose config names FILTER as `key` of `driver`, which its .gitattributes marks
    `a` for, has a stale stat in the index (which has git filter it to compare): FILTER, run,
    makes the path returned."""
    (tmp_path / "filter.py").write_text(FILTER, encoding="utf-8")
    ran = tmp_path / "ran"
    paths = (Path(sys.executable), tmp_path / "filter.py", ran)
    command = " ".join(f'"{path.as_posix()}"' for path in paths) + f" {key}"
    (Path(repo.directory) / ".gitattributes").write_bytes(f"a filter={driver}\n".encode())
    add(repo, [".gitattributes"])
    commit(repo, "attributes", quiet=True)
    repo.write_configs(
        ConfigSet(f"filter.{driver}.{key}", command), ConfigSet(f"filter.{driver}.required", "true")
    )
    os.utime(Path(repo.directory) / "a", (1e9, 1e9))
    return ran


def test_a_readers_status_runs_no_filter_driver(repo: Git, tmp_path: Path) -> None:
    ran = filtered(repo, tmp_path)

    entries = status(repo.read_only()).entries

    assert not ran.exists()
    # The file as it is: the driver would have changed it.
    assert entries == ()


def test_a_gits_status_runs_filter_drivers_as_git_does(repo: Git, tmp_path: Path) -> None:
    ran = filtered(repo, tmp_path)

    entries = status(repo).entries

    assert ran.exists()
    assert [entry.path for entry in entries] == ["a"]  # cleaned, it's upper case


def test_a_reader_runs_filter_drivers_when_asked(repo: Git, tmp_path: Path) -> None:
    ran = filtered(repo, tmp_path)

    entries = status(repo.read_only(), filters=True).entries

    assert ran.exists()
    assert [entry.path for entry in entries] == ["a"]


def test_a_git_turns_filter_drivers_off_when_asked(repo: Git, tmp_path: Path) -> None:
    ran = filtered(repo, tmp_path)

    assert status(repo, filters=False).entries == ()
    assert not ran.exists()


def test_status_runs_no_long_running_filter_process(repo: Git, tmp_path: Path) -> None:
    ran = filtered(repo, tmp_path, "process")

    assert status(repo.read_only()).entries == ()
    assert not ran.exists()


# A name with dots (git takes the subsection as all between the first and last dot) and one
# in mixed case (a subsection keeps its case, which -c must give it too).
@pytest.mark.parametrize("driver", ["a.b", "MiXed"])
def test_status_turns_off_a_driver_whatever_its_name(
    repo: Git, tmp_path: Path, driver: str
) -> None:
    ran = filtered(repo, tmp_path, driver=driver)

    assert status(repo.read_only()).entries == ()
    assert not ran.exists()


def test_status_turns_off_a_driver_an_included_config_defines(repo: Git, tmp_path: Path) -> None:
    ran = filtered(repo, tmp_path)
    config = Path(repo.directory) / ".git" / "config"
    # The driver moved to a file the repository's config includes.
    driver = git_output(repo.directory, "config", "--get", "filter.evil.clean")
    repo.write_configs(ConfigUnset("filter.evil.clean"))
    included = tmp_path / "included"
    included.write_text(f'[filter "evil"]\n\tclean = {driver}\n', encoding="utf-8")
    with config.open("a", encoding="utf-8") as file:
        file.write(f"[include]\n\tpath = {included.as_posix()}\n")

    assert status(repo.read_only()).entries == ()
    assert not ran.exists()


def test_in_progress_runs_no_filter_driver(repo: Git, tmp_path: Path) -> None:
    ran = filtered(repo, tmp_path)

    assert in_progress(repo.read_only()) == frozenset()
    assert not ran.exists()


def test_status_refuses_a_filter_driver_it_cant_turn_off(repo: Git, tmp_path: Path) -> None:
    repo.write_configs(ConfigSet("filter.a=b.clean", "cat"))

    with pytest.raises(GitError, match="a=b"):
        status(repo.read_only())


def test_status_reads_the_config_for_the_filters_to_turn_off() -> None:
    git = FakeGit()
    git.respond(["config", "--list"], b"filter.x.clean\ncat\0core.bare\nfalse\0")
    git.respond(["-c", "filter.x.clean=", "-c", "filter.x.process="], b"")

    assert status(git, filters=False).entries == ()
    assert git.commands == [
        ["config", "--list", "-z"],
        [
            *("-c", "filter.x.clean=", "-c", "filter.x.process=", "-c", "filter.x.required=false"),
            *STATUS,
        ],
    ]


def test_status_raises_where_git_fails(repo: Git, tmp_path: Path) -> None:
    clone(repo, ".", str(tmp_path / "bare"), bare=True)

    with pytest.raises(GitError):
        status(Git(tmp_path / "bare"))


def same(path: str | Path) -> Path:
    return Path(path).resolve()


def test_worktrees_lists_each_with_its_state(repo: Git, tmp_path: Path) -> None:
    head = rev(repo, "HEAD")
    branch(repo, create=CreateBranch("topic", Head()))
    worktree_add(repo, str(tmp_path / "linked"), "topic")
    worktree_add(repo, str(tmp_path / "detached"), "HEAD", detach=True)
    worktree_lock(repo, tmp_path / "detached", reason="on a\nstick")
    worktree_add(repo, str(tmp_path / "gone"), "HEAD", detach=True)
    worktree_lock(repo, tmp_path / "gone")
    shutil.rmtree(tmp_path / "gone")

    found = [
        (same(w.path), w.head, w.branch, w.detached, w.locked, w.prunable is not None)
        for w in worktree_list(repo.read_only())
    ]
    found[1:] = sorted(found[1:])  # the main one first, the others in no order git promises

    assert found == [
        (same(repo.directory), head, "refs/heads/main", False, None, False),
        (same(tmp_path / "detached"), head, None, True, "on a\nstick", False),
        (same(tmp_path / "gone"), head, None, True, "", False),
        (same(tmp_path / "linked"), head, "refs/heads/topic", False, None, False),
    ]


def test_worktrees_says_why_one_is_prunable(repo: Git, tmp_path: Path) -> None:
    worktree_add(repo, str(tmp_path / "gone"), "HEAD", detach=True)
    shutil.rmtree(tmp_path / "gone")

    gone = worktree_list(repo)[1]

    assert gone.prunable == "gitdir file points to non-existent location"
    assert not gone.bare


def test_worktrees_lists_a_bare_repository(repo: Git, tmp_path: Path) -> None:
    clone(repo, ".", str(tmp_path / "bare"), bare=True)

    (bare,) = worktree_list(Git(tmp_path / "bare"))

    assert (same(bare.path), bare.head, bare.branch, bare.bare, bare.detached) == (
        same(tmp_path / "bare"),
        None,
        None,
        True,
        False,
    )


def test_worktrees_has_no_head_on_an_unborn_branch(tmp_path: Path) -> None:
    init(Git(tmp_path), "unborn", initial_branch="new")

    (unborn,) = worktree_list(Git(tmp_path / "unborn"))

    assert (unborn.head, unborn.branch) == (None, "refs/heads/new")


def test_status_reads_a_renamed_path_that_looks_like_a_header(repo: Git) -> None:
    mv(repo, ["a"], "# branch.head x")
    commit(repo, "odd name", quiet=True)
    mv(repo, ["# branch.head x"], "b")

    found = status(repo, branch=True)

    assert found.entries == (
        Renamed("b", "R", ".", None, original="# branch.head x", similarity=100),
    )
    assert found.branch is not None
    assert found.branch.head == "main"


STATUS = ["--no-optional-locks", "status", "--porcelain=v2", "-z"]


@pytest.mark.parametrize(
    "output",
    [
        b"3 x\0",  # a kind git doesn't document
        b"1 .M N... a\0",  # an entry cut short
        b"2 R. N... 100644 100644 100644 0 0 R100 b\0",  # a rename with no original path
        b"2 R N... 100644 100644 100644 0 0 R100 b\0a\0",  # a one-letter XY
        b"u U N... 100644 100644 100644 100644 0 0 0 a\0",  # a one-letter XY
    ],
)
def test_status_raises_for_output_git_doesnt_document(output: bytes) -> None:
    git = FakeGit()
    git.respond(STATUS, output)

    with pytest.raises(GitError, match="status printed"):
        status(git)


def test_status_skips_a_header_it_doesnt_know() -> None:
    git = FakeGit()
    git.respond(STATUS, b"# stash 3\0? new\0")

    assert status(git).entries == (Untracked("new"),)


def test_add_worktree_checks_out_a_commit_or_a_branch(
    repo: Git, tmp_path: Path, git_calls: list[GitCall]
) -> None:
    branch(repo, create=CreateBranch("topic", Head()))
    head = rev(repo, "HEAD")

    worktree_add(repo, tmp_path / "detached", "topic", detach=True)
    worktree_add(repo, tmp_path / "on-topic", "topic")

    found = sorted((same(w.path), w.branch, w.detached) for w in worktree_list(repo)[1:])
    assert found == [
        (same(tmp_path / "detached"), None, True),
        (same(tmp_path / "on-topic"), "refs/heads/topic", False),
    ]
    assert rev(Git(tmp_path / "detached"), "HEAD") == head
    assert [call for call in git_calls if call[:2] == ["worktree", "add"]] == [
        ["worktree", "add", "--detach", "--", str(tmp_path / "detached"), "topic"],
        ["worktree", "add", "--", str(tmp_path / "on-topic"), "topic"],
    ]


def test_worktrees_are_added_and_removed_at_paths_from_the_clients_directory(repo: Git) -> None:
    # One that starts with "-", which git would otherwise read as an option.
    worktree_add(repo, "-linked", "HEAD", detach=True)
    assert (Path(repo.directory) / "-linked" / "a").exists()

    worktree_remove(repo, "-linked")
    assert not (Path(repo.directory) / "-linked").exists()


def test_add_worktree_raises_what_git_refuses(repo: Git, tmp_path: Path) -> None:
    with pytest.raises(UnknownRevisionError):
        worktree_add(repo, tmp_path / "linked", "no-such-commit", detach=True)
    with pytest.raises(GitError, match="already"):  # main is checked out in repo
        worktree_add(repo, tmp_path / "linked", "main")


def test_remove_worktree_removes_one_with_changes_only_when_forced(
    repo: Git, tmp_path: Path
) -> None:
    linked = tmp_path / "linked"
    worktree_add(repo, linked, "HEAD", detach=True)
    (linked / "a").write_bytes(b"changed\n")

    with pytest.raises(GitError, match="contains modified or untracked files"):
        worktree_remove(repo, linked)
    assert linked.exists()
    worktree_remove(repo, linked, force=True)

    assert not linked.exists()
    assert len(worktree_list(repo)) == 1


def test_prune_worktrees_forgets_one_whose_directory_is_gone(repo: Git, tmp_path: Path) -> None:
    worktree_add(repo, tmp_path / "kept", "HEAD", detach=True)
    worktree_add(repo, tmp_path / "gone", "HEAD", detach=True)
    shutil.rmtree(tmp_path / "gone")

    worktree_prune(repo)

    assert [same(w.path) for w in worktree_list(repo)[1:]] == [same(tmp_path / "kept")]


def test_add_worktree_raises_when_post_checkout_fails_but_leaves_the_worktree(
    repo: Git, tmp_path: Path
) -> None:
    # A hook in git's sh, which runs it on every system.
    hook = Path(repo.directory) / ".git" / "hooks" / "post-checkout"
    hook.write_text("#!/bin/sh\nexit 7\n", encoding="utf-8")
    hook.chmod(0o755)

    with pytest.raises(GitError) as raised:
        worktree_add(repo, tmp_path / "linked", "HEAD", detach=True)

    assert raised.value.returncode == 7
    assert [same(w.path) for w in worktree_list(repo)[1:]] == [same(tmp_path / "linked")]


def test_worktree_add_creates_a_branch(repo: Git, tmp_path: Path) -> None:
    worktree_add(repo, tmp_path / "one", create=CreateBranch("one", Head()))
    worktree_add(repo, tmp_path / "two", create=CreateBranch("two", "HEAD", track=False))
    branch(repo, create=CreateBranch("free", Head()))
    worktree_add(repo, tmp_path / "free", create=CreateBranch("free", Head(), force=True))

    assert {w.branch for w in worktree_list(repo)[1:]} == {
        "refs/heads/one",
        "refs/heads/two",
        "refs/heads/free",
    }


@pytest.mark.parametrize(
    ("commit", "create", "detach", "message"),
    [
        ("HEAD", CreateBranch("x", Head()), False, "no commit"),
        (None, CreateBranch("x", Head()), True, "no detach"),
        (None, CreateBranch("x", Head(), track="inherit"), False, "track='inherit'"),
        (None, None, False, "a commit to check out"),
    ],
)
def test_worktree_add_refuses_create_with_a_commit_detach_or_inherit_and_neither(
    repo: Git,
    tmp_path: Path,
    commit: str | None,
    create: CreateBranch | None,
    detach: bool,
    message: str,
    git_calls: list[GitCall],
) -> None:
    with pytest.raises(ValueError, match=re.escape(message)):
        worktree_add(repo, tmp_path / "w", commit, create=create, detach=detach)
    assert git_calls == []
