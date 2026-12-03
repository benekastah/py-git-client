import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import pytest
from conftest import read_blob, rev
from oracle import git_bytes, git_result

import git_client.diffs
from git_client import (
    Ancestor,
    Backend,
    CatFile,
    CommitPatches,
    ConfigAdd,
    ConfigSet,
    CreateBranch,
    DiffPatch,
    Git,
    GitCache,
    GitError,
    GitTimeoutError,
    Head,
    IndexEntry,
    IndexPath,
    NeedsGitError,
    NotARepositoryError,
    Peel,
    Push,
    ReadOnlyGit,
    Ref,
    RefUpdate,
    Rev,
    Revisions,
    SetUpstream,
    Signature,
    Timeout,
    Track,
    TreeEntry,
    TreePath,
    UnknownRevisionError,
    Upstream,
    add,
    branch,
    cherry_pick,
    clone,
    commit,
    commit_tree,
    config_get,
    config_get_colorbool,
    config_list,
    decode,
    fetch,
    for_each_ref,
    hash_object,
    init,
    merge,
    merge_file,
    mktree,
    mv,
    patch_id,
    printable,
    reflog,
    remote_add,
    remote_set_head,
    replace,
    rev_list,
    rev_parse,
    revert,
    switch,
    symbolic_ref,
    tag,
    update_index,
    update_ref,
    worktree_add,
)
from git_client.batch import _ahead_behind_alone  # pyright: ignore[reportPrivateUsage]
from git_client.client import added_environment
from git_client.diffs import OWN_ATTRIBUTES_CONFIG, PATCH_CONFIG
from git_client.revisions import revision_arg
from git_client.testing import FakeGit, GitCall, RepoTemplates

ZEROS = "0" * 40


def test_config_gives_every_value_of_each_key_in_order(repo: Git) -> None:
    repo.write_configs(ConfigAdd("remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*"))
    repo.write_configs(ConfigAdd("remote.origin.fetch", "+refs/tags/*:refs/tags/*"))
    repo.write_configs(ConfigSet("branch.main.description", "line one\nline two"))

    entries = config_list(repo)

    assert entries["remote.origin.fetch"] == [
        "+refs/heads/*:refs/remotes/origin/*",
        "+refs/tags/*:refs/tags/*",
    ]
    assert entries["branch.main.description"] == ["line one\nline two"]
    assert entries["user.name"] == ["Test"]


def test_a_fixed_reads_own_timeout_takes_the_clients_place(repo: Git) -> None:
    # These reads run a command the library fixes, so a test can't have git wait on an alias:
    # a client timeout of 0 stops whatever git runs, and each call's own timeout replaces it.
    impatient = ReadOnlyGit(repo.directory, timeout=0, backend=Backend.GIT)

    assert config_list(impatient, timeout=None)["user.name"] == ["Test"]
    assert config_get(impatient, "user.name", timeout=None) == {"user.name": "Test"}
    assert not config_get_colorbool(impatient, "color.ui", stdout_is_tty=False, timeout=None)
    assert set(for_each_ref(impatient, "refs/heads/", timeout=None)) == {"refs/heads/main"}

    with pytest.raises(GitTimeoutError):
        config_list(impatient)


def test_config_tells_a_key_with_no_value_from_an_empty_one(repo: Git) -> None:
    with (Path(repo.directory) / ".git" / "config").open("a", encoding="utf-8") as f:
        f.write("[flags]\n\tbare\n\tempty =\n")

    entries = config_list(repo)

    # git reads the first as true and the second as false.
    assert entries["flags.bare"] == [None]
    assert entries["flags.empty"] == [""]


def test_config_keeps_bytes_that_arent_utf8_for_printable_to_replace(repo: Git) -> None:
    with (Path(repo.directory) / ".git" / "config").open("ab") as f:
        f.write(b"[tool]\n\tname = caf\xe9\n")

    [name] = config_list(repo)["tool.name"]

    assert name == "caf\udce9"
    assert printable(name) == "caf\ufffd"


def test_config_gives_keys_as_git_prints_them(repo: Git) -> None:
    repo.write_configs(ConfigSet("Branch.Topic.pushRemote", "origin"))

    # The section and name in lower case, the subsection as written.
    assert config_list(repo)["branch.Topic.pushremote"] == ["origin"]


def test_patch_ids_in_a_sha256_repository(tmp_path: Path) -> None:
    git = Git(tmp_path / "repo")
    init(Git(tmp_path), str(tmp_path / "repo"), object_format="sha256")
    (tmp_path / "repo" / "a").write_bytes(b"a\n")
    add(git, ["a"])
    commit(git, "first", quiet=True)

    [patches] = patch_id(git, [CommitPatches(Revisions("HEAD"))])

    assert [commit for _, commit in patches] == [rev(git, "HEAD")]


def test_refs_gives_each_refs_object_upstream_and_whether_head_is_on_it(
    repo: Git, tmp_path: Path
) -> None:
    origin = tmp_path / "origin.git"
    clone(repo, repo.directory, str(origin), bare=True)
    remote_add(repo, "origin", str(origin))
    fetch(repo, ["origin"])
    branch(repo, set_upstream=SetUpstream("main", "origin/main"))
    branch(repo, create=CreateBranch("topic", Head()))
    remote_set_head(repo, "origin", "main")

    found = for_each_ref(repo, "refs/heads/", "refs/remotes/")

    head = rev(repo, "HEAD")
    assert found["refs/heads/main"].object == head
    assert found["refs/heads/main"].upstream == "refs/remotes/origin/main"
    assert found["refs/heads/main"].head
    assert not found["refs/heads/topic"].head
    assert found["refs/heads/topic"].upstream == ""
    assert found["refs/remotes/origin/HEAD"].symref == "refs/remotes/origin/main"


def test_refs_names_a_branch_fully_even_when_a_tag_has_its_name(repo: Git) -> None:
    # %(refname:short) would give the branch as "heads/v1", which names no branch.
    tag(repo, "v1", Head())
    commit(repo, "second", quiet=True, allow_empty=True)
    branch(repo, create=CreateBranch("v1", Head()))
    branch(repo, set_upstream=SetUpstream("v1", "main"))

    ref = for_each_ref(repo, "refs/heads/")["refs/heads/v1"]

    assert ref.object == rev(repo, "refs/heads/v1")
    assert ref.object != rev(repo, "refs/tags/v1")
    assert ref.upstream == "refs/heads/main"


def test_refs_keeps_bytes_that_arent_utf8_for_printable_to_replace(repo: Git) -> None:
    # In an upstream's name in the config rather than a branch's name, which macOS and Windows
    # can't store: Latin-1's é, which isn't UTF-8. Written to the file, as Windows can't pass
    # the byte in an argument.
    with (Path(repo.directory) / ".git" / "config").open("ab") as config_file:
        config_file.write(b'[branch "main"]\n\tremote = .\n\tmerge = refs/heads/caf\xe9\n')

    upstream = for_each_ref(repo, "refs/heads/main")["refs/heads/main"].upstream

    assert upstream == "refs/heads/caf\udce9"
    assert printable(upstream) == "refs/heads/caf\ufffd"


def test_refs_splits_its_listing_only_where_git_does(repo: Git) -> None:
    # Python's splitlines would split this name too.
    branch(repo, create=CreateBranch("a\u2028b", Head()))

    assert set(for_each_ref(repo, "refs/heads/")) == {"refs/heads/main", "refs/heads/a\u2028b"}


def test_refs_takes_a_pattern_that_looks_like_an_option_as_a_pattern(repo: Git) -> None:
    branch(repo, create=CreateBranch("topic", Head()))

    assert for_each_ref(repo, "--points-at=topic") == {}


def _branches_that_track(git: Git) -> None:
    """main at "second" (2020-01-02); `synced`, `ahead` (2020-01-04), `behind` (at "first",
    made now) and `topic` ("first" then 2020-01-03), each tracking main; `gone`, tracking
    origin's missing `gone`; topic pushing to origin, whose `topic` is at "first"; and tags:
    `v1` (annotated, at main) and `tree` (at main's tree)."""

    def dated_commit(message: str, day: int) -> None:
        committer = Signature("Test", "test@example.com", datetime(2020, 1, day, tzinfo=UTC))
        commit(git, message, quiet=True, allow_empty=True, committer=committer)

    branch(git, create=CreateBranch("behind", Head()))
    branch(git, create=CreateBranch("topic", Head()))
    dated_commit("second", 2)
    branch(git, create=CreateBranch("synced", Head()))
    branch(git, create=CreateBranch("gone", Head()))
    switch(git, create=CreateBranch("ahead", Head()), quiet=True)
    dated_commit("ahead", 4)
    switch(git, "topic", quiet=True)
    dated_commit("topic", 3)
    switch(git, "main", quiet=True)
    for name in ("synced", "ahead", "behind", "topic"):
        branch(git, set_upstream=SetUpstream(name, "main"))
    remote_add(git, "origin", "https://example.invalid/repo.git")
    git.write_configs(
        ConfigSet("branch.gone.remote", "origin"),
        ConfigSet("branch.gone.merge", "refs/heads/gone"),
        ConfigSet("push.default", "current"),
        ConfigSet("branch.topic.pushRemote", "origin"),
    )
    update_ref(git, [RefUpdate("refs/remotes/origin/topic", "behind")])
    tag(git, "v1", Head(), annotate="v1")
    tag(git, "tree", Peel("main", "tree"))


@pytest.fixture
def tracking(repo_from: RepoFrom) -> Git:
    """A copy of `_branches_that_track`'s repository."""
    return repo_from("tracking", _branches_that_track)


