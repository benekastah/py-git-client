import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from conftest import rev
from oracle import git_bytes, git_output

from git_client import (
    AllParents,
    Ancestor,
    ArgumentListTooLongError,
    Backend,
    Commit,
    CommitPatches,
    ConfigSet,
    CreateBranch,
    Git,
    GitError,
    Head,
    Message,
    NeedsGitError,
    Parent,
    Peel,
    ReadOnlyGit,
    Reflog,
    ReflogEntry,
    RefUpdate,
    Rev,
    Revisions,
    Signature,
    SymmetricDifference,
    UnknownRevisionError,
    add,
    cherry_pick,
    commit,
    commit_tree,
    diff_tree,
    format_patch,
    hash_object,
    merge,
    patch_id,
    reflog,
    replace,
    rev_list,
    switch,
    tag,
    update_ref,
)
from git_client.client import Arg, read_output
from git_client.history import walk_arguments, walk_in_process
from git_client.revisions import walk_arg
from git_client.testing import FakeGit, GitCall

# The repo_from fixture's type (see conftest.py).
RepoFrom = Callable[[str, Callable[[Git], None]], Git]


# When make_history's commits are made: so many seconds after this.
EPOCH = 1_600_000_000


def _at(when: int) -> Signature:
    """The tests' committer (as their config names it) at `when` seconds after EPOCH."""
    return Signature("Test", "test@example.com", datetime.fromtimestamp(EPOCH + when, UTC))


def _authored(name: str, email: str, seconds: int, hours: float) -> Signature:
    """An author at `seconds` since 1970, in a zone `hours` from UTC."""
    zone = timezone(timedelta(hours=hours))
    return Signature(name, email, datetime.fromtimestamp(seconds, zone))


def _commit(git: Git, message: bytes, when: int, author: Signature | None = None) -> None:
    """Commit what's staged with `message`, as it is, by the tests' committer at `when`."""
    commit(
        git, Message(message, cleanup="verbatim"), quiet=True, author=author, committer=_at(when)
    )


def make_history(git: Git) -> None:
    """On make_repo's first commit (tagged `first`): `side`'s s1 and s3, which add src/c and
    src/d; main's `second`, by Other, which adds b, then a merge of side; and `copy`, from
    first, with s1's change picked. Side's are authored in a zone west of UTC. Each committed so
    many thousand seconds after EPOCH as its subject names (the merge 4, the pick 5), so the two
    lines' dates interleave."""
    tag(git, "first", Head())
    switch(git, create=CreateBranch("side", Head()), quiet=True)
    (Path(git.directory) / "src").mkdir()
    for when, name in ((1000, "c"), (3000, "d")):
        (Path(git.directory) / "src" / name).write_bytes(b"x\n")
        add(git, ["src"])
        side = _authored("Test", "test@example.com", 1_700_000_000, -7.5)
        _commit(git, f"s{when // 1000}\n".encode(), when, side)
    switch(git, "main", quiet=True)
    (Path(git.directory) / "b").write_bytes(b"b\n")
    add(git, ["b"])
    other = _authored("Other", "o@e", 1_700_000_000, 1.5)
    _commit(git, "second\n\nbody ü\n".encode(), 2000, other)
    merge(git, "side", quiet=True, committer=_at(4000))
    switch(git, create=CreateBranch("copy", "first"), quiet=True)
    cherry_pick(git, Ancestor("side", 1), committer=_at(5000))
    switch(git, "main", quiet=True)


@pytest.fixture
def history(repo_from: RepoFrom) -> Git:
    return repo_from("history", make_history)


def subjects(found: list[Commit]) -> list[str]:
    return [commit.subject for commit in found]


def test_commits_lists_a_range_newest_first_with_what_git_says_of_each(history: Git) -> None:
    merge, second = rev_list(history.read_only(), Revisions("main", exclude="side"))

    assert merge.subject == "Merge branch 'side'"
    assert merge.parents == (second.id, rev(history, "side"))
    assert second.id == rev(history, "main^")
    assert second.parents == (rev(history, "first"),)
    zone = timezone(timedelta(hours=1, minutes=30))
    assert second.author == Signature("Other", "o@e", datetime(2023, 11, 14, 23, 43, 20, 0, zone))
    assert second.author.date
    assert second.author.date.utcoffset() == timedelta(hours=1, minutes=30)
    assert second.committer == Signature(
        "Test", "test@example.com", datetime.fromtimestamp(EPOCH + 2000, UTC)
    )
    assert second.message is None
    [_, s1] = rev_list(history, Revisions("side", exclude="first"))
    west = timezone(-timedelta(hours=7, minutes=30))
    assert s1.author.date
    assert s1.author.date == datetime(2023, 11, 14, 14, 43, 20, 0, west)
    assert s1.author.date.utcoffset() == -timedelta(hours=7, minutes=30)


