from collections.abc import Callable
from typing import Literal

import pytest
from conftest import config_value

from git_client import (
    ConfigSet,
    CreateBranch,
    CurrentBranch,
    DeleteBranches,
    Git,
    GitError,
    Head,
    MoveBranch,
    Peel,
    RefUpdate,
    SetUpstream,
    branch,
    check_ref_format,
    commit_tree,
    config_get,
    remote_add,
    rev_parse,
    switch,
    symbolic_ref,
    update_ref,
)
from git_client.testing import FakeGit, GitCall
from tests.oracle import git_result

# The repo_from fixture's type (see conftest.py).
RepoFrom = Callable[[str, Callable[[Git], None]], Git]


def make_branches(git: Git) -> None:
    """On make_repo's main: `merged` at main, with config of its own, `ahead` a commit past
    it, and `previous`, checked out before main (so `@{-1}` names it); a remote, `origin`
    (never fetched), with `topic`, at main's commit."""
    ahead = commit_tree(git, Peel("main", "tree"), ["main"], "ahead\n")
    branch(git, create=CreateBranch("merged", Head()))
    git.write_configs(ConfigSet("branch.merged.note", "kept until deleted"))
    branch(git, create=CreateBranch("ahead", ahead))
    switch(git, create=CreateBranch("previous", Head()), quiet=True)
    switch(git, "main", quiet=True)
    remote_add(git, "origin", "../nowhere")
    update_ref(git, [RefUpdate("refs/remotes/origin/topic", "main")])


@pytest.fixture
def branches(repo_from: RepoFrom) -> Git:
    return repo_from("branches", make_branches)


def tip(git: Git, branch: str) -> str | None:
    return rev_parse(git, f"refs/heads/{branch}")[0]


def upstream(git: Git, branch: str) -> list[str]:
    """branch's remote and merge config, as set."""
    keys = (f"branch.{branch}.remote", f"branch.{branch}.merge")
    values = config_get(git, *keys)
    return [values[key] or "" for key in keys]


def test_branch_delete_deletes_all_with_one_process(
    branches: Git, git_calls: list[GitCall]
) -> None:
    merged, ahead = tip(branches, "merged"), tip(branches, "ahead")

    result = branch(branches, delete=DeleteBranches(["ahead", "merged"], force=True))

    assert result.deleted == {"ahead": ahead, "merged": merged}  # full ids, each its own
    assert result.returncode == 0
    calls = [call[:4] for call in git_calls if call[0] != "cat-file"]  # but tip()'s
    assert calls == [["-c", "core.abbrev=no", "branch", "-D"]]
    assert tip(branches, "ahead") is None and tip(branches, "merged") is None
    # git drops its config too
    assert config_get(branches, "branch.merged.note")["branch.merged.note"] is None


def test_branch_delete_deletes_what_git_can_and_says_why_not(branches: Git) -> None:
    merged = tip(branches, "merged")

    result = branch(branches, delete=["missing", "ahead", "merged"])

    assert result.deleted == {"merged": merged}
    assert result.returncode == 1
    assert "'missing' not found" in result.stderr
    assert "'ahead' is not fully merged" in result.stderr.replace("The branch", "the branch")
    assert tip(branches, "ahead") is not None


def test_branch_delete_reads_names_as_names(branches: Git) -> None:
    # Read as an option, "-D" would force ahead's deletion.
    result = branch(branches, delete=["ahead", "-D"])

    assert result.deleted == {}
    assert result.returncode == 1
    assert tip(branches, "ahead") is not None


def test_branch_delete_of_none_starts_nothing(repo: Git, git_calls: list[GitCall]) -> None:
    assert branch(repo, delete=[]).deleted == {}
    assert git_calls == []


def test_branch_delete_refuses_a_name_with_a_line_ending(repo: Git) -> None:
    with pytest.raises(ValueError, match="line ending"):
        branch(repo, delete=["a\nDeleted branch main (was 1)."])


def test_branch_delete_raises_on_a_fatal_error() -> None:
    git = FakeGit()
    git.respond(
        ["-c", "core.abbrev=no", "branch"], stderr="fatal: not a git repository\n", returncode=128
    )
    with pytest.raises(GitError, match="not a git repository"):
        branch(git, delete=["a"])


@pytest.mark.parametrize("line", ["Deleted branch a.", "Deleted branch a (was 1)", "a"])
def test_branch_delete_raises_on_output_git_doesnt_print(line: str) -> None:
    git = FakeGit()
    git.respond(["-c", "core.abbrev=no", "branch"], stdout=line + "\n")
    with pytest.raises(GitError, match="printed"):
        branch(git, delete=["a"])


