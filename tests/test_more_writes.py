"""stash_push, stash_pop and stash_create; replace and replace_delete; submodule_add;
format_patch and am; pack_refs, repack and verify_pack; and worktree_lock,
against real git."""

import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import pytest
from conftest import ALLOW_FILE_PROTOCOL, rev

from git_client import (
    Ancestor,
    Backend,
    CatFile,
    Changed,
    ConfigSet,
    ConflictError,
    CreateBranch,
    CurrentBranch,
    DetachedHeadError,
    Git,
    GitError,
    Head,
    MergeKind,
    MergeResult,
    Message,
    Parent,
    Peel,
    PushUpdate,
    RepositoryState,
    Revisions,
    Signature,
    TreePath,
    Untracked,
    Upstream,
    add,
    am,
    clone,
    commit,
    for_each_ref,
    format_patch,
    hash_object,
    in_progress,
    init,
    ls_files,
    merge,
    pack_refs,
    pull,
    push,
    rebase,
    repack,
    replace,
    replace_delete,
    repository_state,
    restore,
    rev_list,
    rev_parse,
    stash_create,
    stash_pop,
    stash_push,
    status,
    submodule_add,
    switch,
    tag,
    verify_pack,
    worktree_add,
    worktree_list,
    worktree_lock,
)
from git_client.testing import FakeGit, GitCall


def _write(git: Git, path: str, text: str) -> None:
    (Path(git.directory) / path).write_bytes(text.encode())


def _entries(git: Git) -> set[tuple[str, str, str]]:
    found: set[tuple[str, str, str]] = set()
    for entry in status(git, untracked="all").entries:
        if isinstance(entry, Changed):
            found.add((entry.path, entry.index, entry.worktree))
        elif isinstance(entry, Untracked):
            found.add((entry.path, "?", "?"))
    return found


# stash


def test_stash_push_and_pop(repo: Git) -> None:
    _write(repo, "a", "changed\n")
    _write(repo, "new", "new\n")

    stash_push(repo)

    assert _entries(repo) == {("new", "?", "?")}  # untracked files stay
    stash_pop(repo)
    assert _entries(repo) == {("a", ".", "M"), ("new", "?", "?")}


def test_stash_push_untracked_files_too_with_a_message(repo: Git) -> None:
    _write(repo, "new", "new\n")

    stash_push(repo, include_untracked=True, message="wip")

    assert _entries(repo) == set()
    assert rev_list(repo, Revisions("refs/stash"), max_count=1)[0].subject.endswith(": wip")


def test_stash_pop_of_nothing_raises(repo: Git) -> None:
    with pytest.raises(GitError):
        stash_pop(repo)


def test_stash_create_commits_without_changing_anything(repo: Git) -> None:
    assert stash_create(repo) is None  # nothing to stash
    _write(repo, "a", "changed\n")

    made = stash_create(repo)

    assert made is not None
    assert _entries(repo) == {("a", ".", "M")}
    assert for_each_ref(repo, "refs/stash") == {}
    assert rev_parse(repo, Parent(made)) == rev_parse(repo, "HEAD")


def test_stash_create_of_nothing_with_a_stale_index_is_none(repo: Git) -> None:
    # A file whose stat information isn't the index's, its content unchanged: git finds
    # nothing to stash, and says so by exiting 1, with no output.
    path = Path(repo.directory) / "a"
    os.utime(path, (0, 0))

    assert stash_create(repo) is None


# replace


def test_replace_and_replace_delete(repo: Git) -> None:
    original, replacement, other = hash_object(
        repo, [b"original\n", b"replacement\n", b"o\n"], write=True
    )

    replace(repo, original, replacement)
    replace(repo, other, replacement)

    assert set(for_each_ref(repo, "refs/replace/")) == {
        f"refs/replace/{original}",
        f"refs/replace/{other}",
    }
    replace_delete(repo, [original, other])
    assert for_each_ref(repo, "refs/replace/") == {}