def test_refs_reads_how_each_branch_stands_against_its_upstream_as_git_says(
    tracking: Git,
) -> None:
    found = for_each_ref(tracking, "refs/heads/", track=True)

    assert {name.removeprefix("refs/heads/"): ref.track for name, ref in found.items()} == {
        "main": None,  # no upstream
        "synced": Track(),
        "ahead": Track(ahead=1),
        "behind": Track(behind=1),
        "topic": Track(ahead=1, behind=1),
        "gone": Track(gone=True),
    }


def test_refs_reads_where_each_branch_fetches_from_and_pushes_to(tracking: Git) -> None:
    found = for_each_ref(tracking, "refs/heads/", "refs/tags/v1", remotes=True, push_track=True)

    topic, gone, tag = (found[f"refs/{name}"] for name in ("heads/topic", "heads/gone", "tags/v1"))
    assert (topic.upstream_remote, topic.upstream_remote_ref) == (".", "refs/heads/main")
    assert (topic.push, topic.push_remote) == ("refs/remotes/origin/topic", "origin")
    assert topic.push_track == Track(ahead=1)
    assert (gone.upstream_remote, gone.upstream_remote_ref) == ("origin", "refs/heads/gone")
    assert gone.push_track == Track(gone=True)  # origin has no gone
    # push.default=current pushes main to origin, but no push remote is set for it.
    main = found["refs/heads/main"]
    assert (main.push, main.push_remote) == ("refs/remotes/origin/main", "")
    assert (tag.upstream_remote, tag.push, tag.push_track) == ("", "", None)


def test_refs_reads_each_refs_and_upstreams_short_name_as_git_shortens_it(
    tracking: Git,
) -> None:
    branch(tracking, create=CreateBranch("v1", "topic", track=True))  # named like a tag
    branch(tracking, set_upstream=SetUpstream("main", "refs/heads/v1"))

    found = for_each_ref(tracking, short_names=True)

    shortened = {ref.short_name: ref.upstream_short_name for ref in found.values()}
    assert shortened == {
        "main": "heads/v1",  # unambiguous, unlike "v1"
        "synced": "main",
        "ahead": "main",
        "behind": "main",
        "topic": "main",
        "gone": "origin/gone",
        "heads/v1": "topic",
        "origin/topic": "",
        "tags/v1": "",
        "tree": "",
    }
    unasked = for_each_ref(tracking, "refs/heads/main")["refs/heads/main"]
    assert (unasked.short_name, unasked.upstream_short_name) == (None, None)


def test_refs_reads_each_commits_committer_date(tracking: Git) -> None:
    found = for_each_ref(tracking, "refs/heads/main", "refs/tags/v1", dates=True)

    assert found["refs/heads/main"].committer_date == datetime(2020, 1, 2, tzinfo=UTC)
    assert found["refs/tags/v1"].committer_date is None  # a tag, not a commit


def test_refs_counts_each_refs_commits_ahead_of_and_behind_a_base(tracking: Git) -> None:
    found = for_each_ref(tracking, ahead_behind="main")

    assert found["refs/heads/topic"].ahead_behind == (1, 1)
    assert found["refs/heads/behind"].ahead_behind == (0, 1)
    assert found["refs/tags/v1"].ahead_behind == (0, 0)  # the commit it tags
    assert found["refs/tags/tree"].ahead_behind is None  # no commit


def test_refs_counts_ahead_behind_a_ref_at_a_time_as_git_before_2_41_must(
    tracking: Git,
) -> None:
    # Called directly, so that a newer git tests it too; git 2.36's CI runs it through refs.
    counted = _ahead_behind_alone(tracking, "main", for_each_ref(tracking).values())

    assert counted["refs/heads/topic"] == (1, 1)
    assert counted["refs/heads/behind"] == (0, 1)
    assert counted["refs/tags/v1"] == (0, 0)
    assert counted["refs/tags/tree"] is None


def test_refs_counts_ahead_behind_beside_the_other_fields_it_reads(
    tracking: Git, git_calls: list[GitCall], git_version: tuple[int, int, int]
) -> None:
    found = for_each_ref(
        tracking, "refs/heads/", "refs/tags/", ahead_behind="main", dates=True, track=True
    )

    topic = found["refs/heads/topic"]
    assert (topic.ahead_behind, topic.track) == ((1, 1), Track(ahead=1, behind=1))
    assert topic.committer_date == datetime(2020, 1, 3, tzinfo=UTC)
    assert found["refs/tags/v1"].ahead_behind == (0, 0)  # the commit it tags
    assert found["refs/tags/tree"].ahead_behind is None  # no commit
    # A git before 2.41 doesn't know %(ahead-behind:<base>), so its for-each-ref fails: the
    # refs are listed again without it (the other fields still read), and counted from a
    # rev-parse of the base and one rev-list per ref (see _ahead_behind_alone).
    expected = ["for-each-ref"]
    if git_version < (2, 41):
        expected += ["for-each-ref", "rev-parse", *["rev-list"] * len(found)]
    assert [call[0] for call in git_calls] == expected


def test_refs_says_an_ahead_behind_base_names_nothing_on_every_git(tracking: Git) -> None:
    # git 2.41 says "failed to find 'nothing'"; before, the fallback's rev-parse says why.
    with pytest.raises(UnknownRevisionError):
        for_each_ref(tracking, ahead_behind="nothing")


# A path names a blob or tree, never a commit: as a base (and so in the fallback's
# <base>^{commit}, where git would read the rest as the path's), it's refused before git starts.
@pytest.mark.parametrize("base", [TreePath("main", "a"), IndexPath("a")])
def test_refs_refuses_a_path_as_an_ahead_behind_base(
    tracking: Git, base: Rev, git_calls: list[GitCall]
) -> None:
    with pytest.raises(TypeError, match="names no commit"):
        for_each_ref(tracking, ahead_behind=base)
    with pytest.raises(TypeError, match="names no commit"):
        _ahead_behind_alone(tracking, base, [])
    assert git_calls == []


def test_refs_counts_ahead_behind_an_object_base_alone_too(tracking: Git) -> None:
    counted = _ahead_behind_alone(tracking, Ancestor("main", 0), for_each_ref(tracking).values())

    assert counted["refs/heads/topic"] == (1, 1)


def test_refs_refuses_an_ahead_behind_base_a_format_cant_hold(repo: Git) -> None:
    with pytest.raises(ValueError, match=r"\)"):
        for_each_ref(repo, ahead_behind="a)b")


def test_refs_keeps_the_refs_git_filters_for(tracking: Git) -> None:
    def names(found: dict[str, Ref]) -> set[str]:
        return {name.removeprefix("refs/heads/") for name in found}

    main = rev(tracking, "main")
    heads = "refs/heads/"
    assert names(for_each_ref(tracking, heads, contains="topic")) == {"topic"}
    assert names(for_each_ref(tracking, heads, no_contains="main")) == {"behind", "topic"}
    assert names(for_each_ref(tracking, heads, merged="behind")) == {"behind"}
    assert names(for_each_ref(tracking, heads, merged="ahead", no_merged="main")) == {"ahead"}
    assert names(for_each_ref(tracking, heads, points_at=main)) == {"main", "synced", "gone"}


def test_refs_filters_take_one_revision_or_several(tracking: Git) -> None:
    def names(found: dict[str, Ref]) -> set[str]:
        return {name.removeprefix("refs/heads/") for name in found}

    heads = "refs/heads/"
    first, second = rev(tracking, "behind"), rev(tracking, "main")
    second_is_at = {"main", "synced", "gone"}

    # git keeps a ref that matches any of contains', merged's and points_at's revisions, and
    # one that matches none of no_contains' and no_merged's.
    assert names(for_each_ref(tracking, heads, contains=["topic", "ahead"])) == {"topic", "ahead"}
    assert names(for_each_ref(tracking, heads, no_contains=["topic", "ahead"])) == {
        *second_is_at,
        "behind",
    }
    assert names(for_each_ref(tracking, heads, merged=["behind", "ahead"])) == {
        *second_is_at,
        "behind",
        "ahead",
    }
    assert names(for_each_ref(tracking, heads, no_merged=["topic", "behind"])) == {
        *second_is_at,
        "ahead",
    }
    assert names(for_each_ref(tracking, heads, points_at=[first, second])) == {
        *second_is_at,
        "behind",
    }


def test_refs_refuses_an_empty_positive_filter(repo: Git, git_calls: list[GitCall]) -> None:
    # A ref is kept if it matches one of them, so none would keep none; but git, given no
    # option at all, keeps every ref. As for count=0, which it would read as all of them,
    # the library refuses it rather than answer the opposite of what was asked.
    with pytest.raises(ValueError, match="contains"):
        for_each_ref(repo, contains=[])
    with pytest.raises(ValueError, match="merged"):
        for_each_ref(repo, merged=[])
    with pytest.raises(ValueError, match="points_at"):
        for_each_ref(repo, points_at=[])
    assert git_calls == []

    # An empty negative filter leaves every ref, which is what excluding none of them means.
    found = for_each_ref(repo, "refs/heads/", no_contains=[], no_merged=[])

    assert set(found) == {"refs/heads/main"}


def test_refs_sorts_by_its_first_key_first_and_keeps_count(tracking: Git) -> None:
    found = for_each_ref(tracking, "refs/heads/", sort=["-committerdate", "refname"], count=3)

    assert list(found) == ["refs/heads/behind", "refs/heads/ahead", "refs/heads/topic"]


@pytest.mark.parametrize("count", [0, -1])
def test_refs_refuses_a_count_below_one(repo: Git, count: int) -> None:
    # git would list every ref for 0.
    with pytest.raises(ValueError, match="count"):
        for_each_ref(repo, count=count)


def test_refs_sort_is_a_sequence(repo: Git, git_calls: list[GitCall]) -> None:
    # The keys are read in reverse (git's last key decides), which an iterator can't be: it
    # raises "not reversible", saying nothing about what to pass instead.
    with pytest.raises(TypeError, match="sequence"):
        for_each_ref(repo, sort=(key for key in ["refname"]))  # pyright: ignore[reportArgumentType]

    assert git_calls == []


