from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from git_client import (
    CatFile,
    ConfigSet,
    Git,
    GitError,
    Peel,
    Revisions,
    Signature,
    TreeEntry,
    UnknownRevisionError,
    WrongTypeError,
    commit_tree,
    encode,
    hash_object,
    ls_tree,
    mktree,
    rev_list,
    rev_parse,
)
from git_client.testing import FakeGit, GitCall

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
MISSING = "1" * 40


def blob(git: Git, content: bytes) -> str:
    [found] = hash_object(git, [content], write=True)
    return found


def test_write_trees_writes_every_tree_with_one_mktree(repo: Git, git_calls: list[GitCall]) -> None:
    x, y = blob(repo, b"x\n"), blob(repo, b"y\n")
    [inner] = mktree(repo, [[TreeEntry("100755", "blob", y, "tool")]])
    git_calls.clear()

    trees = [
        # Not in git's order, which mktree sorts them into; a name with a newline (-z).
        [TreeEntry("100644", "blob", x, "z\nnewline"), TreeEntry("040000", "tree", inner, "d")],
        [],
        [TreeEntry("120000", "blob", x, "link"), TreeEntry("160000", "commit", MISSING, "sub")],
    ]
    first, empty, last = mktree(repo, trees)

    assert [call[call.index("mktree") :] for call in git_calls] == [["mktree", "-z", "--batch"]]
    assert ls_tree(repo, first) == sorted(trees[0], key=lambda e: e.path)
    assert empty == EMPTY_TREE
    assert ls_tree(repo, last) == trees[2]
    assert ls_tree(repo, first, recursive=True)[0] == TreeEntry("100755", "blob", y, "d/tool")


def test_write_trees_of_nothing_starts_no_git(repo: Git, git_calls: list[GitCall]) -> None:
    assert mktree(repo, []) == []
    assert git_calls == []


def test_write_trees_writes_an_empty_tree_last(repo: Git) -> None:
    x = blob(repo, b"x\n")
    assert mktree(repo, [[TreeEntry("100644", "blob", x, "a")], []])[1] == EMPTY_TREE


@pytest.mark.parametrize(
    ("entry", "says"),
    [
        (TreeEntry("100644", "blob", "x", ""), "empty"),
        (TreeEntry("100644", "blob", "x", "a\0b"), "NUL"),
        (TreeEntry("100644 ", "blob", "x", "a"), "mode"),
        (TreeEntry("100644", "blob", "x\tb", "a"), "id"),
        (TreeEntry("10\x000644", "blob", "x", "a"), "mode"),
    ],
)
def test_write_trees_refuses_what_mktree_would_read_otherwise(
    repo: Git, git_calls: list[GitCall], entry: TreeEntry, says: str
) -> None:
    with pytest.raises(ValueError, match=says):
        mktree(repo, [[entry]])
    assert git_calls == []


def test_write_trees_raises_what_git_refuses(repo: Git) -> None:
    x = blob(repo, b"x\n")
    with pytest.raises(GitError, match="contains slash"):
        mktree(repo, [[TreeEntry("100644", "blob", x, "a/b")]])
    with pytest.raises(GitError, match="doesn't match mode type"):
        mktree(repo, [[TreeEntry("040000", "blob", x, "a")]])
    with pytest.raises(GitError, match="is unavailable"):
        mktree(
            repo,
            [[TreeEntry("100644", "blob", x, "ok")], [TreeEntry("100644", "blob", MISSING, "a")]],
        )


def test_write_trees_takes_missing_objects_when_asked(repo: Git) -> None:
    [tree] = mktree(repo, [[TreeEntry("100644", "blob", MISSING, "a")]], missing=True)
    assert ls_tree(repo, tree) == [TreeEntry("100644", "blob", MISSING, "a")]


@pytest.mark.parametrize("stdout", [b"", f"{EMPTY_TREE}\n{EMPTY_TREE}\n".encode(), b"not an id\n"])
def test_write_trees_raises_for_output_mktree_doesnt_document(stdout: bytes) -> None:
    git = FakeGit()
    git.respond(["mktree"], stdout)
    with pytest.raises(GitError, match="mktree printed"):
        mktree(git, [[TreeEntry("100644", "blob", MISSING, "a")]])


AUTHOR = Signature(
    "Ann Author",
    "ann@example.com",
    datetime(2021, 3, 4, 5, 6, 7, tzinfo=timezone(timedelta(hours=5, minutes=30))),
)
COMMITTER = Signature(
    "Cy Committer",
    "cy@example.com",
    datetime(2022, 1, 2, 3, 4, 5, tzinfo=timezone(-timedelta(hours=7))),
)


