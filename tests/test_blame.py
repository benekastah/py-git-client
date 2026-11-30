from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import rev

from git_client import (
    Ancestor,
    BlameLine,
    BlameRequest,
    ConfigSet,
    Git,
    GitError,
    Parent,
    TreeEntry,
    UnknownRevisionError,
    blame,
    commit_tree,
    decode,
    hash_object,
    mktree,
    tag,
)
from git_client.client import CLIENT_TIMEOUT, Timeout
from git_client.testing import FakeGit, GitCall

# The repo_from fixture's type (see conftest.py).
RepoFrom = Callable[[str, Callable[[Git], None]], Git]

RENAMED = "r\té"  # which git quotes, as "r\t\303\251"


def make_history(git: Git) -> None:
    """Commits made of trees git builds: `c1`, a root commit, with `f` ("a", "b", "c") and a
    binary file, `bin`; `c2`, which changes `f`'s "b" to "B" and adds "d"; and `c3`, which
    renames `f` to RENAMED, adding "e" with no newline after it."""
    blobs = hash_object(
        git, [b"a\nb\nc\n", b"x\0y\nz\n", b"a\nB\nc\nd\n", b"a\nB\nc\nd\ne"], write=True
    )
    f1, binary, f2, f3 = (blob.encode() for blob in blobs)

    def commit(name: str, *entries: tuple[bytes, bytes], parent: str = "") -> None:
        [tree] = mktree(
            git,
            [[TreeEntry("100644", "blob", id.decode(), decode(path)) for path, id in entries]],
        )
        tag(git, name, commit_tree(git, tree, [parent] if parent else [], f"{name}\n"))

    commit("c1", (b"f", f1), (b"bin", binary))
    commit("c2", (b"f", f2), (b"bin", binary), parent="c1")
    commit("c3", (RENAMED.encode(), f3), (b"bin", binary), parent="c2")


@pytest.fixture
def history(repo_from: RepoFrom) -> Git:
    return repo_from("blame", make_history)


def ids(git: Git) -> tuple[str, str, str]:
    c1, c2, c3 = (rev(git, name) for name in ("c1", "c2", "c3"))
    return c1, c2, c3


def test_blame_gives_each_lines_commit(history: Git, git_calls: list[GitCall]) -> None:
    [lines] = blame(history.read_only(), [BlameRequest(RENAMED, "c3")])
    assert [call[0] for call in git_calls] == ["rev-parse", "blame"]  # cdup(), then blame

    c1, c2, c3 = ids(history)
    assert lines == [
        BlameLine(1, c1, 1, "f", b"a"),
        BlameLine(2, c2, 2, "f", b"B", previous_commit=c1, previous_path="f"),
        BlameLine(3, c1, 3, "f", b"c"),  # c1 again: git doesn't repeat its details
        BlameLine(4, c2, 4, "f", b"d", previous_commit=c1, previous_path="f"),
        # The file's last line, with no newline: git ends it with one, which it leaves out.
        BlameLine(5, c3, 5, RENAMED, b"e", previous_commit=c2, previous_path="f"),
    ]


def test_blame_answers_each_request_in_order(history: Git, git_calls: list[GitCall]) -> None:
    c1, c2, c3 = ids(history)
    git_calls.clear()

    since, binary, backwards = blame(
        history,
        [
            BlameRequest(RENAMED, "c3", start="c1"),
            BlameRequest("bin", "c3"),
            BlameRequest("f", "c3", start="c1", reverse=True),
        ],
    )

    # Lines older than start are c1's, which git says is a boundary.
    assert [(line.commit, line.boundary) for line in since][:3] == [
        (c1, True), (c2, False), (c1, True),
    ]  # fmt: skip
    assert [line.content for line in binary] == [b"x\0y", b"z"]
    assert binary[0].boundary is False  # a root commit, with no start, isn't, as with --root
    # With reverse, the last commit with each of start's lines, following the rename.
    assert [(line.commit, line.content, line.path) for line in backwards] == [
        (c3, b"a", RENAMED), (c1, b"b", "f"), (c3, b"c", RENAMED),
    ]  # fmt: skip
    assert [call[0] for call in git_calls] == ["rev-parse", "blame", "blame", "blame"]


def test_blame_ignores_only_the_revisions_asked_for(history: Git, tmp_path: Path) -> None:
    c1, c2, _ = ids(history)
    ignored = tmp_path / "ignored"
    ignored.write_text(c2 + "\n", encoding="utf-8")
    history.write_configs(ConfigSet("blame.ignoreRevsFile", str(ignored)))

    [lines] = blame(history, [BlameRequest("f", "c2")])
    [past] = blame(history, [BlameRequest("f", "c2", ignore_revs_file=ignored)])

    assert lines[1].commit == c2  # not the config's file's
    assert (past[1].commit, past[1].content) == (c1, b"B")  # its change, passed over


def test_blame_takes_a_path_from_the_top(history: Git) -> None:
    below = Path(history.directory, "below")
    below.mkdir()

    [lines] = blame(Git(below), [BlameRequest("bin", "c1")])

    assert len(lines) == 2


def test_blame_raises_for_what_git_cant_blame(history: Git) -> None:
    with pytest.raises(UnknownRevisionError):
        blame(history, [BlameRequest("f", "nope")])
    with pytest.raises(GitError, match="no such path"):
        blame(history, [BlameRequest("nope", "c1")])


