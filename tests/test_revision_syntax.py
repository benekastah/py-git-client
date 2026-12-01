"""parse_revision and parse_revisions, against real git: git resolves each text, and the
library resolves the parsed object to the same id (or lists the same commits); and Name's
operators."""

import pytest
from oracle import git_result

from git_client import (
    AllParents,
    Ancestor,
    CurrentBranch,
    Git,
    IndexPath,
    Name,
    Parent,
    Peel,
    PreviousBranch,
    Push,
    Reflog,
    Revisions,
    SymmetricDifference,
    TreePath,
    Upstream,
    parse_revision,
    parse_revisions,
    rev_list,
    rev_parse,
    switch,
)
from git_client.client import git_run


def git_says(git: Git, text: str) -> str:
    """The id git resolves `text` to (through the raw runner: the library takes no syntax)."""
    return git_run(git, "rev-parse", "--verify", "--end-of-options", text)


# Each form git documents that the parser reads, on make_revisions' repository (HEAD is main,
# switched to from feat; feat's upstream is main, and it pushes to origin/feat).
FORMS = [
    "main",
    "HEAD",
    "@",
    "v1",
    "main~2",
    "main~",
    "@~1",
    "main^",
    "main^2",
    "main^0",
    "main^^",
    "main~1^1",
    "v1^{}",
    "v1^{commit}",
    "v1^{tree}",
    "v1^{tag}",
    "v1^{object}",
    "main:src/b",
    "main:src",
    "main:",
    "main~1:src/b",
    "v1^{tree}:src",
    "feat@{upstream}",
    "feat@{u}",
    "feat@{UPSTREAM}",
    "feat@{u}~1",
    "feat@{push}",
    "main@{1}",
    "HEAD@{1}",
    "@{0}",
    "@{1}~1",
    "@{-1}",
    "@{-1}~1",
    ":src/b",
    ":0:src/b",
]


@pytest.mark.parametrize("text", FORMS)
def test_each_form_resolves_as_git_resolves_it(revs: Git, text: str) -> None:
    assert rev_parse(revs, parse_revision(text)) == [git_says(revs, text)]


@pytest.mark.parametrize("text", ["@{u}", "HEAD@{u}", "@{upstream}", "@{push}", "@{u}^{tree}"])
def test_the_current_branchs_upstream_and_push(revs: Git, text: str) -> None:
    switch(revs, "feat", quiet=True)

    assert rev_parse(revs, parse_revision(text)) == [git_says(revs, text)]


@pytest.mark.parametrize(
    ("text", "parsed"),
    [
        ("main", "main"),
        ("@", "HEAD"),
        ("main~2", Ancestor("main", 2)),
        ("main~", Ancestor("main", 1)),
        ("main^2", Parent("main", 2)),
        ("main^^", Parent(Parent("main"))),
        ("v1^{}", Peel("v1")),
        ("v1^{tree}", Peel("v1", "tree")),
        ("main:src/b", TreePath("main", "src/b")),
        ("main:a:b", TreePath("main", "a:b")),  # the path runs to the end
        ("main:", Peel("main", "tree")),
        ("feat@{u}", Upstream("feat")),
        ("@{upstream}", Upstream(CurrentBranch())),
        ("HEAD@{u}", Upstream(CurrentBranch())),
        ("@@{UPSTREAM}", Upstream(CurrentBranch())),
        ("@{push}", Push(CurrentBranch())),
        ("HEAD@{push}", Push(CurrentBranch())),
        ("HEAD", "HEAD"),  # a name, as the str "HEAD" is: not Head()
        ("HEAD@{2}", Reflog("HEAD", 2)),  # HEAD's own reflog
        ("@@{2}", Reflog("HEAD", 2)),
        ("feat@{push}", Push("feat")),
        ("main@{1}", Reflog("main", 1)),
        ("@{2}", Reflog(CurrentBranch(), 2)),
        ("@{-2}", PreviousBranch(2)),
        (":a", IndexPath("a")),
        (":2:a", IndexPath("a", 2)),
        ("refs/heads/a@b", "refs/heads/a@b"),  # "@" not before "{" is a name's
        ("a@b~1", Ancestor("a@b", 1)),
        ("br{x^", Parent("br{x")),  # "{" not after "@" or "^" is a name's
        # A path runs to the end, whatever it holds: "..", "^@", "^!", "^-".
        ("main:x..y", TreePath("main", "x..y")),
        (":x..y", IndexPath("x..y")),
        ("main:w^@", TreePath("main", "w^@")),
        ("main:v^!", TreePath("main", "v^!")),
        ("main:x^-", TreePath("main", "x^-")),
    ],
)
def test_each_form_is_its_object(text: str, parsed: object) -> None:
    assert parse_revision(text) == parsed


def test_names_are_names_with_operators() -> None:
    assert isinstance(parse_revision("main"), Name)
    parsed = parse_revision("main~1")
    assert isinstance(parsed, Ancestor)
    assert parsed.parent() == Parent(Ancestor("main", 1))