def command_name(call: list[str]) -> str:
    """The command a call of git ran, after any `-c <setting>`."""
    while call[0] == "-c":
        call = call[2:]
    return call[0]


@pytest.mark.parametrize("backend", [Backend.SMART, Backend.GIT])
def test_patch_ids_reads_each_specs_patches_with_one_patch_id(
    repo: Git, git_calls: list[list[str]], backend: Backend
) -> None:
    repo = Git(repo.directory, backend=backend)
    switch(repo, create=CreateBranch("topic", Head()), quiet=True)
    for name in ("b", "c"):
        (Path(repo.directory) / name).write_bytes(f"{name}\n".encode())
        add(repo, [name])
        commit(repo, name, quiet=True)
    switch(repo, "main", quiet=True)
    # A commit of main's own first, so the cherry-pick has another parent, and so another id.
    commit(repo, "on main", quiet=True, allow_empty=True)
    cherry_pick(repo, Ancestor("topic", 1))
    topic, topic_1, main = (rev(repo, name) for name in ("topic", "topic~1", "main"))
    git_calls.clear()

    on_topic, on_main, a_diff, nothing, an_empty_commit, a_commit = patch_id(
        repo,
        [
            CommitPatches(Revisions("topic", "main")),
            CommitPatches(Revisions("main", "topic")),
            DiffPatch((Ancestor("topic", 2), Ancestor("topic", 1))),
            CommitPatches(Revisions("main", "main")),
            DiffPatch(Ancestor("main", 1)),
            DiffPatch(Ancestor("topic", 1)),
        ],
    )

    assert [commit for _, commit in on_topic] == [
        topic,
        topic_1,
    ]
    # The cherry-pick is the same change as topic's first commit, and so are the diffs. (The
    # empty commit has no patch.)
    assert on_main == [(on_topic[1][0], main)]
    assert a_diff == [(on_topic[1][0], "0" * 40)]
    assert nothing == []
    assert a_commit == [on_topic[1]]
    assert an_empty_commit == []
    # One diff-tree for the diffs, the walks' commits' too, which libgit2 walks, and whose
    # names it resolves; and one patch-id for all. Under Backend.GIT, a log for each walk, and
    # a CatFile for the diffs' names.
    by_git = ["cat-file", "log", "log", "log"] if backend is Backend.GIT else []
    assert sorted(command_name(call) for call in git_calls if call[0] != "rev-parse") == sorted(
        ["diff-tree", "patch-id", *by_git]
    )


def test_patch_ids_takes_a_read_only_client(repo: Git) -> None:
    assert patch_id(repo.read_only(), [CommitPatches(Revisions("HEAD"))]) == patch_id(
        repo, [CommitPatches(Revisions("HEAD"))]
    )


def reverting(repo: Git) -> None:
    """Changes for repo_from: on main, a file of five lines, a commit changing its second
    ("change"), one changing its fourth ("later"), and a revert of "change"."""
    path = Path(repo.directory) / "f"
    lines = [b"1\n", b"2\n", b"3\n", b"4\n", b"5\n"]
    for line, message in ((None, "add f"), (1, "change"), (3, "later")):
        if line is not None:
            lines[line] = b"x" + lines[line]
        path.write_bytes(b"".join(lines))
        add(repo, ["f"])
        commit(repo, message, quiet=True)
    revert(repo, Ancestor("HEAD", 1))


def test_patch_ids_gives_a_reversed_patch_the_id_of_its_revert(repo_from: RepoFrom) -> None:
    repo = repo_from("reverting", reverting)
    change = rev(repo, "HEAD~2")

    undone, revert, swapped, reversed_diff = (
        patch_id
        for [(patch_id, _)] in patch_id(
            repo,
            [
                CommitPatches(Revisions(change, Ancestor(change, 1)), reverse=True, context=0),
                CommitPatches(Revisions("HEAD", Ancestor("HEAD", 1)), context=0),
                DiffPatch((change, Ancestor(change, 1)), context=0),
                DiffPatch(change, reverse=True, context=0),
            ],
        )
    )

    assert undone == revert == swapped == reversed_diff


def test_patch_ids_takes_context_lines_into_the_id(repo_from: RepoFrom) -> None:
    # The revert was made after "later" changed a line near the one "change" changed, so with
    # context, undoing "change" isn't the same patch.
    repo = repo_from("reverting", reverting)

    [undone], [revert] = patch_id(
        repo,
        [
            CommitPatches(Revisions(Ancestor("HEAD", 2), Ancestor("HEAD", 3)), reverse=True),
            CommitPatches(Revisions("HEAD", Ancestor("HEAD", 1))),
        ],
    )

    assert undone[0] != revert[0]


def test_patch_ids_gives_a_commits_whole_patch_with_full_diff(repo_from: RepoFrom) -> None:
    def change_two(repo: Git) -> None:
        for name in ("b", "c"):
            (Path(repo.directory) / name).write_bytes(b"x\n")
        add(repo, ["b", "c"])
        commit(repo, "two", quiet=True)

    repo = repo_from("changing-two", change_two)
    walk = Revisions("HEAD", Ancestor("HEAD", 1), paths=["b"])

    [whole], [full], [limited] = patch_id(
        repo,
        [
            CommitPatches(Revisions("HEAD", Ancestor("HEAD", 1))),
            CommitPatches(walk, full_diff=True),
            CommitPatches(walk),
        ],
    )

    assert full == whole
    assert limited != whole


def test_patch_ids_refuses_negative_context() -> None:
    with pytest.raises(ValueError, match="context"):
        CommitPatches(Revisions("HEAD"), context=-1)
    with pytest.raises(ValueError, match="context"):
        DiffPatch("HEAD", context=-1)


# The repo_from fixture's type (see conftest.py).
RepoFrom = Callable[[str, Callable[[Git], None]], Git]

# patch_id's specs for topic_changing's topic: its log, and a diff.
TOPIC = [CommitPatches(Revisions("topic", "main")), DiffPatch(("main", "topic"))]


def topic_changing(repo_from: RepoFrom, path: str, after: bytes = b"after\n") -> Git:
    """A repository with a commit of `path` on main, and a change to it on a new branch,
    topic (see TOPIC)."""

    def change(repo: Git) -> None:
        file = Path(repo.directory) / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"before\n")
        add(repo, [path])
        commit(repo, f"add {path}", quiet=True)
        switch(repo, create=CreateBranch("topic", Head()), quiet=True)
        file.write_bytes(after)
        commit(repo, f"change {path}", quiet=True, all=True)

    return repo_from(f"topic-changing-{path}-{after.hex()}", change)


def test_patch_ids_sees_the_whole_worktree_whatever_diff_relative_says(
    repo_from: RepoFrom,
) -> None:
    repo = topic_changing(repo_from, "top")
    (Path(repo.directory) / "sub").mkdir()
    expected = patch_id(repo, TOPIC)
    repo.write_configs(ConfigSet("diff.relative", "true"))

    assert patch_id(Git(Path(repo.directory) / "sub"), TOPIC) == expected
    assert all(expected)


def test_patch_ids_sees_a_submodule_the_config_ignores(repo: Git) -> None:
    (Path(repo.directory) / ".gitmodules").write_text(
        '[submodule "mod"]\n\tpath = mod\n\turl = ./mod\n', encoding="utf-8"
    )
    add(repo, [".gitmodules"])
    update_index(repo, [IndexEntry("160000", f"{'1' * 40}", "mod")])
    commit(repo, "add mod", quiet=True)
    switch(repo, create=CreateBranch("topic", Head()), quiet=True)
    update_index(repo, [IndexEntry("160000", f"{'2' * 40}", "mod")])
    commit(repo, "move mod", quiet=True)
    expected = patch_id(repo, TOPIC)
    repo.write_configs(ConfigSet("submodule.mod.ignore", "all"))

    assert patch_id(repo, TOPIC) == expected
    assert all(expected)


def moving_a_submodule(repo: Git) -> None:
    """Changes for repo_from: on main, a commit adding a submodule, mod, then one moving it to
    another commit (neither of which the repository has)."""
    (Path(repo.directory) / ".gitmodules").write_text(
        '[submodule "mod"]\n\tpath = mod\n\turl = ./mod\n', encoding="utf-8"
    )
    add(repo, [".gitmodules"])
    update_index(repo, [IndexEntry("160000", f"{'1' * 40}", "mod")])
    commit(repo, "add mod", quiet=True)
    update_index(repo, [IndexEntry("160000", f"{'2' * 40}", "mod")])
    commit(repo, "move mod", quiet=True)


# patch_id's specs for moving_a_submodule's main: every commit, the root's too, a diff, and the
# root commit's own patch.
MAIN = [
    CommitPatches(Revisions("main")),
    DiffPatch((Ancestor("main", 2), "main")),
    DiffPatch(Ancestor("main", 2)),
]


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("diff.noprefix", "true"),
        ("color.ui", "always"),
        ("log.abbrevCommit", "true"),
        ("format.pretty", "format:%s"),
        ("diff.submodule", "log"),
        ("diff.submodule", "diff"),
        ("log.showRoot", "false"),
    ],
)
def test_patch_ids_gives_the_same_ids_whatever_the_config_says(
    repo_from: RepoFrom, key: str, value: str
) -> None:
    repo = repo_from("moving-a-submodule", moving_a_submodule)
    expected = patch_id(repo, MAIN)
    repo.write_configs(ConfigSet(key, value))

    assert patch_id(repo, MAIN) == expected
    # Each commit's patch: the root's, adding mod, and moving it; the diff's; and the root's.
    assert [len(patches) for patches in expected] == [3, 1, 1]
    assert expected[2] == expected[0][-1:]