# Dates git prints as the commit records them, which fsck only warns of, and a datetime can't
# hold: a zone out of range or not 4 digits, no date at all, a year past 9999.
@pytest.mark.parametrize(
    "date",
    [
        "1700000000 +9999",
        "1700000000 +2400",
        "1700000000 +0060",
        "1700000000 +123456",
        "",
        "99999999999999 +0000",
    ],
)
def test_a_date_a_datetime_cant_hold_is_none(history: Git, date: str) -> None:
    tree, first = rev(history, "first^{tree}"), rev(history, "first")
    ident = f"A <a@e> {date}".rstrip()
    content = f"tree {tree}\nparent {first}\nauthor {ident}\ncommitter C <c@e> {EPOCH} +0000\n\nx\n"
    [made] = hash_object(history, [content.encode()], type="commit", literally=True, write=True)

    [commit] = rev_list(history, Revisions(made, exclude="first"))

    assert (commit.author.name, commit.author.email, commit.author.date) == ("A", "a@e", None)
    assert commit.committer.date == datetime.fromtimestamp(EPOCH, UTC)


def test_commits_gives_each_message_as_it_is_when_asked_in_utf8(history: Git) -> None:
    history.write_configs(ConfigSet("i18n.logOutputEncoding", "ISO-8859-1"))

    [second] = rev_list(history, Revisions(Parent("main"), exclude="first"), messages=True)

    assert (second.subject, second.message) == ("second", "second\n\nbody ü\n")


def test_a_commits_subject_is_gits_for_any_message(history: Git) -> None:
    """Git's own `%s`, which no rule of Python's gives: a line holding only \\v or \\f isn't
    blank to git (its isspace is " \\t\\n\\r"), so it doesn't end the first paragraph, where
    str.splitlines() or str.isspace() would say it does."""
    messages = [
        "title\n\v\nbody",
        "title\n\f\nbody",
        "title \v\nnext",
        "title\nsecond line\n\nbody",
        "\n\n  \nafter blank lines\n",
        "trailing spaces  \t\nnext\t \n",
        "carriage\r\nreturn\r\n\r\nbody",
        "\ttabs\tinside\t",
        "one\n \n",
    ]
    tree = Peel("main", "tree")
    made = [commit_tree(history, tree, ["main"], message) for message in messages]

    found = rev_list(history, Revisions(made, no_walk=True))

    printed = git_bytes(history.directory, "log", "--no-walk", "-z", "--format=%H %s", *made)
    expected = dict(
        entry.split(" ", 1) for entry in printed.decode().removesuffix("\0").split("\0")
    )
    assert {commit.id: commit.subject for commit in found} == expected
    assert expected[made[0]] == "title \v body"


def test_commits_gives_each_id_as_git_abbreviates_it_when_asked(history: Git) -> None:
    history.write_configs(ConfigSet("core.abbrev", "9"))
    tips = Revisions(["main", Ancestor("main", 1)], no_walk=True)

    merge, second = rev_list(history, tips, short_ids=True, messages=True)

    assert (merge.short_id, second.short_id) == tuple(
        git_output(history.directory, "rev-parse", "--short", tip) for tip in ("main", "main~")
    )
    assert len(second.short_id or "") == 9
    assert second.message == "second\n\nbody ü\n"
    assert rev_list(history, tips)[0].short_id is None
    assert rev_list(history, tips, short_ids=True) == rev_list(history, tips)


def test_commits_filters_merges_and_first_parents(history: Git) -> None:
    since_first = Revisions("main", exclude="first")
    assert subjects(rev_list(history, since_first)) == ["Merge branch 'side'", "s3", "second", "s1"]
    merges_only = Revisions("main", exclude="first", merges=True)
    assert subjects(rev_list(history, merges_only)) == ["Merge branch 'side'"]
    no_merges = Revisions("main", exclude="first", merges=False)
    assert subjects(rev_list(history, no_merges)) == ["s3", "second", "s1"]
    first_parent = Revisions("main", exclude="first", first_parent=True)
    assert subjects(rev_list(history, first_parent)) == ["Merge branch 'side'", "second"]


def test_commits_limits_then_reverses_and_orders_by_topology(history: Git) -> None:
    since_first = Revisions("main", exclude="first")

    # As git does: the newest two, then oldest first.
    assert subjects(rev_list(history, since_first, max_count=2, reverse=True)) == [
        "s3",
        "Merge branch 'side'",
    ]
    # No line's commits between another's, whatever their dates.
    assert subjects(rev_list(history, since_first, topo_order=True)) in (
        ["Merge branch 'side'", "s3", "s1", "second"],
        ["Merge branch 'side'", "second", "s3", "s1"],
    )


def test_commits_leaves_out_patches_the_excluded_side_has_when_asked(history: Git) -> None:
    assert subjects(rev_list(history, Revisions("side", exclude="copy"))) == ["s3", "s1"]
    picked = Revisions("side", exclude="copy", cherry_pick=True)
    assert subjects(rev_list(history, picked)) == ["s3"]
    assert rev_list(history, picked, count=True) == 1


