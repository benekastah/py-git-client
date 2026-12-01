import sys
from collections.abc import Callable
from pathlib import Path
from typing import Literal

import pytest
from conftest import rev
from oracle import git_output

import git_client.diffs
from git_client import (
    Backend,
    ConfigSet,
    CurrentBranch,
    FilePatch,
    Git,
    GitError,
    LineChange,
    MergeBase,
    NeedsGitError,
    Parent,
    Patch,
    Peel,
    Push,
    ReadOnlyGit,
    Rev,
    Revisions,
    TreeChange,
    TreeEntry,
    TreePath,
    UnknownRevisionError,
    Upstream,
    WrongTypeError,
    commit_tree,
    decode,
    diff_tree,
    hash_object,
    ls_tree,
    merge_base,
    mktree,
    tag,
)
from git_client.diffs import PATCH_CONFIG
from git_client.testing import FakeGit, GitCall

# The repo_from fixture's type (see conftest.py).
RepoFrom = Callable[[str, Callable[[Git], None]], Git]

KEEP = b"".join(b"line %d\n" % i for i in range(10))
ZEROS = "0" * 40


def make_diffs(git: Git) -> None:
    """Commits made of trees git builds, so paths no filesystem takes can be in them: `p0`, a
    root commit, and `p1` on it, which changes `a` (3 lines added, 1 removed), renames `keep`
    to `kept` (changing a line), makes `run` executable, turns the files `link` and `gitl`
    into a symlink and a submodule, the file `fd` into a directory and the directory `df` into
    a file, and adds a binary file, `*`, a path with a newline, one that isn't UTF-8, `:x`,
    `dir/f` and a submodule, `sub` (its message "add dir"); `m`, a merge of p1 and p0 with
    p1's tree; and `ann`, an annotated tag of p1."""
    a0, a1, keep, kept, run, binary, other, link, gitl, fd, dx, target = hash_object(
        git,
        [b"a\n", b"x\ny\nz\n", KEEP, KEEP.replace(b"9", b"nine"), b"r\n",
         b"\0\1", b"o\n", b"l\n", b"g\n", b"fd\n", b"dx\n", b"target"],
        write=True,
    )  # fmt: skip

    def tree(*entries: tuple[str, str, bytes]) -> str:
        kinds: dict[str, Literal["tree", "commit"]] = {"040000": "tree", "160000": "commit"}
        [written] = mktree(
            git,
            [
                [
                    TreeEntry(mode, kinds.get(mode, "blob"), id, decode(path))
                    for mode, id, path in entries
                ]
            ],
        )
        return written

    def commit(tree: str, *parents: str, message: str = "x") -> str:
        return commit_tree(git, tree, parents, f"{message}\n")

    p0 = commit(
        tree(
            ("100644", a0, b"a"),
            ("100644", keep, b"keep"),
            ("100644", run, b"run"),
            ("100644", link, b"link"),
            ("100644", gitl, b"gitl"),
            ("100644", fd, b"fd"),
            ("040000", tree(("100644", dx, b"x")), b"df"),
        )
    )
    t1 = tree(
        ("100644", a1, b"a"),
        ("100644", kept, b"kept"),
        ("100755", run, b"run"),
        ("100644", binary, b"bin"),
        ("100644", other, b"*"),
        ("100644", other, b":x"),
        ("100644", other, b"new\nline"),
        ("100644", other, b"caf\xe9"),
        ("040000", tree(("100644", other, b"f")), b"dir"),
        ("160000", p0, b"sub"),
        ("120000", target, b"link"),
        ("160000", p0, b"gitl"),
        ("040000", tree(("100644", other, b"y")), b"fd"),
        ("100644", other, b"df"),
    )
    p1 = commit(t1, p0, message="add dir")
    m = commit(t1, p1, p0)
    for name, id in (("p0", p0), ("p1", p1), ("m", m)):
        tag(git, name, id)
    tag(git, "ann", p1, annotate="x")


@pytest.fixture
def diffs(repo_from: RepoFrom) -> Git:
    return repo_from("diffs", make_diffs)