def renaming_topic(repo_from: RepoFrom) -> Git:
    """A repository whose topic renames a file and changes it: lines that myers and histogram
    diff differently, and two changes 8 lines apart, which git's default context keeps in
    hunks of their own, but diff.context or diff.interHunkContext doesn't (see TOPIC)."""

    def change(repo: Git) -> None:
        directory = Path(repo.directory)
        (directory / "old").write_bytes(b"b\na\n{\na\n}\n}\n}\n}\nx\ny\nz\n1\n2\n3\n4\n5\nq\n")
        add(repo, ["old"])
        commit(repo, "add old", quiet=True)
        switch(repo, create=CreateBranch("topic", Head()), quiet=True)
        mv(repo, ["old"], "new")
        (directory / "new").write_bytes(b"}\nb\na\n{\n}\n}\na\n}\n}\nx\ny\nz\n1\n2\n3\n4\n5\nQ\n")
        commit(repo, "rename old", quiet=True, all=True)

    return repo_from("renaming-topic", change)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("diff.renames", "false"),
        ("diff.context", "1"),
        ("diff.algorithm", "histogram"),
        ("diff.interHunkContext", "10"),
    ],
)
def test_patch_ids_gives_a_diff_and_a_log_the_same_ids_whatever_the_config_says(
    repo_from: RepoFrom, key: str, value: str
) -> None:
    repo = renaming_topic(repo_from)
    expected = patch_id(repo, TOPIC)
    repo.write_configs(ConfigSet(key, value))

    [log], [diff] = patch_id(repo, TOPIC)

    assert [log, diff] == [patch for [patch] in expected]
    assert diff == (log[0], "0" * 40)


def test_patch_ids_follows_no_rename_whatever_log_follow_says(repo_from: RepoFrom) -> None:
    repo = renaming_topic(repo_from)
    repo.write_configs(ConfigSet("log.follow", "true"))

    [patches] = patch_id(repo, [CommitPatches(Revisions("topic", paths=["new"]))])

    # Only the rename: "add old" changed no "new".
    assert [commit for _, commit in patches] == [rev(repo, "topic")]


def test_patch_ids_maps_no_author_whatever_the_mailmap_says(repo: Git) -> None:
    # As commits' Revisions(author=...) does: the author as the commit records it.
    (Path(repo.directory) / ".mailmap").write_text(
        "Other <other@example.com> <test@example.com>\n", encoding="utf-8"
    )
    author = rev_list(repo, Revisions("HEAD"), max_count=1)[0].author.email

    mapped, recorded = patch_id(
        repo,
        [
            CommitPatches(Revisions("HEAD", author="Other")),
            CommitPatches(Revisions("HEAD", author=author)),
        ],
    )

    assert mapped == []
    assert len(recorded) == 1


@pytest.mark.parametrize(
    ("path", "after", "key", "value"),
    [
        ("bin", b"\0after\n", "core.abbrev", "20"),  # a binary file's ids
        ("café", b"after\n", "core.quotePath", "false"),  # how a path is quoted
    ],
)
def test_patch_ids_gives_a_file_the_same_id_whatever_the_config_says(
    repo_from: RepoFrom, path: str, after: bytes, key: str, value: str
) -> None:
    repo = topic_changing(repo_from, path, after)
    expected = patch_id(repo, TOPIC)
    repo.write_configs(ConfigSet(key, value))

    assert patch_id(repo, TOPIC) == expected
    assert all(expected)


def merging(repo: Git) -> None:
    """Changes for repo_from: on main, a commit, then a merge of topic, which adds a file."""
    switch(repo, create=CreateBranch("topic", Head()), quiet=True)
    (Path(repo.directory) / "t").write_bytes(b"t\n")
    add(repo, ["t"])
    commit(repo, "t", quiet=True)
    switch(repo, "main", quiet=True)
    commit(repo, "m", quiet=True, allow_empty=True)
    merge(repo, "topic", quiet=True)


def test_patch_ids_gives_a_merge_no_patch_even_walking_first_parents(
    repo_from: RepoFrom,
) -> None:
    # git 2.31 and newer show each merge's diff against its first parent with --first-parent.
    repo = repo_from("merging", merging)

    walk, merge = patch_id(
        repo, [CommitPatches(Revisions("main", "topic", first_parent=True)), DiffPatch("main")]
    )

    assert walk == []  # the merge, and "m", which changes nothing
    assert merge == []


def changing_two_with_blank_lines(repo: Git) -> None:
    """Changes for repo_from: a commit changing two files, the first next to a blank line."""
    for contents in ((b"1\n2\n\n4\n", b"x\n"), (b"1\nTWO\n\n4\n", b"y\n")):
        for name, content in zip(("a", "b"), contents, strict=True):
            (Path(repo.directory) / name).write_bytes(content)
        add(repo, ["a", "b"])
        commit(repo, "change", quiet=True)


def test_patch_ids_gives_the_same_ids_whatever_diff_suppress_blank_empty_says(
    repo_from: RepoFrom,
) -> None:
    # Which prints a blank line of context as an empty line, which patch-id doesn't count.
    repo = repo_from("changing-two-with-blank-lines", changing_two_with_blank_lines)
    specs = [CommitPatches(Revisions("HEAD", Ancestor("HEAD", 1))), DiffPatch("HEAD")]
    expected = patch_id(repo, specs)
    repo.write_configs(ConfigSet("diff.suppressBlankEmpty", "true"))

    assert patch_id(repo, specs) == expected
    assert all(expected)