def headers(git: Git, commit: str) -> tuple[list[str], bytes]:
    """The commit's header lines and its message, as git stores them."""
    with CatFile(git) as cat_file:
        raw = cat_file.read(commit, "commit")[1]
    head, _, message = raw.partition(b"\n\n")
    return head.decode().split("\n"), message


def test_write_commit_writes_a_root_commit_with_identities_and_message_as_given(repo: Git) -> None:
    message = b"Subject\n\n  kept as it is, without a newline at its end  "
    commit = commit_tree(repo, EMPTY_TREE, [], message, author=AUTHOR, committer=COMMITTER)

    lines, stored = headers(repo, commit)
    assert lines == [
        f"tree {EMPTY_TREE}",
        "author Ann Author <ann@example.com> 1614814567 +0530",
        "committer Cy Committer <cy@example.com> 1641117845 -0700",
    ]
    assert stored == message


def test_write_commit_gives_parents_in_order(repo: Git) -> None:
    first = rev_parse(repo, "HEAD")[0]
    assert first is not None
    second = commit_tree(repo, EMPTY_TREE, [first], "second")
    merge = commit_tree(repo, Peel("HEAD", "tree"), [second, first], "merge\n")

    lines, stored = headers(repo, merge)
    assert lines[1:3] == [f"parent {second}", f"parent {first}"]
    assert stored == b"merge\n"


def test_write_commit_takes_identities_from_one_call_alone(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The user's environment names someone else and a date; an identity given replaces it
    # whole, for that call alone.
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Env Author")
    monkeypatch.setenv("GIT_AUTHOR_DATE", "@1000000000 +0000")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "env@example.com")
    given = commit_tree(repo, EMPTY_TREE, [], "m", author=AUTHOR)
    default = commit_tree(repo, EMPTY_TREE, [], "m")

    author, committer = headers(repo, given)[0][1:3]
    assert author == "author Ann Author <ann@example.com> 1614814567 +0530"
    assert committer.startswith("committer Test <env@example.com> ")  # git's, from the env
    assert headers(repo, default)[0][1] == "author Env Author <test@example.com> 1000000000 +0000"


def test_write_commit_encodes_a_str_message_as_utf8_whatever_the_config(repo: Git) -> None:
    # Which would otherwise label the UTF-8 bytes as Latin-1.
    repo.write_configs(ConfigSet("i18n.commitEncoding", "ISO-8859-1"))

    commit = commit_tree(repo, EMPTY_TREE, [], "café ✓\n")

    lines, stored = headers(repo, commit)
    assert stored == "café ✓\n".encode()
    assert not any(line.startswith("encoding") for line in lines)


def test_write_commit_labels_bytes_by_the_config(repo: Git) -> None:
    repo.write_configs(ConfigSet("i18n.commitEncoding", "ISO-8859-1"))

    commit = commit_tree(repo, EMPTY_TREE, [], b"caf\xe9\n")

    lines, stored = headers(repo, commit)
    assert stored == b"caf\xe9\n"
    assert "encoding ISO-8859-1" in lines
    assert rev_list(repo, Revisions(commit), max_count=1)[0].subject == "café"


def raw_commit(git: Git, date: str) -> str:
    """A commit whose author and committer have `date`, as git stores it, which git's own
    commands can't all write."""
    text = (
        f"tree {EMPTY_TREE}\n"
        f"author A <a@example.com> {date}\ncommitter C <c@example.com> {date}\n\nm\n"
    )
    [made] = hash_object(git, [encode(text)], type="commit", literally=True, write=True)
    return made


@pytest.mark.parametrize(
    ("stored", "written"),
    [
        ("253402300800 +0000", "253402300800 +0000"),  # the year 10000, past a datetime's
        ("99999999999999 +0100", "99999999999999 +0100"),
        ("1700000000 +0130", "1700000000 +0130"),
        ("1700000000 -0000", "1700000000 +0000"),  # git reads -0000 as +0000
    ],
)
def test_write_commit_keeps_a_read_commits_dates(repo: Git, stored: str, written: str) -> None:
    [old] = rev_list(repo, Revisions(raw_commit(repo, stored)), max_count=1)

    copy = commit_tree(repo, EMPTY_TREE, [], "m", author=old.author, committer=old.committer)

    assert headers(repo, copy)[0][1:3] == [
        f"author A <a@example.com> {written}",
        f"committer C <c@example.com> {written}",
    ]


@pytest.mark.parametrize("stored", ["garbage", "-5 +0000", "1700000000"])
def test_write_commit_refuses_a_read_date_git_doesnt_print(repo: Git, stored: str) -> None:
    # git prints no raw date for these, so there's none to write.
    [old] = rev_list(repo, Revisions(raw_commit(repo, stored)), max_count=1)
    assert old.author.raw_date is None
    with pytest.raises(ValueError, match="no date"):
        commit_tree(repo, EMPTY_TREE, [], "m", author=old.author)