def commands(calls: list[GitCall]) -> list[str]:
    """Each call's git command, after diff-tree's two `-c` options."""
    return [call[4] if call[0] == "-c" else call[0] for call in calls]


def statuses(changes: list[TreeChange]) -> list[tuple[str, str]]:
    return [(change.status, change.path) for change in changes]


P1_PATHS = [
    "*", ":x", "a", "bin", "caf\udce9", "df", "df/x", "dir/f", "fd", "fd/y", "gitl", "kept",
    "link", "new\nline", "run", "sub",
]  # fmt: skip


def test_diff_tree_raw_lists_what_a_commit_changes_in_gits_order(diffs: Git) -> None:
    [changes] = diff_tree(diffs.read_only(), ["p1"])

    assert [change.path for change in changes] == P1_PATHS
    by_path = {change.path: change for change in changes}
    a0, a1, run, link, target = (
        rev(diffs, name) for name in ("p0:a", "p1:a", "p0:run", "p0:link", "p1:link")
    )
    assert by_path["a"] == TreeChange("M", "a", "100644", "100644", a0, a1)
    assert by_path["run"] == TreeChange("M", "run", "100644", "100755", run, run)
    # A rename, found by default, as porcelain finds them.
    assert by_path["kept"].status == "R"
    assert (by_path["kept"].old_path, by_path["kept"].similarity) == ("keep", 86)
    assert (by_path["sub"].status, by_path["sub"].new_mode) == ("A", "160000")
    assert (by_path["sub"].old_mode, by_path["sub"].old_id) == ("000000", ZEROS)
    # A file that becomes a symlink or a submodule changes type; one that becomes a
    # directory, or a directory that becomes a file, is deleted, and its new form added.
    assert by_path["link"] == TreeChange("T", "link", "100644", "120000", link, target)
    assert (by_path["gitl"].status, by_path["gitl"].new_mode) == ("T", "160000")
    assert [by_path[p].status for p in ("df", "df/x", "fd", "fd/y")] == ["A", "D", "D", "A"]


def test_diff_tree_raw_finds_no_renames_if_asked(diffs: Git) -> None:
    [changes] = diff_tree(diffs, ["p1"], renames=False)

    assert ("D", "keep") in statuses(changes)
    assert ("A", "kept") in statuses(changes)
    assert all(change.old_path is None for change in changes)


def test_diff_tree_raw_answers_each_diff_in_order(diffs: Git, git_calls: list[GitCall]) -> None:
    root, backwards, same, merge = diff_tree(
        diffs, ["p0", ("p1", Peel("p0", "tree")), ("p1", "m"), "m"]
    )

    assert statuses(root) == [
        ("A", "a"), ("A", "df/x"), ("A", "fd"), ("A", "gitl"), ("A", "keep"), ("A", "link"),
        ("A", "run"),
    ]  # fmt: skip
    assert set(statuses(backwards)) >= {("R", "keep"), ("D", "sub"), ("T", "link")}
    [a] = [change for change in backwards if change.path == "a"]
    assert (a.old_id, a.new_id) == (rev(diffs, "p1:a"), rev(diffs, "p0:a"))
    assert same == []
    assert merge == []  # as git diffs a merge by default: not at all
    assert commands(git_calls[:1]) == ["diff-tree"]  # libgit2 resolves the names


