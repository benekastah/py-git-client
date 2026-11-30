import contextlib
import random
from pathlib import Path

import pytest
from conftest import make_repo, rev, with_remotes

import git_client
import git_client.plan
from git_client import (
    Ancestor,
    Backend,
    ConfigSet,
    Git,
    IndexPath,
    Name,
    Peel,
    PreviousBranch,
    Upstream,
    for_each_ref,
    rev_parse,
    symbolic_ref,
)
from git_client.plan import (
    CONFIG,
    OBJECTS,
    CheckRefFormat,
    ExecutionException,
    ForEachRef,
    LocalRef,
    Node,
    Plan,
    RefPattern,
    RepositoryPath,
    RevParse,
    SymbolicRef,
    TrackingRef,
    Value,
    Var,
    WriteConfig,
    rev_reads,
)
from git_client.plan.resources import overlap
from git_client.testing import GitCall, RepoTemplates
from tests.oracle import git_bytes
from tests.plan_helpers import MoveRef, SwitchHead, git_branch, outcome

FOR_EACH_REF = "for-each-ref"


@pytest.fixture(params=[Backend.SMART, Backend.GIT])
def client(request: pytest.FixtureRequest, remotes: Git) -> Git:
    """`remotes`' client under each backend: libgit2's reads in-process, or git's."""
    backend: Backend = request.param
    return Git(remotes.directory, backend=backend)


def counted(calls: list[GitCall], command: str) -> int:
    """How many of git_calls' run `command`."""
    return sum(1 for call in calls if command in call)


def test_a_rounds_names_are_one_rev_parse(client: Git, git_calls: list[GitCall]) -> None:
    git_calls.clear()
    plan = Plan(client)
    names = ["HEAD", "main", "refs/heads/a", Peel("main", "tree"), "nothing", "main"]
    nodes = [plan.add(RevParse(name)) for name in names]

    plan.execute()

    # In-process under Backend.SMART; one git for every name under Backend.GIT.
    assert len(git_calls) == (client.backend is Backend.GIT)
    expected = [rev(client, "HEAD")] * 3 + [rev(client, "main^{tree}"), None, rev(client, "main")]
    assert [node.get() for node in nodes] == expected


def test_full_names_are_a_group_of_their_own(client: Git, git_calls: list[GitCall]) -> None:
    git_calls.clear()
    plan = Plan(client)
    head = plan.add(RevParse("HEAD", symbolic_full_name=True))
    short = plan.add(RevParse("a", symbolic_full_name=True))
    an_id = plan.add(RevParse("a"))

    plan.execute()

    # Under Backend.GIT: a rev-parse for each full name (git takes one), one for the ids.
    assert len(git_calls) == (3 if client.backend is Backend.GIT else 0)
    assert (head.get(), short.get(), an_id.get()) == (
        "refs/heads/main",
        "refs/heads/a",
        rev(client, "a"),
    )


def test_an_upstream_is_read_from_the_config_written_before_it(remotes: Git) -> None:
    plan = Plan(remotes)
    plan.add(WriteConfig(ConfigSet("branch.a.remote", "origin")))
    plan.add(WriteConfig(ConfigSet("branch.a.merge", "refs/heads/a")))
    upstream = plan.add(RevParse(Upstream("a"), symbolic_full_name=True))
    tip = plan.add(RevParse(Upstream("a")))

    plan.execute()

    assert (upstream.get(), tip.get()) == ("refs/remotes/origin/a", rev(remotes, "origin/a"))


@pytest.mark.parametrize("reorder", [True, False])
def test_a_read_sees_the_ref_writes_before_it_and_none_after(
    client: Git, git_calls: list[GitCall], reorder: bool
) -> None:
    second, first = rev(client, "HEAD"), rev(client, "HEAD~1")
    git_calls.clear()
    plan = Plan(client, reorder=reorder)
    before = plan.add(RevParse("a"))
    plan.add(MoveRef("refs/heads/a", first))
    short = plan.add(RevParse("a"))  # found as refs/heads/a
    head = plan.add(RevParse("HEAD"))
    plan.add(MoveRef("refs/heads/main", first))  # HEAD's branch: HEAD moves too
    moved_head = plan.add(RevParse("HEAD"))
    parent = plan.add(RevParse(Name("HEAD").parent()))
    plan.add(MoveRef("refs/heads/b", first))
    other = plan.add(RevParse("refs/remotes/origin/b"))

    plan.execute()

    assert (before.get(), short.get(), head.get()) == (second, first, second)
    assert (moved_head.get(), parent.get(), other.get()) == (first, None, second)


