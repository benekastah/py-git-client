"""The writes that make repositories, tags, remotes, symbolic refs and index entries (init,
clone, tag, remote_add, remote_set_head, symbolic_ref, mv, update_index,
read_tree, write_tree), against real git."""

import sys
from pathlib import Path

import pytest

from git_client import (
    CatFile,
    ConfigSet,
    ConflictError,
    CreateBranch,
    Git,
    GitError,
    Head,
    IndexEntry,
    Message,
    Peel,
    RefUpdate,
    TemporaryIndex,
    add,
    clone,
    commit,
    fetch,
    for_each_ref,
    hash_object,
    init,
    ls_files,
    ls_tree,
    merge,
    mv,
    read_tree,
    remote,
    remote_add,
    remote_set_head,
    rev_parse,
    status,
    switch,
    symbolic_ref,
    tag,
    update_index,
    update_ref,
    write_tree,
)
from git_client.testing import FakeGit, GitCall

ZERO = "0" * 40


# init and clone


def test_init_makes_a_repository_relative_to_the_client(tmp_path: Path) -> None:
    init(Git(tmp_path), "new", initial_branch="trunk")

    made = Git(tmp_path / "new")
    assert rev_parse(made, git_dir=True) == (tmp_path / "new" / ".git").resolve()
    branch = status(made, branch=True).branch
    assert branch is not None
    assert (branch.commit, branch.head) == (None, "trunk")  # unborn


def test_init_bare_and_of_another_object_format(tmp_path: Path) -> None:
    init(Git(tmp_path), "bare.git", bare=True, object_format="sha256")

    made = Git(tmp_path / "bare.git")
    assert rev_parse(made, git_dir=True) == (tmp_path / "bare.git").resolve()
    assert made.object_id_length() == 64


def test_init_with_a_separate_git_dir(tmp_path: Path) -> None:
    init(Git(tmp_path), "work", separate_git_dir=tmp_path / "elsewhere.git")

    assert rev_parse(Git(tmp_path / "work"), git_dir=True) == (tmp_path / "elsewhere.git").resolve()


def test_init_takes_a_path_that_looks_like_an_option(tmp_path: Path) -> None:
    init(Git(tmp_path), "--bare")

    assert (tmp_path / "--bare" / ".git").is_dir()


def test_clone_copies_a_repository(repo: Git, tmp_path: Path) -> None:
    clone(repo, repo.directory, tmp_path / "cloned")
    clone(repo, repo.directory, tmp_path / "bare.git", bare=True)
    clone(repo, repo.directory, tmp_path / "empty", no_checkout=True)

    head = rev_parse(repo, "HEAD")
    assert rev_parse(Git(tmp_path / "cloned"), "HEAD") == head
    assert (tmp_path / "cloned" / "a").read_bytes() == b"a\n"
    assert rev_parse(Git(tmp_path / "bare.git"), git_dir=True) == (tmp_path / "bare.git").resolve()
    assert rev_parse(Git(tmp_path / "empty"), "HEAD") == head
    assert not (tmp_path / "empty" / "a").exists()


def test_clone_with_a_filter_is_a_partial_clone(repo: Git, tmp_path: Path) -> None:
    repo.write_configs(ConfigSet("uploadpack.allowFilter", "true"))

    clone(repo, Path(repo.directory).as_uri(), tmp_path / "partial", filter="blob:none")

    partial = Git(tmp_path / "partial").read_only()  # which fetches no missing object
    assert rev_parse(partial, "HEAD") == rev_parse(repo, "HEAD")


def test_clone_takes_a_source_and_path_that_look_like_options(repo: Git, tmp_path: Path) -> None:
    clone(repo, repo.directory, tmp_path / "-src.git", bare=True)

    clone(Git(tmp_path), "-src.git", "-cloned")

    assert rev_parse(Git(tmp_path / "-cloned"), "HEAD") == rev_parse(repo, "HEAD")


def test_clone_of_nothing_raises(repo: Git, tmp_path: Path) -> None:
    with pytest.raises(GitError):
        clone(repo, str(tmp_path / "missing"), tmp_path / "cloned")


# tag


def test_create_tag_lightweight_and_annotated(repo: Git) -> None:
    head = rev_parse(repo, "HEAD")[0]

    tag(repo, "light", Head())
    tag(repo, "annotated", "main", annotate="Release\n# a comment, which git strips")

    found = for_each_ref(repo, "refs/tags/")
    assert found["refs/tags/light"].object == head
    annotated = found["refs/tags/annotated"].object
    assert annotated != head
    with CatFile(repo) as cat_file:
        kind, content = cat_file.read(annotated)
    assert kind == "tag"
    assert content.endswith(b"\n\nRelease\n")
    assert rev_parse(repo, Peel("annotated", "commit")) == [head]