def test_branch_create_at_a_start_point_or_head(branches: Git, git_calls: list[GitCall]) -> None:
    branch(branches, create=CreateBranch("new", "ahead"))
    branch(branches, create=CreateBranch("here", Head()))

    assert tip(branches, "new") == tip(branches, "ahead")
    assert tip(branches, "here") == tip(branches, "main")
    assert [call[:2] for call in git_calls if call[0] != "cat-file"] == [["branch", "--quiet"]] * 2


def test_a_branch_to_create_starts_at_head_by_default(branches: Git) -> None:
    # Head() is in what's made, so a plan reads HEAD for it (see plan.head).
    assert CreateBranch("x") == CreateBranch("x", Head())
    branch(branches, create="by-name")
    switch(branches, create="switched", quiet=True)

    assert tip(branches, "by-name") == tip(branches, "main")
    assert tip(branches, "switched") == tip(branches, "main")


@pytest.mark.parametrize("track", [True, "inherit"])
def test_a_branch_tracking_heads_commit_is_refused(track: Literal[True, "inherit"]) -> None:
    # Head() is a commit (in a plan, its id), which tracks nothing: the current branch is
    # CurrentBranch().
    with pytest.raises(ValueError, match=r"CurrentBranch\(\)"):
        CreateBranch("x", Head(), track=track)
    with pytest.raises(ValueError, match=r"CurrentBranch\(\)"):
        CreateBranch("x", track=track)


def test_a_branch_tracking_the_current_branch(branches: Git) -> None:
    branch(branches, create=CreateBranch("follows", CurrentBranch(), track=True))

    assert upstream(branches, "follows") == [".", "refs/heads/main"]


def test_branch_create_refuses_an_existing_branch_unless_forced(branches: Git) -> None:
    with pytest.raises(GitError, match="already exists"):
        branch(branches, create=CreateBranch("merged", "ahead"))
    branch(branches, create=CreateBranch("merged", "ahead", force=True))
    assert tip(branches, "merged") == tip(branches, "ahead")


def test_branch_create_tracks_as_asked(branches: Git) -> None:
    branches.write_configs(ConfigSet("branch.autoSetupMerge", "always"))
    branch(branches, create=CreateBranch("tracking", "origin/topic", track=True))
    branch(branches, create=CreateBranch("inheriting", "tracking", track="inherit"))
    branch(branches, create=CreateBranch("untracked", "origin/topic", track=False))
    branch(branches, create=CreateBranch("by-config", "origin/topic"))

    assert upstream(branches, "tracking") == ["origin", "refs/heads/topic"]
    assert upstream(branches, "inheriting") == ["origin", "refs/heads/topic"]
    assert upstream(branches, "untracked") == ["", ""]
    assert upstream(branches, "by-config") == ["origin", "refs/heads/topic"]


def test_branch_create_reads_names_as_names(branches: Git) -> None:
    with pytest.raises(GitError, match="'--force' is not a valid branch name"):
        branch(branches, create=CreateBranch("--force", "main"))


def test_branch_move_moves_its_config(branches: Git) -> None:
    merged = tip(branches, "merged")
    branch(branches, move=MoveBranch("merged", "renamed"))

    assert tip(branches, "renamed") == merged and tip(branches, "merged") is None
    assert config_value(branches, "branch.renamed.note") == "kept until deleted"


def test_branch_move_refuses_an_existing_name_unless_forced(branches: Git) -> None:
    ahead = tip(branches, "ahead")
    with pytest.raises(GitError, match="already exists"):
        branch(branches, move=MoveBranch("ahead", "merged"))
    branch(branches, move=MoveBranch("ahead", "merged", force=True))
    assert tip(branches, "merged") == ahead and tip(branches, "ahead") is None


def test_branch_move_and_set_upstream_read_names_as_names(branches: Git) -> None:
    # A ref no branch command would make, which read as an option is an unknown one.
    update_ref(branches, [RefUpdate("refs/heads/-x", "main")])

    branch(branches, set_upstream=SetUpstream("-x", "origin/topic"))
    assert upstream(branches, "-x") == ["origin", "refs/heads/topic"]
    branch(branches, set_upstream=SetUpstream("-x", None))
    assert upstream(branches, "-x") == ["", ""]
    branch(branches, move=MoveBranch("-x", "renamed"))
    assert tip(branches, "renamed") == tip(branches, "main") and tip(branches, "-x") is None