def test_replace_of_one_replaced_raises_unless_forced(repo: Git) -> None:
    original, first, second = hash_object(
        repo, [b"original\n", b"first\n", b"second\n"], write=True
    )
    replace(repo, original, first)

    with pytest.raises(GitError, match="already exists"):
        replace(repo, original, second)
    replace(repo, original, second, force=True)

    assert for_each_ref(repo, "refs/replace/")[f"refs/replace/{original}"].object == second


def test_replace_delete_of_none_starts_no_process(repo: Git, git_calls: list[GitCall]) -> None:
    replace_delete(repo, [])
    assert git_calls == []


# submodule_add


def test_submodule_add(repo: Git, tmp_path: Path) -> None:
    super_repo = Git(repo.directory, config=ALLOW_FILE_PROTOCOL)

    submodule_add(super_repo, "./", "mod")

    assert (Path(repo.directory) / "mod" / "a").read_bytes() == b"a\n"
    assert {path for path, _, _ in _entries(repo)} == {".gitmodules", "mod"}


# format_patch and am


def test_format_patch_and_am(repo: Git) -> None:
    switch(repo, create=CreateBranch("topic", Head()), quiet=True)
    _write(repo, "b", "b\n")
    add(repo, ["b"])
    commit(repo, "add b", quiet=True)
    _write(repo, "c", "c\n")
    add(repo, ["c"])
    commit(repo, "add c", quiet=True)
    switch(repo, "main", quiet=True)

    mailbox = format_patch(repo, Revisions("topic", "main"))
    one = format_patch(repo, Revisions(Ancestor("topic", 1), "main"))

    assert mailbox.count(b"\nSubject: ") == 2
    assert b"Subject: [PATCH] add b" in one
    am(repo, mailbox)
    assert [c.subject for c in rev_list(repo, Revisions("HEAD"), max_count=2)] == ["add c", "add b"]


def test_format_patch_of_one_commit_is_that_commit_not_since_it(repo: Git) -> None:
    commit(repo, "second", allow_empty=True, quiet=True)
    _write(repo, "b", "b\n")
    add(repo, ["b"])
    commit(repo, "third", quiet=True)

    # git format-patch HEAD~1 would be HEAD~1..HEAD: here it's HEAD~1's history, from the root.
    mailbox = format_patch(repo, Revisions(Ancestor("HEAD", 1)))

    assert b"Subject: [PATCH 1/2] first" in mailbox
    assert b"third" not in mailbox


def test_format_patch_leaves_the_users_format_config_out(repo: Git) -> None:
    switch(repo, create=CreateBranch("topic", Head()), quiet=True)
    _write(repo, "b", "b\n")
    add(repo, ["b"])
    commit(repo, "add b", quiet=True)
    mailbox = format_patch(repo, Revisions("topic", "main"))
    (Path(repo.directory) / "signature").write_bytes(b"from a file\n")
    repo.write_configs(
        ConfigSet("format.coverLetter", "true"),
        ConfigSet("format.numbered", "true"),
        ConfigSet("format.subjectPrefix", "PREFIX"),
        ConfigSet("format.signature", "sig"),
        ConfigSet("format.signatureFile", "signature"),
        ConfigSet("format.headers", "X-Extra: yes"),
        ConfigSet("format.to", "to@example.com"),
        ConfigSet("format.cc", "cc@example.com"),
        ConfigSet("format.from", "true"),
        ConfigSet("format.signOff", "true"),
        ConfigSet("format.thread", "deep"),
        ConfigSet("format.attach", ""),
        ConfigSet("format.attach", "boundary"),
        ConfigSet("format.notes", "true"),
        ConfigSet("format.useAutoBase", "true"),
        ConfigSet("format.mboxrd", "true"),
    )

    assert format_patch(repo, Revisions("topic", "main")) == mailbox