def test_cherry_pick_takes_one_revision_on_each_side() -> None:
    with pytest.raises(ValueError, match="one include and one exclude"):
        Revisions(["side", "main"], exclude="copy", cherry_pick=True)


def test_a_path_with_a_nul_is_refused() -> None:
    # Each path becomes a pathspec on git's command line, which can hold no NUL. "" is the
    # whole worktree, so only a NUL is refused.
    with pytest.raises(ValueError, match="NUL"):
        Revisions("main", paths=["src", "a\0b"])
    assert Revisions("main", paths=["", "src"]).paths == ("", "src")


def test_commits_by_author_text_and_committer_date(history: Git) -> None:
    def found(revisions: Revisions) -> list[str]:
        return subjects(rev_list(history, revisions))

    assert found(Revisions("main", author="<o@e>")) == ["second"]
    # A fixed string, not a pattern, which "o.e" would be.
    assert found(Revisions("main", author="o.e")) == []
    # As the commit records it: the mailmap (which `git log` reads by default) maps no one.
    (Path(history.directory) / ".mailmap").write_text("New <n@e> <o@e>\n", encoding="utf-8")
    assert found(Revisions("main", author="<n@e>")) == []
    assert found(Revisions("main", author="<o@e>")) == ["second"]
    # By the committer's date (second's author's is later).
    since = datetime.fromtimestamp(EPOCH + 3000, UTC)
    assert found(Revisions("main", exclude="first", since=since)) == ["Merge branch 'side'", "s3"]
    # At or after it: not s3, a microsecond before.
    later = since + timedelta(microseconds=1)
    assert found(Revisions("main", exclude="first", since=later)) == ["Merge branch 'side'"]


def test_since_before_1970_keeps_every_commit(history: Git) -> None:
    before = Revisions("main", exclude="first", since=datetime(1969, 12, 31, tzinfo=UTC))

    assert rev_list(history, before, count=True) == 4


def test_since_must_say_its_zone() -> None:
    with pytest.raises(ValueError, match="naive"):
        Revisions("main", since=datetime(2026, 1, 1))