def test_write_commit_takes_a_new_date_over_the_one_read(repo: Git) -> None:
    [old] = rev_list(repo, Revisions(raw_commit(repo, "1700000000 +0130")), max_count=1)
    author = replace(old.author, date=AUTHOR.date)

    copy = commit_tree(repo, EMPTY_TREE, [], "m", author=author)

    assert headers(repo, copy)[0][1] == "author A <a@example.com> 1614814567 +0530"
    # The same instant, in another zone.
    assert old.author.date is not None
    author = replace(old.author, date=old.author.date.astimezone(UTC))
    copy = commit_tree(repo, EMPTY_TREE, [], "m", author=author)
    assert headers(repo, copy)[0][1] == "author A <a@example.com> 1700000000 +0000"


@pytest.mark.parametrize(
    ("sign", "switch"), [(False, []), (True, ["-S"]), ("ABC123", ["-SABC123"])]
)
def test_write_commit_signs_when_asked(sign: bool | str, switch: list[str]) -> None:
    git = FakeGit()
    git.respond(["commit-tree"], f"{'2' * 40}\n")

    assert commit_tree(git, EMPTY_TREE, ["p"], b"m", sign=sign) == "2" * 40
    assert git.commands == [["commit-tree", EMPTY_TREE, "-p", "p", *switch, "-F", "-"]]


def test_write_commit_gives_git_a_str_message_as_utf8() -> None:
    git = FakeGit()
    git.respond(["-c", "i18n.commitEncoding=UTF-8", "commit-tree"], f"{'2' * 40}\n")
    assert commit_tree(git, EMPTY_TREE, [], "m") == "2" * 40


def test_write_commit_signs_with_git_signing_program(repo: Git, tmp_path: Path) -> None:
    # A fake gpg, in git's sh on every system: git reads its signature, and its status line.
    gpg = tmp_path / "fake-gpg"
    gpg.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" > "$0.args"\n'
        "cat > /dev/null\n"
        'printf "\\n[GNUPG:] SIG_CREATED D 1 8 00 0 F\\n" >&2\n'
        'printf "%s\\n" "-----BEGIN PGP SIGNATURE-----" fake "-----END PGP SIGNATURE-----"\n',
        encoding="utf-8",
    )
    gpg.chmod(0o755)
    repo.write_configs(ConfigSet("gpg.program", gpg.as_posix()))

    commit = commit_tree(repo, EMPTY_TREE, [], "signed\n", sign="KEY1")

    assert headers(repo, commit)[0][3:5] == ["gpgsig -----BEGIN PGP SIGNATURE-----", " fake"]
    assert Path(f"{gpg}.args").read_text(encoding="utf-8").endswith(" KEY1\n")


def test_write_commit_leaves_signing_to_the_caller_whatever_the_config(repo: Git) -> None:
    # commit-tree doesn't read commit.gpgSign; were it to, this gpg would fail the commit.
    repo.write_configs(
        ConfigSet("commit.gpgSign", "true"),
        ConfigSet("gpg.program", "no-such-gpg"),
    )
    commit = commit_tree(repo, EMPTY_TREE, [], "m")
    assert not any(line.startswith("gpgsig") for line in headers(repo, commit)[0])


def test_write_commit_refuses_what_git_would_read_otherwise(
    repo: Git, git_calls: list[GitCall]
) -> None:
    naive = Signature("A", "a@example.com", datetime(2021, 1, 1))
    seconds = Signature(
        "A", "a@example.com", datetime(2021, 1, 1, tzinfo=timezone(timedelta(seconds=30)))
    )
    with pytest.raises(ValueError, match="isn't a name"):
        commit_tree(repo, "-tree", [], "m")
    with pytest.raises(ValueError, match="isn't a name"):
        commit_tree(repo, EMPTY_TREE, ["HEAD~1"], "m")
    with pytest.raises(ValueError, match="time zone"):
        commit_tree(repo, EMPTY_TREE, [], "m", author=naive)
    with pytest.raises(ValueError, match="whole minutes"):
        commit_tree(repo, EMPTY_TREE, [], "m", committer=seconds)
    with pytest.raises(ValueError, match="key"):
        commit_tree(repo, EMPTY_TREE, [], "m", sign="")
    with pytest.raises(ValueError, match="no date"):
        commit_tree(repo, EMPTY_TREE, [], "m", author=Signature("A", "a@example.com", None))
    assert git_calls == []