def test_am_that_doesnt_apply_raises_and_stops(repo: Git) -> None:
    switch(repo, create=CreateBranch("topic", Head()), quiet=True)
    _write(repo, "a", "topic\n")
    commit(repo, "topic", all=True, quiet=True)
    mailbox = format_patch(repo, Revisions("topic", "main"))
    switch(repo, "main", quiet=True)
    _write(repo, "a", "main\n")
    commit(repo, "main", all=True, quiet=True)

    with pytest.raises(GitError):
        am(repo, mailbox)

    assert in_progress(repo) == {"am"}


# pack_refs, repack and verify_pack


def test_pack_refs_packs_every_ref(repo: Git) -> None:
    [loose] = rev_parse(repo, git_path=["refs/heads/main"])
    assert loose.exists()

    pack_refs(repo, all=True)

    assert not loose.exists()
    assert set(for_each_ref(repo, "refs/heads/")) == {"refs/heads/main"}


def test_verify_pack_of_two_packs_gives_each_its_objects(repo: Git) -> None:
    first = frozenset(rev_parse(repo, "HEAD", Peel("HEAD", "tree"), TreePath("HEAD", "a")))
    repack(repo)
    _write(repo, "b", "b\n")
    add(repo, ["b"])
    commit(repo, "b", quiet=True)
    second = frozenset(rev_parse(repo, "HEAD", Peel("HEAD", "tree"), TreePath("HEAD", "b")))
    repack(repo)  # its loose objects, in a pack of their own

    [pack_dir] = rev_parse(repo, git_path=["objects/pack"])
    indexes = sorted(pack_dir.glob("*.idx"))
    found = [frozenset(packed.id for packed in objects) for objects in verify_pack(repo, indexes)]

    # Each pack's objects, as many lists as packs, whichever pack's name sorts first.
    assert len(indexes) == 2
    assert found in ([first, second], [second, first])


def test_verify_pack_gives_a_deltas_depth_and_base(repo: Git) -> None:
    text = "".join(f"line {i}\n" for i in range(2000))
    _write(repo, "old", text)
    _write(repo, "new", text + "one more\n")
    add(repo, ["old", "new"])
    commit(repo, "similar", quiet=True)
    old, new = rev_parse(repo, TreePath("HEAD", "old"), TreePath("HEAD", "new"))
    repack(repo, all=True, delete=True)  # -a packs what's reachable

    [pack_dir] = rev_parse(repo, git_path=["objects/pack"])
    [objects] = verify_pack(repo, list(pack_dir.glob("*.idx")))

    by_id = {packed.id: packed for packed in objects}
    assert old is not None and new is not None
    deltas = [by_id[blob] for blob in (old, new) if by_id[blob].depth is not None]
    assert [(delta.depth, delta.base) for delta in deltas] in (
        [(1, new)],  # the old one against the new, as git usually stores them
        [(1, old)],
    )


def test_verify_pack_takes_an_index_named_like_an_option(repo: Git) -> None:
    repack(repo, all=True, delete=True)
    [pack_dir] = rev_parse(repo, git_path=["objects/pack"])
    [index] = pack_dir.glob("*.idx")
    for suffix in (".idx", ".pack"):
        (Path(repo.directory) / f"-x{suffix}").write_bytes(index.with_suffix(suffix).read_bytes())

    # From the client's directory, as git reads a relative path.
    [objects] = verify_pack(repo, ["-x.idx"])

    assert rev(repo, "HEAD") in {packed.id for packed in objects}


def test_verify_pack_raises_for_a_line_it_doesnt_know() -> None:
    git = FakeGit()
    git.respond(["verify-pack"], stdout="what's this\n")
    with pytest.raises(GitError, match="verify-pack printed"):
        verify_pack(git, ["p.idx"])


def test_verify_pack_raises_for_fewer_packs_than_it_was_given() -> None:
    git = FakeGit()
    git.respond(["verify-pack"], stdout="p.pack: ok\n")
    with pytest.raises(GitError, match="checked 1 packs"):
        verify_pack(git, ["p.idx", "q.idx"])