def test_diff_tree_raw_takes_only_the_paths_asked_for(
    diffs: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_LITERAL_PATHSPECS", "1")  # which would take paths' marks as names
    [literal] = diff_tree(diffs, ["p1"], paths=["*", "dir", "new\nline"])
    [matched] = diff_tree(diffs, ["p1"], pathspecs=["k*"])

    assert statuses(literal) == [("A", "*"), ("A", "dir/f"), ("A", "new\nline")]
    assert statuses(matched) == [("R", "kept")]


def test_diff_tree_raw_can_ignore_submodules(diffs: Git) -> None:
    [changes] = diff_tree(diffs, ["p1"], ignore_submodules=True)

    assert "sub" not in [change.path for change in changes]
    assert "dir/f" in [change.path for change in changes]


def test_diff_tree_raw_takes_any_revision(diffs: Git) -> None:
    # A path's tree, a commit's parent, an annotated tag, a tree.
    [subtree, parent, tagged, tree] = diff_tree(
        diffs,
        [
            (TreePath("p0", "df"), TreePath("p1", "fd")),
            Parent("m"),
            "ann",
            (Peel("p1", "tree"), "ann"),
        ],
    )

    assert statuses(subtree) == [("D", "x"), ("A", "y")]
    [p1] = diff_tree(diffs, ["p1"])
    assert parent == p1
    assert tagged == p1
    assert tree == []


def test_diff_tree_raw_diffs_from_merge_bases_libgit2_answers_in_process(
    diffs: Git, git_calls: list[GitCall]
) -> None:
    # p0 is p1's parent: from p0 to p1, and from p0 to p0.
    forward, backward = diff_tree(diffs, [MergeBase("p0", "p1"), MergeBase("p1", "p0")])

    # libgit2 answers the merge bases (one is the other's ancestor) and the names.
    assert commands(git_calls) == ["diff-tree"]
    assert forward == diff_tree(diffs, [("p0", "p1")])[0]
    assert backward == []


def test_diff_tree_raw_diffs_from_merge_bases_git_answers_with_one_process_for_all(
    diffs: Git, git_calls: list[GitCall]
) -> None:
    by_git = Git(diffs.directory, backend=Backend.GIT)

    found = diff_tree(by_git, [MergeBase("p0", "p1"), MergeBase("p1", "p0")])

    assert commands(git_calls) == ["rev-parse", "cat-file", "diff-tree"]
    assert found == diff_tree(diffs, [("p0", "p1"), ("p0", "p0")])


def test_diff_tree_raw_diffs_from_the_merge_base_git_merge_base_picks(diffs: Git) -> None:
    # A criss-cross: x and y each merge b1 and b2, whose trees differ, so they have two merge
    # bases, and the diff to y (b1's tree) shows which one it starts from.
    t0, t1 = rev(diffs, "p0^{tree}"), rev(diffs, "p1^{tree}")
    root = commit_tree(diffs, t0, [], "root\n")
    b1 = commit_tree(diffs, t0, [root], "b1\n")
    b2 = commit_tree(diffs, t1, [root], "b2\n")
    x = commit_tree(diffs, t0, [b1, b2], "x\n")
    y = commit_tree(diffs, t0, [b2, b1], "y\n")
    assert sorted(merge_base(diffs, x, y, all=True)) == sorted([b1, b2])
    [x_y] = merge_base(diffs, x, y)
    [y_x] = merge_base(diffs, y, x)

    found = diff_tree(diffs, [MergeBase("p0", "p1"), MergeBase(x, y), MergeBase(y, x)])

    assert found == diff_tree(diffs, [("p0", "p1"), (x_y, y), (y_x, x)])


# libgit2 says there's none in-process; git, in the one rev-parse, before any other process.
@pytest.mark.parametrize(("backend", "ran"), [(Backend.SMART, []), (Backend.GIT, ["rev-parse"])])
def test_diff_tree_raw_raises_for_a_merge_base_of_no_common_history(
    diffs: Git, git_calls: list[GitCall], backend: Backend, ran: list[str]
) -> None:
    unrelated = commit_tree(diffs, rev(diffs, "p0^{tree}"), [], "unrelated\n")
    git_calls.clear()

    with pytest.raises(GitError, match="no merge base"):
        diff_tree(
            Git(diffs.directory, backend=backend),
            [MergeBase("p0", "p1"), MergeBase("p1", unrelated), "p1"],
        )
    assert commands(git_calls) == ran


def test_diff_tree_raw_raises_for_a_name_that_names_nothing(diffs: Git) -> None:
    with pytest.raises(UnknownRevisionError, match="nope"):
        diff_tree(diffs, ["p0", ("p0", "nope")])
    with pytest.raises(UnknownRevisionError, match="nope"):
        # Not the tree's error, which comes after.
        diff_tree(diffs, ["nope", Peel("p0", "tree")])
    with pytest.raises(UnknownRevisionError, match="no upstream"):
        diff_tree(diffs, [Upstream(CurrentBranch())])  # which cat-file exits on
    with pytest.raises(WrongTypeError, match="p0:a"):
        diff_tree(diffs, [("p0", TreePath("p0", "a"))])  # a blob, where a tree is diffed
    with pytest.raises(WrongTypeError):
        diff_tree(diffs, [Peel("p0", "tree")])  # a tree, where a commit is diffed
    with pytest.raises(UnknownRevisionError, match="nope"):
        diff_tree(diffs, [MergeBase("p0", "nope")])
    with pytest.raises(UnknownRevisionError, match="nope2"):
        # A MergeBase's names are resolved first, all at once, before the other diffs'.
        diff_tree(diffs, ["nope1", MergeBase("p0", "nope2")])
    with pytest.raises(WrongTypeError):
        diff_tree(diffs, [MergeBase(Peel("p0", "tree"), "p1")])  # a merge base of commits


@pytest.mark.parametrize("name", ["", "p0\np1", "p0\r", "p0\0", "p0~1", "p0..p1"])
def test_diff_tree_raw_refuses_a_str_that_isnt_a_name(name: str) -> None:
    with pytest.raises(ValueError, match="isn't a name"):
        diff_tree(FakeGit(), [("p0", name)])
    with pytest.raises(ValueError, match="isn't a name"):
        diff_tree(FakeGit(), [name])
    with pytest.raises(ValueError, match="isn't a name"):
        MergeBase("p0", name)


def test_diff_tree_refuses_a_path_or_pathspec_with_a_nul() -> None:
    # Both go on git's command line, which can hold no NUL; "" is the whole worktree.
    with pytest.raises(ValueError, match="NUL"):
        diff_tree(FakeGit(), ["p0"], paths=["src", "a\0b"])
    with pytest.raises(ValueError, match="NUL"):
        diff_tree(FakeGit(), ["p0"], pathspecs=["a\0b"])


@pytest.fixture
def fake_diff(monkeypatch: pytest.MonkeyPatch) -> Callable[[bytes], FakeGit]:
    """A FakeGit whose diff-tree prints the output given, every name naming ZEROS (in place
    of the CatFile, which a FakeGit can't start)."""

    def resolve(git: ReadOnlyGit, names: list[tuple[Rev, str]]) -> list[bytes]:
        return [ZEROS.encode()] * len(names)

    monkeypatch.setattr(git_client.diffs, "_resolve", resolve)

    def fake(output: bytes) -> FakeGit:
        git = FakeGit()
        git.respond(list(PATCH_CONFIG), output)
        return git

    return fake


HEADER = ZEROS.encode() + b"\0"


@pytest.mark.parametrize(
    "output",
    [
        b"",  # nothing for the commit, as git prints for one it can't read
        HEADER + b":100644 100644 0 1 Q\0p\0",  # a status git doesn't document
        HEADER + b":100644 100644 0 1\0p\0",  # too few fields
        HEADER + b":100644 100644 0 1 M\0",  # no path
        HEADER + b":100644 100644 0 1 M\0\0",  # an empty one
        HEADER + b":100644 100644 0 1 R90\0p\0",  # a rename with one path
        HEADER + b":100644 100644 0 1 R\0p\0q\0",  # a rename with no score
        HEADER + b":100644 100644 0 1 M90\0p\0",  # a score for what isn't a rename
        HEADER + b"stray",
    ],
)
def test_diff_tree_raw_raises_for_output_git_doesnt_document(
    fake_diff: Callable[[bytes], FakeGit], output: bytes
) -> None:
    with pytest.raises(GitError, match="diff-tree printed"):
        diff_tree(fake_diff(output), ["p0"])


def test_diff_tree_numstat_counts_each_files_lines(diffs: Git, git_calls: list[GitCall]) -> None:
    [changes] = diff_tree(diffs.read_only(), [("p0", "p1")], output="numstat")

    by_path = {change.path: change for change in changes}
    assert by_path["a"] == LineChange("a", 3, 1)
    assert by_path["kept"] == LineChange("kept", 1, 1, old_path="keep")
    assert by_path["bin"] == LineChange("bin", None, None)  # binary
    assert by_path["run"] == LineChange("run", 0, 0)
    assert by_path["new\nline"] == LineChange("new\nline", 1, 0)
    assert by_path["link"] == LineChange("link", 1, 1)  # a type change: one entry
    assert [change.path for change in changes].count("gitl") == 1
    assert commands(git_calls) == ["diff-tree"]  # libgit2 resolves the names


@pytest.mark.parametrize(
    "output",
    [
        b"",
        HEADER + b"1\tx\tp\0",  # a count that isn't one
        HEADER + b"1\t2\t\0p\0",  # a rename with one path
    ],
)
def test_diff_tree_numstat_raises_for_output_git_doesnt_document(
    fake_diff: Callable[[bytes], FakeGit], output: bytes
) -> None:
    with pytest.raises(GitError, match="diff-tree printed"):
        diff_tree(fake_diff(output), ["p0"], output="numstat")


def test_diff_tree_patch_gives_each_files_patch_with_its_change_and_counts(
    diffs: Git, git_calls: list[GitCall]
) -> None:
    [found] = diff_tree(diffs.read_only(), [("p0", "p1")], output=Patch())
    assert commands(git_calls) == ["diff-tree"]  # libgit2 resolves the names

    [changes] = diff_tree(diffs, [("p0", "p1")])
    [counts] = diff_tree(diffs, [("p0", "p1")], output="numstat")
    assert [file.change for file in found] == changes
    assert [(file.added, file.removed) for file in found] == [(c.added, c.removed) for c in counts]
    by_path = {file.change.path: file.patch for file in found}
    a0, a1 = rev(diffs, "p0:a"), rev(diffs, "p1:a")
    assert by_path["a"] == (
        f"diff --git a/a b/a\nindex {a0}..{a1} 100644\n--- a/a\n+++ b/a\n".encode()
        + b"@@ -1 +1,3 @@\n-a\n+x\n+y\n+z\n"
    )  # the full index, with no config's prefixes or context
    assert by_path["kept"].startswith(b"diff --git a/keep b/kept\nsimilarity index 86%\n")
    assert b"@@ -7,4 +7,4 @@ line 5\n line 6\n" in by_path["kept"]
    assert by_path["bin"].endswith(b"\nBinary files /dev/null and b/bin differ\n")
    # A type change: the deletion, then the addition, as git prints it.
    assert by_path["link"].count(b"diff --git a/link b/link\n") == 2
    assert b'\n+++ "b/caf\\351"\n' in by_path["caf\udce9"]  # git's quoting, as it prints it


def test_diff_tree_patch_answers_each_diff_in_order(diffs: Git) -> None:
    first, same, root, merge, last = diff_tree(
        diffs, [("p0", "p1"), ("p1", "m"), "p0", "m", ("p1", "p0")], output=Patch()
    )

    assert [file.change.path for file in first] == P1_PATHS
    assert same == []
    a0 = rev(diffs, "p0:a")
    assert root[0] == FilePatch(
        TreeChange("A", "a", "000000", "100644", ZEROS, a0),
        1,
        0,
        f"diff --git a/a b/a\nnew file mode 100644\nindex {ZEROS}..{a0}\n".encode()
        + b"--- /dev/null\n+++ b/a\n@@ -0,0 +1 @@\n+a\n",
    )
    assert root[1].change.path == "df/x"
    assert merge == []
    assert last[0].patch.startswith(b"diff --git a/* b/*\ndeleted file mode 100644\n")
    assert last[-1].change.path == "sub"


def test_diff_tree_patch_are_the_same_whatever_the_config_says(diffs: Git) -> None:
    # A blank line of context, and one that would start a file's part if it started a line.
    old, new = hash_object(
        diffs, [b"a\n\nb\ndiff --git a/x b/x\n", b"a\n\nB\ndiff --git a/x b/x\n"], write=True
    )
    trees = mktree(diffs, [[TreeEntry("100644", "blob", blob, "café")] for blob in (old, new)])
    diffs.write_configs(
        # " " before a blank line: none
        ConfigSet("diff.suppressBlankEmpty", "true"),
        # "café" unquoted
        ConfigSet("core.quotePath", "false"),
    )

    [[found]] = diff_tree(diffs, [(trees[0], trees[1])], output=Patch())

    assert found.patch == (
        f'diff --git "a/caf\\303\\251" "b/caf\\303\\251"\nindex {old}..{new} 100644\n'.encode()
        + b'--- "a/caf\\303\\251"\n+++ "b/caf\\303\\251"\n'
        + b"@@ -1,4 +1,4 @@\n a\n \n-b\n+B\n diff --git a/x b/x\n"
    )


def test_diff_tree_patch_takes_its_switches(diffs: Git) -> None:
    [found] = diff_tree(diffs, [("p0", "p1")], output=Patch(context=0, binary=True))
    [unrenamed] = diff_tree(
        diffs, [("p0", "p1")], output=Patch(), renames=False, paths=["keep", "kept"]
    )

    by_path = {file.change.path: file.patch for file in found}
    assert b"@@ -10 +10 @@ line 8\n-line 9\n+line nine\n" in by_path["kept"]
    assert b"\nGIT binary patch\n" in by_path["bin"]
    assert [file.change.status for file in unrenamed] == ["D", "A"]


@pytest.mark.parametrize(
    "output",
    [
        b"",
        HEADER + b":100644 100644 0 1 M\0p\0",  # no counts
        HEADER + b":100644 100644 0 1 M\0p\0" + b"1\t1\tq\0\0diff --git a/p b/p\n",  # not p's
        HEADER + b":100644 100644 0 1 M\0p\0" + b"1\t1\tp\0diff --git a/p b/p\n",  # no NUL
        HEADER + b":100644 100644 0 1 M\0p\0" + b"1\t1\tp\0\0index 0..1\n",  # no diff line
        HEADER + b":100644 100644 0 1 M\0p\0" + b"1\t1\tp\0\0x\ndiff --git a/p b/p\n",
        HEADER + b":100644 100644 0 1 M\0p\0" + b"1\t1\tp\0\0diff --git a\ndiff --git b\n",
        HEADER + b":100644 120000 0 1 T\0p\0" + b"1\t1\tp\0\0diff --git a/p b/p\n",
    ],
)
def test_diff_tree_patch_raises_for_output_git_doesnt_document(
    fake_diff: Callable[[bytes], FakeGit], output: bytes
) -> None:
    with pytest.raises(GitError, match="diff-tree printed"):
        diff_tree(fake_diff(output), ["p0"], output=Patch())


def test_diff_tree_patch_raises_where_the_next_diff_doesnt_start(
    fake_diff: Callable[[bytes], FakeGit],
) -> None:
    one = b":100644 100644 0 1 M\0p\0" + b"1\t1\tp\0\0diff --git a/p b/p\n"
    git = fake_diff(HEADER + one + HEADER)
    assert len(diff_tree(git, ["p0", "p0"], output=Patch())) == 2
    with pytest.raises(GitError, match="diff-tree printed"):
        diff_tree(fake_diff(HEADER + one + b"x" + HEADER), ["p0", "p0"], output=Patch())


def test_no_diffs_take_no_process() -> None:
    assert diff_tree(FakeGit(), []) == []  # which fails the test on any command
    assert diff_tree(FakeGit(), [], renames=True, output="numstat") == []
    assert diff_tree(FakeGit(), [], output=Patch()) == []


def test_diff_tree_refuses_an_output_it_cant_read() -> None:
    with pytest.raises(ValueError, match="output"):
        diff_tree(FakeGit(), ["p1"], output="name-status")  # pyright: ignore[reportCallIssue, reportArgumentType]


def test_diff_tree_raw_refuses_one_diff_for_many() -> None:
    with pytest.raises(TypeError, match="not one"):
        diff_tree(FakeGit(), "p1")


def test_tree_entries_lists_a_trees_entries(diffs: Git, git_calls: list[GitCall]) -> None:
    entries = ls_tree(diffs.read_only(), "p1")
    assert not git_calls  # libgit2's

    top = [
        "*", ":x", "a", "bin", "caf\udce9", "df", "dir", "fd", "gitl", "kept", "link",
        "new\nline", "run", "sub",
    ]  # fmt: skip
    assert [entry.path for entry in entries] == top
    by_path = {entry.path: entry for entry in entries}
    assert by_path["a"] == TreeEntry("100644", "blob", rev(diffs, "p1:a"), "a")
    assert (by_path["run"].mode, by_path["run"].type) == ("100755", "blob")
    assert (by_path["dir"].mode, by_path["dir"].type) == ("040000", "tree")
    assert (by_path["sub"].mode, by_path["sub"].type) == ("160000", "commit")
    assert entries == ls_tree(Git(diffs.directory, backend=Backend.GIT), "p1")


def test_legacy_modes_are_listed_as_git_lists_them(repo: Git, git_calls: list[GitCall]) -> None:
    # Modes git once wrote (and fsck still takes), which git reads as 100644 and 100755.
    [blob] = hash_object(repo, [b"x\n"], write=True)
    raw = bytes.fromhex(blob)
    [inner] = hash_object(repo, [b"100664 f\0" + raw], type="tree", literally=True, write=True)
    [tree] = hash_object(
        repo,
        [b"100600 g\0" + raw + b"100777 h\0" + raw + b"40000 i\0" + bytes.fromhex(inner)],
        type="tree",
        literally=True,
        write=True,
    )
    by_git = Git(repo.directory, backend=Backend.GIT)
    expected = [ls_tree(by_git, tree), ls_tree(by_git, tree, recursive=True)]
    assert [entry.mode for entry in expected[1]] == ["100644", "100755", "100644"]
    git_calls.clear()
    strict = Git(repo.directory, backend=Backend.LIBGIT2)
    assert [ls_tree(strict, tree), ls_tree(strict, tree, recursive=True)] == expected
    assert not git_calls


def test_tree_entries_from_libgit2_are_gits(diffs: Git, git_calls: list[GitCall]) -> None:
    by_git = Git(diffs.directory, backend=Backend.GIT)
    strict = Git(diffs.directory, backend=Backend.LIBGIT2)
    for tree in ("p1", Peel("p1", "tree"), TreePath("p1", "dir")):
        expected = ls_tree(by_git, tree, recursive=True)
        if tree == "p1":  # a submodule, and paths that aren't UTF-8 or have a newline
            assert {"sub", "gitl", "caf\udce9", "new\nline"} <= {entry.path for entry in expected}
        git_calls.clear()
        if sys.platform == "win32" and tree != TreePath("p1", "dir"):
            # pygit2 decodes the paths as file names, on Windows as UTF-8 alone, which
            # caf\xe9 isn't: git's to list (test_tree_entries_recurses_if_asked, through git).
            with pytest.raises(NeedsGitError, match="can't decode a path"):
                ls_tree(strict, tree, recursive=True)
        else:
            assert ls_tree(strict, tree, recursive=True) == expected
        assert not git_calls
    with pytest.raises(NeedsGitError, match="pathspecs"):
        ls_tree(strict, "p1", ["a"])
    with pytest.raises(NeedsGitError, match="no tree"):
        ls_tree(strict, TreePath("p1", "a"))  # a blob: git says so
    with pytest.raises(NeedsGitError, match="doesn't read"):
        ls_tree(strict, Push("p1"))


def test_tree_entries_recurses_if_asked(diffs: Git) -> None:
    paths = [entry.path for entry in ls_tree(diffs, Peel("p1", "tree"), recursive=True)]

    assert "dir/f" in paths
    assert "dir" not in paths


def test_tree_entries_takes_only_the_paths_asked_for(
    diffs: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_LITERAL_PATHSPECS", "0")  # which would take ":x" as magic

    def paths(*asked: str, recursive: bool = False) -> list[str]:
        return [e.path for e in ls_tree(diffs, "p1", asked, recursive=recursive)]

    assert paths("*", ":x", "dir", "nope", "-r") == ["*", ":x", "dir"]
    assert paths("dir", recursive=True) == ["dir/f"]
    assert paths("dir/") == ["dir/f"]
    below = Path(diffs.directory, "below")
    below.mkdir()
    assert [e.path for e in ls_tree(Git(below), "p1", ["a"])] == ["a"]  # from the top


def test_tree_entries_raises_for_a_name_that_names_no_tree(diffs: Git) -> None:
    with pytest.raises(UnknownRevisionError):
        ls_tree(diffs, "nope")


@pytest.mark.parametrize("tree", ["-x", "p1:a", "p1^{tree}"])
def test_tree_entries_refuses_a_str_that_isnt_a_name(tree: str, git_calls: list[GitCall]) -> None:
    with pytest.raises(ValueError, match="isn't a name"):
        ls_tree(FakeGit(), tree)
    assert git_calls == []


def test_tree_entries_of_a_tree_path(diffs: Git) -> None:
    [entry] = ls_tree(diffs, TreePath("p1", "dir"))

    assert entry.path == "f"


def test_tree_entries_raises_for_a_name_of_a_blob(diffs: Git) -> None:
    with pytest.raises(WrongTypeError, match="not a tree object"):
        ls_tree(diffs, TreePath("p1", "a"))


@pytest.mark.parametrize(
    "output",
    [
        b"100644 blob 0\0",  # no path
        b"100644 blob 0\t\0",  # an empty one
        b"100644 blob\ta\0",  # too few fields
        b"100644 tag 0\ta\0",  # a type a tree can't hold
    ],
)
def test_tree_entries_raises_for_output_git_doesnt_document(output: bytes) -> None:
    git = FakeGit()
    git.respond(["ls-tree"], output)

    with pytest.raises(GitError, match="ls-tree printed"):
        ls_tree(git, "p0")


def test_diff_tree_of_a_walk_diffs_each_commit_it_lists_by_id(
    diffs: Git, git_calls: list[GitCall]
) -> None:
    reader = diffs.read_only()
    ids = [rev(diffs, name) for name in ("m", "p1", "p0")]
    git_calls.clear()

    walked = diff_tree(reader, Revisions("m"), output="numstat", renames=False)
    # No CatFile, and the walk libgit2's, in-process (a rev-list under Backend.GIT).
    assert commands(git_calls) == ["diff-tree"]
    git_calls.clear()
    by_git = Git(diffs.directory, backend=Backend.GIT)
    assert diff_tree(by_git, Revisions("m"), output="numstat", renames=False) == walked
    assert commands(git_calls) == ["rev-list", "diff-tree"]

    # As git log does: newest first, the merge not diffed, the root against nothing.
    assert list(walked) == ids
    assert list(walked.values()) == diff_tree(reader, ids, output="numstat", renames=False)
    assert walked[ids[0]] == []


def test_diff_tree_of_a_walk_takes_its_range_and_paths(diffs: Git) -> None:
    reader = diffs.read_only()
    p1 = rev(diffs, "p1")

    assert diff_tree(reader, Revisions("m", exclude="p0", merges=False)) == {
        p1: diff_tree(reader, ["p1"])[0]
    }
    [patches] = diff_tree(reader, ["p1"], output=Patch(), paths=["a"])
    assert diff_tree(reader, Revisions("p1", exclude="p0"), output=Patch(), paths=["a"]) == {
        p1: patches
    }
    assert diff_tree(reader, Revisions("p1", exclude="p1")) == {}


def test_diff_tree_of_a_walk_takes_rev_lists_order(diffs: Git) -> None:
    reader = diffs.read_only()
    expected = git_output(diffs.directory, "rev-list", "--reverse", "--topo-order", "m").split()

    assert list(diff_tree(reader, Revisions("m"), reverse=True, topo_order=True)) == expected
    with pytest.raises(ValueError, match="only for a walk"):
        diff_tree(reader, ["p1"], reverse=True)  # pyright: ignore[reportArgumentType]
