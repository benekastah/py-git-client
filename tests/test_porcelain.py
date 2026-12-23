"""The porcelain writes, against real git: what each switch does, and how a stop or a failure
is raised."""

import io
import shutil
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from conftest import read_blob, rev
from oracle import git_result

from git_client import (
    Amend,
    Ancestor,
    Backend,
    Commit,
    ConfigSet,
    ConflictError,
    CreateBranch,
    CurrentBranch,
    DetachedHeadError,
    EmptyCherryPickError,
    Git,
    GitError,
    Head,
    MergeKind,
    MergeResult,
    Message,
    Operation,
    OperationInProgressError,
    Parent,
    RebaseResult,
    Revisions,
    SequenceOperation,
    Signature,
    UnknownRevisionError,
    Unmerged,
    UnmergedPathsError,
    Untracked,
    Upstream,
    abort,
    add,
    am,
    branch,
    cherry_pick,
    commit,
    config_get,
    continue_,
    decode,
    format_patch,
    in_progress,
    merge,
    porcelain,
    rebase,
    reset,
    restore,
    rev_list,
    rev_parse,
    revert,
    sequence,
    skip,
    stash_pop,
    stash_push,
    status,
    switch,
    tag,
)
from git_client.client import git_run
from git_client.testing import FakeGit, GitCall

RepoFrom = Callable[[str, Callable[[Git], None]], Git]


def branches(git: Git) -> None:
    """From main (a: "a"): b changes a to "b", c adds c, ahead (on main) adds e; then main
    changes a to "m". So b conflicts with main, c doesn't, and ahead is main's fast-forward."""
    root = Path(git.directory)
    for name, path, text in (("b", "a", "b\n"), ("c", "c", "c\n")):
        switch(git, create=CreateBranch(name, "main"), quiet=True)
        (root / path).write_bytes(text.encode())
        add(git, [path])
        commit(git, name, quiet=True)
    switch(git, "main", quiet=True)
    (root / "a").write_bytes(b"m\n")
    commit(git, "m", quiet=True, all=True)
    switch(git, create=CreateBranch("ahead", Head()), quiet=True)
    (root / "e").write_bytes(b"e\n")
    add(git, ["e"])
    commit(git, "e", quiet=True)
    switch(git, "main", quiet=True)


@pytest.fixture
def repo(repo_from: RepoFrom) -> Git:
    return repo_from("porcelain", branches)


def head(git: Git) -> str:
    """HEAD's branch, or its commit when detached."""
    [found] = rev_parse(git, "HEAD", symbolic_full_name=True)
    return rev(git, "HEAD") if found in (None, "HEAD") else found


def text(git: Git, path: str) -> str:
    return (Path(git.directory) / path).read_text(encoding="utf-8")


def hook(git: Git, name: str, script: str) -> None:
    """Install a hook; hooks run in git's sh on every system."""
    path = Path(git.directory) / ".git" / "hooks" / name
    path.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    path.chmod(0o755)


# switch


def test_switch_moves_head_to_a_branch_returning_its_commit(repo: Git) -> None:
    assert switch(repo, "b") == rev(repo, "b")

    assert head(repo) == "refs/heads/b"
    assert text(repo, "a") == "b\n"


@pytest.mark.parametrize("warn", [True, False])
def test_switch_warns_of_a_tag_with_the_branchs_name_unless_told_not_to(
    repo: Git, capfd: pytest.CaptureFixture[str], warn: bool
) -> None:
    # git switch takes only a branch, so a tag of the same name can't be meant; git warns
    # all the same, unless core.warnAmbiguousRefs is off for the call.
    tag(repo, "b", "main")

    assert switch(repo, "b", quiet=True, inherit_output=True, warn_ambiguous_refs=warn) == rev(
        repo, "refs/heads/b"
    )

    warned = "warning: refname 'b' is ambiguous." in capfd.readouterr().err
    assert warned is warn
    assert head(repo) == "refs/heads/b"


def test_switch_to_an_orphan_branch_returns_no_commit(repo: Git) -> None:
    assert switch(repo, orphan="unborn") is None


def test_quiet_has_git_print_nothing(repo: Git, capfd: pytest.CaptureFixture[str]) -> None:
    # git's output is the test's, as with inherit_output it's the tool's.
    switch(repo, "b", inherit_output=True)
    assert "Switched to branch 'b'" in capfd.readouterr().err

    switch(repo, "main", quiet=True, inherit_output=True)
    reset(repo, Head(), quiet=True, inherit_output=True)
    merge(repo, "ahead", quiet=True, inherit_output=True)
    commit(repo, "quiet", allow_empty=True, quiet=True, inherit_output=True)
    assert capfd.readouterr() == ("", "")


def test_switch_detach_checks_out_a_commit(repo: Git) -> None:
    switch(repo, "b", detach=True)

    assert head(repo) == rev(repo, "b")


def test_switch_creates_a_branch_at_a_start_point(repo: Git) -> None:
    switch(repo, create=CreateBranch("new", "c"))

    assert head(repo) == "refs/heads/new"
    assert rev(repo, "new") == rev(repo, "c")


@pytest.mark.parametrize(
    ("setting", "track", "upstream"),
    [("always", False, ""), ("false", True, "refs/heads/c"), ("false", None, "")],
)
def test_switch_track_sets_the_new_branchs_upstream(
    repo: Git, setting: str, track: bool | None, upstream: str
) -> None:
    repo.write_configs(ConfigSet("branch.autoSetupMerge", setting))

    switch(repo, create=CreateBranch("new", "c", track=track))

    assert (config_get(repo, "branch.new.merge")["branch.new.merge"] or "") == upstream


def test_switch_creates_a_branch_at_head(repo: Git) -> None:
    switch(repo, create=CreateBranch("new", Head()))

    assert head(repo) == "refs/heads/new"
    assert rev(repo, "new") == rev(repo, "main")


def test_switch_force_create_moves_an_existing_branch(repo: Git) -> None:
    with pytest.raises(GitError, match="already exists"):
        switch(repo, create=CreateBranch("b", "c"))

    switch(repo, create=CreateBranch("b", "c", force=True))

    assert head(repo) == "refs/heads/b"
    assert rev(repo, "b") == rev(repo, "c")


def test_switch_create_inherits_the_start_points_upstream(repo: Git) -> None:
    repo.write_configs(
        ConfigSet("branch.c.remote", "."), ConfigSet("branch.c.merge", "refs/heads/b")
    )

    switch(repo, create=CreateBranch("new", "c", track="inherit"))

    assert config_get(repo, "branch.new.merge")["branch.new.merge"] == "refs/heads/b"


def test_switch_refuses_a_name_like_an_option(repo: Git) -> None:
    with pytest.raises(ValueError, match="isn't a name"):
        switch(repo, "--orphan=x")
    assert head(repo) == "refs/heads/main"


def test_switch_refuses_to_lose_changes_unless_forced(repo: Git) -> None:
    (Path(repo.directory) / "a").write_bytes(b"changed\n")

    with pytest.raises(GitError) as raised:
        switch(repo, "b")
    assert type(raised.value) is GitError
    assert "would be overwritten by checkout" in raised.value.stderr
    assert head(repo) == "refs/heads/main"

    switch(repo, "b", force=True)
    assert text(repo, "a") == "b\n"


def test_switch_keeps_an_untracked_file_in_the_way(repo: Git) -> None:
    (Path(repo.directory) / "c").write_bytes(b"mine\n")

    with pytest.raises(GitError, match="untracked working tree files would be overwritten"):
        switch(repo, "c")
    assert text(repo, "c") == "mine\n"


def test_switch_runs_the_post_checkout_hook(repo: Git) -> None:
    hook(repo, "post-checkout", 'echo "$3" > checked-out')

    switch(repo, "b")

    assert text(repo, "checked-out") == "1\n"


def test_switch_from_an_unborn_branch(repo: Git) -> None:
    switch(repo, orphan="unborn", quiet=True)

    switch(repo, "c")

    assert head(repo) == "refs/heads/c"


# reset