def test_repack_and_verify_pack(repo: Git) -> None:
    head, tree, blob = rev_parse(repo, "HEAD", Peel("HEAD", "tree"), TreePath("HEAD", "a"))
    assert head is not None and tree is not None and blob is not None

    repack(repo, all=True, delete=True)

    [pack_dir] = rev_parse(repo, git_path=["objects/pack"])
    indexes = sorted(pack_dir.glob("*.idx"))
    [found] = verify_pack(repo, indexes)
    by_id = {packed.id: packed for packed in found}
    assert set(by_id) == {head, tree, blob}
    assert (by_id[head].type, by_id[tree].type, by_id[blob].type) == ("commit", "tree", "blob")
    assert by_id[blob].size == 2  # "a\n"
    assert all(packed.offset > 0 and packed.packed_size > 0 for packed in found)


def test_verify_pack_of_none_starts_no_process(repo: Git, git_calls: list[GitCall]) -> None:
    assert verify_pack(repo, []) == []
    assert git_calls == []


# worktree_lock


def test_worktree_lock_with_and_without_a_reason(repo: Git, tmp_path: Path) -> None:
    worktree_add(repo, tmp_path / "one", "HEAD", detach=True)
    worktree_add(repo, tmp_path / "two", "HEAD", detach=True)

    worktree_lock(repo, tmp_path / "one", reason="on a\nstick")
    worktree_lock(repo, tmp_path / "two")

    locked = {Path(w.path).name: w.locked for w in worktree_list(repo)[1:]}
    assert locked == {"one": "on a\nstick", "two": ""}


def test_worktree_lock_of_one_locked_raises(repo: Git, tmp_path: Path) -> None:
    worktree_add(repo, tmp_path / "one", "HEAD", detach=True)
    worktree_lock(repo, tmp_path / "one")

    with pytest.raises(GitError, match="already locked"):
        worktree_lock(repo, tmp_path / "one")


# Options of existing writes, and pull, restore and ls_files


def test_switch_orphan_starts_a_branch_with_no_commits(repo: Git) -> None:
    switch(repo, orphan="unborn", quiet=True)

    branch = status(repo, branch=True).branch
    assert branch is not None
    assert (branch.commit, branch.head) == (None, "unborn")
    assert ls_files(repo) == []


def test_switch_takes_one_of_a_target_create_and_orphan(repo: Git) -> None:
    with pytest.raises(ValueError, match="exactly one"):
        switch(repo, "main", orphan="unborn")
    with pytest.raises(ValueError, match="exactly one"):
        switch(repo)
    with pytest.raises(ValueError, match="detaches only at a target"):
        switch(repo, create=CreateBranch("topic", Head()), detach=True)


def test_merge_no_commit_leaves_the_merge_in_progress(repo: Git) -> None:
    switch(repo, create=CreateBranch("topic", Head()), quiet=True)
    _write(repo, "b", "b\n")
    add(repo, ["b"])
    commit(repo, "b", quiet=True)
    switch(repo, "main", quiet=True)
    commit(repo, "main", allow_empty=True, quiet=True)

    merge(repo, "topic", no_commit=True, ff="no")

    assert in_progress(repo) == {"merge"}
    assert _entries(repo) == {("b", "A", ".")}


def test_rebase_apply_uses_the_apply_backend(repo: Git) -> None:
    switch(repo, create=CreateBranch("topic", Head()), quiet=True)
    _write(repo, "a", "topic\n")
    commit(repo, "topic", all=True, quiet=True)
    switch(repo, "main", quiet=True)
    _write(repo, "a", "main\n")
    commit(repo, "main", all=True, quiet=True)

    with pytest.raises(ConflictError):
        rebase(repo, "main", "topic", apply=True)

    assert repository_state(repo) == RepositoryState.REBASE  # the apply backend's state


def test_commit_a_bytes_message_verbatim(repo: Git) -> None:
    message = Message("café\n\n# kept\n".encode(), cleanup="verbatim")
    commit(repo, message, allow_empty=True, quiet=True)

    with CatFile(repo) as cat_file:
        [head] = rev_parse(repo, "HEAD")
        assert head is not None
        # The comment line kept, as default cleanup would strip it.
        assert cat_file.read(head, "commit")[1].endswith("\n\ncafé\n\n# kept\n".encode())