def test_tag_takes_a_message_with_its_cleanup(repo: Git) -> None:
    tag(repo, "verbatim", Head(), annotate=Message("Release\n# kept", cleanup="verbatim"))
    tag(repo, "bytes", Head(), annotate=Message(b"caf\xc3\xa9\n"))

    verbatim, as_bytes = rev_parse(repo, "refs/tags/verbatim", "refs/tags/bytes")
    assert verbatim is not None and as_bytes is not None
    with CatFile(repo) as cat_file:
        assert cat_file.read(verbatim, "tag")[1].endswith(b"\n\nRelease\n# kept")
        assert cat_file.read(as_bytes, "tag")[1].endswith("\n\ncafé\n".encode())


def test_create_tag_refuses_a_name_and_target_that_look_like_options(repo: Git) -> None:
    # The name refused by git, not taken as an option ("unknown switch"); the target before
    # any git starts.
    with pytest.raises(GitError, match="not a valid tag name"):
        tag(repo, "-x", Head())
    with pytest.raises(ValueError, match="isn't a name"):
        tag(repo, "v1", "-x")


def test_create_tag_of_a_tree(repo: Git) -> None:
    tag(repo, "tree", Peel("main", "tree"))

    assert (
        for_each_ref(repo, "refs/tags/tree")["refs/tags/tree"].object
        == rev_parse(repo, Peel("main", "tree"))[0]
    )


def test_create_tag_that_exists_raises(repo: Git) -> None:
    tag(repo, "v1", Head())
    with pytest.raises(GitError, match="already exists"):
        tag(repo, "v1", Head())


# remote_add and remote_set_head


def test_add_remote_and_set_its_head(repo: Git, tmp_path: Path) -> None:
    clone(repo, repo.directory, tmp_path / "origin.git", bare=True)
    remote_add(repo, "origin", str(tmp_path / "origin.git"))
    fetch(repo, ["origin"])

    remote_set_head(repo, "origin", "main")

    assert "origin" in remote(repo)
    head = for_each_ref(repo, "refs/remotes/origin/HEAD")["refs/remotes/origin/HEAD"]
    assert head.symref == "refs/remotes/origin/main"

    remote_set_head(repo, "origin", None)

    assert for_each_ref(repo, "refs/remotes/origin/HEAD") == {}

    remote_set_head(repo, "origin", None, auto=True)  # as the remote's HEAD says

    head = for_each_ref(repo, "refs/remotes/origin/HEAD")["refs/remotes/origin/HEAD"]
    assert head.symref == "refs/remotes/origin/main"


def test_remote_set_head_takes_a_head_or_auto(git_calls: list[GitCall]) -> None:
    with pytest.raises(ValueError, match="auto"):
        remote_set_head(FakeGit(), "origin", "main", auto=True)
    assert git_calls == []


def test_remote_names_that_look_like_options(repo: Git) -> None:
    remote_add(repo, "-x", "https://example.invalid/repo.git")
    update_ref(repo, [RefUpdate("refs/remotes/-x/main", "HEAD")])

    remote_set_head(repo, "-x", "main")

    head = for_each_ref(repo, "refs/remotes/-x/HEAD")["refs/remotes/-x/HEAD"]
    assert head.symref == "refs/remotes/-x/main"
    remote_set_head(repo, "-x", None)
    assert for_each_ref(repo, "refs/remotes/-x/HEAD") == {}


def test_add_remote_that_exists_raises(repo: Git) -> None:
    remote_add(repo, "origin", "https://example.invalid/repo.git")
    with pytest.raises(GitError):
        remote_add(repo, "origin", "https://example.invalid/other.git")


# symbolic_ref


def test_set_symbolic_ref_points_a_ref_at_another(repo: Git) -> None:
    symbolic_ref(repo, "refs/heads/sym", "refs/heads/main", message="pointed")

    assert for_each_ref(repo, "refs/heads/sym")["refs/heads/sym"].symref == "refs/heads/main"


def test_set_symbolic_ref_of_head_switches_without_a_checkout(repo: Git) -> None:
    symbolic_ref(repo, "HEAD", "refs/heads/unborn")

    assert for_each_ref(repo, "refs/heads/").keys() == {"refs/heads/main"}
    branch = status(repo, branch=True).branch
    assert branch is not None
    assert (branch.commit, branch.head) == (None, "unborn")


def test_set_symbolic_ref_takes_a_target_that_looks_like_an_option(repo: Git) -> None:
    # Refused for what it is, not taken as an option ("unknown switch").
    with pytest.raises(GitError, match="(?i)refusing to point HEAD outside of refs/"):
        symbolic_ref(repo, "HEAD", "-x")


# mv


def test_move_renames_files_in_the_worktree_and_the_index(repo: Git) -> None:
    mv(repo, ["a"], "# branch.head x")

    assert not (Path(repo.directory) / "a").exists()
    assert (Path(repo.directory) / "# branch.head x").read_bytes() == b"a\n"
    assert {entry.path for entry in status(repo).entries} == {"# branch.head x"}