def test_write_commit_raises_what_git_refuses(repo: Git) -> None:
    with pytest.raises(UnknownRevisionError):
        commit_tree(repo, "no-such-tree", [], "m")
    with pytest.raises(UnknownRevisionError):
        commit_tree(repo, EMPTY_TREE, ["no-such-parent"], "m")
    with pytest.raises(GitError, match="empty ident name"):
        commit_tree(repo, EMPTY_TREE, [], "m", author=replace(AUTHOR, name=""))
    with pytest.raises(GitError, match="invalid date format"):  # git takes none before 1970
        commit_tree(
            repo,
            EMPTY_TREE,
            [],
            "m",
            author=replace(AUTHOR, date=datetime(1969, 12, 31, tzinfo=UTC)),
        )
    with pytest.raises(GitError, match="NUL byte"):
        commit_tree(repo, EMPTY_TREE, [], b"a\0b")
    with pytest.raises(WrongTypeError) as raised:
        commit_tree(repo, "HEAD", [], "m")  # a commit for the tree
    assert raised.value.expected == "tree"
    with pytest.raises(WrongTypeError) as raised:
        commit_tree(repo, EMPTY_TREE, [EMPTY_TREE], "m")  # a tree for a parent
    assert raised.value.expected == "commit"


@pytest.mark.parametrize(
    "stdout", [b"", b"not an id\n", f"{EMPTY_TREE}x".encode(), f"{EMPTY_TREE}\nmore\n".encode()]
)
def test_write_commit_raises_for_output_git_doesnt_document(stdout: bytes) -> None:
    git = FakeGit()
    git.respond(["commit-tree"], stdout)
    with pytest.raises(GitError, match="commit-tree printed"):
        commit_tree(git, EMPTY_TREE, [], b"m")


def test_write_commit_refuses_a_nul_in_an_identity(repo: Git) -> None:
    # Python refuses it in a variable, which would end there.
    with pytest.raises(ValueError, match="null"):
        commit_tree(repo, EMPTY_TREE, [], "m", author=replace(AUTHOR, name="A\0B"))


# hash_object


def test_hash_object_hashes_many_in_one_process_writing_only_on_request(
    repo: Git, git_calls: list[GitCall]
) -> None:
    ids = hash_object(repo, [b"one\n", b"two\n"])

    assert len(git_calls) == 1
    assert ids == hash_object(repo, [b"one\n", b"two\n"], write=True)  # the same ids
    with CatFile(repo) as cat_file:
        assert [cat_file.read(found, "blob")[1] for found in ids] == [b"one\n", b"two\n"]


def test_hash_object_of_no_contents_starts_no_process(repo: Git, git_calls: list[GitCall]) -> None:
    assert hash_object(repo, []) == []
    assert git_calls == []


def test_hash_object_of_another_type(repo: Git) -> None:
    [tree] = rev_parse(repo, Peel("HEAD", "tree"))
    assert tree is not None
    content = f"tree {tree}\nauthor A <a@e> 0 +0000\ncommitter C <c@e> 0 +0000\n\nx\n".encode()

    [made] = hash_object(repo, [content], type="commit", write=True)

    with CatFile(repo) as cat_file:
        assert cat_file.read(made) == ("commit", content)


def test_hash_object_literally_writes_what_git_would_refuse(repo: Git) -> None:
    with pytest.raises(GitError):
        hash_object(repo, [b"not a commit"], type="commit", write=True)

    [made] = hash_object(repo, [b"not a commit"], type="commit", literally=True, write=True)

    with CatFile(repo) as cat_file:
        info = cat_file.info(made)
    assert info is not None and info.type == "commit"


def test_hash_object_at_a_path_goes_through_its_filters(repo: Git) -> None:
    (Path(repo.directory) / ".gitattributes").write_bytes(b"*.txt text eol=lf\n")

    [as_is] = hash_object(repo, [b"a\r\n"])
    [at_path] = hash_object(repo, [b"a\r\n"], path="x.txt")

    assert as_is != at_path
    assert at_path == hash_object(repo, [b"a\n"])[0]  # the line ending converted


def test_hash_object_at_a_path_from_the_top(repo: Git) -> None:
    (Path(repo.directory) / ".gitattributes").write_bytes(b"sub/*.txt text eol=lf\n")
    (Path(repo.directory) / "sub").mkdir()
    inside = Git(Path(repo.directory) / "sub")

    [from_top] = hash_object(inside, [b"a\r\n"], path="sub/x.txt", paths_from_top=True)
    [from_here] = hash_object(inside, [b"a\r\n"], path="sub/x.txt")  # sub/sub/x.txt

    assert from_top == hash_object(repo, [b"a\n"])[0]
    assert from_here == hash_object(repo, [b"a\r\n"])[0]


def test_hash_object_refuses_literally_with_a_path(repo: Git) -> None:
    with pytest.raises(ValueError, match="literally or a path"):
        hash_object(repo, [b"x"], literally=True, path="x.txt")
    with pytest.raises(ValueError, match="only with a path"):
        hash_object(repo, [b"x"], paths_from_top=True)