@pytest.mark.parametrize(
    ("mode", "index", "worktree"),
    [("soft", "m\n", "m\n"), ("mixed", "a\n", "m\n"), ("hard", "a\n", "a\n")],
)
def test_reset_modes_move_the_index_and_worktree(
    repo: Git, mode: str, index: str, worktree: str
) -> None:
    parent = rev(repo, "main~1")

    found = reset(repo, Ancestor("main", 1), mode=mode)  # pyright: ignore[reportArgumentType]

    assert rev(repo, "HEAD") == found == parent
    assert decode(read_blob(repo, rev(repo, ":a"))) == index
    assert text(repo, "a") == worktree


def test_reset_on_a_branch_with_no_commits_returns_none(repo: Git) -> None:
    switch(repo, orphan="unborn", quiet=True)
    (Path(repo.directory) / "new").write_bytes(b"new\n")
    add(repo, ["new"])

    assert reset(repo, Head()) is None
    assert status(repo).entries == (Untracked("new"),)


def test_reset_defaults_to_mixed_at_head(repo: Git) -> None:
    (Path(repo.directory) / "a").write_bytes(b"changed\n")
    add(repo, ["a"])

    assert reset(repo, Head(), quiet=True) == rev(repo, "main")

    assert decode(read_blob(repo, rev(repo, ":a"))) == "m\n"
    assert text(repo, "a") == "changed\n"


def test_reset_keep_refuses_to_lose_a_change(repo: Git) -> None:
    (Path(repo.directory) / "a").write_bytes(b"changed\n")

    with pytest.raises(GitError, match="not uptodate"):
        reset(repo, "b", mode="keep")
    assert rev(repo, "HEAD") == rev(repo, "main")

    reset(repo, "ahead", mode="keep")
    assert rev(repo, "HEAD") == rev(repo, "ahead")
    assert text(repo, "a") == "changed\n"


def test_reset_merge_keeps_an_unstaged_change(repo: Git) -> None:
    (Path(repo.directory) / "e").write_bytes(b"mine\n")
    add(repo, ["e"])
    (Path(repo.directory) / "a").write_bytes(b"changed\n")

    reset(repo, "ahead", mode="merge")

    assert rev(repo, "HEAD") == rev(repo, "ahead")
    assert text(repo, "a") == "changed\n"
    assert text(repo, "e") == "e\n"


def test_reset_reads_a_commit_that_is_also_a_path_as_a_commit(repo: Git) -> None:
    branch(repo, create=CreateBranch("a", Ancestor("main", 1)))

    reset(repo, "a", mode="hard")

    assert text(repo, "a") == "a\n"


def test_reset_refuses_a_commit_like_an_option(repo: Git) -> None:
    with pytest.raises(ValueError, match="-q"):
        reset(repo, "-q")


# merge


def test_merge_fast_forwards_only(repo: Git) -> None:
    ahead = rev(repo, "ahead")
    assert merge(repo, "ahead", ff="only") == MergeResult(ahead, MergeKind.FAST_FORWARD)
    assert rev(repo, "HEAD") == ahead

    with pytest.raises(GitError, match="Not possible to fast-forward"):
        merge(repo, "c", ff="only")


def test_merge_no_ff_makes_a_merge_commit_with_the_message(repo: Git) -> None:
    result = merge(repo, "ahead", ff="no", message="Merge ahead")

    assert result == MergeResult(rev(repo, "HEAD"), MergeKind.MERGE)
    assert rev(repo, "HEAD^2") == rev(repo, "ahead")
    assert last_message(repo) == "Merge ahead"