def test_commits_that_change_paths_from_the_top_taken_literally(
    history: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Which would take the marks commits gives each path as part of its name, and match a
    # path that differs only in case.
    monkeypatch.setenv("GIT_LITERAL_PATHSPECS", "1")
    monkeypatch.setenv("GIT_ICASE_PATHSPECS", "1")

    def found(git: ReadOnlyGit, *paths: str) -> list[str]:
        return subjects(rev_list(git, Revisions("main", exclude="first", paths=paths)))

    for git in (history, history.read_only()):
        assert found(git, "src") == ["s3", "s1"]
        assert len(found(git, "")) == 4  # the top: the whole worktree
        assert found(git, "*") == []  # no file named *
        assert found(git, "B") == []  # nor B
    assert found(Git(Path(history.directory) / "src"), "b") == ["second"]


# Taken literally, as git reports no path with them, these match nothing: the top is "".
@pytest.mark.parametrize("path", [".", "./b", "src/.", "src/../src", ".."])
def test_a_path_with_a_dot_part_matches_nothing(history: Git, path: str) -> None:
    assert rev_list(history, Revisions("main", paths=[path])) == []


def test_many_revisions_take_one_process(history: Git, git_calls: list[GitCall]) -> None:
    tips = ["main", "side", "copy", *(Ancestor("main", n) for n in range(1, 3))]

    found = rev_list(history, Revisions(tips, exclude=["first", Ancestor("copy", 1)]))

    assert sorted(subjects(found)) == ["Merge branch 'side'", "s1", "s1", "s3", "second"]
    assert [call[0] for call in git_calls] == ["rev-list"]


# On git's stdin, an empty line ends the revisions, a NUL ends the line, a "\r" ending it is
# dropped, a line starting with "-" is an option ("--not" flips the rest), and one starting
# with "^" an exclude.
@pytest.mark.parametrize("name", ["", "--not", "-x", "main\n--all", "main\0x", "main\r", "^x"])
def test_a_revision_is_never_read_as_something_else(name: str) -> None:
    with pytest.raises(ValueError, match="isn't a name"):
        Revisions("main", exclude=name)
    with pytest.raises(ValueError, match="isn't a name"):
        Revisions(["main", name], exclude="other")
    with pytest.raises(ValueError, match="isn't a name"):
        Revisions([name, "main"])
    with pytest.raises(ValueError, match="isn't a name"):
        Revisions([Parent(name)])


def test_an_unknown_revision_raises(history: Git) -> None:
    with pytest.raises(UnknownRevisionError):
        rev_list(history, Revisions("main", exclude="nothing"))


@pytest.mark.parametrize("backend", [Backend.GIT, Backend.SMART])
def test_count_counts_without_listing(
    history: Git, git_calls: list[GitCall], backend: Backend
) -> None:
    git = Git(history.directory, backend=backend)
    assert rev_list(git.read_only(), Revisions("main", exclude="first"), count=True) == 4
    assert rev_list(git, Revisions("side", exclude="main"), count=True) == 0
    assert rev_list(git, Revisions("main", exclude="first"), count=True, max_count=2) == 2
    # One rev-list each, or libgit2's walk, in-process.
    by_git = backend is Backend.GIT
    assert [call[:2] for call in git_calls] == [["rev-list", "--count"]] * 3 * by_git


def test_count_of_at_most_one_says_whether_there_are_any(history: Git) -> None:
    assert rev_list(history, Revisions("main", exclude="first"), count=True, max_count=1) == 1
    assert rev_list(history, Revisions("side", exclude="main"), count=True, max_count=1) == 0


@pytest.mark.parametrize("option", ["messages", "short_ids", "reverse", "topo_order"])
def test_count_takes_no_format_or_order(
    history: Git, option: str, git_calls: list[GitCall]
) -> None:
    with pytest.raises(ValueError, match=option):
        rev_list(history, Revisions("main"), count=True, **{option: True})  # pyright: ignore[reportCallIssue, reportArgumentType]
    assert git_calls == []


def test_no_walk_lists_only_the_commits_given_in_one_process(
    history: Git, git_calls: list[GitCall]
) -> None:
    given = Revisions([Ancestor("side", 1), Ancestor("main", 1), Ancestor("main", 1)], no_walk=True)

    # Newest first, each once, and none of their parents.
    assert subjects(rev_list(history, given)) == ["second", "s1"]
    assert subjects(rev_list(history, given, reverse=True)) == ["s1", "second"]
    assert rev_list(history.read_only(), given, count=True) == 2
    assert [call[0] for call in git_calls] == ["rev-list"] * 3


def test_no_walk_still_filters_the_commits_given(history: Git) -> None:
    def found(**filters: Any) -> list[str]:
        tips = ["main", Ancestor("main", 1), "side", Ancestor("side", 1)]
        return subjects(rev_list(history, Revisions(tips, no_walk=True, **filters)))

    assert found(merges=True) == ["Merge branch 'side'"]
    assert found(merges=False) == ["s3", "second", "s1"]
    assert found(author="<o@e>") == ["second"]
    assert found(since=datetime.fromtimestamp(EPOCH + 2000, UTC)) == [
        "Merge branch 'side'",
        "s3",
        "second",
    ]


def test_no_walk_still_filters_the_commits_given_by_paths(
    history: Git, git_version: tuple[int, int, int]
) -> None:
    if git_version[:2] == (2, 55):
        # git's regression: dd4bc01c0a ("revision: use priority queue for non-limited
        # streaming walks", in 2.55.0) made --no-walk skip the pathspec, listing each commit
        # given; 32c4ed70e28 ("revision: fix --no-walk path filtering regression") fixed it
        # in 2.56.0.
        pytest.skip("git 2.55 applies no pathspec with --no-walk (fixed in 2.56.0)")
    tips = ["main", Ancestor("main", 1), "side", Ancestor("side", 1)]
    given = Revisions(tips, no_walk=True, paths=["src"])

    assert subjects(rev_list(history, given)) == ["s3", "s1"]


# Without a walk, an exclude or a range would only drop the commits it names, not their
# history: git would quietly list a range's tip alone.
@pytest.mark.parametrize("walk", [{"exclude": "first"}, {"exclude": "copy", "cherry_pick": True}])
def test_no_walk_refuses_an_exclude(walk: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="no_walk"):
        Revisions("side", no_walk=True, **walk)


def test_no_walk_refuses_a_symmetric_difference() -> None:
    difference = SymmetricDifference("copy", "side")
    with pytest.raises(ValueError, match="no_walk"):
        Revisions(["main", difference], no_walk=True)
    Revisions(difference)  # a walk takes it


@pytest.mark.parametrize(
    "walk",
    [
        {"include": AllParents("side"), "exclude": "copy"},
        {"include": "side", "exclude": AllParents("copy")},
        {"include": SymmetricDifference("side", "main"), "exclude": "copy"},
    ],
)
def test_cherry_pick_refuses_a_range(walk: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="not a range"):
        Revisions(**walk, cherry_pick=True)


def test_no_walk_follows_the_revisions_git_reads_from_stdin() -> None:
    # git turns --no-walk off when it reads an excluded revision after it: before --stdin, a
    # range the check misses would walk every include's history; after it, git cuts only
    # that range to its tip.
    options, _, _ = walk_arguments(Revisions("main", no_walk=True))

    assert options.index("--stdin") < options.index("--no-walk")


def make_moves(git: Git) -> None:
    """From make_repo's first commit: `topic`, made there by Test, then moved by Mover to a
    commit on it, `moved`; `quiet`, with no reflog; `-x`, a branch whose name starts with "-";
    and, with a reflog each, a remote-tracking ref, origin/main, and a tag, t."""
    moved = commit_tree(git, Peel("main", "tree"), ["main"], "moved\n")
    update_ref(git, [RefUpdate("refs/heads/topic", "main")], message="made: here")
    mover = Git(git.directory, config={"user.name": "Mover", "user.email": "m@e"})
    update_ref(mover, [RefUpdate("refs/heads/topic", moved)], message="déplacé: on")
    git.write_configs(ConfigSet("core.logAllRefUpdates", "false"))
    update_ref(git, [RefUpdate("refs/heads/quiet", "main")])
    git.write_configs(ConfigSet("core.logAllRefUpdates", "true"))  # as `git init` set it
    update_ref(git, [RefUpdate("refs/heads/-x", "main")], message="dash")
    update_ref(git, [RefUpdate("refs/remotes/origin/main", "main")], message="fetched")
    # git logs no tag's moves by default.
    git.write_configs(ConfigSet("core.logAllRefUpdates", "always"))
    update_ref(git, [RefUpdate("refs/tags/t", "main")], message="tagged")
    git.write_configs(ConfigSet("core.logAllRefUpdates", "true"))


@pytest.fixture
def moves(repo_from: RepoFrom) -> Git:
    return repo_from("moves", make_moves)


def test_reflogs_reads_many_refs_newest_first_with_one_process(
    moves: Git, git_calls: list[GitCall]
) -> None:
    found = reflog(moves.read_only(), "refs/heads/topic", "refs/heads/main", "refs/heads/quiet")

    assert [call[0] for call in git_calls] == ["log"]
    first, moved = rev(moves, "main"), rev(moves, "topic")
    assert found == {
        "refs/heads/topic": [
            ReflogEntry(0, moved, "Mover", "m@e", "déplacé: on"),
            ReflogEntry(1, first, "Test", "test@example.com", "made: here"),
        ],
        "refs/heads/main": [
            ReflogEntry(0, first, "Test", "test@example.com", "commit (initial): first")
        ],
        "refs/heads/quiet": [],  # a ref with no reflog
    }


def test_reflogs_gives_each_ref_once_as_given(moves: Git) -> None:
    refs = ["refs/heads/topic", "HEAD", "refs/heads/topic", "refs/heads/-x"]
    found = reflog(moves, *refs, "refs/remotes/origin/main", "refs/tags/t")

    assert {ref: [entry.message for entry in entries] for ref, entries in found.items()} == {
        "refs/heads/topic": ["déplacé: on", "made: here"],
        "HEAD": ["commit (initial): first"],
        "refs/heads/-x": ["dash"],
        "refs/remotes/origin/main": ["fetched"],
        "refs/tags/t": ["tagged"],
    }


def test_reflogs_prints_no_signature_whatever_the_config(moves: Git) -> None:
    tree = rev(moves, "main^{tree}")
    signature = "gpgsig -----BEGIN PGP SIGNATURE-----\n x\n -----END PGP SIGNATURE-----\n"
    content = f"tree {tree}\nauthor A <a@e> 1 +0000\ncommitter A <a@e> 1 +0000\n{signature}\ns\n"
    [signed] = hash_object(moves, [content.encode()], type="commit", write=True)
    update_ref(moves, [RefUpdate("refs/heads/signed", signed)], message="signed")
    moves.write_configs(
        ConfigSet("log.showSignature", "true"),
        # Which prints its usage, as gpg would its verdict, among the entries.
        ConfigSet("gpg.program", "git"),
    )

    found = reflog(moves, "refs/heads/signed")

    assert found == {
        "refs/heads/signed": [ReflogEntry(0, signed, "Test", "test@example.com", "signed")]
    }


def test_reflogs_of_no_refs_starts_no_git(git_calls: list[GitCall]) -> None:
    assert reflog(FakeGit()) == {}
    assert git_calls == []


def test_reflogs_of_an_unknown_ref_raises(moves: Git) -> None:
    with pytest.raises(UnknownRevisionError):
        reflog(moves, "HEAD", "refs/heads/nothing")


# What git would print another ref's name for, in its selectors (a short name of what it
# finds the reflog of elsewhere, e.g. origin/main's, or a tag's), so its entries couldn't be
# told apart; what git reads as a revision that's no ref (an id, `main~1`, `:/text`), of which
# it prints nothing, as of a ref with no reflog; a range; a reflog selector; and no name at all.
@pytest.mark.parametrize(
    "name",
    [
        "origin/main",
        "main",
        "@",
        "t",
        "1" * 40,
        "refs/heads/main~1",
        "refs/heads/main^0",
        "refs/heads/main:a",
        "refs/heads/a..refs/heads/b",  # a range
        "refs/heads/a...refs/heads/b",
        "refs/heads/main@{1}",
        "refs/heads/main@{u}",
        "",
        "refs/heads/ma\0in",
    ],
)
def test_reflogs_refuses_what_isnt_a_full_ref_name(name: str) -> None:
    with pytest.raises(ValueError, match="not a full ref name"):
        reflog(FakeGit(), "HEAD", name)


REFLOG = ["log", "--walk-reflogs"]


@pytest.mark.parametrize(
    "output",
    [
        b"HEAD@{0}\0" + b"1" * 40 + b"\0T\0t@e\0",  # a field short
        b"HEAD@{0}\0" + b"1" * 40 + b"\0T\0t@e\0m\0x\0",  # a field over
        b"HEAD\0" + b"1" * 40 + b"\0T\0t@e\0m\0",  # no index
        b"HEAD@{now}\0" + b"1" * 40 + b"\0T\0t@e\0m\0",  # not an index
        "HEAD@{\u0663}\0".encode() + b"1" * 40 + b"\0T\0t@e\0m\0",  # a digit, not ASCII
        b"HEAD@{0}\0" + b"1" * 40 + b"\0T\0t@e\0m\0x",  # an entry unended
        b"other@{0}\0" + b"1" * 40 + b"\0T\0t@e\0m\0",  # a ref not asked for
    ],
)
def test_reflogs_raises_for_output_git_doesnt_document(output: bytes) -> None:
    git = FakeGit()
    git.respond(REFLOG, output)

    with pytest.raises(GitError, match="log printed"):
        reflog(git, "HEAD")


def test_cherry_pick_is_gits_right_only_side_of_a_symmetric_difference(history: Git) -> None:
    # git-stack's `rev-list --reverse --topo-order --no-merges --cherry-pick --right-only
    # copy...side`, and the other side with the two swapped (--left-only).
    right = Revisions("side", exclude="copy", cherry_pick=True, merges=False)
    left = Revisions("copy", exclude="side", cherry_pick=True, merges=False)
    for walk, side in ((right, "--right-only"), (left, "--left-only")):
        args = ("--reverse", "--topo-order", "--no-merges", "--cherry-pick", side, "copy...side")
        expected = git_output(history.directory, "rev-list", *args).split()
        found = rev_list(history, walk, reverse=True, topo_order=True)
        assert [commit.id for commit in found] == expected


# A history of commits of main's tree, each by name: its parents, and when it's committed (so
# many seconds after EPOCH). Many share a date, where only the order git inserts them in tells
# git's order apart; two roots; merges of two and three parents; no date before a parent's.
_TANGLE: dict[str, tuple[tuple[str, ...], int]] = {
    "a0": ((), 10),
    "e1": (("a0",), 15),
    "a1": (("a0",), 20),
    "b1": (("a0",), 20),
    "c1": (("a1",), 25),
    "a2": (("a1",), 30),
    "b2": (("b1",), 30),
    "m1": (("a2", "b2"), 40),
    "m2": (("m1", "c1"), 40),
    "d1": (("b2",), 40),
    "x0": ((), 40),
    "x1": (("x0", "m2"), 45),
    "tip": (("x1", "d1", "c1"), 50),
    "f1": (("e1",), 50),
    "late": (("f1", "a2", "d1"), 50),
}


def make_tangle(git: Git) -> None:
    """_TANGLE's commits, each a branch of its name."""
    ids: dict[str, str] = {}
    for name, (parents, when) in _TANGLE.items():
        ids[name] = commit_tree(
            git,
            Peel("main", "tree"),
            [ids[parent] for parent in parents],
            f"{name}\n",
            author=_at(when),
            committer=_at(when),
        )
    update_ref(git, [RefUpdate(f"refs/heads/{name}", found) for name, found in ids.items()])


@pytest.fixture
def tangle(repo_from: RepoFrom) -> Git:
    return repo_from("tangle", make_tangle)


def _command(call: GitCall) -> str:
    """The git command a call ran, after any `-c <setting>`."""
    args = list(call)
    while args[0] == "-c":
        args = args[2:]
    return args[0]


def _oracle_walk(git: Git, walk: Revisions, *options: str) -> list[str]:
    """The ids `git rev-list` lists for `walk`, with `options` (its filters given as switches)."""
    switches = [
        switch
        for switch, on in (
            ("--first-parent", walk.first_parent),
            ("--merges", walk.merges is True),
            ("--no-merges", walk.merges is False),
        )
        if on
    ]
    revisions = [walk_arg(walk.include[0]), *(f"^{walk_arg(rev)}" for rev in walk.exclude)]
    return git_output(git.directory, "rev-list", *switches, *options, *revisions, "--").split()


def test_libgit2_walks_as_git_does_in_its_order(tangle: Git, git_calls: list[GitCall]) -> None:
    strict = Git(tangle.directory, backend=Backend.LIBGIT2)  # which would raise, not ask git
    excludes: list[list[Rev | AllParents]] = [
        [], ["b2"], ["c1"], ["a2", "d1"], ["x0"], [AllParents("m2")], ["e1"], ["tip"]
    ]  # fmt: skip
    for include in ("tip", "late", "m2"):
        for exclude in excludes:
            for first_parent in (False, True):
                walk = Revisions(include, exclude, first_parent=first_parent)
                assert walk_in_process(strict, walk) == _oracle_walk(tangle, walk), walk
    for merges in (True, False):
        walk = Revisions("tip", "e1", merges=merges)
        assert walk_in_process(strict, walk) == _oracle_walk(tangle, walk), walk
    walk = Revisions("late", ["b1", Ancestor("tip", 1)], first_parent=True, merges=False)
    for max_count in (0, 1, 3):
        for reverse in (False, True):
            found = walk_in_process(strict, walk, max_count=max_count, reverse=reverse)
            options = [f"--max-count={max_count}", *(["--reverse"] if reverse else [])]
            assert found == _oracle_walk(tangle, walk, *options), (max_count, reverse)
    assert not git_calls


def test_a_count_libgit2_walks_is_in_process(tangle: Git, git_calls: list[GitCall]) -> None:
    walks = [Revisions("tip", "b2"), Revisions("late", merges=True), Revisions("tip", "tip")]
    by_git = Git(tangle.directory, backend=Backend.GIT)
    expected = [rev_list(by_git, walk, count=True, max_count=4) for walk in walks]
    assert expected == [4, 1, 0]
    assert [call[0] for call in git_calls] == ["rev-list"] * len(walks)
    git_calls.clear()

    assert [rev_list(tangle, walk, count=True, max_count=4) for walk in walks] == expected
    assert not git_calls


def test_a_walk_diff_tree_lists_is_libgit2s(tangle: Git, git_calls: list[GitCall]) -> None:
    walk = Revisions("tip", ["b2", "x0"])
    expected = list(diff_tree(Git(tangle.directory, backend=Backend.GIT), walk, reverse=True))
    git_calls.clear()

    assert list(diff_tree(tangle, walk, reverse=True)) == expected
    assert [_command(call) for call in git_calls] == ["diff-tree"]


@pytest.mark.parametrize(
    "walk",
    [
        Revisions(["tip", "late"], "b2"),  # git sorts the includes by date first
        Revisions(AllParents("tip")),
        Revisions(SymmetricDifference("tip", "late")),
        Revisions("tip", "late", cherry_pick=True),
        Revisions("tip", since=datetime.fromtimestamp(EPOCH + 30, UTC)),
        Revisions("tip", author="Test"),
        Revisions("tip", paths=[""]),
        Revisions(["tip", "late"], no_walk=True),
    ],
)
def test_a_walk_libgit2_has_no_path_for_is_gits_whatever_the_backend(
    tangle: Git, git_calls: list[GitCall], walk: Revisions
) -> None:
    strict = Git(tangle.directory, backend=Backend.LIBGIT2)
    by_git = Git(tangle.directory, backend=Backend.GIT)
    assert rev_list(strict, walk, count=True) == rev_list(by_git, walk, count=True)
    assert [_command(call) for call in git_calls] == ["rev-list"] * 2


def test_a_walk_of_one_commit_given_without_its_history_is_gits(
    tangle: Git, git_calls: list[GitCall]
) -> None:
    # One include, which libgit2 would walk the history of: no_walk is git's alone.
    strict = Git(tangle.directory, backend=Backend.LIBGIT2)
    walk = Revisions("tip", no_walk=True)
    assert rev_list(strict, walk, count=True) == 1
    assert list(diff_tree(strict, walk)) == [rev(tangle, "tip")]
    assert [_command(call) for call in git_calls] == ["rev-list", "rev-list", "diff-tree"]


def test_a_walk_in_topological_order_is_gits_whatever_the_backend(
    tangle: Git, git_calls: list[GitCall]
) -> None:
    strict = Git(tangle.directory, backend=Backend.LIBGIT2)
    by_git = Git(tangle.directory, backend=Backend.GIT)
    walk = Revisions("tip", "b2")
    found = list(diff_tree(strict, walk, reverse=True, topo_order=True))
    assert found == list(diff_tree(by_git, walk, reverse=True, topo_order=True))
    assert [_command(call) for call in git_calls] == ["rev-list", "diff-tree"] * 2


def test_a_walk_libgit2_reads_otherwise_is_gits(tangle: Git, git_calls: list[GitCall]) -> None:
    strict = Git(tangle.directory, backend=Backend.LIBGIT2)
    by_git = Git(tangle.directory, backend=Backend.GIT)
    # A reflog's newest entry (@{0}), which libgit2 reads as the ref, not its log.
    walk = Revisions(Reflog("refs/heads/tip", 0), "b2")
    with pytest.raises(NeedsGitError):
        rev_list(strict, walk, count=True)
    assert not git_calls
    assert rev_list(tangle, walk, count=True) == rev_list(by_git, walk, count=True) == 9
    assert [call[0] for call in git_calls] == ["rev-list"] * 2
    git_calls.clear()
    with pytest.raises(UnknownRevisionError):  # git says what it names nothing
        rev_list(tangle, Revisions("tip", "nothing"), count=True)
    with pytest.raises(NeedsGitError):
        rev_list(strict, Revisions("tip", "nothing"), count=True)


def test_a_walk_through_replaced_commits_is_gits(tangle: Git, git_calls: list[GitCall]) -> None:
    replace(tangle, "c1", "b1")  # c1 now reads as b1, on a0 alone
    strict = Git(tangle.directory, backend=Backend.LIBGIT2)
    by_git = Git(tangle.directory, backend=Backend.GIT)
    with pytest.raises(NeedsGitError, match="replace refs"):
        rev_list(strict, Revisions("c1", "a1"), count=True)
    git_calls.clear()
    assert rev_list(tangle, Revisions("c1", "a1"), count=True) == 1  # b1, not a1's child
    assert rev_list(by_git, Revisions("c1", "a1"), count=True) == 1
    assert [call[0] for call in git_calls] == ["rev-list"] * 2


def test_a_walk_through_grafts_is_read_as_git_reads_it(
    tangle: Git, git_calls: list[GitCall]
) -> None:
    # m1 with a2 alone for a parent: b1 and b2 are no longer in m2's history.
    m1, a2 = rev(tangle, "m1"), rev(tangle, "a2")
    # Bytes, not text, which on Windows would end the line with CRLF, which libgit2 refuses.
    (Path(tangle.directory) / ".git" / "info" / "grafts").write_bytes(f"{m1} {a2}\n".encode())
    walk = Revisions("m2", "a0")
    expected = rev_list(Git(tangle.directory, backend=Backend.GIT), walk, count=True)
    assert expected == 5  # m2, m1, a2, c1 and a1: not b2 or b1
    git_calls.clear()
    strict = Git(tangle.directory, backend=Backend.LIBGIT2)
    assert walk_in_process(strict, walk) == _oracle_walk(tangle, walk)
    assert rev_list(strict, walk, count=True) == expected


def test_large_literal_filters_stay_in_one_walk(
    repo: Git, monkeypatch: pytest.MonkeyPatch, git_calls: list[GitCall]
) -> None:
    names = ["literal[abc]"]
    if sys.platform != "win32":
        names += ["line\nbreak", "end\r"]
    for name in [*names, "unselected"]:
        (Path(repo.directory) / name).write_text(name, encoding="utf-8")
        add(repo, [name])
        commit(repo, name, quiet=True)
    given = Revisions("HEAD", merges=False, paths=[*names, "missing"])
    specs = [
        CommitPatches(given),
        CommitPatches(given, full_diff=True),
        CommitPatches(given, full_diff=True),
    ]

    expected = (
        rev_list(repo, given),
        diff_tree(repo, given),
        patch_id(repo, specs),
        format_patch(repo, given),
    )

    def oversized(*_args: object) -> bool:
        return False

    monkeypatch.setattr("git_client.history.read_arguments_fit", oversized)
    git_calls.clear()

    assert (
        rev_list(repo, given),
        diff_tree(repo, given),
        patch_id(repo, specs),
        format_patch(repo, given),
    ) == expected
    walks = [
        call
        for call in git_calls
        if "--stdin" in call and any(name in call for name in ("rev-list", "log", "format-patch"))
    ]
    assert len(walks) == 5
    assert sum("log" in call and "--no-patch" in call for call in walks) == 1
    assert all(":(top,literal)literal[abc]" not in call for call in walks)
    if sys.platform != "win32":
        assert any(
            ":(top,literal)line\nbreak" in call and ":(top,literal)end\r" in call for call in walks
        )


@pytest.mark.parametrize("fails_again", [False, True])
def test_filtered_walk_retries_once_after_a_launch_size_error(
    history: Git, monkeypatch: pytest.MonkeyPatch, fails_again: bool
) -> None:
    given = Revisions("main", paths=["src/c"])
    expected = rev_list(history, given)
    commands: list[tuple[Arg, ...]] = []

    def read(git: ReadOnlyGit, *args: Arg, **options: Any) -> bytes:
        commands.append(args)
        if len(commands) == 1 or fails_again:
            raise ArgumentListTooLongError(args, None, "argument list too long")
        return read_output(git, *args, **options)

    monkeypatch.setattr("git_client.history.read_output", read)
    if fails_again:
        with pytest.raises(ArgumentListTooLongError):
            rev_list(history, given)
    else:
        assert rev_list(history, given) == expected
    assert len(commands) == 2
    assert commands[0][-1] == ":(top,literal)src/c"
    assert commands[1][-1] == "--"