def test_merge_takes_a_message_with_its_cleanup(repo: Git) -> None:
    switch(repo, create=CreateBranch("topic", Head()), quiet=True)
    commit(repo, "on topic", allow_empty=True, quiet=True)
    switch(repo, "main", quiet=True)

    merge(repo, "topic", ff="no", message=Message("m\n# kept", cleanup="verbatim"), quiet=True)

    assert rev_list(repo, Revisions("HEAD"), max_count=1, messages=True)[0].message == "m\n# kept"


def test_merge_takes_no_bytes_message(repo: Git) -> None:
    # git merge reads no message from stdin (--file=- is a file named "-").
    with pytest.raises(ValueError, match="bytes"):
        merge(repo, "main", message=Message(b"m"))


@pytest.mark.parametrize(("side", "content"), [("ours", b"main\n"), ("theirs", b"topic\n")])
def test_restore_takes_a_side_of_a_conflict(
    repo: Git, side: Literal["ours", "theirs"], content: bytes
) -> None:
    switch(repo, create=CreateBranch("topic", Head()), quiet=True)
    _write(repo, "a", "topic\n")
    commit(repo, "topic", all=True, quiet=True)
    switch(repo, "main", quiet=True)
    _write(repo, "a", "main\n")
    commit(repo, "main", all=True, quiet=True)
    with pytest.raises(ConflictError):
        merge(repo, "topic")

    restore(repo, ["a"], side=side)

    assert (Path(repo.directory) / "a").read_bytes() == content


def test_restore_staged_alone_leaves_the_worktree(repo: Git) -> None:
    _write(repo, "a", "changed\n")
    add(repo, ["a"])

    restore(repo, ["a"], source=Head(), staged=True)

    assert _entries(repo) == {("a", ".", "M")}
    assert (Path(repo.directory) / "a").read_bytes() == b"changed\n"
    restore(repo, ["a"])
    assert _entries(repo) == set()


def test_restore_staged_and_worktree_restores_both(repo: Git) -> None:
    _write(repo, "a", "changed\n")
    add(repo, ["a"])

    restore(repo, ["a"], source=Head(), staged=True, worktree=True)

    assert _entries(repo) == set()


def test_restore_from_a_source(repo: Git) -> None:
    _write(repo, "a", "changed\n")
    commit(repo, "changed", all=True, quiet=True)

    restore(repo, ["a"], source=Ancestor("HEAD", 1))

    assert (Path(repo.directory) / "a").read_bytes() == b"a\n"
    assert _entries(repo) == {("a", ".", "M")}  # the index still has HEAD's


def test_restore_of_no_paths_starts_no_process(repo: Git, git_calls: list[GitCall]) -> None:
    restore(repo, [])
    assert git_calls == []


def test_restore_refuses_neither_the_index_nor_the_worktree(repo: Git) -> None:
    with pytest.raises(ValueError, match="the index"):
        restore(repo, ["a"], worktree=False)


def test_restore_refuses_another_side(repo: Git) -> None:
    with pytest.raises(ValueError, match="ours or theirs"):
        restore(repo, ["a"], side="base")  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize("backend", list(Backend))
def test_pull_fast_forwards_to_the_remotes_branch(
    repo: Git, tmp_path: Path, backend: Backend
) -> None:
    clone(repo, repo.directory, tmp_path / "cloned")
    cloned = Git(tmp_path / "cloned", backend=backend)
    upstream = commit(repo, "upstream", allow_empty=True, quiet=True)

    result = pull(cloned, "origin", ["main"], ff="only", quiet=True)

    assert result == MergeResult(upstream, MergeKind.FAST_FORWARD)
    assert rev_parse(cloned, "HEAD") == [upstream]
    assert pull(cloned, "origin", ["main"]) == MergeResult(upstream, MergeKind.UP_TO_DATE)