def test_blame_takes_revision_objects(history: Git) -> None:
    c1, c2, _ = ids(history)

    [lines] = blame(history, [BlameRequest("f", Ancestor("c3", 1), start=Parent("c2"))])

    assert [(line.commit, line.boundary) for line in lines] == [
        (c1, True), (c2, False), (c1, True), (c2, False),
    ]  # fmt: skip


@pytest.mark.parametrize(
    "request_",
    [
        BlameRequest("", "c1"),
        BlameRequest("f\0x", "c1"),  # a path on git's command line, which holds no NUL
        BlameRequest("f", ""),
        BlameRequest("f", "-c1"),
        BlameRequest("f", "c1", start=""),
        BlameRequest("f", "c1", start="-c1"),
        BlameRequest("f", "c1", reverse=True),  # with no start, which reverse needs
        # Ranges and syntax, which git would read as another, not one commit.
        BlameRequest("f", "c2~1"),
        BlameRequest("f", "^c1"),
        BlameRequest("f", "c1..c2"),
        BlameRequest("f", "c2", start="c1...c2"),
        BlameRequest("f", "c2", start="^c1"),
    ],
)
def test_blame_refuses_what_git_would_read_as_another(request_: BlameRequest) -> None:
    with pytest.raises(ValueError):
        blame(FakeGit(), [request_])


class TopFakeGit(FakeGit):
    """A FakeGit at the top of a worktree, for blame's cdup()."""

    def cdup(self, *, timeout: Timeout = CLIENT_TIMEOUT) -> str:
        return ""


ID = "1" * 40
DETAILS = b"author a\nsummary s\nfilename f\n"


@pytest.mark.parametrize(
    "output",
    [
        b"\ta\n",  # no header
        ID.encode() + b" 1 1 1\n" + DETAILS,  # no line
        ID.encode() + b" 1 1 1\n" + DETAILS + b"\ta",  # not ended
        ID.encode() + b" 1 2 1\n" + DETAILS + b"\ta\n",  # not the first line
        ID.encode() + b" 1 1 1\nauthor a\n\ta\n",  # no filename
        ID.encode() + b" 1 1\n" + DETAILS + b"\ta\n",  # no count
        ID.encode() + b" 1 1 2\n" + DETAILS + b"\ta\n" + ID.encode() + b" 2 2 1\n\tb\n",  # a count
        ID.encode() + b" 1 1 2\n" + DETAILS + b"\ta\n",  # fewer lines than its count
        ID.encode() + b" 1 1 0\n" + DETAILS + b"\ta\n" + ID.encode() + b" 2 2 1\n\tb\n",  # none
        ID.encode() + b' 1 1 1\nfilename "f\\q"\n\ta\n',  # an escape git doesn't make
        ID.encode() + b' 1 1 1\nfilename "f"g"\n\ta\n',  # a quote in a quoted path
        ID.encode() + b' 1 1 1\nfilename "f\n\ta\n',  # with no end
        ID.encode() + b' 1 1 1\nfilename "\n\ta\n',  # a quote alone
        ID.encode() + b" 1 1 1\nprevious " + ID.encode() + b"\n" + DETAILS + b"\ta\n",  # no path
        ID.encode() + b" 1 1 1\nprevious x f\n" + DETAILS + b"\ta\n",  # no commit
    ],
)
def test_blame_raises_for_output_git_doesnt_document(output: bytes) -> None:
    git = TopFakeGit()
    git.respond(["blame"], output)

    with pytest.raises(GitError, match="blame printed"):
        blame(git, [BlameRequest("f", "c1")])


def test_blame_reads_each_path_of_a_commit_with_lines_from_more_than_one() -> None:
    git = TopFakeGit()
    # git names a commit's path again for each group when it has lines from two paths.
    output = (
        ID.encode() + b" 1 1 1\n" + DETAILS + b"\ta\n"
        + ID.encode() + b" 5 2 2\nprevious " + ID.encode() + b" h\nfilename g\n\tb\n"
        + ID.encode() + b" 6 3\n\tc\n"
    )  # fmt: skip
    git.respond(["blame"], output)

    [lines] = blame(git, [BlameRequest("f", "c1")])

    assert [(line.path, line.previous_path) for line in lines] == [
        ("f", None), ("g", "h"), ("g", "h"),
    ]  # fmt: skip


def test_blame_reads_git_quoting_and_skips_headers_it_doesnt_know() -> None:
    git = TopFakeGit()
    quoted = b'filename "\\a\\b\\t\\n\\v\\f\\r\\"\\\\\\303\\251"\n'
    git.respond(
        ["blame"],
        ID.encode() + b" 7 1 2\nnew-header x\n" + quoted + b"\ta\n" + ID.encode() + b" 9 2\n\tb\n",
    )

    [lines] = blame(git, [BlameRequest("f", "c1")])

    path = '\a\b\t\n\v\f\r"\\é'
    assert lines == [BlameLine(1, ID, 7, path, b"a"), BlameLine(2, ID, 9, path, b"b")]


def test_no_requests_take_no_process() -> None:
    assert blame(FakeGit(), []) == []  # which fails the test on any command