def test_merge_never_opens_an_editor_unless_asked(
    repo: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    edited = tmp_path / "edited"
    monkeypatch.setenv("GIT_EDITOR", f'echo edited > "{edited.as_posix()}" #')
    monkeypatch.setenv("GIT_MERGE_AUTOEDIT", "yes")

    merge(repo, "c")
    assert not edited.exists()
    assert rev_list(repo, Revisions("HEAD"), max_count=1)[0].subject == "Merge branch 'c'"

    reset(repo, Parent("HEAD"), mode="hard", quiet=True)
    merge(repo, "c", edit=True, inherit_output=True, stdout=subprocess.DEVNULL)
    assert edited.exists()


@pytest.mark.parametrize("write", [merge, revert])
def test_edit_needs_inherit_output(repo: Git, write: Callable[..., object]) -> None:
    # Else a terminal editor (e.g. vim) would wait for a terminal, forever without a timeout.
    with pytest.raises(ValueError, match="inherit_output"):
        write(repo, "c", edit=True)


def test_merge_of_a_commit_head_has_is_up_to_date(repo: Git) -> None:
    main = rev(repo, "main")

    assert merge(repo, Parent("HEAD")) == MergeResult(main, MergeKind.UP_TO_DATE)
    assert merge(repo, "main", ff="no") == MergeResult(main, MergeKind.UP_TO_DATE)


def test_merge_makes_a_merge_commit_where_it_cant_fast_forward(repo: Git) -> None:
    result = merge(repo, "c", inherit_output=True, stdout=subprocess.DEVNULL)

    assert result == MergeResult(rev(repo, "HEAD"), MergeKind.MERGE)
    assert rev(repo, "HEAD^1") == rev(repo, "main@{1}")
    assert rev(repo, "HEAD^2") == rev(repo, "c")


def test_merge_no_commit_is_a_merge_left_in_progress(repo: Git) -> None:
    main = rev(repo, "main")

    assert merge(repo, "c", no_commit=True) == MergeResult(main, MergeKind.MERGE)
    assert in_progress(repo) == {"merge"}
    # Nothing to stop before: a fast-forward makes no commit.
    abort(repo, "merge")
    assert merge(repo, "ahead", no_commit=True) == MergeResult(
        rev(repo, "ahead"), MergeKind.FAST_FORWARD
    )


def test_merge_of_an_annotated_tag_fast_forwards_to_its_commit(repo: Git) -> None:
    tag(repo, "v1", "ahead", annotate="v1")

    assert merge(repo, "v1", ff="only") == MergeResult(rev(repo, "ahead"), MergeKind.FAST_FORWARD)


def test_merge_conflict_raises_conflict_error(repo: Git) -> None:
    with pytest.raises(ConflictError) as raised:
        merge(repo, "b")

    assert "CONFLICT (content): Merge conflict in a" in raised.value.stdout
    assert any(isinstance(entry, Unmerged) for entry in status(repo).entries)
    abort(repo, "merge")
    assert not any(isinstance(entry, Unmerged) for entry in status(repo).entries)
    assert text(repo, "a") == "m\n"


def test_merge_keeps_an_untracked_file_in_the_way(repo: Git) -> None:
    (Path(repo.directory) / "c").write_bytes(b"mine\n")

    with pytest.raises(GitError) as raised:
        merge(repo, "c")
    assert type(raised.value) is GitError
    assert text(repo, "c") == "mine\n"


def test_merge_of_nothing_named_raises_unknown_revision(repo: Git) -> None:
    with pytest.raises(UnknownRevisionError):
        merge(repo, "nothing")


def test_merge_refuses_a_name_like_an_option(repo: Git) -> None:
    with pytest.raises(ValueError, match="isn't a name"):
        merge(repo, "--abort")


def test_merge_refused_by_its_hook_is_an_error(repo: Git) -> None:
    hook(repo, "pre-merge-commit", "echo no >&2; exit 1")

    with pytest.raises(GitError) as raised:
        merge(repo, "c")
    assert type(raised.value) is GitError
    assert raised.value.stderr.startswith("no\n")


# cherry-pick, revert, abort and skip


def test_cherry_pick_applies_each_commit_returning_them(repo: Git) -> None:
    picked = cherry_pick(repo, "c", "ahead")

    assert picked == [rev(repo, "HEAD~1"), rev(repo, "HEAD")]
    assert last_subjects(repo, 3) == "e\nc\nm"
    assert last_body(repo) == ""


def test_cherry_pick_record_origin_adds_the_line(repo: Git) -> None:
    cherry_pick(repo, "c", record_origin=True)

    assert last_body(repo) == f"(cherry picked from commit {rev(repo, 'c')})"


def test_cherry_pick_ff_fast_forwards(repo: Git) -> None:
    # A later date than the template's commits', or git would make the same commit again.
    assert cherry_pick(repo, "ahead", ff=True, committer=COMMITTER) == [rev(repo, "ahead")]
    assert rev(repo, "HEAD") == rev(repo, "ahead")


def test_cherry_pick_without_ff_makes_a_new_commit(repo: Git) -> None:
    # A later date than the template's commits', or git would make the same commit again.
    cherry_pick(repo, "ahead", committer=COMMITTER)
    assert rev(repo, "HEAD") != rev(repo, "ahead")
    assert rev(repo, "HEAD^") == rev(repo, "main@{1}")


def test_cherry_pick_allow_empty_keeps_an_empty_commit(repo: Git) -> None:
    commit(repo, "empty", quiet=True, allow_empty=True)
    empty = rev(repo, "HEAD")
    reset(repo, Parent("HEAD"), mode="hard", quiet=True)

    with pytest.raises(EmptyCherryPickError):
        cherry_pick(repo, empty)
    skip(repo, "cherry-pick")
    assert rev(repo, "HEAD") == rev(repo, "main")

    cherry_pick(repo, empty, allow_empty=True)
    assert rev_list(repo, Revisions("HEAD"), max_count=1)[0].subject == "empty"


@pytest.mark.parametrize("git_stacks", [False, True])  # its `cherry-pick -x --allow-empty`
def test_cherry_pick_of_a_change_already_made_stops_and_skip_goes_on(
    repo: Git, git_stacks: bool
) -> None:
    cherry_pick(repo, "c")

    with pytest.raises(EmptyCherryPickError) as raised:
        cherry_pick(repo, "c", "ahead", allow_empty=git_stacks, record_origin=git_stacks)

    assert raised.value.returncode == 1
    skip(repo, "cherry-pick")
    assert last_subjects(repo, 3) == "e\nc\nm"


def test_commit_of_a_conflict_resolved_to_nothing_in_a_pick_of_several_is_empty(
    repo: Git,
) -> None:
    # `git commit` in a stopped pick of several commits, not cherry-pick itself.
    with pytest.raises(ConflictError):
        cherry_pick(repo, "b", "c")
    restore(repo, ["a"], side="ours")
    add(repo, ["a"])

    with pytest.raises(EmptyCherryPickError):
        commit(repo, "resolved to nothing")
    skip(repo, "cherry-pick")
    assert last_subjects(repo, 2) == "c\nm"


def test_an_empty_commit_in_a_rebase_is_no_empty_cherry_pick(repo: Git) -> None:
    # git says the same "cherry-pick is now empty", but to skip it with `git rebase --skip`.
    cherry_pick(repo, "c")  # onto main, so c's commit makes no change on it
    with pytest.raises(GitError):
        git_run(
            repo,
            *("-c", "sequence.editor=true", "rebase", "-i", "--reapply-cherry-picks", "main", "c"),
        )

    with pytest.raises(GitError) as raised:
        commit(repo, "nothing")
    assert type(raised.value) is GitError
    assert "git rebase --skip" in raised.value.stderr


def test_cherry_pick_conflict_raises_and_skip_goes_on(repo: Git) -> None:
    with pytest.raises(ConflictError):
        cherry_pick(repo, "b", "c")

    assert skip(repo, "cherry-pick") == [rev(repo, "HEAD")]

    assert last_subjects(repo, 2) == "c\nm"


def test_abort_puts_back_what_a_cherry_pick_changed(repo: Git) -> None:
    with pytest.raises(ConflictError):
        cherry_pick(repo, "c", "b")

    abort(repo, "cherry-pick")

    assert rev(repo, "HEAD") == rev(repo, "main")


def test_abort_with_nothing_to_abort_raises(repo: Git) -> None:
    with pytest.raises(GitError, match="no cherry-pick or revert in progress") as raised:
        abort(repo, "cherry-pick")
    assert type(raised.value) is GitError


def _subjects(git: Git, count: int) -> list[str]:
    return [found.subject for found in rev_list(git, Revisions("HEAD"), max_count=count)]


def _resolve_a(git: Git) -> None:
    (Path(git.directory) / "a").write_bytes(b"resolved\n")
    add(git, ["a"])


def test_continue_goes_on_with_a_cherry_pick_once_resolved(repo: Git) -> None:
    with pytest.raises(ConflictError):
        cherry_pick(repo, "b", "c")
    _resolve_a(repo)

    # No editor opens: b's message is kept. Both commits are the continue's, b's resolved.
    assert continue_(repo, "cherry-pick") == [rev(repo, "HEAD~1"), rev(repo, "HEAD")]

    assert _subjects(repo, 3) == ["c", "b", "m"]
    assert in_progress(repo) == frozenset()


def test_continue_goes_on_with_a_rebase_once_resolved(repo: Git) -> None:
    with pytest.raises(ConflictError):
        rebase(repo, "main", "b")
    _resolve_a(repo)

    assert continue_(repo, "rebase") == RebaseResult(rev(repo, "b"))

    assert not rebasing(repo)
    assert _subjects(repo, 2) == ["b", "m"]


def test_continue_commits_a_merge_once_resolved(repo: Git) -> None:
    with pytest.raises(ConflictError):
        merge(repo, "b")
    _resolve_a(repo)

    assert continue_(repo, "merge") == MergeResult(rev(repo, "HEAD"), MergeKind.MERGE)

    [merged] = rev_list(repo, Revisions("HEAD"), max_count=1)
    assert len(merged.parents) == 2


def test_continue_is_sequence_with_continue(repo: Git, git_calls: list[GitCall]) -> None:
    with pytest.raises(ConflictError):
        cherry_pick(repo, "b")
    _resolve_a(repo)
    git_calls.clear()

    sequence(repo, "cherry-pick", "continue")

    assert [call for call in git_calls if call[:1] == ["cherry-pick"]] == [
        ["cherry-pick", "--continue"]
    ]


def test_abort_puts_back_what_a_rebase_changed(repo: Git) -> None:
    before = rev_parse(repo, "b")
    with pytest.raises(ConflictError):
        rebase(repo, "main", "b")

    assert abort(repo, "rebase") is None

    assert not rebasing(repo)
    assert rev_parse(repo, "b") == before


def test_skip_goes_on_past_the_commit_a_rebase_stopped_at(repo: Git) -> None:
    with pytest.raises(ConflictError):
        rebase(repo, "main", "b")

    assert skip(repo, "rebase") == RebaseResult(rev(repo, "main"))

    assert not rebasing(repo)
    assert rev_parse(repo, "b") == rev_parse(repo, "main")


def test_continue_goes_on_with_a_revert_once_resolved(repo: Git) -> None:
    with pytest.raises(ConflictError):
        revert(repo, "b")
    _resolve_a(repo)

    assert continue_(repo, "revert") == [rev(repo, "HEAD")]

    assert _subjects(repo, 2) == ['Revert "b"', "m"]
    assert in_progress(repo) == frozenset()


def _stopped_am(git: Git) -> None:
    """An am of b's patch, stopped on main, whose a it doesn't apply to."""
    mailbox = format_patch(git, Revisions("b", "main"))
    with pytest.raises(GitError):
        am(git, mailbox)
    assert in_progress(git) == {"am"}


def test_continue_goes_on_with_an_am_once_resolved(repo: Git) -> None:
    _stopped_am(repo)
    _resolve_a(repo)

    assert continue_(repo, "am") == [rev(repo, "HEAD")]

    assert _subjects(repo, 2) == ["b", "m"]
    assert in_progress(repo) == frozenset()


@pytest.mark.parametrize(("action", "made"), [(abort, None), (skip, [])])
def test_abort_and_skip_end_an_am_leaving_head(
    repo: Git, action: Callable[[Git, SequenceOperation], object], made: list[str] | None
) -> None:
    before = rev(repo, "HEAD")
    _stopped_am(repo)

    assert action(repo, "am") == made

    assert in_progress(repo) == frozenset()
    assert rev(repo, "HEAD") == before


@pytest.mark.parametrize(
    ("write", "args", "options"),
    [
        (merge, ("b",), {}),
        (merge, (), {"quiet": True}),
        (cherry_pick, ("b",), {}),
        (revert, ("b",), {}),
        (rebase, ("main",), {}),
        (rebase, (), {"rebase_merges": False}),
        (am, (b"x",), {}),
    ],
)  # fmt: skip
def test_an_action_takes_none_of_the_operations_own_arguments(
    repo: Git,
    write: Callable[..., object],
    args: tuple[object, ...],
    options: dict[str, object],
) -> None:
    with pytest.raises(ValueError, match="--abort takes none of"):
        write(repo, *args, **options, action="abort")


@pytest.mark.parametrize("write", [merge, am])
def test_an_operation_needs_what_it_works_on_or_an_action(
    repo: Git, write: Callable[..., object]
) -> None:
    with pytest.raises(ValueError, match="or an action"):
        write(repo)


def test_rebase_takes_an_upstream_and_a_branch(repo: Git, git_calls: list[GitCall]) -> None:
    # git would take the current branch, or its upstream, for one left out.
    with pytest.raises(ValueError, match=r"takes an upstream .*Upstream\(CurrentBranch\(\)\)"):
        rebase(repo, None, "b")
    with pytest.raises(ValueError, match=r"takes a branch: CurrentBranch\(\)"):
        rebase(repo, "main", None)  # pyright: ignore[reportArgumentType]
    with pytest.raises(ValueError, match=r"takes a branch: CurrentBranch\(\)"):
        rebase(repo, None, None, root=True)  # pyright: ignore[reportArgumentType]
    assert git_calls == []


def _rewritten_upstream(git: Git) -> None:
    """main at "first", "B"; topic from it, tracking main (a CreateBranch at Head(), as git
    takes HEAD's branch to track), with "T"; then main rewritten: "B" replaced by "B2"."""
    root = Path(git.directory)
    for name, subject in (("b", "B"), ("t", "T"), ("b2", "B2")):
        if subject == "T":
            switch(git, create=CreateBranch("topic", CurrentBranch(), track=True), quiet=True)
        elif subject == "B2":
            switch(git, "main", quiet=True)
            reset(git, Parent(Head()), mode="hard", quiet=True)
        (root / name).write_bytes(f"{name}\n".encode())
        add(git, [name])
        commit(git, subject, quiet=True)
    switch(git, "topic", quiet=True)


def _history(git: Git) -> list[str]:
    """HEAD's commits' subjects, newest first."""
    return [found.subject for found in rev_list(git, Revisions("HEAD"))]


def test_rebase_of_the_current_branch_onto_its_upstream_is_git_rebase_alone(
    repo_from: RepoFrom, tmp_path: Path
) -> None:
    git = repo_from("rewritten-upstream", _rewritten_upstream)
    assert config_get(git, "branch.topic.merge") == {"branch.topic.merge": "refs/heads/main"}
    gits = shutil.copytree(git.directory, tmp_path / "gits")
    explicit = Git(shutil.copytree(git.directory, tmp_path / "explicit"))

    rebase(git, Upstream(CurrentBranch()), CurrentBranch())
    assert git_result(gits, "rebase").returncode == 0
    rebase(explicit, Upstream(CurrentBranch()), "topic")

    # git's own form, given neither, finds the fork point in main's reflog: "B" was main's,
    # so it's dropped, as main dropped it. Given @{upstream}, git looks for none.
    assert _history(git) == _history(Git(gits)) == ["T", "B2", "first"]
    assert _history(explicit) == ["T", "B", "B2", "first"]
    assert head(git) == "refs/heads/topic"


def test_rebase_of_the_current_branch_refuses_a_detached_head(
    repo: Git, git_calls: list[GitCall]
) -> None:
    switch(repo, "main", detach=True, quiet=True)
    git_calls.clear()
    with pytest.raises(DetachedHeadError):
        rebase(repo, "main", CurrentBranch())
    assert git_calls == []


def test_switch_refuses_the_current_branch_before_git_runs(
    repo: Git, git_calls: list[GitCall]
) -> None:
    # It would be "HEAD", which git refuses: a branch is expected.
    with pytest.raises(ValueError, match=r"switch to CurrentBranch\(\)"):
        switch(repo, CurrentBranch())
    assert git_calls == []


def test_reset_and_tag_default_to_head(repo: Git) -> None:
    commit(repo, "second", allow_empty=True, quiet=True)
    (Path(repo.directory) / "a").write_bytes(b"changed\n")
    add(repo, ["a"])

    assert reset(repo) == rev(repo, "main")  # git reset: the index, at HEAD
    tag(repo, "here")

    assert status(repo).entries != ()
    assert rev(repo, "here") == rev(repo, "main")


def test_rebase_from_the_root_takes_no_upstream(repo: Git) -> None:
    with pytest.raises(ValueError, match="takes no upstream"):
        rebase(repo, "main", CurrentBranch(), root=True)


def test_continue_with_the_editor_needs_the_terminal(repo: Git) -> None:
    with pytest.raises(ValueError, match="inherit_output"):
        continue_(repo, "merge", edit=True)


def test_continue_returns_every_commit_it_made_however_many(repo: Git) -> None:
    # More than the first 8 it asks for, as it can't tell how many are left.
    switch(repo, create=CreateBranch("many", "main"), quiet=True)
    for n in range(10):
        commit(repo, f"many {n}", allow_empty=True, quiet=True)
    many = [found.id for found in rev_list(repo, Revisions("many", exclude="main"), reverse=True)]
    before = switch(repo, "main", quiet=True)
    assert before is not None
    with pytest.raises(ConflictError):
        cherry_pick(repo, "b", *many, allow_empty=True)
    _resolve_a(repo)

    made = continue_(repo, "cherry-pick")

    assert len(made) == 11
    assert made == [
        found.id for found in rev_list(repo, Revisions("HEAD", exclude=before), reverse=True)
    ]


def test_revert_returns_each_reverting_commit_oldest_first(repo: Git) -> None:
    made = revert(repo, "HEAD", Ancestor("HEAD", 1))

    assert made == [rev(repo, "HEAD~1"), rev(repo, "HEAD")]
    assert _subjects(repo, 2) == ['Revert "first"', 'Revert "m"']


def test_am_returns_every_commit_it_made_however_many(repo: Git) -> None:
    # More than the first 8 it asks for, as it doesn't count the patches.
    switch(repo, create=CreateBranch("many", "main"), quiet=True)
    for n in range(10):
        (Path(repo.directory) / f"many{n}").write_bytes(b"x\n")
        add(repo, [f"many{n}"])
        commit(repo, f"many {n}", quiet=True)
    mailbox = format_patch(repo, Revisions("many", exclude="main"))
    before = switch(repo, "main", quiet=True)
    assert before is not None

    made = am(repo, mailbox)

    assert made == [
        found.id for found in rev_list(repo, Revisions("HEAD", exclude=before), reverse=True)
    ]
    assert len(made) == 10


def test_am_returns_each_commit_it_made_oldest_first(repo: Git) -> None:
    mailbox = format_patch(repo, Revisions("ahead", exclude="main"))
    reset(repo, Parent("HEAD"), mode="hard", quiet=True)
    commit(repo, "elsewhere", allow_empty=True, quiet=True)

    assert am(repo, mailbox) == [rev(repo, "HEAD")]
    assert _subjects(repo, 2) == ["e", "elsewhere"]


@pytest.mark.parametrize("backend", list(Backend))
def test_each_result_is_the_same_whatever_the_backend(repo: Git, backend: Backend) -> None:
    git = Git(repo.directory, backend=backend)
    main = rev(git, "main")

    assert merge(git, "c", no_commit=True) == MergeResult(main, MergeKind.MERGE)
    abort(git, "merge")
    assert merge(git, "ahead", ff="only") == MergeResult(rev(git, "ahead"), MergeKind.FAST_FORWARD)
    assert merge(git, "main") == MergeResult(rev(git, "ahead"), MergeKind.UP_TO_DATE)
    assert reset(git, main, mode="hard") == main
    assert cherry_pick(git, "c") == [rev(git, "HEAD")]
    assert commit(git, "empty", allow_empty=True) == rev(git, "HEAD")
    assert switch(git, "c") == rev(git, "c")
    assert rebase(git, "main", CurrentBranch()) == RebaseResult(rev(git, "c"))


def test_a_writes_reads_start_no_process_where_libgit2_answers(
    repo: Git, git_calls: list[GitCall]
) -> None:
    merge(repo, "ahead")
    cherry_pick(repo, "c")
    rebase(repo, "main", "c", update_refs=False, onto="ahead")

    assert [call[0] for call in git_calls] == ["merge", "cherry-pick", "-c"]
    git_calls.clear()

    # Which branches a rebase moves: in-process too.
    rebase(repo, "main", "c")
    assert [call[0] for call in git_calls] == ["rebase"]


@pytest.mark.parametrize("write", [cherry_pick, revert])
def test_cherry_pick_and_revert_refuse_a_commit_like_an_option(
    repo: Git, write: Callable[..., object]
) -> None:
    with pytest.raises(ValueError, match="--quit"):
        write(repo, "c", "--quit")
    with pytest.raises(ValueError, match="no commits"):
        write(repo)


def test_revert_makes_the_reverting_commit_without_an_editor(
    repo: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    edited = tmp_path / "edited"
    monkeypatch.setenv("GIT_EDITOR", f'echo edited > "{edited.as_posix()}" #')

    assert revert(repo, "HEAD") == [rev(repo, "HEAD")]

    assert not edited.exists()
    assert rev_list(repo, Revisions("HEAD"), max_count=1)[0].subject == 'Revert "m"'
    assert text(repo, "a") == "a\n"

    revert(repo, "HEAD", edit=True, inherit_output=True, stdout=subprocess.DEVNULL)
    assert edited.exists()


def test_revert_conflict_raises_conflict_error(repo: Git) -> None:
    switch(repo, "b", quiet=True)
    (Path(repo.directory) / "a").write_bytes(b"later\n")
    commit(repo, "later", quiet=True, all=True)

    with pytest.raises(ConflictError):
        revert(repo, Ancestor("HEAD", 1))
    abort(repo, "revert")
    assert text(repo, "a") == "later\n"


# commit


@pytest.mark.parametrize("text", ["a\0b", b"a\0b"])
def test_a_message_refuses_a_nul(repo: Git, text: str | bytes, git_calls: list[GitCall]) -> None:
    with pytest.raises(ValueError, match="NUL"):
        Message(text)
    with pytest.raises(ValueError, match="NUL"):
        commit(repo, text)
    assert git_calls == []


def test_commit_all_commits_tracked_changes_alone(repo: Git) -> None:
    (Path(repo.directory) / "a").write_bytes(b"changed\n")
    (Path(repo.directory) / "new").write_bytes(b"untracked\n")

    assert commit(repo, "WIP", all=True, quiet=True) == rev(repo, "HEAD")

    assert last_message(repo) == "WIP"
    assert decode(read_blob(repo, rev(repo, "HEAD:a"))) == "changed\n"
    assert status(repo).entries == (Untracked("new"),)


def test_commit_of_nothing_raises_unless_empty_allowed(repo: Git) -> None:
    with pytest.raises(GitError) as raised:
        commit(repo, "nothing")
    assert "nothing to commit" in raised.value.stdout

    commit(repo, "empty", allow_empty=True)
    assert rev_list(repo, Revisions("HEAD"), max_count=1)[0].subject == "empty"


def test_commit_amend_keeps_or_replaces_the_message(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    (Path(repo.directory) / "a").write_bytes(b"changed\n")
    add(repo, ["a"])
    monkeypatch.setenv("GIT_EDITOR", "false")  # which would fail it

    commit(repo, amend=Amend(no_edit=True))
    assert rev_list(repo, Revisions("HEAD"), max_count=1)[0].subject == "m"
    assert rev(repo, "HEAD^") == rev(repo, "main@{1}^")

    commit(repo, "reworded", amend=True)
    assert rev_list(repo, Revisions("HEAD"), max_count=1)[0].subject == "reworded"


def test_commit_needs_a_message_unless_amending_with_no_edit(repo: Git) -> None:
    for amend in (False, True, Amend()):
        with pytest.raises(ValueError, match="message"):
            commit(repo, amend=amend)
    with pytest.raises(ValueError, match="no_edit"):
        commit(repo, "m", amend=Amend(no_edit=True))


@pytest.mark.parametrize("name", ["pre-commit", "commit-msg"])
def test_commit_refused_by_a_hook_is_an_error_unless_no_verify(repo: Git, name: str) -> None:
    hook(repo, name, "exit 1")

    with pytest.raises(GitError):
        commit(repo, "hooked", allow_empty=True)
    assert rev_list(repo, Revisions("HEAD"), max_count=1)[0].subject == "m"

    commit(repo, "hooked", allow_empty=True, no_verify=True)
    assert rev_list(repo, Revisions("HEAD"), max_count=1)[0].subject == "hooked"


def test_commit_message_like_an_option_is_the_message(repo: Git) -> None:
    commit(repo, "--amend", allow_empty=True)
    assert rev_list(repo, Revisions("HEAD"), max_count=1)[0].subject == "--amend"


def test_commit_on_an_unborn_branch(repo: Git) -> None:
    switch(repo, orphan="unborn", quiet=True)
    (Path(repo.directory) / "a").write_bytes(b"root\n")
    add(repo, ["a"])

    assert commit(repo, "root") == rev(repo, "unborn")

    assert rev_list(repo, Revisions("unborn"), count=True) == 1


def test_commit_in_detached_head(repo: Git) -> None:
    switch(repo, "main", quiet=True, detach=True)

    commit(repo, "detached", allow_empty=True)

    assert rev(repo, "HEAD^") == rev(repo, "main")


# inherit_output


def test_inherit_output_shows_gits_output_and_returns_the_same(repo: Git, tmp_path: Path) -> None:
    printed = tmp_path / "printed"
    with printed.open("wb") as stdout:
        made = commit(repo, "shown", allow_empty=True, inherit_output=True, stdout=stdout)

    assert made == rev(repo, "HEAD")
    assert "shown" in printed.read_text(encoding="utf-8")


def test_stdout_needs_inherit_output(repo: Git) -> None:
    with pytest.raises(ValueError, match="inherit_output"):
        switch(repo, "b", stdout=io.BytesIO())


def test_inherited_conflict_raises_conflict_error(repo: Git) -> None:
    # From a subdirectory, the conflict in the one above it.
    (Path(repo.directory) / "sub").mkdir()
    with pytest.raises(ConflictError) as raised:
        merge(
            Git(Path(repo.directory) / "sub"), "b", inherit_output=True, stdout=subprocess.DEVNULL
        )

    assert raised.value.returncode == 1
    assert raised.value.stdout == raised.value.stderr == ""


def test_inherited_skip_that_stops_at_the_next_conflict_raises_conflict_error(repo: Git) -> None:
    switch(repo, create=CreateBranch("b2", "b"), quiet=True)
    (Path(repo.directory) / "a").write_bytes(b"b2\n")
    commit(repo, "b2", quiet=True, all=True)
    switch(repo, "main", quiet=True)
    with pytest.raises(ConflictError):
        cherry_pick(repo, "b", "b2", inherit_output=True, stdout=subprocess.DEVNULL)

    with pytest.raises(ConflictError):
        skip(repo, "cherry-pick", inherit_output=True, stdout=subprocess.DEVNULL)
    assert rev(repo, "CHERRY_PICK_HEAD") == rev(repo, "b2")


def test_inherited_stop_without_a_conflict_raises_git_error(repo: Git) -> None:
    hook(repo, "pre-merge-commit", "exit 1")

    with pytest.raises(GitError) as raised:
        merge(repo, "c", inherit_output=True, stdout=subprocess.DEVNULL)

    assert type(raised.value) is GitError
    assert raised.value.returncode == 1


def test_inherited_refusal_over_an_earlier_conflict_raises_git_error(repo: Git) -> None:
    with pytest.raises(ConflictError):
        merge(repo, "b")

    with pytest.raises(GitError) as raised:
        merge(repo, "c", inherit_output=True, stdout=subprocess.DEVNULL)

    assert type(raised.value) is GitError
    assert raised.value.returncode == 128


# Through the client's process


def test_each_write_starts_one_process_through_the_client(
    repo: Git, git_calls: list[GitCall]
) -> None:
    switch(repo, "b", quiet=True)

    assert [(call[0], call.program) for call in git_calls] == [("switch", repo.program)]


ZEROS = "0" * 40
HEAD = "1" * 40
B = "2" * 40
MERGED = "3" * 40


def test_fake_git_answers_a_write() -> None:
    git = FakeGit()
    git.respond(["cat-file", "--batch-check"], f"{ZEROS} missing\n{HEAD} commit 1\n{B} commit 1\n")
    git.respond(["merge"], stdout="CONFLICT (content): Merge conflict in a\n", returncode=1)

    with pytest.raises(ConflictError):
        merge(git, "b")
    assert [command[0] for command in git.commands] == ["cat-file", "merge"]
    assert git.calls[0].input == f"{ZEROS}\nHEAD\nb^{{commit}}\n".encode()


def test_fake_git_answers_a_writes_reads_before_and_after_it() -> None:
    git = FakeGit()
    check = ["cat-file", "--batch-check"]
    git.respond(check, f"{ZEROS} missing\n{HEAD} commit 1\n{B} commit 1\n", once=True)
    git.respond(check, f"{ZEROS} missing\n{MERGED} commit 1\n")
    git.respond(["merge"])

    assert merge(git, "b") == MergeResult(MERGED, MergeKind.MERGE)
    assert [call.input for call in git.calls if call.args == check] == [
        f"{ZEROS}\nHEAD\nb^{{commit}}\n".encode(),
        f"{ZEROS}\nHEAD\n".encode(),
    ]


def test_fake_git_answers_an_inherited_stop_with_the_unmerged_paths() -> None:
    git = FakeGit()
    git.respond(["cat-file", "--batch-check"], f"{ZEROS} missing\n{HEAD} commit 1\n")
    git.respond(["cherry-pick"], returncode=1)
    git.respond(["ls-files", "--unmerged", "-z", "--", ":/"], stdout="100644 x 1\ta\0")

    with pytest.raises(ConflictError):
        cherry_pick(git, "b", inherit_output=True)


# rebase


def chain(git: Git) -> None:
    """branches(), then x on main and y on x, each adding a file of its name."""
    branches(git)
    for name in ("x", "y"):
        switch(git, create=CreateBranch(name, Head()), quiet=True)
        (Path(git.directory) / name).write_bytes(f"{name}\n".encode())
        add(git, [name])
        commit(git, name, quiet=True)
    switch(git, "main", quiet=True)


@pytest.fixture
def chained(repo_from: RepoFrom) -> Git:
    return repo_from("porcelain-chain", chain)


def last_subjects(git: Git, count: int) -> str:
    """The subjects of HEAD's last `count` commits, a line each, newest first."""
    return "\n".join(commit.subject for commit in rev_list(git, Revisions("HEAD"), max_count=count))


def last_message(git: Git) -> str:
    """HEAD's commit message, without the newlines it ends in."""
    message = rev_list(git, Revisions("HEAD"), max_count=1, messages=True)[0].message
    assert message is not None  # asked for
    return message.rstrip("\n")


def last_body(git: Git) -> str:
    """HEAD's commit message after its first blank line, without the newlines it ends in: its
    body, for these tests' messages, whose subject is one line."""
    return last_message(git).partition("\n\n")[2]


def subjects(git: Git, revision: str) -> str:
    return "\n".join(commit.subject for commit in rev_list(git, Revisions(revision)))


def rebasing(git: Git) -> bool:
    return rev_parse(git, git_path=["rebase-merge"])[0].exists()


def test_rebase_onto_moves_the_branch(chained: Git) -> None:
    result = rebase(chained, "x", "y", onto="ahead")

    assert result == RebaseResult(rev(chained, "y"))  # x isn't in what's replayed
    assert subjects(chained, "y") == "y\ne\nm\nfirst"
    assert head(chained) == "refs/heads/y"


@pytest.mark.needs_git(2, 38, reason="--update-refs")
def test_rebase_update_refs_moves_the_branches_between(chained: Git) -> None:
    result = rebase(chained, "main", "y", onto="ahead", update_refs=True)

    assert result == RebaseResult(rev(chained, "y"), {"refs/heads/x": rev(chained, "x")})
    assert subjects(chained, "x") == "x\ne\nm\nfirst"


@pytest.mark.needs_git(2, 38, reason="--update-refs")
def test_a_detached_rebase_returns_every_branch_it_moved(chained: Git) -> None:
    switch(chained, "y", detach=True, quiet=True)
    before = {name: rev(chained, name) for name in ("x", "y", "main")}

    result = rebase(chained, "main", Head(), onto="ahead", update_refs=True)

    moved = {
        f"refs/heads/{name}": rev(chained, name)
        for name, old in before.items()
        if rev(chained, name) != old
    }
    assert "refs/heads/x" in moved  # HEAD's branch is none, so every moved branch is listed
    assert result == RebaseResult(rev(chained, "HEAD"), moved)


@pytest.mark.needs_git(2, 38, reason="--update-refs")
def test_rebase_update_refs_as_the_config_says_returns_what_it_moved(chained: Git) -> None:
    chained.write_configs(ConfigSet("rebase.updateRefs", "true"))
    switch(chained, "y", quiet=True)

    result = rebase(chained, "main", CurrentBranch(), onto="ahead")

    assert result == RebaseResult(rev(chained, "y"), {"refs/heads/x": rev(chained, "x")})


@pytest.mark.needs_git(2, 38, reason="--update-refs")
def test_a_stopped_rebase_moves_the_branches_as_it_finishes(chained: Git) -> None:
    x = rev(chained, "x")
    stopped = rebase(chained, "main", "y", onto="ahead", update_refs=True, stop_at=[x])
    assert stopped == RebaseResult(rev(chained, "HEAD"))  # x's copy, the branch not moved yet
    assert rev(chained, "x") == x

    result = continue_(chained, "rebase")

    assert result == RebaseResult(rev(chained, "y"), {"refs/heads/x": rev(chained, "x")})
    assert rev(chained, "x") == stopped.head


def test_rebase_without_update_refs_leaves_them_whatever_the_config(chained: Git) -> None:
    chained.write_configs(ConfigSet("rebase.updateRefs", "true"))
    x = rev(chained, "x")

    result = rebase(chained, "main", "y", onto="ahead", update_refs=False)

    assert result == RebaseResult(rev(chained, "y"))
    assert rev(chained, "x") == x
    assert subjects(chained, "y") == "y\nx\ne\nm\nfirst"


def test_rebase_update_refs_raises_before_git_2_38(
    chained: Git, git_version: tuple[int, int, int]
) -> None:
    if git_version >= (2, 38):
        pytest.skip("git 2.38 has --update-refs")
    with pytest.raises(GitError):
        rebase(chained, "main", "y", onto="ahead", update_refs=True)


def test_rebase_conflict_raises_conflict_error(repo: Git) -> None:
    with pytest.raises(ConflictError) as raised:
        rebase(repo, "main", "b")

    assert "CONFLICT (content): Merge conflict in a" in raised.value.stdout
    assert rebasing(repo)


def test_inherited_rebase_conflict_raises_conflict_error(repo: Git) -> None:
    with pytest.raises(ConflictError):
        rebase(repo, "main", "b", inherit_output=True, stdout=subprocess.DEVNULL)
    assert rebasing(repo)


def test_rebase_refuses_a_dirty_worktree(repo: Git) -> None:
    (Path(repo.directory) / "a").write_bytes(b"changed\n")

    with pytest.raises(GitError) as raised:
        rebase(repo, "main", "b")
    assert type(raised.value) is GitError
    assert not rebasing(repo)


def test_rebase_refused_by_its_hook_is_an_error(repo: Git) -> None:
    hook(repo, "pre-rebase", "exit 1")

    with pytest.raises(GitError, match="pre-rebase hook refused"):
        rebase(repo, "main", "c")


def test_rebase_refuses_to_recreate_merges_with_the_apply_backend(repo: Git) -> None:
    with pytest.raises(ValueError, match="merge backend"):
        rebase(repo, "main", CurrentBranch(), apply=True, rebase_merges=True)
    assert not rebasing(repo)


def test_rebase_refuses_names_like_options(repo: Git) -> None:
    with pytest.raises(ValueError, match="isn't a name"):
        rebase(repo, "--root", CurrentBranch())
    with pytest.raises(ValueError, match="isn't a name"):
        rebase(repo, "main", "--root")
    with pytest.raises(ValueError, match="isn't a name"):
        rebase(repo, "main", CurrentBranch(), onto="--root")
    assert not rebasing(repo)
    assert head(repo) == "refs/heads/main"


@pytest.mark.parametrize("abbreviate", ["false", "true"])
def test_rebase_stops_at_a_commit_to_edit(chained: Git, abbreviate: str) -> None:
    chained.write_configs(
        ConfigSet("rebase.abbreviateCommands", abbreviate),
        # Which stop_at turns off (--no-autosquash): the fixup below stays where it is.
        ConfigSet("rebase.autoSquash", "true"),
    )
    switch(chained, "y", quiet=True)
    commit(chained, "fixup! x", quiet=True, allow_empty=True)
    x = rev(chained, "x")

    assert rebase(chained, "main", CurrentBranch(), stop_at=[x, x]) == RebaseResult(x)

    assert rebasing(chained)
    assert rev(chained, "HEAD") == x
    commit(chained, "x amended", quiet=True, amend=True)
    continue_(chained, "rebase")
    assert subjects(chained, "y") == "fixup! x\ny\nx amended\nm\nfirst"


def test_rebase_root_stops_at_the_root(chained: Git) -> None:
    [root] = [found.id for found in rev_list(chained, Revisions("HEAD")) if not found.parents]

    rebase(chained, None, CurrentBranch(), root=True, stop_at=[root])

    assert rev(chained, "HEAD") == root
    assert rebasing(chained)


def test_rebase_stop_at_a_commit_outside_it_raises(chained: Git) -> None:
    with pytest.raises(GitError):
        rebase(chained, "main", "y", stop_at=[rev(chained, "c")])

    assert not rebasing(chained)
    assert subjects(chained, "y") == "y\nx\nm\nfirst"


def test_rebase_stop_at_an_id_of_nothing_raises_though_it_begins_like_a_commit(
    chained: Git,
) -> None:
    x = rev(chained, "x")
    made_up = x[:7] + ("0" if x[7] != "0" else "1") * (len(x) - 7)

    with pytest.raises(GitError):
        rebase(chained, "main", "y", stop_at=[made_up])

    assert not rebasing(chained)


def test_rebase_stops_at_each_commit_in_turn(chained: Git) -> None:
    x, y = rev(chained, "x"), rev(chained, "y")

    rebase(chained, "main", "y", stop_at=[y, x])

    assert rev(chained, "HEAD") == x
    continue_(chained, "rebase")
    assert rev(chained, "HEAD") == y
    assert rebasing(chained)


def test_rebase_runs_its_editor_from_a_path_the_shell_must_quote(
    chained: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "a b's $x"
    directory.mkdir()
    editor = directory / "_sequence_editor.py"
    shutil.copy(porcelain._SEQUENCE_EDITOR, editor)  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(porcelain, "_SEQUENCE_EDITOR", editor.as_posix())
    x = rev(chained, "x")

    rebase(chained, "main", "y", stop_at=[x])

    assert rev(chained, "HEAD") == x


def test_rebase_stop_at_needs_full_ids(chained: Git) -> None:
    with pytest.raises(ValueError, match="full"):
        rebase(chained, "main", CurrentBranch(), stop_at=["x"])


def test_rebase_refuses_a_stop_at_that_isnt_a_sequence(
    chained: Git, git_calls: list[GitCall]
) -> None:
    # stop_at is read twice: each id is checked, then the editor's arguments are built from
    # them. A generator would be empty the second time, so the rebase would run through to
    # the tip with no stop at all.
    x = rev(chained, "x")
    git_calls.clear()

    with pytest.raises(TypeError, match="sequence"):
        rebase(chained, "main", CurrentBranch(), stop_at=(commit for commit in [x]))  # pyright: ignore[reportArgumentType]

    assert git_calls == []
    assert not rebasing(chained)
    assert rev(chained, "HEAD") == rev(chained, "main")


# Another operation in progress: git refuses to start, saying so (exit status 128)


def merging(git: Git) -> None:
    with pytest.raises(ConflictError):
        merge(git, "b")


def merged(git: Git) -> None:
    """A merge whose conflict is resolved and staged, but not committed."""
    merging(git)
    add(git, ["a"])


def cherry_picking(git: Git) -> None:
    with pytest.raises(ConflictError):
        cherry_pick(git, "b")


def cherry_picked(git: Git) -> None:
    cherry_picking(git)
    add(git, ["a"])


def picking_several(git: Git) -> None:
    with pytest.raises(ConflictError):
        cherry_pick(git, "b", "c")


def reverting(git: Git, *commits: str) -> None:
    switch(git, create=CreateBranch("b2", "b"))
    (Path(git.directory) / "a").write_bytes(b"b2\n")
    commit(git, "b2", quiet=True, all=True)
    with pytest.raises(ConflictError):
        revert(git, "b", *commits)


def reverting_several(git: Git) -> None:
    reverting(git, "c")


def rebasing_b(git: Git) -> None:
    with pytest.raises(ConflictError):
        rebase(git, "main", "b")


def applying(git: Git) -> None:
    """A rebase with the apply backend, stopped on a conflict."""
    with pytest.raises(GitError):
        rebase(git, "main", "b", apply=True)


def applying_mail(git: Git) -> None:
    """A `git am` of b's patch onto main, stopped on a conflict."""
    patch = format_patch(git, Revisions("b", Ancestor("b", 1)))
    with pytest.raises(GitError):
        am(git, patch)


# Each a state, a write git refuses in it, and the operation its message names.
IN_PROGRESS: list[tuple[Callable[[Git], None], Callable[[Git], object], Operation]] = [
    # "You have not concluded your merge (MERGE_HEAD exists)." and its cherry-pick's.
    (merged, lambda git: merge(git, "c"), "merge"),
    (cherry_picked, lambda git: merge(git, "c"), "cherry-pick"),
    # "You are in the middle of a merge -- cannot amend." and its cherry-pick's.
    (merging, lambda git: commit(git, amend=Amend(no_edit=True)), "merge"),
    (cherry_picking, lambda git: commit(git, amend=Amend(no_edit=True)), "cherry-pick"),
    # "cannot switch branch while merging", ... and "in the middle of an am session".
    (merged, lambda git: switch(git, "c"), "merge"),
    (cherry_picked, lambda git: switch(git, "c"), "cherry-pick"),
    (reverting, lambda git: switch(git, "c"), "revert"),
    (rebasing_b, lambda git: switch(git, "c"), "rebase"),
    (applying_mail, lambda git: switch(git, "c"), "am"),
    # "It seems that there is already a rebase-merge directory", and rebase-apply's.
    (rebasing_b, lambda git: rebase(git, "main", "c"), "rebase"),
    (applying, lambda git: rebase(git, "main", "c"), "rebase"),
    # "It looks like 'git am' is in progress. Cannot rebase."
    (applying_mail, lambda git: rebase(git, "main", "c"), "am"),
    # "cherry-pick is already in progress", and revert's, for several commits.
    (picking_several, lambda git: cherry_pick(git, "c", "ahead"), "cherry-pick"),
    (picking_several, lambda git: revert(git, "c", "ahead"), "cherry-pick"),
    (reverting_several, lambda git: cherry_pick(git, "c", "ahead"), "revert"),
]


@pytest.mark.parametrize(("state", "write", "operation"), IN_PROGRESS)
def test_a_write_during_another_operation_raises_operation_in_progress(
    repo: Git,
    state: Callable[[Git], None],
    write: Callable[[Git], object],
    operation: Operation,
) -> None:
    state(repo)

    with pytest.raises(OperationInProgressError) as raised:
        write(repo)

    assert raised.value.operation == operation
    assert raised.value.returncode == 128


def popping_a_conflicting_stash(git: Git) -> None:
    """Unmerged paths with no operation in progress: `git stash pop`'s conflict."""
    (Path(git.directory) / "a").write_bytes(b"stashed\n")
    stash_push(git)
    (Path(git.directory) / "a").write_bytes(b"committed\n")
    commit(git, "committed", quiet=True, all=True)
    with pytest.raises(GitError):
        stash_pop(git)


# "Merging is not possible because you have unmerged files.", and the others'.
UNMERGED: list[tuple[Callable[[Git], None], Callable[[Git], object]]] = [
    (popping_a_conflicting_stash, lambda git: merge(git, "c")),
    (popping_a_conflicting_stash, lambda git: cherry_pick(git, "c")),
    (popping_a_conflicting_stash, lambda git: revert(git, "c")),
    (popping_a_conflicting_stash, lambda git: commit(git, "x")),
    (merging, lambda git: merge(git, "c")),
    (rebasing_b, lambda git: cherry_pick(git, "c")),
]


@pytest.mark.parametrize(("state", "write"), UNMERGED)
def test_a_write_refused_for_unmerged_paths_raises_unmerged_paths(
    repo: Git, state: Callable[[Git], None], write: Callable[[Git], object]
) -> None:
    state(repo)

    with pytest.raises(UnmergedPathsError) as raised:
        write(repo)

    assert raised.value.returncode == 128


def test_reset_refused_in_the_middle_of_a_merge_there_isnt_is_another_failure(
    repo: Git,
) -> None:
    # git says "Cannot do a soft reset in the middle of a merge." of unmerged paths too.
    popping_a_conflicting_stash(repo)

    with pytest.raises(GitError) as raised:
        reset(repo, Head(), mode="soft")

    assert type(raised.value) is GitError


def test_a_write_refused_for_staged_changes_in_another_operation_is_another_failure(
    repo: Git,
) -> None:
    # git says only that the index has changes, as it would with no operation in progress.
    cherry_picked(repo)

    with pytest.raises(GitError) as raised:
        cherry_pick(repo, "c")

    assert type(raised.value) is GitError


AUTHOR = Signature(
    "Ann Author",
    "ann@example.com",
    datetime(2021, 3, 4, 5, 6, 7, tzinfo=timezone(timedelta(hours=5, minutes=30))),
)
COMMITTER = Signature("Cam Committer", "cam@example.com", datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC))


def _head(git: Git) -> Commit:
    return rev_list(git, Revisions("HEAD"), max_count=1)[0]


def test_commit_takes_its_author_and_committer_whatever_the_environment_says(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME", "GIT_COMMITTER_DATE"):
        monkeypatch.setenv(name, "@1000000000 +0000" if name.endswith("DATE") else "Env")

    commit(repo, "given", allow_empty=True, author=AUTHOR, committer=COMMITTER)

    head = _head(repo)
    assert (head.author, head.committer) == (AUTHOR, COMMITTER)
    assert head.author.date is not None and head.author.date.utcoffset() == timedelta(
        hours=5, minutes=30
    )


def test_commit_amending_with_an_author_gives_it_the_author(repo: Git) -> None:
    # git keeps the amended commit's author, whatever the environment says, unless told.
    kept = _head(repo).author
    commit(repo, "kept", amend=True, allow_empty=True, committer=COMMITTER)
    assert _head(repo).author == kept

    commit(repo, "given", amend=True, allow_empty=True, author=AUTHOR, committer=COMMITTER)

    head = _head(repo)
    assert (head.subject, head.author, head.committer) == ("given", AUTHOR, COMMITTER)


def test_merge_and_revert_take_an_author_and_committer(repo: Git) -> None:
    merge(repo, "c", ff="no", author=AUTHOR, committer=COMMITTER)
    merged = _head(repo)
    revert(repo, Parent("HEAD"), author=AUTHOR, committer=COMMITTER)
    reverted = _head(repo)

    assert (merged.author, merged.committer) == (AUTHOR, COMMITTER)
    assert (reverted.author, reverted.committer) == (AUTHOR, COMMITTER)


def test_cherry_pick_rebase_and_am_take_a_committer_keeping_each_author(repo: Git) -> None:
    c = _head_of(repo, "c")
    cherry_pick(repo, "c", committer=COMMITTER)
    picked = _head(repo)
    reset(repo, Parent("HEAD"), mode="hard", quiet=True)
    am(repo, format_patch(repo, Revisions("c", "main")), committer=COMMITTER)
    applied = _head(repo)
    rebase(repo, "main", "c", committer=COMMITTER)
    rebased = _head(repo)

    for commit_ in (picked, applied, rebased):
        assert (commit_.author, commit_.committer) == (c.author, COMMITTER)


def test_continue_takes_an_author_and_committer(repo: Git) -> None:
    with pytest.raises(ConflictError):
        cherry_pick(repo, "b")
    _resolve_a(repo)
    continue_(repo, "cherry-pick", committer=COMMITTER)
    picked = _head(repo)
    with pytest.raises(ConflictError):
        revert(repo, Parent("HEAD"))
    (Path(repo.directory) / "a").write_bytes(b"reverted\n")  # not what HEAD has
    add(repo, ["a"])
    continue_(repo, "revert", author=AUTHOR, committer=COMMITTER)
    reverted = _head(repo)

    assert (picked.author, picked.committer) == (_head_of(repo, "b").author, COMMITTER)
    assert (reverted.author, reverted.committer) == (AUTHOR, COMMITTER)


def test_skip_takes_an_author_and_committer_for_the_commits_going_on_makes(repo: Git) -> None:
    with pytest.raises(ConflictError):
        cherry_pick(repo, "b", "c")
    skip(repo, "cherry-pick", committer=COMMITTER)
    picked = _head(repo)
    for content in ("x\n", "y\n"):  # reverting the first onto the second conflicts
        (Path(repo.directory) / "a").write_text(content, encoding="utf-8")
        commit(repo, content, all=True, quiet=True)
    with pytest.raises(ConflictError):
        revert(repo, Parent("HEAD"), "HEAD")
    skip(repo, "revert", author=AUTHOR, committer=COMMITTER)
    reverted = _head(repo)

    assert (picked.author, picked.committer) == (_head_of(repo, "c").author, COMMITTER)
    assert (reverted.subject, reverted.author, reverted.committer) == (
        'Revert "y"',
        AUTHOR,
        COMMITTER,
    )


# What an action doesn't take, through sequence and through an operation's own function.
REFUSED_ACTIONS: list[tuple[Callable[[Git], object], str]] = [
    (lambda git: sequence(git, "merge", "skip"), "merge has no --skip"),
    *[
        (lambda git, op=op, action=action: sequence(git, op, action, edit=True,
                                                    inherit_output=True), "doesn't make")
        for op in ("merge", "revert")
        for action in ("abort", "skip")
        if (op, action) != ("merge", "skip")
    ],
    *[
        (lambda git, op=op: sequence(git, op, "continue", edit=True, inherit_output=True),
         "edit isn't for continuing")
        for op in ("cherry-pick", "rebase", "am")
    ],
    *[
        (lambda git, op=op: sequence(git, op, "continue", author=AUTHOR), "keep their author")
        for op in ("cherry-pick", "rebase", "am")
    ],
    *[
        (lambda git, op=op: sequence(git, op, "abort", committer=COMMITTER), "makes no commit")
        for op in ("merge", "cherry-pick", "revert", "rebase", "am")
    ],
    (lambda git: sequence(git, "revert", "abort", author=AUTHOR), "makes no commit"),
    # Which their types refuse too.
    (lambda git: merge(git, action="abort", author=AUTHOR), "makes no commit"),  # pyright: ignore[reportCallIssue, reportArgumentType]
    (lambda git: revert(git, action="skip", edit=True, inherit_output=True), "doesn't make"),
    (lambda git: cherry_pick(git, action="abort", committer=COMMITTER), "makes no commit"),  # pyright: ignore[reportCallIssue, reportArgumentType]
]  # fmt: skip


@pytest.mark.parametrize(("call", "match"), REFUSED_ACTIONS)
def test_an_action_refuses_what_it_doesnt_take_starting_no_git(
    repo: Git, git_calls: list[GitCall], call: Callable[[Git], object], match: str
) -> None:
    with pytest.raises(ValueError, match=match):
        call(repo)
    assert git_calls == []


def test_skip_opens_no_editor_for_the_commits_going_on_makes(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    for content in ("x\n", "y\n"):  # reverting the first onto the second conflicts
        (Path(repo.directory) / "a").write_text(content, encoding="utf-8")
        commit(repo, content, all=True, quiet=True)
    # With edit, which git keeps for the rest of the revert (the first stops before its own).
    with pytest.raises(ConflictError):
        revert(repo, Parent("HEAD"), "HEAD", edit=True, inherit_output=True)
    monkeypatch.setenv("GIT_EDITOR", "false")  # which would fail it

    assert skip(repo, "revert") == [rev(repo, "HEAD")]
    assert _head(repo).subject == 'Revert "y"'


def test_an_identity_with_no_date_raises_before_git_starts(
    repo: Git, git_calls: list[GitCall]
) -> None:
    with pytest.raises(ValueError, match="no date"):
        commit(repo, "x", allow_empty=True, author=Signature("A", "a@example.com", None))
    assert git_calls == []


def _head_of(git: Git, name: str) -> Commit:
    return rev_list(git, Revisions(name), max_count=1)[0]