def test_reads_of_refs_no_write_touches_hoist_into_one_read(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    first = rev(remotes, "HEAD~1")
    plan = Plan(Git(remotes.directory, backend=Backend.GIT))
    reads = [plan.add(RevParse("refs/heads/b"))]
    for name in ("x", "y"):
        plan.add(MoveRef(f"refs/heads/{name}", first))
        reads.append(plan.add(RevParse("refs/heads/b")))
    git_calls.clear()

    plan.execute()

    assert len({read.get() for read in reads}) == 1
    assert counted(git_calls, "cat-file") == 1


def test_what_reading_a_revision_reads() -> None:
    def reads(rev: object, *resources: object) -> list[bool]:
        found = rev_reads(rev)  # pyright: ignore[reportArgumentType]
        assert found is not None
        return [overlap(found, [resource]) for resource in resources]  # pyright: ignore[reportArgumentType]

    # A short name may be found as any ref gitrevisions' rules name, or a remote's HEAD.
    assert (
        reads(
            "main",
            LocalRef("refs/heads/main"),
            LocalRef("refs/tags/main"),
            LocalRef("refs/remotes/main"),
            LocalRef("refs/remotes/main/HEAD"),
            LocalRef("refs/remotes/main/x"),  # the remote's HEAD may point at it
            LocalRef("refs/heads/other"),
            OBJECTS,
            CONFIG,
        )
        == [True] * 5 + [False] * 3
    )
    # HEAD points at any ref; an id may name an object; a peel reads replace refs.
    assert reads("HEAD", LocalRef("refs/heads/x"), LocalRef("HEAD")) == [True, True]
    assert reads("abc123", OBJECTS) == [True]
    assert reads(Peel("refs/heads/a"), LocalRef("refs/replace/x"), LocalRef("refs/heads/b")) == [
        True,
        False,
    ]
    # An upstream is any ref its branch's config names.
    assert (
        reads(Upstream("a"), CONFIG, LocalRef("refs/heads/a"), LocalRef("refs/remotes/o/a"))
        == [True] * 3
    )
    assert reads(PreviousBranch(), LocalRef("HEAD"), LocalRef("refs/heads/x")) == [True, True]
    # The plan has no resource for the index: undeclared.
    assert rev_reads(IndexPath("a")) is None


def test_what_a_pattern_of_refs_overlaps() -> None:
    heads = RefPattern("refs/heads/")
    assert heads.overlaps(LocalRef("refs/heads/a"))
    assert not heads.overlaps(LocalRef("refs/tags/a"))
    assert heads.overlaps(RefPattern("refs/")) and RefPattern("refs/").overlaps(heads)
    assert not heads.overlaps(RefPattern("refs/remotes/"))
    # A tracking ref not known yet may be any ref but a branch or tag.
    unknown = TrackingRef("origin", "refs/heads/a")
    assert not heads.overlaps(unknown)
    assert RefPattern("refs/remotes/").overlaps(unknown) and RefPattern("refs/").overlaps(unknown)
    assert not RefPattern("HEAD").overlaps(unknown)


def test_ref_lists_with_one_filter_are_one_for_each_ref(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    git_branch(remotes, "ab")
    git_calls.clear()
    plan = Plan(remotes)
    heads = plan.add(ForEachRef("refs/heads/"))
    a = plan.add(ForEachRef("refs/heads/a"))
    remote = plan.add(ForEachRef("refs/remotes/origin", "refs/heads/b"))
    everything = plan.add(ForEachRef())
    glob = plan.add(ForEachRef("refs/heads/a*"))
    merged = plan.add(ForEachRef("refs/heads/", merged=Ancestor("HEAD", 1)))
    again = plan.add(ForEachRef("refs/remotes/", merged=Value(Ancestor("HEAD", 1))))

    plan.execute()

    # One for the unfiltered literal patterns, one for the glob, one for the filtered.
    assert counted(git_calls, FOR_EACH_REF) == 3
    assert heads.get() == for_each_ref(remotes, "refs/heads/")
    assert list(a.get()) == ["refs/heads/a"]  # not ab: a literal name matches whole or to a /
    assert remote.get() == for_each_ref(remotes, "refs/remotes/origin", "refs/heads/b")
    assert everything.get() == for_each_ref(remotes)
    assert list(glob.get()) == ["refs/heads/a", "refs/heads/ab"]
    assert merged.get() == for_each_ref(remotes, "refs/heads/", merged=Ancestor("HEAD", 1))
    assert again.get() == for_each_ref(remotes, "refs/remotes/", merged=Ancestor("HEAD", 1))


@pytest.mark.parametrize("reorder", [True, False])
def test_a_ref_list_sees_the_writes_under_its_patterns(
    remotes: Git, git_calls: list[GitCall], reorder: bool
) -> None:
    first = rev(remotes, "HEAD~1")
    remotes.write_configs(
        ConfigSet("branch.b.remote", "origin"), ConfigSet("branch.b.merge", "refs/heads/b")
    )
    git_calls.clear()
    plan = Plan(remotes, reorder=reorder)
    tags = [plan.add(ForEachRef("refs/tags/"))]
    plan.add(MoveRef("refs/heads/a", first))
    heads = plan.add(ForEachRef("refs/heads/a"))
    tags.append(plan.add(ForEachRef("refs/tags/")))
    # b's upstream, outside its pattern: read for its track.
    plan.add(MoveRef("refs/remotes/origin/b", first))
    tracked = plan.add(ForEachRef("refs/heads/b", track=True))
    plan.add(WriteConfig(ConfigSet("branch.b.merge", "refs/heads/a")))
    upstream = plan.add(ForEachRef("refs/heads/b", track=True))

    plan.execute()

    assert heads.get()["refs/heads/a"].object == first
    track = tracked.get()["refs/heads/b"].track
    assert track is not None and (track.ahead, track.behind) == (1, 0)
    assert upstream.get()["refs/heads/b"].upstream == "refs/remotes/origin/a"
    # The tags' reads hoisted into one.
    assert counted(git_calls, FOR_EACH_REF) == (4 if reorder else 5)


def test_a_symbolic_refs_target_is_read_with_the_rounds_others(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    symbolic_ref(remotes, "refs/remotes/origin/HEAD", "refs/remotes/origin/a")
    symbolic_ref(remotes, "refs/remotes/mirror/HEAD", "refs/remotes/mirror/gone")
    git_calls.clear()
    plan = Plan(remotes)
    origin = plan.add(SymbolicRef("refs/remotes/origin/HEAD"))
    dangling = plan.add(SymbolicRef("refs/remotes/mirror/HEAD"))
    plain = plan.add(SymbolicRef("refs/heads/a"))
    missing = plan.add(SymbolicRef(Value("refs/remotes/nowhere/HEAD")))

    plan.execute()

    assert counted(git_calls, FOR_EACH_REF) == 1
    expected = git_bytes(remotes.directory, "symbolic-ref", "refs/remotes/origin/HEAD")
    assert (origin.get(), dangling.get(), plain.get(), missing.get()) == (
        "refs/remotes/origin/a",
        None,
        None,
        None,
    )
    assert expected.decode().strip() == origin.get()


@pytest.mark.parametrize("reorder", [True, False])
def test_a_symbolic_ref_read_sees_its_remotes_refs_written_before_it(
    remotes: Git, reorder: bool
) -> None:
    symbolic_ref(remotes, "refs/remotes/origin/HEAD", "refs/remotes/origin/new")
    plan = Plan(remotes, reorder=reorder)
    before = plan.add(SymbolicRef("refs/remotes/origin/HEAD"))
    plan.add(MoveRef("refs/remotes/origin/new", "HEAD"))
    after = plan.add(SymbolicRef("refs/remotes/origin/HEAD"))

    plan.execute()

    assert (before.get(), after.get()) == (None, "refs/remotes/origin/new")


def test_a_symbolic_ref_outside_refs_fails_alone(repo: Git) -> None:
    plan = Plan(repo)
    head = plan.add(SymbolicRef("HEAD"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is head
    assert isinstance(raised.value.__cause__, ValueError)


def test_branch_names_are_checked_a_process_each_name(repo: Git, git_calls: list[GitCall]) -> None:
    git_calls.clear()
    plan = Plan(repo)
    names = ["ok", "bad..name", "ok", "@{-1}", "HEAD"]
    nodes = [plan.add(CheckRefFormat(name)) for name in names]

    plan.execute()

    assert [node.get() for node in nodes] == [True, False, True, False, False]
    assert counted(git_calls, "check-ref-format") == 4


@pytest.mark.parametrize("reorder", [True, False])
def test_a_variable_is_read_once_a_round_after_the_config_before_it(
    repo: Git, git_calls: list[GitCall], reorder: bool
) -> None:
    git_calls.clear()
    plan = Plan(repo, reorder=reorder)
    first = [plan.add(Var("GIT_AUTHOR_IDENT")) for _ in range(2)]
    plan.add(WriteConfig(ConfigSet("user.name", "Someone Else")))
    after = plan.add(Var("GIT_AUTHOR_IDENT"))

    plan.execute()

    assert first[0].get() == first[1].get()
    assert "Someone Else" not in (first[0].get() or "")
    assert (after.get() or "").startswith("Someone Else <")
    assert counted(git_calls, "var") == (2 if reorder else 3)


def test_the_repositorys_paths_are_read_once_each(client: Git, git_calls: list[GitCall]) -> None:
    git_calls.clear()
    plan = Plan(client)
    dirs = [plan.add(RepositoryPath("git_dir")) for _ in range(2)]
    common = plan.add(RepositoryPath("git_common_dir"))
    top = plan.add(RepositoryPath("show_toplevel"))

    plan.execute()

    assert len(git_calls) <= (3 if client.backend is Backend.GIT else 0)
    assert [node.get() for node in dirs] == [rev_parse(client, git_dir=True)] * 2
    assert common.get() == rev_parse(client, git_common_dir=True)
    assert top.get() == rev_parse(client, show_toplevel=True)


def random_ref_node(rng: random.Random, commits: list[str]) -> Node[object]:
    """A random move of a branch (HEAD's too) or of origin's tracking ref, switch, change of
    a's upstream, or read of a ref, a list of refs, or a remote's HEAD."""
    kind = rng.random()
    if kind < 0.25:
        ref = rng.choice(
            ["refs/heads/a", "refs/heads/main", "refs/remotes/origin/a", "refs/tags/t"]
        )
        return MoveRef(ref, rng.choice(commits))
    if kind < 0.3:
        return SwitchHead(rng.choice(["a", "main"]))
    if kind < 0.35:
        return WriteConfig(
            ConfigSet("branch.a.merge", rng.choice(["refs/heads/a", "refs/heads/b"]))
        )
    if kind < 0.7:
        names = ["HEAD", "a", "main", "refs/heads/b", "t", Upstream("a"), Name("HEAD").parent()]
        return RevParse(rng.choice(names), symbolic_full_name=rng.random() < 0.2)
    if kind < 0.9:
        patterns = rng.choice(
            [(), ("refs/heads/",), ("refs/heads/a",), ("refs/remotes/", "refs/tags/")]
        )
        return ForEachRef(*patterns, track=rng.random() < 0.3)
    return SymbolicRef("refs/remotes/origin/HEAD")


def run_random_ref_plan(seed: int, git: Git, reorder: bool) -> list[str]:
    """A random plan of random_ref_node, run, then given more and run again: each node's
    outcome."""
    rng = random.Random(seed)
    commits = [rev(git, "HEAD"), rev(git, "HEAD~1")]
    plan = Plan(git, reorder=reorder)
    nodes: list[Node[object]] = []
    for count in (12, 4):
        nodes += [plan.add(random_ref_node(rng, commits)) for _ in range(count)]
        with contextlib.suppress(ExecutionException):
            plan.execute()
    return [outcome(node) for node in nodes]


def test_reordering_ref_reads_gives_what_program_order_gives(
    repo_templates: RepoTemplates, tmp_path: Path
) -> None:
    def make(directory: Path) -> None:
        make_repo(directory)
        git = Git(directory / "repo")
        with_remotes(git)
        git.write_configs(ConfigSet("branch.a.remote", "origin"))
        symbolic_ref(git, "refs/remotes/origin/HEAD", "refs/remotes/origin/a")

    repo_templates.build("plan-refs", make)
    for seed in range(30):
        copies = [
            Git(repo_templates.copy("plan-refs", tmp_path / f"{seed}-{reorder}") / "repo")
            for reorder in (True, False)
        ]
        reordered = run_random_ref_plan(seed, copies[0], reorder=True)
        in_order = run_random_ref_plan(seed, copies[1], reorder=False)
        assert reordered == in_order, seed


def test_the_plans_ref_nodes_dont_shadow_git_clients_names() -> None:
    for name in ("RevParse", "ForEachRef", "SymbolicRef", "CheckRefFormat", "Var", "RefPattern"):
        assert name in git_client.plan.__all__
        assert not hasattr(git_client, name)