@pytest.mark.parametrize(("rebase", "kind"), [(True, MergeKind.REBASE), (False, MergeKind.MERGE)])
def test_pull_rebases_or_merges(repo: Git, tmp_path: Path, rebase: bool, kind: MergeKind) -> None:
    clone(repo, repo.directory, tmp_path / "cloned")
    cloned = Git(tmp_path / "cloned")
    commit(repo, "upstream", allow_empty=True, quiet=True)
    commit(cloned, "local", allow_empty=True, quiet=True)

    result = pull(cloned, "origin", ["main"], rebase=rebase, quiet=True)

    assert result == MergeResult(rev(cloned, "HEAD"), kind)
    [last] = rev_list(cloned, Revisions("HEAD"), max_count=1)
    if rebase:
        assert (last.subject, last.parents) == ("local", (rev(repo, "HEAD"),))
    else:
        assert len(last.parents) == 2


def test_pull_of_an_annotated_tag_fast_forwards_to_its_commit(repo: Git, tmp_path: Path) -> None:
    clone(repo, repo.directory, tmp_path / "cloned")
    cloned = Git(tmp_path / "cloned")
    upstream = commit(repo, "upstream", allow_empty=True, quiet=True)
    tag(repo, "v1", Head(), annotate="v1")

    result = pull(cloned, "origin", ["refs/tags/v1"], ff="only", quiet=True)

    assert result == MergeResult(upstream, MergeKind.FAST_FORWARD)


def test_a_rebasing_pull_that_drops_every_local_commit_is_a_rebase(
    repo: Git, tmp_path: Path
) -> None:
    clone(repo, repo.directory, tmp_path / "cloned")
    cloned = Git(tmp_path / "cloned")
    for git in (repo, cloned):  # the same change on both: the local commit is upstream's
        _write(git, "a", "same\n")
        commit(git, f"same, in {Path(git.directory).name}", all=True, quiet=True)
    upstream = rev(repo, "HEAD")
    assert rev(cloned, "HEAD") != upstream

    result = pull(cloned, "origin", ["main"], rebase=True, quiet=True)

    # HEAD is the commit pulled, but the local one was dropped: not a fast-forward.
    assert result == MergeResult(upstream, MergeKind.REBASE)


def test_pull_as_the_config_says_tells_a_rebase_from_a_merge(repo: Git, tmp_path: Path) -> None:
    clone(repo, repo.directory, tmp_path / "cloned")
    cloned = Git(tmp_path / "cloned")
    cloned.write_configs(ConfigSet("pull.rebase", "true"))
    commit(repo, "upstream", allow_empty=True, quiet=True)
    commit(cloned, "local", allow_empty=True, quiet=True)

    assert pull(cloned, "origin", ["main"]).kind is MergeKind.REBASE


AUTHOR = Signature("Ann Author", "ann@example.com", datetime(2021, 3, 4, 5, 6, 7, tzinfo=UTC))
COMMITTER = Signature("Cam Committer", "cam@example.com", datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC))


@pytest.mark.parametrize("rebase", [True, False])
def test_pull_takes_a_committer_and_a_merge_pull_an_author(
    repo: Git, tmp_path: Path, rebase: bool
) -> None:
    clone(repo, repo.directory, tmp_path / "cloned")
    cloned = Git(tmp_path / "cloned")
    commit(repo, "upstream", allow_empty=True, quiet=True)
    commit(cloned, "local", allow_empty=True, quiet=True)
    [local] = rev_list(cloned, Revisions("HEAD"), max_count=1)

    pull(cloned, "origin", ["main"], rebase=rebase, quiet=True,
         author=None if rebase else AUTHOR, committer=COMMITTER)  # fmt: skip

    [last] = rev_list(cloned, Revisions("HEAD"), max_count=1)
    # A rebased commit keeps its author; a merge commit is the given author's.
    assert (last.author, last.committer) == (local.author if rebase else AUTHOR, COMMITTER)


