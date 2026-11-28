"""stash_push, stash_pop and stash_create; replace and replace_delete; submodule_add;
bisect_start; format_patch and am; pack_refs, repack and verify_pack; and worktree_lock,
against real git."""

from pathlib import Path

import pytest

from git_client import (
    Changed,
    Git,
    GitError,
    Revisions,
    Untracked,
    add,
    add_worktree,
    am,
    bisect_start,
    commit,
    commits,
    format_patch,
    git_paths,
    hash_blobs,
    operations_in_progress,
    pack_refs,
    refs,
    repack,
    replace,
    replace_delete,
    resolve,
    stash_create,
    stash_pop,
    stash_push,
    status,
    submodule_add,
    switch,
    verify_pack,
    worktree_lock,
    worktrees,
)
from git_client.testing import GitCall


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
    assert commits(repo, Revisions("refs/stash"), max_count=1)[0].subject.endswith(": wip")


def test_stash_pop_of_nothing_raises(repo: Git) -> None:
    with pytest.raises(GitError):
        stash_pop(repo)


def test_stash_create_commits_without_changing_anything(repo: Git) -> None:
    assert stash_create(repo) is None  # nothing to stash
    _write(repo, "a", "changed\n")

    made = stash_create(repo)

    assert made is not None
    assert _entries(repo) == {("a", ".", "M")}
    assert refs(repo, "refs/stash") == {}
    assert resolve(repo, f"{made}^1") == resolve(repo, "HEAD")


# replace


def test_replace_and_replace_delete(repo: Git) -> None:
    original, replacement, other = hash_blobs(repo, [b"original\n", b"replacement\n", b"o\n"])

    replace(repo, original, replacement)
    replace(repo, other, replacement)

    assert set(refs(repo, "refs/replace/")) == {
        f"refs/replace/{original}",
        f"refs/replace/{other}",
    }
    replace_delete(repo, [original, other])
    assert refs(repo, "refs/replace/") == {}


def test_replace_of_one_replaced_raises_unless_forced(repo: Git) -> None:
    original, first, second = hash_blobs(repo, [b"original\n", b"first\n", b"second\n"])
    replace(repo, original, first)

    with pytest.raises(GitError, match="already exists"):
        replace(repo, original, second)
    replace(repo, original, second, force=True)

    assert refs(repo, "refs/replace/")[f"refs/replace/{original}"].object == second


def test_replace_delete_of_none_starts_no_process(repo: Git, git_calls: list[GitCall]) -> None:
    replace_delete(repo, [])
    assert git_calls == []


# submodule_add


def test_submodule_add(repo: Git, tmp_path: Path) -> None:
    allow_file = {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "protocol.file.allow",
        "GIT_CONFIG_VALUE_0": "always",
    }
    super_repo = Git(repo.directory, env=allow_file)

    submodule_add(super_repo, "./", "mod")

    assert (Path(repo.directory) / "mod" / "a").read_bytes() == b"a\n"
    assert {path for path, _, _ in _entries(repo)} == {".gitmodules", "mod"}


# bisect_start


def test_bisect_start(repo: Git) -> None:
    bisect_start(repo)

    assert operations_in_progress(repo) == {"bisect"}


def test_bisect_start_with_bad_and_good(repo: Git) -> None:
    commit(repo, "second", allow_empty=True, quiet=True)

    bisect_start(repo, "HEAD", ["HEAD~1"])

    assert operations_in_progress(repo) == {"bisect"}


# format_patch and am


def test_format_patch_and_am(repo: Git) -> None:
    switch(repo, "topic", create=True, quiet=True)
    _write(repo, "b", "b\n")
    add(repo, ["b"])
    commit(repo, "add b", quiet=True)
    _write(repo, "c", "c\n")
    add(repo, ["c"])
    commit(repo, "add c", quiet=True)
    switch(repo, "main", quiet=True)

    mailbox = format_patch(repo, Revisions("topic", "main"))
    one = format_patch(repo, Revisions("topic~1", "main"))

    assert mailbox.count(b"\nSubject: ") == 2
    assert b"Subject: [PATCH] add b" in one
    am(repo, mailbox)
    assert [c.subject for c in commits(repo, Revisions("HEAD"), max_count=2)] == ["add c", "add b"]


def test_format_patch_of_one_commit_is_that_commit_not_since_it(repo: Git) -> None:
    commit(repo, "second", allow_empty=True, quiet=True)
    _write(repo, "b", "b\n")
    add(repo, ["b"])
    commit(repo, "third", quiet=True)

    # git format-patch HEAD~1 would be HEAD~1..HEAD: here it's HEAD~1's history, from the root.
    mailbox = format_patch(repo, Revisions("HEAD~1"))

    assert b"Subject: [PATCH 1/2] first" in mailbox
    assert b"third" not in mailbox


def test_am_that_doesnt_apply_raises_and_stops(repo: Git) -> None:
    switch(repo, "topic", create=True, quiet=True)
    _write(repo, "a", "topic\n")
    commit(repo, "topic", all=True, quiet=True)
    mailbox = format_patch(repo, Revisions("topic", "main"))
    switch(repo, "main", quiet=True)
    _write(repo, "a", "main\n")
    commit(repo, "main", all=True, quiet=True)

    with pytest.raises(GitError):
        am(repo, mailbox)

    assert operations_in_progress(repo) == {"am"}


# pack_refs, repack and verify_pack


def test_pack_refs_packs_every_ref(repo: Git) -> None:
    [loose] = git_paths(repo, "refs/heads/main")
    assert loose.exists()

    pack_refs(repo, all=True)

    assert not loose.exists()
    assert set(refs(repo, "refs/heads/")) == {"refs/heads/main"}


def test_repack_and_verify_pack(repo: Git) -> None:
    head, tree, blob = resolve(repo, "HEAD", "HEAD^{tree}", "HEAD:a")
    assert head is not None and tree is not None and blob is not None

    repack(repo, all=True, delete=True)

    [pack_dir] = git_paths(repo, "objects/pack")
    indexes = sorted(pack_dir.glob("*.idx"))
    [found] = verify_pack(repo, indexes)
    by_id = {packed.id: packed for packed in found}
    assert set(by_id) == {head, tree, blob}
    assert (by_id[head].type, by_id[tree].type, by_id[blob].type) == ("commit", "tree", "blob")
    assert by_id[blob].size == 2  # "a\n"
    assert all(packed.offset >= 12 and packed.packed_size > 0 for packed in found)


def test_verify_pack_of_none_starts_no_process(repo: Git, git_calls: list[GitCall]) -> None:
    assert verify_pack(repo, []) == []
    assert git_calls == []


# worktree_lock


def test_worktree_lock_with_and_without_a_reason(repo: Git, tmp_path: Path) -> None:
    add_worktree(repo, tmp_path / "one", "HEAD", detach=True)
    add_worktree(repo, tmp_path / "two", "HEAD", detach=True)

    worktree_lock(repo, tmp_path / "one", reason="on a\nstick")
    worktree_lock(repo, tmp_path / "two")

    locked = {Path(w.path).name: w.locked for w in worktrees(repo)[1:]}
    assert locked == {"one": "on a\nstick", "two": ""}


def test_worktree_lock_of_one_locked_raises(repo: Git, tmp_path: Path) -> None:
    add_worktree(repo, tmp_path / "one", "HEAD", detach=True)
    worktree_lock(repo, tmp_path / "one")

    with pytest.raises(GitError, match="already locked"):
        worktree_lock(repo, tmp_path / "one")