@pytest.mark.parametrize(
    ("texts", "include", "exclude"),
    [
        ("main..feat", ["feat"], ["main"]),
        ("feat..", ["HEAD"], ["feat"]),
        ("..feat", ["feat"], ["HEAD"]),
        ("side...feat", [SymmetricDifference("side", "feat")], []),
        ("side...", [SymmetricDifference("side", "HEAD")], []),
        ("main^@", [AllParents("main")], []),
        (["main", "^side"], ["main"], ["side"]),
        (["main", "^main^@"], ["main"], [AllParents("main")]),
        (["main~1..main", "^feat"], ["main"], [Ancestor("main", 1), "feat"]),
    ],
)
def test_parse_revisions_lists_what_git_rev_list_does(
    revs: Git, texts: str | list[str], include: list[object], exclude: list[object]
) -> None:
    walk = parse_revisions(texts)

    assert (list(walk.include), list(walk.exclude)) == (include, exclude)
    args = [texts] if isinstance(texts, str) else texts
    expected = git_run(revs, "rev-list", *args, "--").split()
    assert [commit.id for commit in rev_list(revs, walk)] == expected


def test_parse_revisions_is_a_revisions() -> None:
    assert parse_revisions("main..feat") == Revisions("feat", exclude="main")


@pytest.mark.parametrize(
    ("text", "names"),
    [
        (":/fix", "message search"),
        ("main^{/fix}", "message search"),
        ("main@{yesterday}", "isn't supported"),
        ("@{2.days.ago}", "isn't supported"),
        ("@{-1}@{u}", "only supported right after a name"),
        ("main^{bogus}", "peels to no type"),
        ("main~x", "isn't revision syntax"),
        ("main@{1", "no }"),
        ("main@{-1}", "takes no name"),
        ("~1", "no revision before"),
        ("a..b", "a range"),
        ("a...b", "a range"),
        ("^a", "an exclude"),
        ("a^@", "walk's range"),
        ("a^!", "walk's range"),
        ("a^-", "walk's range"),
        ("-x", "isn't a name"),
        ("main:./a", "not a path from the top"),
    ],
)
def test_parse_revision_names_what_it_doesnt_read(text: str, names: str) -> None:
    with pytest.raises(ValueError, match=names):
        parse_revision(text)


@pytest.mark.parametrize("text", ["main^!", "main^-", "main^-2", "a^{/x}..b"])
def test_parse_revisions_refuses_what_it_doesnt_read(text: str) -> None:
    with pytest.raises(ValueError, match="aren't supported|message search"):
        parse_revisions(text)


# A path names a blob or tree, no commit, so a walk takes none: ValueError, as for the rest
# parse_revisions doesn't read, however the path ends (it's git's path, not syntax).
@pytest.mark.parametrize(
    "text", ["main:a", "main:a^@", "^main:a^@", "main:x..y^@", "a..main:x", "main:v^!", ":a"]
)
def test_parse_revisions_refuses_a_path(text: str) -> None:
    with pytest.raises(ValueError, match="names no commit"):
        parse_revisions(text)


def test_parse_revisions_refuses_an_exclude_of_ats_parents_as_git_does(revs: Git) -> None:
    # git reads "@^@" as HEAD's parents, but refuses "^@^@": give "^HEAD^@".
    assert git_result(revs.directory, "rev-list", "HEAD", "^@^@", "--").returncode != 0
    with pytest.raises(ValueError, match="HEAD"):
        parse_revisions(["HEAD", "^@^@"])
    assert parse_revisions(["@^@", "^HEAD^@"]) == Revisions(
        [AllParents("HEAD")], [AllParents("HEAD")]
    )


@pytest.mark.parametrize("text", ["..", "..."])
def test_parse_revisions_refuses_a_range_of_nothing(text: str) -> None:
    with pytest.raises(ValueError, match="no revision on either side"):
        parse_revisions(text)


# Name: a name, and git's operators as methods.


def test_name_is_a_checked_str() -> None:
    assert Name("main") == "main"
    assert hash(Name("main")) == hash("main")
    with pytest.raises(ValueError, match="isn't a name"):
        Name("main~1")


def test_names_operators_make_the_objects() -> None:
    head = Name("HEAD")

    assert head - 2 == Ancestor("HEAD", 2)
    assert head.parent(2) == Parent("HEAD", 2)
    assert head.peel("tree") == Peel("HEAD", "tree")
    assert head / "src/b" == TreePath("HEAD", "src/b")
    assert Name("feat").upstream == Upstream("feat")
    assert Name("feat").push == Push("feat")
    with pytest.raises(ValueError, match=r"CurrentBranch\(\) for the current one"):
        _ = head.upstream
    with pytest.raises(ValueError, match=r"CurrentBranch\(\) for the current one"):
        _ = head.push
    assert CurrentBranch().upstream == Upstream(CurrentBranch())
    assert CurrentBranch().push == Push(CurrentBranch())
    assert head ^ "b" == SymmetricDifference("HEAD", "b")
    assert "a" ^ head == SymmetricDifference("a", "HEAD")


def test_the_objects_chain_as_git_does(revs: Git) -> None:
    chained = ((Name("feat").upstream - 1).parent(0).peel("tree")) / "src/b"

    assert chained == TreePath(Peel(Parent(Ancestor(Upstream("feat"), 1), 0), "tree"), "src/b")
    assert rev_parse(revs, chained) == [git_says(revs, "feat@{upstream}~1^0^{tree}:src/b")]


def test_a_tree_path_has_no_operators() -> None:
    assert not hasattr(TreePath("main", "a"), "parent")