def test_a_rebasing_pull_takes_no_author(repo: Git, git_calls: list[GitCall]) -> None:
    # Its commits keep the author they had.
    with pytest.raises(ValueError, match="author"):
        pull(repo, Upstream(CurrentBranch()), rebase=True, author=AUTHOR)
    assert git_calls == []


def test_pull_takes_a_remote_and_branches_or_the_current_branchs_upstream(
    repo: Git, git_calls: list[GitCall]
) -> None:
    # git would take the current branch's config for what's left out.
    with pytest.raises(ValueError, match=r"takes the branches .*Upstream\(CurrentBranch\(\)\)"):
        pull(repo, "origin")
    with pytest.raises(ValueError, match="current branch's upstream"):
        pull(repo, Upstream("main"))
    with pytest.raises(ValueError, match="current branch's upstream"):
        pull(repo, Upstream(CurrentBranch()), ["main"])
    with pytest.raises(TypeError):
        pull(repo)  # pyright: ignore[reportCallIssue]
    assert git_calls == []


def test_pull_of_the_current_branchs_upstream_is_git_pull_alone(
    repo: Git, tmp_path: Path, git_calls: list[GitCall]
) -> None:
    clone(repo, repo.directory, tmp_path / "cloned")
    cloned = Git(tmp_path / "cloned")
    upstream = commit(repo, "upstream", allow_empty=True, quiet=True)
    git_calls.clear()

    result = pull(cloned, Upstream(CurrentBranch()), ff="only", quiet=True)

    assert result == MergeResult(upstream, MergeKind.FAST_FORWARD)
    [pulled] = [call for call in git_calls if "pull" in call]
    assert pulled[pulled.index("pull") :] == ["pull", "--quiet", "--ff-only", "--no-edit"]


def test_pull_of_the_current_branchs_upstream_refuses_a_detached_head(
    repo: Git, git_calls: list[GitCall]
) -> None:
    switch(repo, "main", detach=True, quiet=True)
    git_calls.clear()
    with pytest.raises(DetachedHeadError):
        pull(repo, Upstream(CurrentBranch()))
    assert git_calls == []


def test_push_dry_run_changes_nothing(repo: Git, tmp_path: Path) -> None:
    clone(repo, repo.directory, tmp_path / "remote.git", bare=True)
    commit(repo, "local", allow_empty=True, quiet=True)
    before = rev_parse(Git(tmp_path / "remote.git"), "main")

    result = push(repo, str(tmp_path / "remote.git"), [PushUpdate("refs/heads/main", "main")],
                  dry_run=True)  # fmt: skip

    assert result.returncode == 0
    assert rev_parse(Git(tmp_path / "remote.git"), "main") == before


@pytest.mark.needs_git(2, 45, reason="for --ref-format")
def test_init_with_reftable(tmp_path: Path) -> None:
    init(Git(tmp_path), "new", ref_format="reftable")

    assert not (tmp_path / "new" / ".git" / "refs" / "heads" / "main").exists()
    assert (tmp_path / "new" / ".git" / "reftable").is_dir()


def test_ls_files_lists_the_index(repo: Git) -> None:
    _write(repo, "untracked", "u\n")
    (Path(repo.directory) / "sub").mkdir()
    _write(repo, "sub/b", "b\n")
    add(repo, ["sub/b"], intent_to_add=True)

    assert ls_files(repo) == ["a", "sub/b"]
    assert ls_files(Git(Path(repo.directory) / "sub")) == ["a", "sub/b"]
    assert ls_files(repo, ["sub"]) == ["sub/b"]


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows takes no newline in a file's name, and Git for Windows none in its index",
)
def test_ls_files_lists_a_name_with_a_newline(repo: Git) -> None:
    _write(repo, "new\nline", "x\n")
    add(repo, ["new\nline"])

    assert ls_files(repo) == ["a", "new\nline"]


@pytest.mark.parametrize("path", ["", "a\0b"])
def test_ls_files_refuses_a_path_git_cant_take(repo: Git, path: str) -> None:
    with pytest.raises(ValueError, match="empty or holds a NUL"):
        ls_files(repo, [path])
