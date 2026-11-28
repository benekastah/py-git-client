import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import pytest

import git_client.diffs
from git_client import (
    CommitPatches,
    DiffPatch,
    Git,
    GitCache,
    GitError,
    Head,
    NotARepositoryError,
    ReadOnlyGit,
    Ref,
    RefUpdate,
    Revisions,
    Track,
    UnknownRevisionError,
    config,
    decode,
    git_common_dir,
    git_dir,
    git_paths,
    git_paths_and_head,
    hash_blob_at,
    hash_blobs,
    merge_file,
    patch_ids,
    printable,
    refs,
    toplevel,
    update_refs,
)
from git_client.batch import _ahead_behind_alone  # pyright: ignore[reportPrivateUsage]
from git_client.client import git_ok, git_process, git_run, git_run_bytes
from git_client.diffs import PATCH_CONFIG
from git_client.testing import FakeGit, GitCall, RepoTemplates

ZEROS = "0" * 40


def test_config_gives_every_value_of_each_key_in_order(repo: Git) -> None:
    git_run(repo, "config", "--add", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
    git_run(repo, "config", "--add", "remote.origin.fetch", "+refs/tags/*:refs/tags/*")
    git_run(repo, "config", "branch.main.description", "line one\nline two")

    entries = config(repo)

    assert entries["remote.origin.fetch"] == [
        "+refs/heads/*:refs/remotes/origin/*",
        "+refs/tags/*:refs/tags/*",
    ]
    assert entries["branch.main.description"] == ["line one\nline two"]
    assert entries["user.name"] == ["Test"]


def test_config_tells_a_key_with_no_value_from_an_empty_one(repo: Git) -> None:
    with (Path(repo.directory) / ".git" / "config").open("a", encoding="utf-8") as f:
        f.write("[flags]\n\tbare\n\tempty =\n")

    entries = config(repo)

    # git reads the first as true and the second as false.
    assert entries["flags.bare"] == [None]
    assert entries["flags.empty"] == [""]


def test_config_keeps_bytes_that_arent_utf8_for_printable_to_replace(repo: Git) -> None:
    with (Path(repo.directory) / ".git" / "config").open("ab") as f:
        f.write(b"[tool]\n\tname = caf\xe9\n")

    [name] = config(repo)["tool.name"]

    assert name == "caf\udce9"
    assert printable(name) == "caf\ufffd"


def test_config_gives_keys_as_git_prints_them(repo: Git) -> None:
    git_run(repo, "config", "Branch.Topic.pushRemote", "origin")

    # The section and name in lower case, the subsection as written.
    assert config(repo)["branch.Topic.pushremote"] == ["origin"]


def test_patch_ids_in_a_sha256_repository(tmp_path: Path) -> None:
    git = Git(tmp_path / "repo")
    git_run(Git(tmp_path), "init", "--quiet", "--object-format=sha256", str(tmp_path / "repo"))
    (tmp_path / "repo" / "a").write_bytes(b"a\n")
    git_run(git, "add", "a")
    git_run(git, "commit", "--quiet", "-m", "first")

    [patches] = patch_ids(git, [CommitPatches(Revisions("HEAD"))])

    assert [commit for _, commit in patches] == [git_run(git, "rev-parse", "HEAD")]


def test_refs_gives_each_refs_object_upstream_and_whether_head_is_on_it(
    repo: Git, tmp_path: Path
) -> None:
    origin = tmp_path / "origin.git"
    git_run(repo, "clone", "--quiet", "--bare", repo.directory, str(origin))
    git_run(repo, "remote", "add", "origin", str(origin))
    git_run(repo, "fetch", "--quiet", "origin")
    git_run(repo, "branch", "--quiet", "--set-upstream-to", "origin/main", "main")
    git_run(repo, "branch", "topic")
    git_run(repo, "remote", "set-head", "origin", "main")

    found = refs(repo, "refs/heads/", "refs/remotes/")

    head = git_run(repo, "rev-parse", "HEAD")
    assert found["refs/heads/main"].object == head
    assert found["refs/heads/main"].upstream == "refs/remotes/origin/main"
    assert found["refs/heads/main"].head
    assert not found["refs/heads/topic"].head
    assert found["refs/heads/topic"].upstream == ""
    assert found["refs/remotes/origin/HEAD"].symref == "refs/remotes/origin/main"


def test_refs_names_a_branch_fully_even_when_a_tag_has_its_name(repo: Git) -> None:
    # %(refname:short) would give the branch as "heads/v1", which names no branch.
    git_run(repo, "tag", "v1")
    git_run(repo, "commit", "--quiet", "--allow-empty", "-m", "second")
    git_run(repo, "branch", "--quiet", "v1")
    git_run(repo, "branch", "--quiet", "--set-upstream-to", "main", "v1")

    branch = refs(repo, "refs/heads/")["refs/heads/v1"]

    assert branch.object == git_run(repo, "rev-parse", "refs/heads/v1")
    assert branch.object != git_run(repo, "rev-parse", "refs/tags/v1")
    assert branch.upstream == "refs/heads/main"


def test_refs_keeps_bytes_that_arent_utf8_for_printable_to_replace(repo: Git) -> None:
    # In an upstream's name in the config rather than a branch's name, which macOS and Windows
    # can't store: Latin-1's é, which isn't UTF-8. Written to the file, as Windows can't pass
    # the byte in an argument.
    with (Path(repo.directory) / ".git" / "config").open("ab") as config_file:
        config_file.write(b'[branch "main"]\n\tremote = .\n\tmerge = refs/heads/caf\xe9\n')

    upstream = refs(repo, "refs/heads/main")["refs/heads/main"].upstream

    assert upstream == "refs/heads/caf\udce9"
    assert printable(upstream) == "refs/heads/caf\ufffd"


def test_refs_splits_its_listing_only_where_git_does(repo: Git) -> None:
    # Python's splitlines would split this name too.
    git_run(repo, "branch", "a\u2028b")

    assert set(refs(repo, "refs/heads/")) == {"refs/heads/main", "refs/heads/a\u2028b"}


def test_refs_takes_a_pattern_that_looks_like_an_option_as_a_pattern(repo: Git) -> None:
    git_run(repo, "branch", "topic")

    assert refs(repo, "--points-at=topic") == {}


def _branches_that_track(git: Git) -> None:
    """main at "second" (2020-01-02); `synced`, `ahead` (2020-01-04), `behind` (at "first",
    made now) and `topic` ("first" then 2020-01-03), each tracking main; `gone`, tracking
    origin's missing `gone`; topic pushing to origin, whose `topic` is at "first"; and tags:
    `v1` (annotated, at main) and `tree` (at main's tree)."""

    def commit(message: str, day: int) -> None:
        env = {"GIT_COMMITTER_DATE": f"2020-01-0{day}T00:00:00+00:00"}
        git_run(git, "commit", "--quiet", "--allow-empty", "-m", message, env=env)

    git_run(git, "branch", "behind")
    git_run(git, "branch", "topic")
    commit("second", 2)
    git_run(git, "branch", "synced")
    git_run(git, "branch", "gone")
    git_run(git, "switch", "--quiet", "-c", "ahead")
    commit("ahead", 4)
    git_run(git, "switch", "--quiet", "topic")
    commit("topic", 3)
    git_run(git, "switch", "--quiet", "main")
    for branch in ("synced", "ahead", "behind", "topic"):
        git_run(git, "branch", "--quiet", "--set-upstream-to", "main", branch)
    git_run(git, "remote", "add", "origin", "https://example.invalid/repo.git")
    git_run(git, "config", "branch.gone.remote", "origin")
    git_run(git, "config", "branch.gone.merge", "refs/heads/gone")
    git_run(git, "config", "push.default", "current")
    git_run(git, "config", "branch.topic.pushRemote", "origin")
    git_run(git, "update-ref", "refs/remotes/origin/topic", "behind")
    git_run(git, "tag", "-a", "-m", "v1", "v1")
    git_run(git, "tag", "tree", "main^{tree}")


@pytest.fixture
def tracking(repo_from: RepoFrom) -> Git:
    """A copy of `_branches_that_track`'s repository."""
    return repo_from("tracking", _branches_that_track)


def test_refs_reads_how_each_branch_stands_against_its_upstream_as_git_says(
    tracking: Git,
) -> None:
    found = refs(tracking, "refs/heads/", track=True)

    assert {name.removeprefix("refs/heads/"): ref.track for name, ref in found.items()} == {
        "main": None,  # no upstream
        "synced": Track(),
        "ahead": Track(ahead=1),
        "behind": Track(behind=1),
        "topic": Track(ahead=1, behind=1),
        "gone": Track(gone=True),
    }


def test_refs_reads_where_each_branch_fetches_from_and_pushes_to(tracking: Git) -> None:
    found = refs(tracking, "refs/heads/", "refs/tags/v1", remotes=True, push_track=True)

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
    git_run(tracking, "branch", "--quiet", "--track", "v1", "topic")  # named like a tag
    git_run(tracking, "branch", "--quiet", "--set-upstream-to", "refs/heads/v1", "main")

    found = refs(tracking, short_names=True)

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
    unasked = refs(tracking, "refs/heads/main")["refs/heads/main"]
    assert (unasked.short_name, unasked.upstream_short_name) == (None, None)


def test_refs_reads_each_commits_committer_date(tracking: Git) -> None:
    found = refs(tracking, "refs/heads/main", "refs/tags/v1", dates=True)

    assert found["refs/heads/main"].committer_date == datetime(2020, 1, 2, tzinfo=UTC)
    assert found["refs/tags/v1"].committer_date is None  # a tag, not a commit


def test_refs_counts_each_refs_commits_ahead_of_and_behind_a_base(tracking: Git) -> None:
    found = refs(tracking, ahead_behind="main")

    assert found["refs/heads/topic"].ahead_behind == (1, 1)
    assert found["refs/heads/behind"].ahead_behind == (0, 1)
    assert found["refs/tags/v1"].ahead_behind == (0, 0)  # the commit it tags
    assert found["refs/tags/tree"].ahead_behind is None  # no commit


def test_refs_counts_ahead_behind_a_ref_at_a_time_as_git_before_2_41_must(
    tracking: Git,
) -> None:
    # Called directly, so that a newer git tests it too; git 2.36's CI runs it through refs.
    counted = _ahead_behind_alone(tracking, "main", refs(tracking).values())

    assert counted["refs/heads/topic"] == (1, 1)
    assert counted["refs/heads/behind"] == (0, 1)
    assert counted["refs/tags/v1"] == (0, 0)
    assert counted["refs/tags/tree"] is None


def test_refs_says_an_ahead_behind_base_names_nothing_on_every_git(tracking: Git) -> None:
    # git 2.41 says "failed to find 'nothing'"; before, the fallback's rev-parse says why.
    with pytest.raises(UnknownRevisionError):
        refs(tracking, ahead_behind="nothing")


def test_refs_refuses_an_ahead_behind_base_a_format_cant_hold(repo: Git) -> None:
    with pytest.raises(ValueError, match=r"\)"):
        refs(repo, ahead_behind="a)b")


def test_refs_keeps_the_refs_git_filters_for(tracking: Git) -> None:
    def names(found: dict[str, Ref]) -> set[str]:
        return {name.removeprefix("refs/heads/") for name in found}

    main = git_run(tracking, "rev-parse", "main")
    heads = "refs/heads/"
    assert names(refs(tracking, heads, contains="topic")) == {"topic"}
    assert names(refs(tracking, heads, no_contains="main")) == {"behind", "topic"}
    assert names(refs(tracking, heads, merged="behind")) == {"behind"}
    assert names(refs(tracking, heads, merged="ahead", no_merged="main")) == {"ahead"}
    assert names(refs(tracking, heads, points_at=main)) == {"main", "synced", "gone"}


def test_refs_sorts_by_its_first_key_first_and_keeps_count(tracking: Git) -> None:
    found = refs(tracking, "refs/heads/", sort=["-committerdate", "refname"], count=3)

    assert list(found) == ["refs/heads/behind", "refs/heads/ahead", "refs/heads/topic"]


@pytest.mark.parametrize("count", [0, -1])
def test_refs_refuses_a_count_below_one(repo: Git, count: int) -> None:
    # git would list every ref for 0.
    with pytest.raises(ValueError, match="count"):
        refs(repo, count=count)


def command_name(call: list[str]) -> str:
    """The command a call of git ran, after any `-c <setting>`."""
    while call[0] == "-c":
        call = call[2:]
    return call[0]


def test_patch_ids_reads_each_specs_patches_with_one_patch_id(
    repo: Git, git_calls: list[list[str]]
) -> None:
    git_run(repo, "switch", "--quiet", "-c", "topic")
    for name in ("b", "c"):
        (Path(repo.directory) / name).write_bytes(f"{name}\n".encode())
        git_run(repo, "add", name)
        git_run(repo, "commit", "--quiet", "-m", name)
    git_run(repo, "switch", "--quiet", "main")
    # A commit of main's own first, so the cherry-pick has another parent, and so another id.
    git_run(repo, "commit", "--quiet", "--allow-empty", "-m", "on main")
    git_run(repo, "cherry-pick", "topic~1")
    git_calls.clear()

    on_topic, on_main, a_diff, nothing, an_empty_commit, a_commit = patch_ids(
        repo,
        [
            CommitPatches(Revisions("topic", "main")),
            CommitPatches(Revisions("main", "topic")),
            DiffPatch(("topic~2", "topic~1")),
            CommitPatches(Revisions("main", "main")),
            DiffPatch("main~1"),
            DiffPatch("topic~1"),
        ],
    )

    assert [commit for _, commit in on_topic] == [
        git_run(repo, "rev-parse", "topic"),
        git_run(repo, "rev-parse", "topic~1"),
    ]
    # The cherry-pick is the same change as topic's first commit, and so are the diffs. (The
    # empty commit has no patch.)
    assert on_main == [(on_topic[1][0], git_run(repo, "rev-parse", "main"))]
    assert a_diff == [(on_topic[1][0], "0" * 40)]
    assert nothing == []
    assert a_commit == [on_topic[1]]
    assert an_empty_commit == []
    # A log for each walk, but one diff-tree (and the cat-file resolving its names) for the
    # diffs, and one patch-id for all.
    assert sorted(command_name(call) for call in git_calls if call[0] != "rev-parse") == [
        "cat-file",
        "diff-tree",
        "log",
        "log",
        "log",
        "patch-id",
    ]


def test_patch_ids_takes_a_read_only_client(repo: Git) -> None:
    assert patch_ids(repo.read_only(), [CommitPatches(Revisions("HEAD"))]) == patch_ids(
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
        git_run(repo, "add", "f")
        git_run(repo, "commit", "--quiet", "-m", message)
    git_run(repo, "revert", "--no-edit", "HEAD~1")


def test_patch_ids_gives_a_reversed_patch_the_id_of_its_revert(repo_from: RepoFrom) -> None:
    repo = repo_from("reverting", reverting)
    change = git_run(repo, "rev-parse", "HEAD~2")

    undone, revert, swapped, reversed_diff = (
        patch_id
        for [(patch_id, _)] in patch_ids(
            repo,
            [
                CommitPatches(Revisions(change, f"{change}~1"), reverse=True, context=0),
                CommitPatches(Revisions("HEAD", "HEAD~1"), context=0),
                DiffPatch((change, f"{change}~1"), context=0),
                DiffPatch(change, reverse=True, context=0),
            ],
        )
    )

    assert undone == revert == swapped == reversed_diff


def test_patch_ids_takes_context_lines_into_the_id(repo_from: RepoFrom) -> None:
    # The revert was made after "later" changed a line near the one "change" changed, so with
    # context, undoing "change" isn't the same patch.
    repo = repo_from("reverting", reverting)

    [undone], [revert] = patch_ids(
        repo,
        [
            CommitPatches(Revisions("HEAD~2", "HEAD~3"), reverse=True),
            CommitPatches(Revisions("HEAD", "HEAD~1")),
        ],
    )

    assert undone[0] != revert[0]


def test_patch_ids_gives_a_commits_whole_patch_with_full_diff(repo_from: RepoFrom) -> None:
    def change_two(repo: Git) -> None:
        for name in ("b", "c"):
            (Path(repo.directory) / name).write_bytes(b"x\n")
        git_run(repo, "add", "b", "c")
        git_run(repo, "commit", "--quiet", "-m", "two")

    repo = repo_from("changing-two", change_two)
    walk = Revisions("HEAD", "HEAD~1", paths=["b"])

    [whole], [full], [limited] = patch_ids(
        repo,
        [
            CommitPatches(Revisions("HEAD", "HEAD~1")),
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

# patch_ids' specs for topic_changing's topic: its log, and a diff.
TOPIC = [CommitPatches(Revisions("topic", "main")), DiffPatch(("main", "topic"))]


def topic_changing(repo_from: RepoFrom, path: str, after: bytes = b"after\n") -> Git:
    """A repository with a commit of `path` on main, and a change to it on a new branch,
    topic (see TOPIC)."""

    def change(repo: Git) -> None:
        file = Path(repo.directory) / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"before\n")
        git_run(repo, "add", path)
        git_run(repo, "commit", "--quiet", "-m", f"add {path}")
        git_run(repo, "switch", "--quiet", "-c", "topic")
        file.write_bytes(after)
        git_run(repo, "commit", "--quiet", "-am", f"change {path}")

    return repo_from(f"topic-changing-{path}-{after.hex()}", change)


def test_patch_ids_sees_the_whole_worktree_whatever_diff_relative_says(
    repo_from: RepoFrom,
) -> None:
    repo = topic_changing(repo_from, "top")
    (Path(repo.directory) / "sub").mkdir()
    expected = patch_ids(repo, TOPIC)
    git_run(repo, "config", "diff.relative", "true")

    assert patch_ids(Git(Path(repo.directory) / "sub"), TOPIC) == expected
    assert all(expected)


def test_patch_ids_sees_a_submodule_the_config_ignores(repo: Git) -> None:
    (Path(repo.directory) / ".gitmodules").write_text(
        '[submodule "mod"]\n\tpath = mod\n\turl = ./mod\n', encoding="utf-8"
    )
    git_run(repo, "add", ".gitmodules")
    git_run(repo, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},mod")
    git_run(repo, "commit", "--quiet", "-m", "add mod")
    git_run(repo, "switch", "--quiet", "-c", "topic")
    git_run(repo, "update-index", "--cacheinfo", f"160000,{'2' * 40},mod")
    git_run(repo, "commit", "--quiet", "-m", "move mod")
    expected = patch_ids(repo, TOPIC)
    git_run(repo, "config", "submodule.mod.ignore", "all")

    assert patch_ids(repo, TOPIC) == expected
    assert all(expected)


def moving_a_submodule(repo: Git) -> None:
    """Changes for repo_from: on main, a commit adding a submodule, mod, then one moving it to
    another commit (neither of which the repository has)."""
    (Path(repo.directory) / ".gitmodules").write_text(
        '[submodule "mod"]\n\tpath = mod\n\turl = ./mod\n', encoding="utf-8"
    )
    git_run(repo, "add", ".gitmodules")
    git_run(repo, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},mod")
    git_run(repo, "commit", "--quiet", "-m", "add mod")
    git_run(repo, "update-index", "--cacheinfo", f"160000,{'2' * 40},mod")
    git_run(repo, "commit", "--quiet", "-m", "move mod")


# patch_ids' specs for moving_a_submodule's main: every commit, the root's too, a diff, and the
# root commit's own patch.
MAIN = [
    CommitPatches(Revisions("main")),
    DiffPatch(("main~2", "main")),
    DiffPatch("main~2"),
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
    expected = patch_ids(repo, MAIN)
    git_run(repo, "config", key, value)

    assert patch_ids(repo, MAIN) == expected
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
        git_run(repo, "add", "old")
        git_run(repo, "commit", "--quiet", "-m", "add old")
        git_run(repo, "switch", "--quiet", "-c", "topic")
        git_run(repo, "mv", "old", "new")
        (directory / "new").write_bytes(b"}\nb\na\n{\n}\n}\na\n}\n}\nx\ny\nz\n1\n2\n3\n4\n5\nQ\n")
        git_run(repo, "commit", "--quiet", "-am", "rename old")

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
    expected = patch_ids(repo, TOPIC)
    git_run(repo, "config", key, value)

    [log], [diff] = patch_ids(repo, TOPIC)

    assert [log, diff] == [patch for [patch] in expected]
    assert diff == (log[0], "0" * 40)


def test_patch_ids_follows_no_rename_whatever_log_follow_says(repo_from: RepoFrom) -> None:
    repo = renaming_topic(repo_from)
    git_run(repo, "config", "log.follow", "true")

    [patches] = patch_ids(repo, [CommitPatches(Revisions("topic", paths=["new"]))])

    # Only the rename: "add old" changed no "new".
    assert [commit for _, commit in patches] == [git_run(repo, "rev-parse", "topic")]


def test_patch_ids_maps_no_author_whatever_the_mailmap_says(repo: Git) -> None:
    # As commits' Revisions(author=...) does: the author as the commit records it.
    (Path(repo.directory) / ".mailmap").write_text(
        "Other <other@example.com> <test@example.com>\n", encoding="utf-8"
    )
    author = git_run(repo, "log", "-1", "--format=%ae")

    mapped, recorded = patch_ids(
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
    expected = patch_ids(repo, TOPIC)
    git_run(repo, "config", key, value)

    assert patch_ids(repo, TOPIC) == expected
    assert all(expected)


def merging(repo: Git) -> None:
    """Changes for repo_from: on main, a commit, then a merge of topic, which adds a file."""
    git_run(repo, "switch", "--quiet", "-c", "topic")
    (Path(repo.directory) / "t").write_bytes(b"t\n")
    git_run(repo, "add", "t")
    git_run(repo, "commit", "--quiet", "-m", "t")
    git_run(repo, "switch", "--quiet", "main")
    git_run(repo, "commit", "--quiet", "--allow-empty", "-m", "m")
    git_run(repo, "merge", "--quiet", "--no-edit", "topic")


def test_patch_ids_gives_a_merge_no_patch_even_walking_first_parents(
    repo_from: RepoFrom,
) -> None:
    # git 2.31 and newer show each merge's diff against its first parent with --first-parent.
    repo = repo_from("merging", merging)

    walk, merge = patch_ids(
        repo, [CommitPatches(Revisions("main", "topic", first_parent=True)), DiffPatch("main")]
    )

    assert walk == []  # the merge, and "m", which changes nothing
    assert merge == []


def changing_two_with_blank_lines(repo: Git) -> None:
    """Changes for repo_from: a commit changing two files, the first next to a blank line."""
    for contents in ((b"1\n2\n\n4\n", b"x\n"), (b"1\nTWO\n\n4\n", b"y\n")):
        for name, content in zip(("a", "b"), contents, strict=True):
            (Path(repo.directory) / name).write_bytes(content)
        git_run(repo, "add", "a", "b")
        git_run(repo, "commit", "--quiet", "-m", "change")


def test_patch_ids_gives_the_same_ids_whatever_diff_suppress_blank_empty_says(
    repo_from: RepoFrom,
) -> None:
    # Which prints a blank line of context as an empty line, which patch-id doesn't count.
    repo = repo_from("changing-two-with-blank-lines", changing_two_with_blank_lines)
    specs = [CommitPatches(Revisions("HEAD", "HEAD~1")), DiffPatch("HEAD")]
    expected = patch_ids(repo, specs)
    git_run(repo, "config", "diff.suppressBlankEmpty", "true")

    assert patch_ids(repo, specs) == expected
    assert all(expected)


def test_patch_ids_takes_paths_from_the_top_as_they_are(repo_from: RepoFrom) -> None:
    repo = topic_changing(repo_from, "top")
    (Path(repo.directory) / "sub").mkdir()
    # Which would have git take ":(top,literal)top" as a name, were it not overridden.
    sub = Git(Path(repo.directory) / "sub", env={"GIT_LITERAL_PATHSPECS": "1"})

    from_top, as_pattern = patch_ids(
        sub,
        [
            CommitPatches(Revisions("topic", "main", paths=["no-such-path", "top"])),
            CommitPatches(Revisions("topic", "main", paths=["to*"])),
        ],
    )

    assert [commit for _, commit in from_top] == [git_run(repo, "rev-parse", "topic")]
    # "to*" names no path: it's taken as a name, not a pattern.
    assert as_pattern == []


def test_patch_ids_takes_paths_from_the_top_case_sensitively(repo_from: RepoFrom) -> None:
    repo = topic_changing(repo_from, "Ab")
    # Which would have "ab" name "Ab" too, were it not overridden.
    git = Git(repo.directory, env={"GIT_ICASE_PATHSPECS": "1"})

    [lower] = patch_ids(git, [CommitPatches(Revisions("topic", "main", paths=["ab"]))])

    assert lower == []


def test_patch_ids_runs_no_textconv(repo_from: RepoFrom) -> None:
    repo = topic_changing(repo_from, "b.txt")
    expected = patch_ids(repo, TOPIC)
    (Path(repo.directory) / ".git" / "info" / "attributes").write_text(
        "*.txt diff=mine\n", encoding="utf-8"
    )
    git_run(repo, "config", "diff.mine.textconv", "no-such-textconv")

    assert patch_ids(repo, TOPIC) == expected


def test_patch_ids_checks_no_signature(repo: Git, tmp_path: Path) -> None:
    # A commit with a signature (not a real one: git runs gpg on it all the same).
    unsigned = git_run_bytes(repo, "cat-file", "commit", "HEAD")
    headers, message = unsigned.split(b"\n\n", 1)
    signature = b"gpgsig -----BEGIN PGP SIGNATURE-----\n \n x\n -----END PGP SIGNATURE-----"
    signed = (
        git_run_bytes(
            repo,
            "hash-object",
            "-t",
            "commit",
            "-w",
            "--stdin",
            input=headers + b"\n" + signature + b"\n\n" + message,
        )
        .decode()
        .strip()
    )
    git_run(repo, "config", "log.showSignature", "true")
    git_run(repo, "config", "gpg.program", "no-such-gpg")
    trace = tmp_path / "trace"
    traced = Git(repo.directory, env={"GIT_TRACE": str(trace)})

    [[(_, commit)]] = patch_ids(traced, [CommitPatches(Revisions(signed))])

    assert commit == signed
    assert "no-such-gpg" not in trace.read_text(encoding="utf-8")


def test_patch_ids_reads_the_object_format_once_per_client(
    repo: Git, git_calls: list[list[str]]
) -> None:
    git = Git(repo.directory, cache=GitCache())
    patch_ids(git, [CommitPatches(Revisions("HEAD"))])
    patch_ids(git, [CommitPatches(Revisions("HEAD"))])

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
    git.respond([*PATCH_CONFIG, "diff-tree"], output)

    with pytest.raises(GitError, match="diff-tree printed"):
        patch_ids(git, [DiffPatch(("a", "b")), DiffPatch("c")])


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
    git.respond([*PATCH_CONFIG, "log"], b"")
    git.respond(["patch-id"], output)

    with pytest.raises(GitError, match="patch-id"):
        patch_ids(git, [CommitPatches(Revisions("HEAD"))])


def test_hash_blobs_writes_each_as_it_is(repo: Git) -> None:
    # Which would have git write one\r\n as one\n.
    git_run(repo, "config", "core.autocrlf", "true")
    contents = [b"one\r\n", b"", b"three\n"]

    ids = hash_blobs(repo, contents)

    assert [git_run_bytes(repo, "cat-file", "blob", blob) for blob in ids] == contents


def test_git_paths_finds_each_name_where_git_keeps_it_with_one_git(
    repo: Git, tmp_path: Path, git_calls: list[list[str]]
) -> None:
    linked = tmp_path / "linked"
    git_run(repo, "worktree", "add", "--quiet", str(linked))
    hooks = tmp_path / "hooks"
    git_run(repo, "config", "core.hooksPath", str(hooks))
    own = Path(git_run(Git(linked), "rev-parse", "--path-format=absolute", "--git-dir"))
    started = len(git_calls)

    found = git_paths(Git(linked), "HEAD", "refs/heads", "hooks")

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
    first = git_paths(git, "HEAD", "index")
    assert git_paths(git, "index", "HEAD", "refs") == [
        first[1],
        first[0],
        first[1].parent / "refs",
    ]
    git_paths(git, "HEAD", "refs")

    assert [call[-2:] for call in git_calls] == [
        ["--git-path", "index"],
        ["--git-path", "refs"],
    ]
    assert len(git_calls) == 2


def test_git_paths_follows_a_change_of_directory_or_environment(repo: Git, tmp_path: Path) -> None:
    linked = tmp_path / "linked"
    git_run(repo, "worktree", "add", "--quiet", str(linked))
    git = Git(repo.directory, cache=GitCache())
    [main] = git_paths(git, "HEAD")

    git.directory = str(linked)
    [own] = git_paths(git, "HEAD")
    git.env["GIT_DIR"] = str(Path(repo.directory) / ".git")
    [forced] = git_paths(git, "HEAD")

    assert own != main
    assert forced == main


def test_git_paths_asks_again_for_hooks_which_a_config_change_moves(repo: Git) -> None:
    git = Git(repo.directory, cache=GitCache())
    [before] = git_paths(git, "hooks")
    [hook_before] = git_paths(git, "hooks/pre-commit")
    git_run(repo, "config", "core.hooksPath", str(Path(repo.directory) / "my-hooks"))

    assert git_paths(git, "hooks") != [before]
    assert git_paths(git, "hooks/pre-commit") != [hook_before]


def test_git_paths_refuses_a_name_with_a_line_ending(repo: Git) -> None:
    with pytest.raises(ValueError, match="line ending"):
        git_paths(repo, "HEAD", "a\nb")


def blob_id(git: Git, content: bytes) -> str:
    """The id of content as a blob, as it is."""
    return (
        git_run_bytes(git, "hash-object", "--stdin", "--no-filters", input=content).decode().strip()
    )


def has_object(git: Git, object_id: str) -> bool:
    return git_ok(git, "cat-file", "-e", object_id)


def test_hash_blob_at_hashes_content_through_its_paths_filters(repo: Git) -> None:
    (Path(repo.directory) / ".gitattributes").write_bytes(b"*.txt text\n")

    # .txt files are text, so git stores them with LF line endings; others as they are.
    assert hash_blob_at(repo, "notes.txt", b"one\r\ntwo\r\n") == blob_id(repo, b"one\ntwo\n")
    assert hash_blob_at(repo, "data.bin", b"one\r\n") == blob_id(repo, b"one\r\n")
    # Unlike hash_blobs, which writes content as it is.
    [as_it_is] = hash_blobs(repo, [b"one\r\ntwo\r\n"])
    assert as_it_is == blob_id(repo, b"one\r\ntwo\r\n")


def test_hash_blob_at_runs_the_paths_clean_filter(repo: Git) -> None:
    # git's own program, as a filter every system can run.
    (Path(repo.directory) / ".gitattributes").write_bytes(b"*.md filter=strip\n")
    git_run(repo, "config", "filter.strip.clean", "git stripspace")

    assert hash_blob_at(repo, "notes.md", b"a  \n\n\n") == blob_id(repo, b"a\n")


def test_hash_blob_at_takes_a_path_from_the_clients_directory(repo: Git) -> None:
    top = Path(repo.directory)
    (top / ".gitattributes").write_bytes(b"*.txt text\n")
    (top / "sub").mkdir()
    (top / "sub" / ".gitattributes").write_bytes(b"*.txt -text\n")
    as_it_is = blob_id(repo, b"one\r\n")

    # notes.txt, from sub, is sub/notes.txt, which isn't text: its CRLF stays.
    assert hash_blob_at(Git(top / "sub"), "notes.txt", b"one\r\n") == as_it_is
    # The same file, from the top, as git prints paths, to a client there.
    assert hash_blob_at(repo, "sub/notes.txt", b"one\r\n") == as_it_is
    assert hash_blob_at(repo, "notes.txt", b"one\r\n") != as_it_is


def test_hash_blob_at_takes_a_path_from_the_top_if_asked(repo: Git) -> None:
    top = Path(repo.directory)
    (top / ".gitattributes").write_bytes(b"*.txt text\n")
    (top / "sub" / "deep").mkdir(parents=True)
    (top / "sub" / ".gitattributes").write_bytes(b"*.txt -text\n")
    as_it_is = blob_id(repo, b"one\r\n")
    converted = blob_id(repo, b"one\n")

    for directory in (top / "sub", top / "sub" / "deep"):
        client = Git(directory)
        assert hash_blob_at(client, "sub/notes.txt", b"one\r\n", paths_from_top=True) == as_it_is
        assert hash_blob_at(client, "notes.txt", b"one\r\n", paths_from_top=True) == converted
        # A path as the filesystem has it, in bytes, as well.
        assert hash_blob_at(client, b"sub/notes.txt", b"one\r\n", paths_from_top=True) == as_it_is
    # At the top, from the top is from the directory.
    assert hash_blob_at(repo, "sub/notes.txt", b"one\r\n", paths_from_top=True) == as_it_is


def test_hash_blob_at_takes_a_path_from_the_top_outside_the_worktree(
    repo: Git, tmp_path: Path
) -> None:
    top = Path(repo.directory)
    (top / "sub").mkdir()
    (top / "sub" / ".gitattributes").write_bytes(b"*.txt text\n")
    # A client outside the worktree, which GIT_WORK_TREE names.
    outside = tmp_path / "outside"
    outside.mkdir()
    env = {"GIT_DIR": str(top / ".git"), "GIT_WORK_TREE": str(top)}
    client = Git(outside, env=env)

    found = hash_blob_at(client, "sub/notes.txt", b"one\r\n", paths_from_top=True)
    assert found == blob_id(repo, b"one\n")


def test_hash_blob_at_writes_the_blob_only_if_asked(repo: Git) -> None:
    (Path(repo.directory) / ".gitattributes").write_bytes(b"*.txt text\n")

    hashed = hash_blob_at(repo, "only-hashed.txt", b"only hashed\r\n")
    written = hash_blob_at(repo, "written.txt", b"written\r\n", write=True)

    assert not has_object(repo, hashed)
    assert git_run_bytes(repo, "cat-file", "blob", written) == b"written\n"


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
    git_run(repo, "config", "merge.conflictStyle", "diff3")

    content, _ = merge_file(repo, ours=b"ours\n", base=b"base\n", theirs=b"theirs\n")

    assert b"||||||| base\nbase\n" in content


def test_merge_file_shows_conflicts_in_the_style_asked_whatever_the_config(repo: Git) -> None:
    git_run(repo, "config", "merge.conflictStyle", "diff3")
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
    assert git_paths(repo) == []
    assert hash_blobs(repo, []) == []
    assert patch_ids(repo, []) == []
    update_refs(repo, [])

    assert git_calls == []


def test_update_refs_makes_every_change(repo: Git) -> None:
    head = git_run(repo, "rev-parse", "HEAD")
    git_run(repo, "branch", "old")

    update_refs(
        repo,
        [
            RefUpdate("refs/heads/new", head, old="0" * 40),
            RefUpdate("refs/heads/old", None, old=head),
        ],
        message="tidy",
    )

    assert set(refs(repo, "refs/heads/")) == {"refs/heads/main", "refs/heads/new"}
    assert git_run(repo, "reflog", "-1", "--format=%gs", "refs/heads/new") == "tidy"


def test_update_refs_makes_none_if_any_cant_be_made(repo: Git) -> None:
    head = git_run(repo, "rev-parse", "HEAD")

    with pytest.raises(GitError):
        update_refs(
            repo,
            [
                RefUpdate("refs/heads/new", head),
                RefUpdate("refs/heads/main", head, old="1" * 40),
            ],
        )

    assert set(refs(repo, "refs/heads/")) == {"refs/heads/main"}


@pytest.mark.parametrize(
    ("where", "prefix"), [(".", ""), ("sub/deep", "sub/deep/"), (" a/b", " a/b/"), (".git", "")]
)
def test_git_paths_learns_the_prefix_in_the_same_process(
    repo: Git, git_calls: list[list[str]], where: str, prefix: str
) -> None:
    (Path(repo.directory) / where).mkdir(parents=True, exist_ok=True)
    git = Git(Path(repo.directory) / where, cache=GitCache())
    git_paths(git, "HEAD")
    assert git.prefix() == prefix
    assert git.cdup() == "../" * prefix.count("/")
    assert len(git_calls) == 1


@pytest.mark.parametrize("ask", [git_paths, git_paths_and_head])
def test_git_paths_learns_the_object_id_length_in_the_same_process(
    ask: Callable[[Git, str], object], tmp_path: Path, git_calls: list[list[str]]
) -> None:
    git_run(Git(tmp_path), "init", "--quiet", "--object-format=sha256", "sha256")
    git = Git(tmp_path / "sha256", cache=GitCache())
    started = len(git_calls)
    ask(git, "HEAD")
    assert git.object_id_length() == 64
    assert len(git_calls) == started + 1


def test_git_paths_asks_no_object_id_length_it_knows(repo: Git, git_calls: list[list[str]]) -> None:
    git = Git(repo.directory, cache=GitCache())
    git.object_id_length()
    git_paths(git, "HEAD")
    assert "--show-object-format" not in git_calls[-1]


def test_git_paths_asks_no_prefix_it_knows(repo: Git, git_calls: list[list[str]]) -> None:
    git = Git(repo.directory, cache=GitCache())
    git.prefix()
    git_paths(git, "HEAD")
    assert "--show-prefix" not in git_calls[-1]


def test_git_paths_refuses_an_answer_a_line_short() -> None:
    git = FakeGit()
    git.respond(["rev-parse"], stdout="/repo/.git/HEAD\n")  # no index line
    with pytest.raises(ValueError):
        git_paths(git, "HEAD", "index")


def test_git_paths_refuses_an_empty_answer() -> None:
    git = FakeGit()
    git.respond(["rev-parse"])
    with pytest.raises(ValueError):
        git_paths(git, "HEAD")


def test_git_paths_and_head_gives_the_paths_and_the_branch_in_one_git(
    repo: Git, git_calls: list[list[str]]
) -> None:
    paths, head = git_paths_and_head(repo, "HEAD", "index")

    assert paths == [Path(repo.directory) / ".git" / name for name in ("HEAD", "index")]
    assert head == Head(branch="refs/heads/main")
    assert len(git_calls) == 1


def test_git_paths_and_head_runs_under_a_read_only_client(repo: Git) -> None:
    assert git_paths_and_head(repo.read_only(), "HEAD")[1].branch == "refs/heads/main"


def test_git_paths_and_head_follows_a_detached_head(repo: Git) -> None:
    git_run(repo, "checkout", "--quiet", "--detach")

    assert git_paths_and_head(repo, "HEAD")[1] == Head(detached=True)


def test_git_paths_and_head_asks_git_each_time_since_head_moves(
    repo: Git, git_calls: list[list[str]]
) -> None:
    git = Git(repo.directory, cache=GitCache())
    assert git_paths_and_head(git, "HEAD")[1].branch == "refs/heads/main"
    git_run(repo, "switch", "--quiet", "--create", "other")
    del git_calls[:]

    assert git_paths_and_head(git, "HEAD")[1].branch == "refs/heads/other"
    assert len(git_calls) == 1


def test_git_paths_and_head_does_not_know_an_unborn_branch(tmp_path: Path) -> None:
    git_run(Git(tmp_path), "init", "--quiet", "--initial-branch=main", "new")
    git = Git(tmp_path / "new")

    paths, head = git_paths_and_head(git, "HEAD")

    assert paths == git_paths(git, "HEAD")
    assert head == Head()


def test_git_paths_and_head_gives_a_linked_worktrees_own_paths(repo: Git, tmp_path: Path) -> None:
    linked = Git(tmp_path / "linked")
    git_run(repo, "worktree", "add", "--quiet", "-b", "feature", str(tmp_path / "linked"))

    paths, head = git_paths_and_head(linked, "HEAD", "refs")

    assert paths == git_paths(linked, "HEAD", "refs")
    assert paths[0] != git_paths(repo, "HEAD")[0]
    assert head.branch == "refs/heads/feature"


def test_git_paths_and_head_fills_what_git_paths_remembers(
    repo: Git, git_calls: list[list[str]]
) -> None:
    git = Git(repo.directory, cache=GitCache())
    git_paths_and_head(git, "HEAD", "refs")
    del git_calls[:]

    git_paths(git, "HEAD", "refs")
    git.prefix()

    assert git_calls == []


def test_git_paths_and_head_raises_when_git_fails_before_the_paths(tmp_path: Path) -> None:
    with pytest.raises(NotARepositoryError):
        git_paths_and_head(Git(tmp_path), "HEAD")


def test_git_paths_and_head_refuses_a_name_with_a_line_ending(repo: Git) -> None:
    with pytest.raises(ValueError, match="line ending"):
        git_paths_and_head(repo, "a\nb")


def test_git_paths_and_head_without_names_still_gives_the_head(repo: Git) -> None:
    assert git_paths_and_head(repo) == ([], Head(branch="refs/heads/main"))


@pytest.mark.parametrize(
    ("stdout", "head"),
    [
        ("/g/HEAD\nrefs/heads/main\n", Head(branch="refs/heads/main")),
        ("/g/HEAD\nHEAD\n", Head(detached=True)),
    ],
)
def test_git_paths_and_head_reads_a_fakes_answer(stdout: str, head: Head) -> None:
    git = FakeGit(object_id_length=40, cache=GitCache())
    # The prefix, cdup, inside and git directories first.
    git.respond(["rev-parse"], stdout=f"\n\ntrue\n/g\n/g\n{stdout}")

    assert git_paths_and_head(git, "HEAD") == ([Path("/g/HEAD")], head)
    assert git.prefix() == ""


def test_git_paths_and_head_does_not_know_an_unborn_branch_wherever_it_is(tmp_path: Path) -> None:
    git = Git(tmp_path)
    git_run(git, "init", "--quiet", "--initial-branch=main", "--bare", "bare")
    git_run(git, "init", "--quiet", "--initial-branch=main", "checkout")
    (tmp_path / "checkout" / "HEAD").write_bytes(b"")  # a file git could take for the ref

    for directory in ("bare", "checkout", "checkout/.git"):
        assert git_paths_and_head(Git(tmp_path / directory), "HEAD")[1] == Head(), directory


def test_git_paths_and_head_raises_when_git_fails_with_no_names_to_print(repo: Git) -> None:
    repo.prefix()  # known, so only the head is asked for
    (Path(repo.directory) / ".git" / "HEAD").unlink()  # no longer a repository

    with pytest.raises(NotARepositoryError):
        git_paths_and_head(repo)


def test_git_paths_and_head_follows_hooks_wherever_config_puts_them(repo: Git) -> None:
    git_paths_and_head(repo, "hooks")
    git_run(repo, "config", "core.hooksPath", "elsewhere")

    assert git_paths(repo, "hooks") == [Path(repo.directory) / "elsewhere"]
    assert git_paths_and_head(repo, "hooks")[0] == [Path(repo.directory) / "elsewhere"]


def test_git_paths_and_head_names_any_ref_head_points_at(repo: Git) -> None:
    git_run(repo, "update-ref", "refs/remotes/origin/x", "HEAD")
    git_run(repo, "symbolic-ref", "HEAD", "refs/remotes/origin/x")

    assert git_paths_and_head(repo, "HEAD")[1] == Head(branch="refs/remotes/origin/x")


def test_git_paths_and_head_does_not_know_head_when_a_branch_is_named_head(repo: Git) -> None:
    git_run(repo, "update-ref", "refs/heads/HEAD", "HEAD")  # which makes "HEAD" ambiguous

    assert git_paths_and_head(repo, "HEAD")[1] == Head()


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
            git_run(Git(directory), "init", "--quiet", str(top))
            git = Git(top)
            (top / name).mkdir()
            if state != "unborn":
                git_run(git, "commit", "--quiet", "--allow-empty", "-m", "first")
            if state == "ambiguous":
                git_run(git, "update-ref", "refs/heads/HEAD", "HEAD")
            bare = directory / state / f"bare{i}{name}"
            if state == "unborn":
                git_run(Git(directory), "init", "--quiet", "--bare", str(bare))
            else:
                git_run(Git(directory), "clone", "--quiet", "--bare", str(top), str(bare))
                if state == "ambiguous":
                    git_run(Git(bare), "update-ref", "refs/heads/HEAD", "HEAD")


def asked_alone(git: Git) -> tuple[str, str, Path, Path, list[Path], Head]:
    """The prefix, cdup, git directory, common directory, paths of HEAD and config, and HEAD,
    each asked of git alone."""

    def answer(*args: str) -> bytes:
        return git_process(git, "rev-parse", *args, capture_output=True).stdout.removesuffix(b"\n")

    def path(*args: str) -> Path:
        return Path(os.fsdecode(answer("--path-format=absolute", *args)))

    paths = [path("--git-path", name) for name in ("HEAD", "config")]
    named = decode(answer("--verify", "--quiet", "--symbolic-full-name", "HEAD"))
    head = Head() if not named else Head(detached=True) if named == "HEAD" else Head(branch=named)
    prefix, cdup = decode(answer("--show-prefix")), decode(answer("--show-cdup"))
    return prefix, cdup, path("--git-dir"), path("--git-common-dir"), paths, head


@pytest.mark.skipif(sys.platform == "win32", reason="Windows' file names can't hold a newline")
@pytest.mark.parametrize("state", HEAD_STATES)
@pytest.mark.parametrize("layout", LAYOUTS)
def test_git_paths_and_head_tells_lines_apart_as_git_asked_alone_does(
    state: str, layout: str, repo_templates: RepoTemplates, tmp_path: Path
) -> None:
    root = repo_templates.build("adversarial", make_adversarial_repositories) / state
    # One name a case, each name in every layout and HEAD state, to keep the processes few.
    i = (HEAD_STATES.index(state) + LAYOUTS.index(layout)) % len(ADVERSARIAL_NAMES)
    name = ADVERSARIAL_NAMES[i]
    env: dict[str, str] = {}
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
        env = {"GIT_DIR": str(root / name / ".git"), "GIT_WORK_TREE": str(top)}
    expected = asked_alone(Git(directory, env=env))
    git = Git(directory, env=env)
    # Each case's first question differs, so each function's fallback is run.
    if LAYOUTS.index(layout) % 2:
        git_dir(git)
    paths, head = git_paths_and_head(git, "HEAD", "config")

    assert (git.prefix(), git.cdup(), git_dir(git), git_common_dir(git), paths, head) == expected


@pytest.mark.skipif(sys.platform == "win32", reason="Windows' file names can't hold a newline")
@pytest.mark.parametrize("ask", [git_paths, git_paths_and_head])
def test_a_bare_repositorys_marker_after_no_cdup_isnt_taken_for_one_line_each(
    ask: Callable[[Git, str], object], tmp_path: Path
) -> None:
    # No cdup, then "false", then as many lines as asked for: the one path with a newline (the
    # objects', which the git directories' don't hold) adds one.
    git_run(Git(tmp_path), "init", "--quiet", "--bare", "bare")
    objects = tmp_path / "o\nz"
    objects.mkdir()
    git = Git(tmp_path / "bare", env={"GIT_OBJECT_DIRECTORY": str(objects)})

    ask(git, "objects")
    assert git_paths(git, "objects") == [objects]
    assert (git.prefix(), git.cdup(), git_dir(git)) == ("", "", tmp_path / "bare")


def test_git_paths_and_head_takes_an_unborn_branch_whatever_git_warns(tmp_path: Path) -> None:
    git = Git(tmp_path)
    git_run(git, "init", "--quiet", "repo")
    repo = Git(tmp_path / "repo")
    # git warns of this ("core.bare and core.worktree do not make sense"), and answers.
    git_run(repo, "config", "core.bare", "true")
    git_run(repo, "config", "core.worktree", str(tmp_path / "repo"))

    assert git_paths_and_head(repo, "HEAD") == ([tmp_path / "repo" / ".git" / "HEAD"], Head())


def test_git_paths_and_head_refuses_an_answer_a_line_short() -> None:
    git = FakeGit()
    git.respond(["rev-parse"], stdout="/g/HEAD\nrefs/heads/main\n")  # a path too few for two

    with pytest.raises(ValueError):
        git_paths_and_head(git, "HEAD", "index")


def test_git_paths_and_head_takes_a_quiet_exit_1_with_the_paths_for_an_unborn_head() -> None:
    git = FakeGit()
    git.respond(["rev-parse"], stdout="/g/HEAD\n", returncode=1)

    assert git_paths_and_head(git, "HEAD") == ([Path("/g/HEAD")], Head())


@pytest.mark.parametrize(
    ("stderr", "returncode", "stdout"),
    [
        ("", 2, "\n\ntrue\n/g\n/g\n/g/HEAD\n"),  # another exit status
        ("", 1, "\n\ntrue\n/g\n/g\n/g/HEAD\nextra\n"),  # more than the paths
        ("", 1, "\n\ntrue\n/g\n/g\n"),  # fewer than the paths
    ],
)
def test_git_paths_and_head_raises_for_a_failure_that_is_not_an_unborn_head(
    stderr: str, returncode: int, stdout: str
) -> None:
    git = FakeGit(object_id_length=40)
    git.respond(["rev-parse"], stdout=stdout, stderr=stderr, returncode=returncode)

    with pytest.raises(GitError):
        git_paths_and_head(git, "HEAD")


def resolved_toplevel(git: ReadOnlyGit) -> Path | None:
    """toplevel(git), resolved (Windows' temporary directory can have short names)."""
    found = toplevel(git)
    return None if found is None else found.resolve()


def test_toplevel_is_the_worktrees_top_wherever_git_knows_one(tmp_path: Path) -> None:
    git = Git(tmp_path)
    git_run(git, "init", "--quiet", "--bare", "bare")
    git_run(git, "init", "--quiet", "checkout")
    top = (tmp_path / "checkout").resolve()
    (top / "sub").mkdir()
    outside = {"GIT_DIR": str(top / ".git"), "GIT_WORK_TREE": str(top)}

    assert resolved_toplevel(Git(top)) == top
    assert resolved_toplevel(Git(top / "sub").read_only()) == top
    assert resolved_toplevel(Git(tmp_path / "bare", env=outside)) == top  # outside it
    # None where git knows no worktree: a bare repository, or a git directory.
    assert toplevel(Git(tmp_path / "bare")) is None
    assert toplevel(Git(top / ".git")) is None


def test_toplevel_raises_where_git_fails(tmp_path: Path) -> None:
    (tmp_path / "plain").mkdir()
    with pytest.raises(NotARepositoryError):
        toplevel(Git(tmp_path / "plain", env={"GIT_CEILING_DIRECTORIES": str(tmp_path)}))
    git = FakeGit()
    git.respond(["rev-parse"], stderr="fatal: bad config line 1\n", returncode=128)
    with pytest.raises(GitError, match="bad config"):
        toplevel(git)


def test_toplevel_is_kept_in_a_cache(repo: Git, git_calls: list[GitCall]) -> None:
    git = Git(repo.directory, cache=GitCache())

    assert toplevel(git) == toplevel(git.read_only()) == toplevel(Git(repo.directory))
    assert len(git_calls) == 2  # the cached client's once, and the other's