def test_branch_set_upstream_and_unset_it(branches: Git, git_calls: list[GitCall]) -> None:
    branch(branches, set_upstream=SetUpstream("merged", "origin/topic"))
    assert upstream(branches, "merged") == ["origin", "refs/heads/topic"]
    branch(branches, set_upstream=SetUpstream("merged", None))
    assert upstream(branches, "merged") == ["", ""]
    assert [call[:2] for call in git_calls if call[0] == "branch"] == [
        ["branch", "--quiet"],
        ["branch", "--unset-upstream"],
    ]


def test_branch_set_upstream_raises_as_git_refuses(branches: Git) -> None:
    with pytest.raises(GitError, match="has no upstream"):
        branch(branches, set_upstream=SetUpstream("ahead", None))
    with pytest.raises(GitError, match="'missing' does not exist"):
        branch(branches, set_upstream=SetUpstream("missing", "origin/topic"))


@pytest.mark.parametrize("name", ["good", "a/b", "@"])
def test_check_ref_format(branches: Git, name: str, git_calls: list[GitCall]) -> None:
    assert check_ref_format(branches.read_only(), name)
    assert [call[:2] for call in git_calls] == [["check-ref-format", "--branch"]]


# "@{-1}" names a branch (previous), but isn't one's name.
@pytest.mark.parametrize("name", ["a..b", "HEAD", "-x", "", "a b", "x/", "@{-1}", "@{u}"])
def test_check_ref_format_no(branches: Git, name: str) -> None:
    assert not check_ref_format(branches, name)


def test_check_ref_format_raises_when_git_fails_otherwise() -> None:
    git = FakeGit()
    git.respond(["check-ref-format"], stderr="usage: git check-ref-format\n", returncode=129)
    with pytest.raises(GitError, match="usage"):
        check_ref_format(git, "a")


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize(
    "ref", ["refs/remotes/origin/HEAD", "refs/remotes/origin/dangling", "HEAD", "refs/heads/main"]
)
def test_symbolic_ref_reads_as_git_symbolic_ref(
    branches: Git, ref: str, short: bool, git_calls: list[GitCall]
) -> None:
    symbolic_ref(branches, "refs/remotes/origin/HEAD", "refs/remotes/origin/topic")
    # Pointing at a branch deleted since: git still names it.
    symbolic_ref(branches, "refs/remotes/origin/dangling", "refs/remotes/origin/gone")
    git_calls.clear()

    found = symbolic_ref(branches.read_only(), ref, short=short)

    assert len(git_calls) == 1
    expected = git_result(
        branches.directory, "symbolic-ref", "--quiet", *(["--short"] * short), ref
    )
    if expected.returncode == 1:  # not symbolic
        assert found is None
    else:
        assert found == expected.stdout.decode().removesuffix("\n")


def test_symbolic_ref_reads_none_for_a_detached_head_or_no_ref(branches: Git) -> None:
    assert symbolic_ref(branches, "refs/heads/nothing") is None
    switch(branches, "main", detach=True, quiet=True)
    assert symbolic_ref(branches, "HEAD") is None


def test_symbolic_ref_raises_where_git_fails(branches: Git) -> None:
    with pytest.raises(GitError, match="No such ref"):
        symbolic_ref(branches, "bad..name")


def test_symbolic_ref_takes_short_only_to_read_and_message_only_to_write(
    branches: Git, git_calls: list[GitCall]
) -> None:
    with pytest.raises(ValueError, match="short"):
        symbolic_ref(branches, "refs/x", "refs/heads/main", short=True)  # pyright: ignore[reportCallIssue]
    with pytest.raises(ValueError, match="message"):
        symbolic_ref(branches, "HEAD", message="m")  # pyright: ignore[reportCallIssue]
    assert git_calls == []


def test_branch_takes_exactly_one_mode(branches: Git, git_calls: list[GitCall]) -> None:
    with pytest.raises(ValueError, match="exactly one"):
        branch(branches, create=CreateBranch("x", Head()), delete="y")  # pyright: ignore[reportCallIssue]
    with pytest.raises(ValueError, match="exactly one"):
        branch(branches)  # pyright: ignore[reportCallIssue]
    assert git_calls == []


def test_branch_delete_takes_one_name_too(branches: Git) -> None:
    branch(branches, create=CreateBranch("gone", Head()))

    assert set(branch(branches, delete="gone").deleted) == {"gone"}


def test_delete_branches_takes_a_name_as_one_name(branches: Git) -> None:
    result = branch(branches, delete=DeleteBranches("merged"))

    assert set(result.deleted) == {"merged"}
    assert result.returncode == 0