def test_patch_ids_takes_paths_from_the_top_as_they_are(
    repo_from: RepoFrom, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = topic_changing(repo_from, "top")
    (Path(repo.directory) / "sub").mkdir()
    # Which would have git take ":(top,literal)top" as a name, were it not overridden.
    monkeypatch.setenv("GIT_LITERAL_PATHSPECS", "1")
    sub = Git(Path(repo.directory) / "sub")

    from_top, as_pattern = patch_id(
        sub,
        [
            CommitPatches(Revisions("topic", "main", paths=["no-such-path", "top"])),
            CommitPatches(Revisions("topic", "main", paths=["to*"])),
        ],
    )

    assert [commit for _, commit in from_top] == [rev(repo, "topic")]
    # "to*" names no path: it's taken as a name, not a pattern.
    assert as_pattern == []


def test_patch_ids_takes_paths_from_the_top_case_sensitively(
    repo_from: RepoFrom, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = topic_changing(repo_from, "Ab")
    # Which would have "ab" name "Ab" too, were it not overridden.
    monkeypatch.setenv("GIT_ICASE_PATHSPECS", "1")
    git = Git(repo.directory)

    [lower] = patch_id(git, [CommitPatches(Revisions("topic", "main", paths=["ab"]))])

    assert lower == []


def test_patch_ids_runs_no_textconv(repo_from: RepoFrom) -> None:
    repo = topic_changing(repo_from, "b.txt")
    expected = patch_id(repo, TOPIC)
    (Path(repo.directory) / ".git" / "info" / "attributes").write_text(
        "*.txt diff=mine\n", encoding="utf-8"
    )
    repo.write_configs(ConfigSet("diff.mine.textconv", "no-such-textconv"))

    assert patch_id(repo, TOPIC) == expected


def test_patch_ids_read_no_attributes_file_of_the_users(
    repo_from: RepoFrom, git_config: Path, tmp_path: Path
) -> None:
    repo = topic_changing(repo_from, "b.txt")
    expected = patch_id(repo, TOPIC)
    # Which would have b.txt hashed by its blobs' ids, as a binary file is.
    (tmp_path / "attributes").write_text("* -diff\n", encoding="utf-8")
    with git_config.open("a", encoding="utf-8") as config:
        config.write(f"[core]\n\tattributesFile = {(tmp_path / 'attributes').as_posix()}\n")

    assert patch_id(repo, TOPIC) == expected


def test_patch_ids_checks_no_signature(
    repo: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A commit with a signature (not a real one: git runs gpg on it all the same).
    with CatFile(repo) as cat_file:
        unsigned = cat_file.read(rev(repo, "HEAD"), "commit")[1]
    headers, message = unsigned.split(b"\n\n", 1)
    signature = b"gpgsig -----BEGIN PGP SIGNATURE-----\n \n x\n -----END PGP SIGNATURE-----"
    [signed] = hash_object(
        repo, [headers + b"\n" + signature + b"\n\n" + message], type="commit", write=True
    )
    repo.write_configs(
        ConfigSet("log.showSignature", "true"),
        ConfigSet("gpg.program", "no-such-gpg"),
    )
    trace = tmp_path / "trace"
    monkeypatch.setenv("GIT_TRACE", str(trace))
    traced = Git(repo.directory)

    [[(_, commit)]] = patch_id(traced, [CommitPatches(Revisions(signed))])

    assert commit == signed
    assert "no-such-gpg" not in trace.read_text(encoding="utf-8")


def test_patch_ids_reads_the_object_format_once_per_client(
    repo: Git, git_calls: list[list[str]]
) -> None:
    git = Git(repo.directory, cache=GitCache(), backend=Backend.GIT)
    patch_id(git, [CommitPatches(Revisions("HEAD"))])
    patch_id(git, [CommitPatches(Revisions("HEAD"))])

    assert [command_name(call) for call in git_calls] == [
        "rev-parse",
        "log",
        "patch-id",
        "log",
        "patch-id",
    ]


@pytest.mark.parametrize(
    "output",
    [
        b"",  # no header
        b"1 2\n",  # another
        ZEROS.encode() + b" " + ZEROS.encode() + b"\n",  # one, but not the second's
    ],
)
def test_patch_ids_raises_for_diff_tree_output_git_doesnt_document(
    monkeypatch: pytest.MonkeyPatch, output: bytes
) -> None:
    # Every name naming ZEROS, in place of the CatFile, which a FakeGit can't start.
    def resolve(git: ReadOnlyGit, names: list[tuple[str, str]]) -> list[bytes]:
        return [ZEROS.encode()] * len(names)

    monkeypatch.setattr(git_client.diffs, "_resolve", resolve)
    git = FakeGit(object_id_length=40)
    git.respond([*PATCH_CONFIG, *OWN_ATTRIBUTES_CONFIG, "diff-tree"], output)

    with pytest.raises(GitError, match="diff-tree printed"):
        patch_id(git, [DiffPatch(("a", "b")), DiffPatch("c")])


@pytest.mark.parametrize(
    "output",
    [
        b"",  # no end marker
        b"x\n",  # a line of one field
        f"x {1:040x}\nx {2:040x}\n".encode(),  # an end marker too many
    ],
)
def test_patch_ids_raises_for_patch_id_output_git_doesnt_document(output: bytes) -> None:
    git = FakeGit(object_id_length=40)
    git.respond([*PATCH_CONFIG, *OWN_ATTRIBUTES_CONFIG, "log"], b"")
    git.respond(["patch-id"], output)

    with pytest.raises(GitError, match="patch-id"):
        patch_id(git, [CommitPatches(Revisions("HEAD"))])


def test_hash_object_writes_each_as_it_is(repo: Git) -> None:
    # Which would have git write one\r\n as one\n.
    repo.write_configs(ConfigSet("core.autocrlf", "true"))
    contents = [b"one\r\n", b"", b"three\n"]

    ids = hash_object(repo, contents, write=True)

    assert [read_blob(repo, blob) for blob in ids] == contents


def test_git_paths_finds_each_name_where_git_keeps_it_with_one_git(
    repo: Git, tmp_path: Path, git_calls: list[list[str]]
) -> None:
    linked = tmp_path / "linked"
    worktree_add(repo, str(linked), "HEAD")
    hooks = tmp_path / "hooks"
    repo.write_configs(ConfigSet("core.hooksPath", str(hooks)))
    own = rev_parse(Git(linked), git_dir=True)
    started = len(git_calls)

    found = rev_parse(Git(linked), git_path=["HEAD", "refs/heads", "hooks"])

    # HEAD is the linked worktree's own; refs are the main repository's.
    main = Path(repo.directory) / ".git"
    assert [path.resolve() for path in found] == [
        (own / "HEAD").resolve(),
        (main / "refs" / "heads").resolve(),
        hooks.resolve(),
    ]
    assert all(path.is_absolute() for path in found)
    assert len(git_calls) == started + 1


def test_git_paths_asks_git_once_per_name(repo: Git, git_calls: list[list[str]]) -> None:
    git = Git(repo.directory, cache=GitCache())
    first = rev_parse(git, git_path=["HEAD", "index"])
    assert rev_parse(git, git_path=["index", "HEAD", "refs"]) == [
        first[1],
        first[0],
        first[1].parent / "refs",
    ]
    rev_parse(git, git_path=["HEAD", "refs"])

    assert [call[-2:] for call in git_calls] == [
        ["--git-path", "index"],
        ["--git-path", "refs"],
    ]
    assert len(git_calls) == 2


def test_git_paths_follows_a_change_of_directory_or_environment(repo: Git, tmp_path: Path) -> None:
    linked = tmp_path / "linked"
    worktree_add(repo, str(linked), "HEAD")
    git = Git(repo.directory, cache=GitCache())
    [main] = rev_parse(git, git_path=["HEAD"])

    git.directory = str(linked)
    [own] = rev_parse(git, git_path=["HEAD"])
    [forced] = rev_parse(
        Git(linked, git_dir=Path(repo.directory) / ".git", cache=git.cache), git_path=["HEAD"]
    )

    assert own != main
    assert forced == main


def test_git_paths_asks_again_for_hooks_which_a_config_change_moves(repo: Git) -> None:
    git = Git(repo.directory, cache=GitCache())
    [before] = rev_parse(git, git_path=["hooks"])
    [hook_before] = rev_parse(git, git_path=["hooks/pre-commit"])
    repo.write_configs(ConfigSet("core.hooksPath", str(Path(repo.directory) / "my-hooks")))

    assert rev_parse(git, git_path=["hooks"]) != [before]
    assert rev_parse(git, git_path=["hooks/pre-commit"]) != [hook_before]


def test_git_paths_refuses_a_name_with_a_line_ending(repo: Git) -> None:
    with pytest.raises(ValueError, match="line ending"):
        rev_parse(repo, git_path=["HEAD", "a\nb"])


def blob_id(git: Git, content: bytes) -> str:
    """The id of content as a blob, as it is."""
    [found] = hash_object(git, [content])
    return found


def has_object(git: Git, object_id: str) -> bool:
    return rev_parse(git, object_id)[0] is not None


def test_hash_object_at_a_path_hashes_content_through_its_paths_filters(repo: Git) -> None:
    (Path(repo.directory) / ".gitattributes").write_bytes(b"*.txt text\n")

    # .txt files are text, so git stores them with LF line endings; others as they are.
    assert hash_object(repo, [b"one\r\ntwo\r\n"], path="notes.txt")[0] == blob_id(
        repo, b"one\ntwo\n"
    )
    assert hash_object(repo, [b"one\r\n"], path="data.bin")[0] == blob_id(repo, b"one\r\n")
    # Unlike without a path, which writes content as it is.
    [as_it_is] = hash_object(repo, [b"one\r\ntwo\r\n"], write=True)
    assert as_it_is == blob_id(repo, b"one\r\ntwo\r\n")


def test_hash_object_at_a_path_runs_the_paths_clean_filter(repo: Git) -> None:
    # git's own program, as a filter every system can run.
    (Path(repo.directory) / ".gitattributes").write_bytes(b"*.md filter=strip\n")
    repo.write_configs(ConfigSet("filter.strip.clean", "git stripspace"))

    assert hash_object(repo, [b"a  \n\n\n"], path="notes.md")[0] == blob_id(repo, b"a\n")


def test_hash_object_at_a_path_takes_a_path_from_the_clients_directory(repo: Git) -> None:
    top = Path(repo.directory)
    (top / ".gitattributes").write_bytes(b"*.txt text\n")
    (top / "sub").mkdir()
    (top / "sub" / ".gitattributes").write_bytes(b"*.txt -text\n")
    as_it_is = blob_id(repo, b"one\r\n")

    # notes.txt, from sub, is sub/notes.txt, which isn't text: its CRLF stays.
    assert hash_object(Git(top / "sub"), [b"one\r\n"], path="notes.txt")[0] == as_it_is
    # The same file, from the top, as git prints paths, to a client there.
    assert hash_object(repo, [b"one\r\n"], path="sub/notes.txt")[0] == as_it_is
    assert hash_object(repo, [b"one\r\n"], path="notes.txt")[0] != as_it_is


def test_hash_object_at_a_path_takes_a_path_from_the_top_if_asked(repo: Git) -> None:
    top = Path(repo.directory)
    (top / ".gitattributes").write_bytes(b"*.txt text\n")
    (top / "sub" / "deep").mkdir(parents=True)
    (top / "sub" / ".gitattributes").write_bytes(b"*.txt -text\n")
    as_it_is = blob_id(repo, b"one\r\n")
    converted = blob_id(repo, b"one\n")

    for directory in (top / "sub", top / "sub" / "deep"):
        client = Git(directory)
        assert (
            hash_object(client, [b"one\r\n"], path="sub/notes.txt", paths_from_top=True)[0]
            == as_it_is
        )
        assert (
            hash_object(client, [b"one\r\n"], path="notes.txt", paths_from_top=True)[0] == converted
        )
        # A path as the filesystem has it, in bytes, as well.
        assert (
            hash_object(client, [b"one\r\n"], path=b"sub/notes.txt", paths_from_top=True)[0]
            == as_it_is
        )
    # At the top, from the top is from the directory.
    assert hash_object(repo, [b"one\r\n"], path="sub/notes.txt", paths_from_top=True)[0] == as_it_is


def test_hash_object_at_a_path_takes_a_path_from_the_top_outside_the_worktree(
    repo: Git, tmp_path: Path
) -> None:
    top = Path(repo.directory)
    (top / "sub").mkdir()
    (top / "sub" / ".gitattributes").write_bytes(b"*.txt text\n")
    # A client outside the worktree, which GIT_WORK_TREE names.
    outside = tmp_path / "outside"
    outside.mkdir()
    client = Git(outside, git_dir=top / ".git", work_tree=top)

    found = hash_object(client, [b"one\r\n"], path="sub/notes.txt", paths_from_top=True)[0]
    assert found == blob_id(repo, b"one\n")


def test_hash_object_at_a_path_writes_the_blob_only_if_asked(repo: Git) -> None:
    (Path(repo.directory) / ".gitattributes").write_bytes(b"*.txt text\n")

    hashed = hash_object(repo, [b"only hashed\r\n"], path="only-hashed.txt")[0]
    written = hash_object(repo, [b"written\r\n"], path="written.txt", write=True)[0]

    assert not has_object(repo, hashed)
    assert read_blob(repo, written) == b"written\n"


def test_merge_file_merges_changes_to_different_lines(repo: Git) -> None:
    merged = merge_file(repo, ours=b"A\nb\nc\n", base=b"a\nb\nc\n", theirs=b"a\nb\nC\n")

    assert merged == (b"A\nb\nC\n", 0)


def test_merge_file_counts_conflicts_and_marks_them_with_its_labels(repo: Git) -> None:
    content, conflicts = merge_file(
        repo,
        ours=b"ours\nsame\nours\n",
        base=b"base\nsame\nbase\n",
        theirs=b"theirs\nsame\ntheirs\n",
        labels=("mine", "original", "yours"),
        style="diff3",
    )

    assert conflicts == 2
    assert content.split(b"\n")[:5] == [
        b"<<<<<<< mine",
        b"ours",
        b"||||||| original",
        b"base",
        b"=======",
    ]


def test_merge_file_shows_conflicts_as_the_repositorys_config_says(repo: Git) -> None:
    repo.write_configs(ConfigSet("merge.conflictStyle", "diff3"))

    content, _ = merge_file(repo, ours=b"ours\n", base=b"base\n", theirs=b"theirs\n")

    assert b"||||||| base\nbase\n" in content


def test_merge_file_shows_conflicts_in_the_style_asked_whatever_the_config(repo: Git) -> None:
    repo.write_configs(ConfigSet("merge.conflictStyle", "diff3"))
    ours, base, theirs = b"same\nours\n", b"base\n", b"same\ntheirs\n"

    merged, _ = merge_file(repo, ours=ours, base=base, theirs=theirs, style="merge", marker_size=3)
    zealous, _ = merge_file(repo, ours=ours, base=base, theirs=theirs, style="zdiff3")

    assert merged == b"same\n<<< ours\nours\n===\ntheirs\n>>> theirs\n"
    # Lines both sides add alike are taken out of the conflict, as "merge" does, not "diff3".
    assert zealous.startswith(b"same\n<<<<<<< ours\nours\n||||||| base\nbase\n")


@pytest.mark.parametrize(
    ("favor", "expected"),
    [("ours", b"a\nours\n"), ("theirs", b"a\ntheirs\n"), ("union", b"a\nours\ntheirs\n")],
)
def test_merge_file_resolves_conflicts_as_favor_says(
    repo: Git, favor: Literal["ours", "theirs", "union"], expected: bytes
) -> None:
    merged = merge_file(
        repo, ours=b"a\nours\n", base=b"a\nbase\n", theirs=b"a\ntheirs\n", favor=favor
    )

    assert merged == (expected, 0)


# git would take a marker size below 1 for its default, 7.
@pytest.mark.parametrize("size", [0, -1])
def test_merge_file_refuses_a_marker_size_below_one(repo: Git, size: int) -> None:
    with pytest.raises(ValueError, match="marker_size"):
        merge_file(repo, ours=b"o\n", base=b"b\n", theirs=b"t\n", marker_size=size)


def test_merge_file_counts_at_most_127_conflicts(repo: Git) -> None:
    # git's exit status is the count, which it holds to 127: above that is an error.
    # 130 of them, each 4 lines from the next: git takes conflicts closer than that as one.
    def lines(word: str) -> bytes:
        return b"".join(f"{word}{i}\n".encode() + b"same\n" * 4 for i in range(130))

    _, conflicts = merge_file(repo, ours=lines("ours"), base=lines("base"), theirs=lines("theirs"))

    assert conflicts == 127


def test_merge_file_raises_if_git_cant_merge(repo: Git) -> None:
    with pytest.raises(GitError, match="binary"):
        merge_file(repo, ours=b"ours\0", base=b"base\0", theirs=b"theirs\0")


def test_nothing_to_do_starts_no_git(repo: Git, git_calls: list[list[str]]) -> None:
    assert rev_parse(repo, git_path=[]) == []
    assert hash_object(repo, [], write=True) == []
    assert patch_id(repo, []) == []
    update_ref(repo, [])

    assert git_calls == []


def test_update_refs_makes_every_change(repo: Git) -> None:
    head = rev(repo, "HEAD")
    branch(repo, create=CreateBranch("old", Head()))

    update_ref(
        repo,
        [
            RefUpdate("refs/heads/new", head, old="0" * 40),
            RefUpdate("refs/heads/old", None, old=head),
        ],
        message="tidy",
    )

    assert set(for_each_ref(repo, "refs/heads/")) == {"refs/heads/main", "refs/heads/new"}
    assert reflog(repo, "refs/heads/new")["refs/heads/new"][0].message == "tidy"


def test_update_refs_makes_none_if_any_cant_be_made(repo: Git) -> None:
    head = rev(repo, "HEAD")

    with pytest.raises(GitError):
        update_ref(
            repo,
            [
                RefUpdate("refs/heads/new", head),
                RefUpdate("refs/heads/main", head, old="1" * 40),
            ],
        )

    assert set(for_each_ref(repo, "refs/heads/")) == {"refs/heads/main"}


@pytest.mark.parametrize(
    "update",
    [
        # Which, sent as it is, would create refs/heads/evil after the change.
        RefUpdate("refs/heads/a\0HEAD\0\0create refs/heads/evil", "HEAD"),
        RefUpdate("", "HEAD"),
        RefUpdate("refs/heads/a", "HEAD\0"),
        RefUpdate("refs/heads/a", "HEAD", old=""),
    ],
)
def test_update_refs_refuses_a_field_git_would_read_otherwise(
    repo: Git, git_calls: list[list[str]], update: RefUpdate
) -> None:
    with pytest.raises(ValueError):
        update_ref(repo, [RefUpdate("refs/heads/b", "HEAD"), update])

    assert git_calls == []
    assert set(for_each_ref(repo, "refs/heads/")) == {"refs/heads/main"}


@pytest.mark.parametrize(
    ("where", "prefix"), [(".", ""), ("sub/deep", "sub/deep/"), (" a/b", " a/b/"), (".git", "")]
)
def test_git_paths_learns_the_prefix_in_the_same_process(
    repo: Git, git_calls: list[list[str]], where: str, prefix: str
) -> None:
    (Path(repo.directory) / where).mkdir(parents=True, exist_ok=True)
    git = Git(Path(repo.directory) / where, cache=GitCache())
    rev_parse(git, git_path=["HEAD"])
    assert git.prefix() == prefix
    assert git.cdup() == "../" * prefix.count("/")
    assert len(git_calls) == 1


def test_git_paths_learns_the_object_id_length_in_the_same_process(
    tmp_path: Path, git_calls: list[list[str]]
) -> None:
    init(Git(tmp_path), "sha256", object_format="sha256")
    git = Git(tmp_path / "sha256", cache=GitCache())
    started = len(git_calls)
    rev_parse(git, git_path=["HEAD"])
    assert git.object_id_length() == 64
    assert len(git_calls) == started + 1


def test_git_paths_asks_no_object_id_length_it_knows(repo: Git, git_calls: list[list[str]]) -> None:
    git = Git(repo.directory, cache=GitCache())
    git.object_id_length()
    rev_parse(git, git_path=["HEAD"])
    assert "--show-object-format" not in git_calls[-1]


def test_git_paths_asks_no_prefix_it_knows(repo: Git, git_calls: list[list[str]]) -> None:
    git = Git(repo.directory, cache=GitCache())
    git.prefix()
    rev_parse(git, git_path=["HEAD"])
    assert "--show-prefix" not in git_calls[-1]


def test_git_paths_refuses_an_answer_a_line_short() -> None:
    git = FakeGit()
    git.respond(["rev-parse"], stdout="/repo/.git/HEAD\n")  # no index line
    with pytest.raises(ValueError):
        rev_parse(git, git_path=["HEAD", "index"])


def test_git_paths_refuses_an_empty_answer() -> None:
    git = FakeGit()
    git.respond(["rev-parse"])
    with pytest.raises(ValueError):
        rev_parse(git, git_path=["HEAD"])


def test_symbolic_full_name_gives_the_ref_each_name_is(repo: Git) -> None:
    head = rev(repo, "HEAD")
    assert rev_parse(repo, "HEAD", "main", head, symbolic_full_name=True) == [
        "refs/heads/main",
        "refs/heads/main",
        None,  # no ref
    ]
    assert rev_parse(repo.read_only(), "HEAD", symbolic_full_name=True) == ["refs/heads/main"]


def test_symbolic_full_name_takes_a_process_per_name(repo: Git, git_calls: list[list[str]]) -> None:
    rev_parse(Git(repo.directory, backend=Backend.GIT), "HEAD", "main", symbolic_full_name=True)
    assert len(git_calls) == 2


def test_symbolic_full_name_of_a_detached_head_is_head(repo: Git) -> None:
    switch(repo, "HEAD", detach=True, quiet=True)

    assert rev_parse(repo, "HEAD", symbolic_full_name=True) == ["HEAD"]


def test_symbolic_full_name_follows_head_as_it_moves(repo: Git) -> None:
    git = Git(repo.directory, cache=GitCache())
    assert rev_parse(git, "HEAD", symbolic_full_name=True) == ["refs/heads/main"]
    switch(repo, create=CreateBranch("other", Head()), quiet=True)

    assert rev_parse(git, "HEAD", symbolic_full_name=True) == ["refs/heads/other"]


# An upstream or push destination that names nothing, each with the config that makes it so
# and what git before 2.41 says of it, exiting 128 rather than 1 (see batch's
# _NO_UPSTREAM_OR_PUSH).
_NO_UPSTREAM = {
    "remote.o.url": ".",
    "branch.main.remote": "o",
    "branch.main.merge": "refs/heads/main",
}
_PUSH_TO_O = {"remote.o.url": ".", "branch.main.pushremote": "o"}


@pytest.mark.parametrize(
    ("name", "config", "says"),
    [
        (Upstream("main"), {}, "no upstream configured for branch 'main'"),
        (Upstream("nosuch"), {}, "no such branch: 'nosuch'"),
        (Upstream("main"), _NO_UPSTREAM, "not stored as a remote-tracking branch"),
        # No remote at all: git takes origin's name for its URL, so this is git's upstream's.
        (Push("main"), {}, "no upstream configured for branch 'main'"),
        (Push("main"), {**_PUSH_TO_O, "push.default": "nothing"}, "push has no destination"),
        (Push("main"), {**_PUSH_TO_O, "push.default": "current"}, "has no local tracking branch"),
        (Push("main"), {**_PUSH_TO_O, "remote.o.push": "refs/heads/x"}, "do not include 'main'"),
        (
            Push("main"),
            {
                **_NO_UPSTREAM,
                "remote.o.fetch": "+refs/heads/*:refs/remotes/o/*",
                "branch.main.merge": "refs/heads/other",
                "push.default": "simple",
            },
            "cannot resolve 'simple' push",
        ),
    ],
)
def test_symbolic_full_name_of_an_upstream_or_push_that_names_nothing_is_none(
    repo: Git,
    git_version: tuple[int, int, int],
    name: Rev,
    config: dict[str, str],
    says: str,
) -> None:
    git = Git(repo.directory, backend=Backend.GIT, config=config)
    options = [arg for key, value in config.items() for arg in ("-c", f"{key}={value}")]
    asked = git_result(
        repo.directory,
        *options,
        "rev-parse",
        "--verify",
        "--quiet",
        "--symbolic-full-name",
        revision_arg(name),
    )
    assert (asked.returncode, asked.stdout) == ((1, b"") if git_version >= (2, 41) else (128, b""))
    if git_version < (2, 41):
        assert says in asked.stderr.decode()

    assert rev_parse(git, name, symbolic_full_name=True) == [None]


def test_symbolic_full_name_raises_outside_a_repository(tmp_path: Path) -> None:
    with pytest.raises(NotARepositoryError):
        rev_parse(Git(tmp_path), "HEAD", symbolic_full_name=True)


@pytest.mark.parametrize(
    ("returncode", "stdout", "found"),
    [(0, "refs/heads/main\n", "refs/heads/main"), (0, "", None), (1, "", None)],
)
def test_symbolic_full_name_reads_a_fakes_answer(
    returncode: int, stdout: str, found: str | None
) -> None:
    git = FakeGit()
    git.respond(["rev-parse"], stdout=stdout, returncode=returncode)

    assert rev_parse(git, "HEAD", symbolic_full_name=True) == [found]
    assert git.commands == [["rev-parse", "--verify", "--quiet", "--symbolic-full-name", "HEAD"]]


def test_symbolic_full_name_raises_for_another_failure() -> None:
    git = FakeGit()
    git.respond(["rev-parse"], stderr="fatal: bad config\n", returncode=128)

    with pytest.raises(GitError):
        rev_parse(git, "HEAD", symbolic_full_name=True)


def test_symbolic_full_name_refuses_what_git_would_take_for_more(
    repo: Git, git_calls: list[GitCall]
) -> None:
    for name in ("a\nb", "--all"):
        with pytest.raises(ValueError, match="isn't a name"):
            rev_parse(repo, name, symbolic_full_name=True)
    assert git_calls == []


def test_symbolic_full_name_does_not_know_an_unborn_branch_wherever_it_is(tmp_path: Path) -> None:
    git = Git(tmp_path)
    init(git, "bare", initial_branch="main", bare=True)
    init(git, "checkout", initial_branch="main")
    (tmp_path / "checkout" / "HEAD").write_bytes(b"")  # a file git could take for the ref

    for directory in ("bare", "checkout", "checkout/.git"):
        found = rev_parse(Git(tmp_path / directory), "HEAD", symbolic_full_name=True)
        assert found == [None], directory


def test_symbolic_full_name_takes_an_unborn_branch_whatever_git_warns(tmp_path: Path) -> None:
    init(Git(tmp_path), "repo")
    repo = Git(tmp_path / "repo")
    # git warns of this ("core.bare and core.worktree do not make sense"), and answers.
    repo.write_configs(ConfigSet("core.bare", "true"))
    repo.write_configs(ConfigSet("core.worktree", str(tmp_path / "repo")))

    assert rev_parse(repo, "HEAD", symbolic_full_name=True) == [None]


def test_symbolic_full_name_names_any_ref_head_points_at(repo: Git) -> None:
    update_ref(repo, [RefUpdate("refs/remotes/origin/x", "HEAD")])
    symbolic_ref(repo, "HEAD", "refs/remotes/origin/x")

    assert rev_parse(repo, "HEAD", symbolic_full_name=True) == ["refs/remotes/origin/x"]


def test_symbolic_full_name_does_not_know_head_when_a_branch_is_named_head(repo: Git) -> None:
    update_ref(repo, [RefUpdate("refs/heads/HEAD", "HEAD")])  # which makes "HEAD" ambiguous

    assert rev_parse(repo, "HEAD", symbolic_full_name=True) == [None]


@pytest.mark.parametrize(
    "modes",
    [
        {"git_dir": True, "git_common_dir": True},
        {"git_path": ["HEAD"], "show_toplevel": True},
        {"symbolic_full_name": True, "git_dir": True},
    ],
)
def test_rev_parse_takes_one_mode_at_a_time(repo: Git, modes: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="one mode"):
        rev_parse(repo, **modes)  # pyright: ignore[reportCallIssue, reportArgumentType]


def test_rev_parse_takes_no_names_with_a_mode_of_the_repository(repo: Git) -> None:
    with pytest.raises(ValueError, match="no names with git_dir"):
        rev_parse(repo, "HEAD", git_dir=True)  # pyright: ignore[reportCallIssue]


# Names whose newline makes a path's lines look like other answers: one newline, before a
# line of "true" (the marker after no cdup); and two, around an empty line, after a space.
ADVERSARIAL_NAMES = ["w\ntrue", " a\n\nb"]
HEAD_STATES = ["main", "ambiguous", "unborn"]
LAYOUTS = ["top", "below", "git directory", "bare", "outside"]


def make_adversarial_repositories(directory: Path) -> None:
    """For each HEAD state and adversarial name: a repository whose path ends in the name,
    with a directory of that name in it, and a bare one beside it."""
    for state in HEAD_STATES:
        for i, name in enumerate(ADVERSARIAL_NAMES):
            top = directory / state / name
            init(Git(directory), str(top))
            git = Git(top)
            (top / name).mkdir()
            if state != "unborn":
                commit(git, "first", quiet=True, allow_empty=True)
            if state == "ambiguous":
                update_ref(git, [RefUpdate("refs/heads/HEAD", "HEAD")])
            bare = directory / state / f"bare{i}{name}"
            if state == "unborn":
                init(Git(directory), str(bare), bare=True)
            else:
                clone(Git(directory), str(top), str(bare), bare=True)
                if state == "ambiguous":
                    update_ref(Git(bare), [RefUpdate("refs/heads/HEAD", "HEAD")])


def asked_alone(git: Git) -> tuple[str, str, Path, Path, list[Path], str | None]:
    """The prefix, cdup, git directory, common directory, paths of HEAD and config, and HEAD,
    each asked of git alone."""

    def answer(*args: str) -> bytes:
        output = git_bytes(
            git.directory, "rev-parse", *args, env=added_environment(git), no_is_an_answer=True
        )
        return output.removesuffix(b"\n")

    def path(*args: str) -> Path:
        return Path(os.fsdecode(answer("--path-format=absolute", *args)))

    paths = [path("--git-path", name) for name in ("HEAD", "config")]
    named = decode(answer("--verify", "--quiet", "--symbolic-full-name", "HEAD"))
    head = named or None
    prefix, cdup = decode(answer("--show-prefix")), decode(answer("--show-cdup"))
    return prefix, cdup, path("--git-dir"), path("--git-common-dir"), paths, head


@pytest.mark.skipif(sys.platform == "win32", reason="Windows' file names can't hold a newline")
@pytest.mark.parametrize("state", HEAD_STATES)
@pytest.mark.parametrize("layout", LAYOUTS)
def test_rev_parse_tells_lines_apart_as_git_asked_alone_does(
    state: str, layout: str, repo_templates: RepoTemplates, tmp_path: Path
) -> None:
    root = repo_templates.build("adversarial", make_adversarial_repositories) / state
    # One name a case, each name in every layout and HEAD state, to keep the processes few.
    i = (HEAD_STATES.index(state) + LAYOUTS.index(layout)) % len(ADVERSARIAL_NAMES)
    name = ADVERSARIAL_NAMES[i]
    repository: Path | None = None
    worktree: Path | None = None
    directory = {
        "top": root / name,
        "below": root / name / name,
        "git directory": root / name / ".git",
        "bare": root / f"bare{i}{name}",
        "outside": tmp_path,
    }[layout]
    if layout == "outside":
        top = tmp_path / f"top{name}"
        top.mkdir()
        repository, worktree = root / name / ".git", top
    expected = asked_alone(Git(directory, git_dir=repository, work_tree=worktree))
    git = Git(directory, git_dir=repository, work_tree=worktree)
    # Each case's first question differs, so each function's fallback is run.
    if LAYOUTS.index(layout) % 2:
        rev_parse(git, git_dir=True)
    paths = rev_parse(git, git_path=["HEAD", "config"])
    [head] = rev_parse(git, "HEAD", symbolic_full_name=True)

    assert (
        git.prefix(),
        git.cdup(),
        rev_parse(git, git_dir=True),
        rev_parse(git, git_common_dir=True),
        paths,
        head,
    ) == expected


@pytest.mark.skipif(sys.platform == "win32", reason="Windows' file names can't hold a newline")
def test_a_bare_repositorys_marker_after_no_cdup_isnt_taken_for_one_line_each(
    tmp_path: Path,
) -> None:
    # No cdup, then "false", then as many lines as asked for: the one path with a newline (the
    # objects', which the git directories' don't hold) adds one.
    init(Git(tmp_path), "bare", bare=True)
    objects = tmp_path / "o\nz"
    objects.mkdir()
    git = Git(tmp_path / "bare", object_directory=objects)

    assert rev_parse(git, git_path=["objects"]) == [objects]
    assert (git.prefix(), git.cdup(), rev_parse(git, git_dir=True)) == ("", "", tmp_path / "bare")


def resolved_toplevel(git: ReadOnlyGit) -> Path | None:
    """`rev_parse(git, show_toplevel=True)`, resolved (Windows' temporary directory can have
    short names)."""
    found = rev_parse(git, show_toplevel=True)
    return None if found is None else found.resolve()


def test_toplevel_is_the_worktrees_top_wherever_git_knows_one(tmp_path: Path) -> None:
    git = Git(tmp_path)
    init(git, "bare", bare=True)
    init(git, "checkout")
    top = (tmp_path / "checkout").resolve()
    (top / "sub").mkdir()

    assert resolved_toplevel(Git(top)) == top
    assert resolved_toplevel(Git(top / "sub").read_only()) == top
    outside = Git(tmp_path / "bare", git_dir=top / ".git", work_tree=top)
    assert resolved_toplevel(outside) == top  # outside it
    # None where git knows no worktree: a bare repository, or a git directory.
    assert rev_parse(Git(tmp_path / "bare"), show_toplevel=True) is None
    assert rev_parse(Git(top / ".git"), show_toplevel=True) is None


def test_toplevel_raises_where_git_fails(tmp_path: Path) -> None:
    (tmp_path / "plain").mkdir()
    with pytest.raises(NotARepositoryError):
        rev_parse(Git(tmp_path / "plain", ceiling_directories=[tmp_path]), show_toplevel=True)
    git = FakeGit()
    git.respond(["rev-parse"], stderr="fatal: bad config line 1\n", returncode=128)
    with pytest.raises(GitError, match="bad config"):
        rev_parse(git, show_toplevel=True)


def test_toplevel_is_kept_in_a_cache(repo: Git, git_calls: list[GitCall]) -> None:
    git = Git(repo.directory, cache=GitCache(), backend=Backend.GIT)

    assert (
        rev_parse(git, show_toplevel=True)
        == rev_parse(git.read_only(), show_toplevel=True)
        == rev_parse(Git(repo.directory, backend=Backend.GIT), show_toplevel=True)
    )
    assert len(git_calls) == 2  # the cached client's once, and the other's


def make_patches(git: Git) -> str:
    """On a root commit of text, a binary file and a script: a rename with an edit; the
    script made executable and the binary changed; on a side line, a file added; a merge of
    the two; then an edit, and the binary deleted. Each committed a second after the last.
    Returns the last commit's id."""
    text = b"".join(f"line {n}\n".encode() for n in range(20))
    blobs = hash_object(
        git,
        [text, text.replace(b"line 3\n", b"line three\n"), b"\0bin\1", b"\0bin\2", b"echo\n"],
        write=True,
    )
    old_text, new_text, binary, binary_2, script = blobs
    edited = hash_object(git, [text.replace(b"line 9\n", b"nine\n")], write=True)[0]
    other = hash_object(git, [b"other\n"], write=True)[0]

    def tree(*entries: tuple[str, str, str]) -> str:
        [found] = mktree(git, [[TreeEntry(mode, "blob", id, path) for mode, id, path in entries]])
        return found

    when = iter(range(1_700_000_000, 1_700_000_100))

    def made(tree_id: str, *parents: str) -> str:
        at = Signature("Test", "test@example.com", datetime.fromtimestamp(next(when), UTC))
        return commit_tree(git, tree_id, parents, "change\n", author=at, committer=at)

    root = made(
        tree(("100644", old_text, "a.txt"), ("100644", binary, "bin"), ("100644", script, "s.sh"))
    )
    renamed = made(
        tree(("100644", new_text, "b.txt"), ("100644", binary, "bin"), ("100644", script, "s.sh")),
        root,
    )
    moded = made(
        tree(
            ("100644", new_text, "b.txt"), ("100644", binary_2, "bin"), ("100755", script, "s.sh")
        ),
        renamed,
    )
    side = made(
        tree(
            ("100644", old_text, "a.txt"),
            ("100644", binary, "bin"),
            ("100644", script, "s.sh"),
            ("100644", other, "c"),
        ),
        root,
    )
    merged = made(
        tree(
            ("100644", new_text, "b.txt"),
            ("100644", binary_2, "bin"),
            ("100755", script, "s.sh"),
            ("100644", other, "c"),
        ),
        moded,
        side,
    )
    last = made(
        tree(("100644", edited, "b.txt"), ("100755", script, "s.sh"), ("100644", other, "c")),
        merged,
    )
    update_ref(git, [RefUpdate("refs/heads/patches", last), RefUpdate("refs/heads/side", side)])
    return last


@pytest.mark.parametrize(
    "spec",
    [
        CommitPatches(Revisions("patches")),
        CommitPatches(Revisions("patches", exclude="side"), reverse=True),
        CommitPatches(Revisions("patches", first_parent=True), context=0),
        CommitPatches(Revisions("patches", merges=False), full_diff=True),
    ],
)
def test_patch_ids_of_the_commits_libgit2_walks_are_gits(
    repo: Git, git_calls: list[list[str]], spec: CommitPatches
) -> None:
    make_patches(repo)
    expected = patch_id(Git(repo.directory, backend=Backend.GIT), [spec])
    git_calls.clear()

    assert patch_id(Git(repo.directory, backend=Backend.LIBGIT2), [spec]) == expected
    ran = [command_name(call) for call in git_calls if call[0] != "rev-parse"]
    assert ran == ["diff-tree", "patch-id"]


def test_patch_ids_are_those_of_gits_log_and_patch_id(repo: Git) -> None:
    make_patches(repo)
    # git's default config (the tests'), with whole ids for the binary file's change, which
    # patch-id reads (see _PATCH_SETTINGS).
    log = git_bytes(repo.directory, "log", "-p", "--full-index", "patches")
    expected = [
        tuple(line.decode().split())
        for line in git_bytes(repo.directory, "patch-id", "--stable", input=log).splitlines()
    ]
    assert len(expected) == 5  # each commit's but the merge's

    assert patch_id(repo, [CommitPatches(Revisions("patches"))]) == [expected]


@pytest.mark.parametrize("backend", [Backend.SMART, Backend.GIT])
def test_patch_ids_share_full_diffs_of_overlapping_filtered_walks(
    repo: Git, git_calls: list[GitCall], monkeypatch: pytest.MonkeyPatch, backend: Backend
) -> None:
    tip = make_patches(repo)
    repo = Git(repo.directory, backend=backend)
    cases = [
        ("patches", ["b.txt"], 3, False, True),
        ("side..patches", ["bin", "b.txt"], 3, False, True),
        ("patches", ["b.txt"], 0, False, True),
        ("side..patches", ["bin", "b.txt"], 0, False, True),
        ("patches", ["b.txt"], 0, True, True),
        ("side..patches", ["bin", "b.txt"], 0, True, True),
        ("patches", ["missing"], 3, False, True),
        ("patches", ["b.txt"], 3, False, False),
    ]
    specs: list[CommitPatches | DiffPatch] = []
    expected: list[list[tuple[str, str]]] = []
    for walk, paths, context, reverse, full in cases:
        exclude, _, include = walk.rpartition("..")
        given = Revisions(include, exclude=exclude or (), merges=False, paths=paths)
        specs.append(CommitPatches(given, context=context, reverse=reverse, full_diff=full))
        options = ["--full-diff"] if full else []
        if reverse:
            options += ["-R", "--src-prefix=b/", "--dst-prefix=a/"]
        log = git_bytes(
            repo.directory,
            "log",
            "-p",
            "--full-index",
            "--no-merges",
            f"-U{context}",
            *options,
            walk,
            "--",
            *paths,
        )
        expected.append(
            [
                (patch.decode(), commit_id.decode())
                for patch, commit_id in (
                    line.split()
                    for line in git_bytes(
                        repo.directory, "patch-id", "--stable", input=log
                    ).splitlines()
                )
            ]
        )
    specs.append(DiffPatch(tip))
    expected.append([item for item in expected[0] if item[1] == tip])
    assert len(expected[-1]) == 1
    assert set(expected[0]) & set(expected[1])
    assert expected[0] != expected[1] and expected[0] != expected[-2]

    diff_tree_texts = git_client.diffs.diff_tree_texts
    default_diffs: list[bytes] = []

    def record_diffs(
        git: ReadOnlyGit, lines: list[bytes], options: tuple[str, ...], timeout: Timeout
    ) -> list[bytes]:
        if "-U3" in options and "-R" not in options:
            default_diffs.extend(lines)
        return diff_tree_texts(git, lines, options, timeout)

    monkeypatch.setattr("git_client.batch.diff_tree_texts", record_diffs)
    git_calls.clear()
    assert patch_id(repo, specs) == expected

    assert sorted(default_diffs) == sorted(
        {commit_id.encode() for part in expected[:2] for _, commit_id in part}
    )
    logs = [call for call in git_calls if command_name(call) == "log"]
    assert sum("-p" in call and "--no-patch" not in call for call in logs) == 1
    assert sum("--no-patch" in call for call in logs) == 3  # one per selection across settings
    assert [command_name(call) for call in git_calls].count("patch-id") == 1


def test_patch_ids_of_many_walks_libgit2_walks_take_two_processes(
    repo: Git, git_calls: list[list[str]]
) -> None:
    make_patches(repo)
    specs = [
        CommitPatches(Revisions("patches", exclude=Ancestor("patches", n))) for n in range(1, 4)
    ]
    git_calls.clear()
    expected = patch_id(Git(repo.directory, backend=Backend.GIT), specs)
    ran = [command_name(call) for call in git_calls if call[0] != "rev-parse"]
    assert ran == ["log"] * 3 + ["patch-id"]
    git_calls.clear()

    assert patch_id(repo, specs) == expected
    ran = [command_name(call) for call in git_calls if call[0] != "rev-parse"]
    assert ran == ["diff-tree", "patch-id"]


def test_patch_ids_of_a_walk_through_replaced_commits_need_git(repo: Git) -> None:
    make_patches(repo)
    replace(repo, "side", Ancestor("patches", 1))
    spec = CommitPatches(Revisions("patches", exclude="side"))
    with pytest.raises(NeedsGitError, match="replace refs"):
        patch_id(Git(repo.directory, backend=Backend.LIBGIT2), [spec])
    assert patch_id(repo, [spec]) == patch_id(Git(repo.directory, backend=Backend.GIT), [spec])