def test_move_of_many_into_a_directory_is_one_process(repo: Git, git_calls: list[GitCall]) -> None:
    (Path(repo.directory) / "b").write_bytes(b"b\n")
    (Path(repo.directory) / "dir").mkdir()
    add(repo, ["b"])
    git_calls.clear()

    mv(repo, ["a", "b"], "dir")

    assert len(git_calls) == 1
    assert sorted(entry.path for entry in ls_tree(repo, write_tree(repo), recursive=True)) == [
        "dir/a",
        "dir/b",
    ]


def test_move_of_nothing_starts_no_process(repo: Git, git_calls: list[GitCall]) -> None:
    mv(repo, [], "dir")
    assert git_calls == []


def test_move_of_a_missing_file_raises(repo: Git) -> None:
    with pytest.raises(GitError):
        mv(repo, ["missing"], "b")


# update_index, read_tree and write_tree


def test_update_index_sets_and_removes_entries_in_one_process(
    repo: Git, git_calls: list[GitCall]
) -> None:
    [blob] = hash_object(repo, [b"new\n"], write=True)
    git_calls.clear()

    update_index(
        repo,
        [
            IndexEntry("100755", blob, "tool"),
            IndexEntry("160000", "1" * 40, "mod"),  # a submodule's commit, which needn't exist
            IndexEntry("0", ZERO, "a"),  # removed
        ],
    )

    assert len(git_calls) == 1
    entries = {e.path: (e.mode, e.id) for e in ls_tree(repo, write_tree(repo))}
    assert entries == {"tool": ("100755", blob), "mod": ("160000", "1" * 40)}


def test_update_index_of_nothing_starts_no_process(repo: Git, git_calls: list[GitCall]) -> None:
    update_index(repo, [])
    assert git_calls == []


def test_update_index_refuses_a_path_git_cant_take(repo: Git) -> None:
    with pytest.raises(ValueError, match="empty or holds a NUL"):
        update_index(repo, [IndexEntry("100644", ZERO, "a\0b")])


def test_update_index_raises_for_a_path_git_ignores(repo: Git) -> None:
    [blob] = hash_object(repo, [b"new\n"], write=True)
    # git refuses a path under .git in an index (and on Windows, a newline in one), but
    # --index-info only says so, and sets the rest.
    with pytest.raises(GitError, match=r"Ignoring path \.git/x"):
        update_index(repo, [IndexEntry("100644", blob, ".git/x"), IndexEntry("100644", blob, "b")])
    assert ls_files(repo) == ["a", "b"]


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="only Git for Windows refuses a newline in an index's path (see"
    " test_ls_files_lists_a_name_with_a_newline)",
)
def test_update_index_raises_for_a_newline_on_windows(repo: Git) -> None:
    [blob] = hash_object(repo, [b"new\n"], write=True)
    with pytest.raises(GitError, match="Ignoring path new"):
        update_index(repo, [IndexEntry("100644", blob, "new\nline")])
    assert ls_files(repo) == ["a"]


def test_read_tree_and_write_tree_in_a_temporary_index(repo: Git, tmp_path: Path) -> None:
    index = TemporaryIndex(repo, tmp_path / "index")
    [blob] = hash_object(repo, [b"b\n"], write=True)

    read_tree(repo, "HEAD", index=index)
    update_index(repo, [IndexEntry("100644", blob, "b")], index=index)
    tree = write_tree(repo, index=index)
    read_tree(repo, None, index=index)  # --empty

    assert sorted(e.path for e in ls_tree(repo, tree)) == ["a", "b"]
    assert write_tree(repo, index=index) == "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
    # The real index is as it was.
    assert write_tree(repo) == rev_parse(repo, Peel("HEAD", "tree"))[0]
    assert status(repo).entries == ()


def test_read_tree_refuses_a_tree_that_looks_like_an_option(repo: Git) -> None:
    with pytest.raises(ValueError, match="isn't a name"):
        read_tree(repo, "-x")


def test_update_index_removes_an_entry_in_a_sha256_repository(tmp_path: Path) -> None:
    init(Git(tmp_path), "repo", object_format="sha256")
    made = Git(tmp_path / "repo")
    [blob] = hash_object(made, [b"a\n"], write=True)
    update_index(made, [IndexEntry("100644", blob, "a"), IndexEntry("100644", blob, "b")])

    update_index(made, [IndexEntry("0", "0" * 64, "a")])

    assert [e.path for e in ls_tree(made, write_tree(made))] == ["b"]


def test_write_tree_of_an_index_with_a_conflict_raises(repo: Git) -> None:
    switch(repo, create=CreateBranch("other", Head()), quiet=True)
    (Path(repo.directory) / "a").write_bytes(b"other\n")
    commit(repo, "other", all=True, quiet=True)
    switch(repo, "main", quiet=True)
    (Path(repo.directory) / "a").write_bytes(b"main\n")
    commit(repo, "main", all=True, quiet=True)
    with pytest.raises(ConflictError):
        merge(repo, "other")

    with pytest.raises(GitError):
        write_tree(repo)
