import contextlib
import os
import random
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Self, override

import pytest
from conftest import make_repo, rev, with_remotes

import git_client
import git_client.plan
import git_client.plan.cost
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
    check_ref_format,
    for_each_ref,
    rev_parse,
    symbolic_ref,
    worktree_add,
)
from git_client.plan import (
    CheckRefFormat,
    ExecutionException,
    ForEachRef,
    Map,
    Node,
    Plan,
    RepositoryPath,
    RevParse,
    SymbolicRef,
    Value,
    Var,
    WriteConfig,
)
from git_client.plan.nodes import Effect
from git_client.plan.refs import rev_reads
from git_client.plan.resources import (
    CONFIG,
    OBJECTS,
    LocalRef,
    RefPattern,
    Resource,
    TrackingRef,
    overlap,
)
from git_client.testing import GitCall, RepoTemplates
from tests.oracle import git_result
from tests.plan_helpers import MoveRef, SwitchHead, git_branch, outcome

FOR_EACH_REF = "for-each-ref"


@pytest.fixture(params=[Backend.SMART, Backend.GIT])
def client(request: pytest.FixtureRequest, remotes: Git) -> Git:
    """`remotes`' client under each backend: libgit2's reads in-process, or git's."""
    backend: Backend = request.param
    return Git(remotes.directory, backend=backend)


class MakeSymbolic(Effect[None]):
    """Makes `ref` a symbolic ref to `target` (`symbolic_ref`): declares that it writes it."""

    def __init__(self, ref: str, target: str) -> None:
        super().__init__()
        self.ref, self.target = ref, target

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return (LocalRef(self.ref),)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            symbolic_ref(plan.git, node.ref, node.target)
            plan.set_result(node, None)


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


def test_full_names_weigh_a_git_a_name_where_git_answers(tmp_path: Path) -> None:
    by_git = Plan(Git(tmp_path, backend=Backend.GIT))
    start, base = git_client.plan.cost.process_start(), git_client.plan.cost.node_base_cost

    def weight(*names: str | Node[str], full: bool = True, plan: Plan = by_git) -> float:
        nodes = [RevParse(name, symbolic_full_name=full) for name in names]
        return RevParse.group_cost(nodes, plan)

    # As many rev-parses as names, as rev_parse runs them.
    assert weight("HEAD", "a", "a") == 2 * start + 3 * base
    unknown = Map(str, Value(1))  # not run: its name isn't known
    assert weight("HEAD", unknown, "HEAD") == 2 * start + 3 * base
    # One for every name, without symbolic_full_name; none in-process.
    assert weight("HEAD", "a", full=False) == start + 2 * base
    assert weight("HEAD", "a", plan=Plan(Git(tmp_path))) < start


def test_an_upstream_is_read_from_the_config_written_before_it(remotes: Git) -> None:
    plan = Plan(remotes)
    plan.add(WriteConfig(ConfigSet("branch.a.remote", "origin")))
    plan.add(WriteConfig(ConfigSet("branch.a.merge", "refs/heads/a")))
    upstream = plan.add(RevParse(Upstream("a"), symbolic_full_name=True))
    tip = plan.add(RevParse(Upstream("a")))

    plan.execute()

    assert (upstream.get(), tip.get()) == ("refs/remotes/origin/a", rev(remotes, "origin/a"))


@pytest.mark.parametrize("optimize", [True, False])
def test_a_read_sees_the_ref_writes_before_it_and_none_after(
    client: Git, git_calls: list[GitCall], optimize: bool
) -> None:
    second, first = rev(client, "HEAD"), rev(client, "HEAD~1")
    git_calls.clear()
    plan = Plan(client, optimize=optimize)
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
    assert reads("tags/x", LocalRef("refs/tags/x")) == [True]  # as refs/<name>
    # HEAD points at any ref; an id may name an object; a peel reads replace refs.
    assert reads("HEAD", LocalRef("refs/heads/x"), LocalRef("HEAD")) == [True, True]
    assert reads("abc123", OBJECTS) == [True]
    # A full id is read as one, not as a ref's name: it reads the objects alone.
    full = "1" * 40
    assert reads(full, OBJECTS, LocalRef(full), LocalRef(f"refs/heads/{full}")) == [
        True,
        False,
        False,
    ]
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


def test_ref_lists_alike_are_one_for_each_ref(remotes: Git, git_calls: list[GitCall]) -> None:
    git_branch(remotes, "ab")
    git_calls.clear()
    plan = Plan(remotes)
    heads = [plan.add(ForEachRef("refs/heads/")) for _ in range(2)]
    a = plan.add(ForEachRef("refs/heads/a"))
    everything = plan.add(ForEachRef())
    glob = [plan.add(ForEachRef(Value("refs/heads/a*"))) for _ in range(2)]
    merged = plan.add(ForEachRef("refs/heads/", merged=Ancestor("HEAD", 1)))
    again = plan.add(ForEachRef("refs/heads/", merged=Value(Ancestor("HEAD", 1))))

    plan.execute()

    # One for each set of patterns and options: the heads, a, every ref, the glob, merged.
    assert counted(git_calls, FOR_EACH_REF) == 5
    assert [node.get() for node in heads] == [for_each_ref(remotes, "refs/heads/")] * 2
    assert a.get() == for_each_ref(remotes, "refs/heads/a")
    assert everything.get() == for_each_ref(remotes)
    assert [node.get() for node in glob] == [for_each_ref(remotes, "refs/heads/a*")] * 2
    expected = for_each_ref(remotes, "refs/heads/", merged=Ancestor("HEAD", 1))
    assert (merged.get(), again.get()) == (expected, expected)


@pytest.mark.parametrize("optimize", [True, False])
def test_a_list_of_short_names_sees_a_write_that_makes_one_ambiguous(
    remotes: Git, optimize: bool
) -> None:
    plan = Plan(remotes, optimize=optimize)
    before = plan.add(ForEachRef("refs/heads/a", short_names=True))
    plan.add(MoveRef("refs/tags/a", "HEAD"))
    after = plan.add(ForEachRef("refs/heads/a", short_names=True))

    plan.execute()

    # git shortens a name only while it's unambiguous against every ref.
    assert before.get()["refs/heads/a"].short_name == "a"
    assert after.get()["refs/heads/a"].short_name == "heads/a"


def test_what_a_ref_list_reads() -> None:
    def reads(node: ForEachRef, resource: object) -> bool:
        found = node.reads(Plan(Git(".")))
        assert found is not None
        return overlap(found, [resource])  # pyright: ignore[reportArgumentType]

    other = LocalRef("refs/remotes/o/x")
    replaced = LocalRef("refs/replace/x")
    assert not reads(ForEachRef("refs/heads/"), other)
    assert not reads(ForEachRef("refs/heads/"), replaced)
    track = ForEachRef("refs/heads/", track=True)
    push_track = ForEachRef("refs/heads/", push_track=True)
    counts = ForEachRef("refs/heads/", ahead_behind="main")
    for node in (track, push_track, counts, ForEachRef("refs/heads/", short_names=True)):
        assert reads(node, other), node
    # What reads a commit reads the replace refs too.
    dates = ForEachRef("refs/heads/", dates=True)
    for node in (track, push_track, counts, dates, ForEachRef("refs/heads/", merged="main")):
        assert reads(node, replaced), node


@pytest.mark.parametrize("optimize", [True, False])
def test_a_ref_list_sees_the_writes_under_its_patterns(
    remotes: Git, git_calls: list[GitCall], optimize: bool
) -> None:
    first = rev(remotes, "HEAD~1")
    remotes.write_configs(
        ConfigSet("branch.b.remote", "origin"), ConfigSet("branch.b.merge", "refs/heads/b")
    )
    git_calls.clear()
    plan = Plan(remotes, optimize=optimize)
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
    assert counted(git_calls, FOR_EACH_REF) == (4 if optimize else 5)


@pytest.mark.parametrize("short", [False, True])
def test_a_symbolic_ref_is_read_as_git_reads_it_once_a_ref(
    remotes: Git, git_calls: list[GitCall], short: bool
) -> None:
    symbolic_ref(remotes, "refs/remotes/origin/HEAD", "refs/remotes/origin/a")
    symbolic_ref(remotes, "refs/remotes/mirror/HEAD", "refs/remotes/mirror/gone")
    git_calls.clear()
    plan = Plan(remotes)
    refs = ["refs/remotes/origin/HEAD", "refs/remotes/mirror/HEAD", "refs/heads/a", "HEAD"]
    refs += ["refs/remotes/nowhere/HEAD", "refs/remotes/origin/HEAD"]
    nodes = [plan.add(SymbolicRef(Value(ref), short=short)) for ref in refs]

    plan.execute()

    # A git each ref (git symbolic-ref takes one), a dangling one named too.
    assert counted(git_calls, "symbolic-ref") == 5
    assert [node.get() for node in nodes] == [
        symbolic_ref(remotes, ref, short=short) for ref in refs
    ]
    assert nodes[1].get() == ("mirror/gone" if short else "refs/remotes/mirror/gone")


@pytest.mark.parametrize("optimize", [True, False])
def test_a_symbolic_ref_read_sees_the_writes_before_it(remotes: Git, optimize: bool) -> None:
    plan = Plan(remotes, optimize=optimize)
    before = plan.add(SymbolicRef("refs/remotes/origin/HEAD"))
    plan.add(MakeSymbolic("refs/remotes/origin/HEAD", "refs/remotes/origin/a"))
    after = plan.add(SymbolicRef("refs/remotes/origin/HEAD"))
    short = plan.add(SymbolicRef("refs/remotes/origin/HEAD", short=True))
    plan.add(MoveRef("refs/tags/origin/a", "HEAD"))  # origin/a is ambiguous now
    ambiguous = plan.add(SymbolicRef("refs/remotes/origin/HEAD", short=True))

    plan.execute()

    assert (before.get(), after.get()) == (None, "refs/remotes/origin/a")
    assert (short.get(), ambiguous.get()) == ("origin/a", "remotes/origin/a")


def test_branch_names_are_checked_a_process_each_name(repo: Git, git_calls: list[GitCall]) -> None:
    git_calls.clear()
    plan = Plan(repo)
    names = ["ok", "bad..name", "ok", "@{-1}", "HEAD"]
    nodes = [plan.add(CheckRefFormat(name)) for name in names]

    plan.execute()

    assert [node.get() for node in nodes] == [True, False, True, False, False]
    assert counted(git_calls, "check-ref-format") == 4


@pytest.mark.parametrize("optimize", [True, False])
def test_a_variable_is_read_once_a_round_after_the_config_before_it(
    repo: Git, git_calls: list[GitCall], optimize: bool
) -> None:
    git_calls.clear()
    plan = Plan(repo, optimize=optimize)
    first = [plan.add(Var("GIT_AUTHOR_IDENT")) for _ in range(2)]
    plan.add(WriteConfig(ConfigSet("user.name", "Someone Else")))
    after = plan.add(Var("GIT_AUTHOR_IDENT"))

    plan.execute()

    # Who, without when: in program order, each asks a git of its own, a second apart at times.
    who = [(node.get() or "").rsplit(" ", 2)[0] for node in first]
    assert who[0] == who[1] == "Test <test@example.com>"
    assert (after.get() or "").startswith("Someone Else <")
    assert counted(git_calls, "var") == (2 if optimize else 3)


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


GIT_PATHS = ["HEAD", "index", "refs/heads", "objects", "hooks", "hooks/pre-commit", "config", ""]


def git_path_alone(git: Git, name: str) -> Path:
    """Where git says it keeps `name`, asked alone, of the real git (the oracle)."""
    output = git_result(git.directory, "rev-parse", "--path-format=absolute", "--git-path", name)
    assert output.returncode == 0, output.stderr
    return Path(os.fsdecode(output.stdout.removesuffix(b"\n")))


@pytest.mark.parametrize("linked", [False, True])
def test_a_rounds_git_paths_are_one_rev_parse_each_as_git_gives_it_alone(
    client: Git, git_calls: list[GitCall], tmp_path: Path, linked: bool
) -> None:
    client.write_configs(ConfigSet("core.hooksPath", "my-hooks"))
    if linked:  # a worktree's own paths (HEAD, index) apart from the common ones
        worktree_add(client, tmp_path / "linked", detach=True, commit="HEAD")
        client = Git(tmp_path / "linked", backend=client.backend)
    git_calls.clear()
    plan = Plan(client)
    paths = [plan.add(RepositoryPath("git_path", name)) for name in GIT_PATHS]
    again = plan.add(RepositoryPath("git_path", Value("HEAD")))

    plan.execute()

    # One rev-parse whatever the backend: libgit2 has no path API for arbitrary names.
    assert [call[0] for call in git_calls] == ["rev-parse"]
    assert [node.get() for node in paths] == [git_path_alone(client, name) for name in GIT_PATHS]
    assert again.get() == paths[0].get()


def test_a_hooks_git_path_reads_the_plans_own_core_hooks_path(client: Git) -> None:
    hooks = git_path_alone(client, "hooks")
    plan = Plan(client)
    before = plan.add(RepositoryPath("git_path", "hooks"))
    head_before = plan.add(RepositoryPath("git_path", "HEAD"))
    plan.add(WriteConfig(ConfigSet("core.hooksPath", "moved")))
    after = plan.add(RepositoryPath("git_path", "hooks/pre-push"))
    head_after = plan.add(RepositoryPath("git_path", "HEAD"))

    plan.execute()

    assert before.get() == hooks
    assert after.get() == git_path_alone(client, "hooks/pre-push")
    assert (moved := after.get()) is not None
    assert moved.parent.name == "moved"
    assert head_before.get() == head_after.get() == git_path_alone(client, "HEAD")


def test_only_a_hooks_git_path_reads_config(repo: Git) -> None:
    # git moves only hooks by config (core.hooksPath: path.c's adjust_git_path); the others
    # by the environment, which a plan doesn't change, and the worktree, which it doesn't.
    plan = Plan(repo)
    hooks = [RepositoryPath("git_path", name) for name in ("hooks", "hooks/pre-commit")]
    others = [RepositoryPath("git_path", name) for name in ("HEAD", "hooksy", "objects")]

    assert all(set(node.reads(plan)) == {CONFIG, LocalRef("HEAD")} for node in hooks)
    assert all(set(node.reads(plan)) == set() for node in others)
    assert all(set(node.writes(plan)) == set() for node in [*hooks, *others])


def test_a_git_path_with_a_line_ending_fails_alone(repo: Git) -> None:
    plan = Plan(repo)
    bad = plan.add(RepositoryPath("git_path", "a\nb"))
    good = plan.add(RepositoryPath("git_path", "HEAD"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is bad
    assert set(dict(raised.value.state.failed)) == {bad}
    assert isinstance(raised.value.__cause__, ValueError)
    assert good.get() == git_path_alone(repo, "HEAD")


@pytest.mark.parametrize("backend", list(Backend))
def test_git_paths_weigh_a_git_under_every_backend(repo: Git, backend: Backend) -> None:
    plan = Plan(Git(repo.directory, backend=backend))
    paths = [RepositoryPath("git_path", "HEAD"), RepositoryPath("git_path", "hooks")]
    one_git = git_client.plan.cost.process_start() + git_client.plan.cost.node_base_cost

    assert paths[0].weight(plan) == one_git
    assert RepositoryPath.group_cost(paths, plan) == one_git + git_client.plan.cost.node_base_cost
    assert RepositoryPath.describe_group(paths, plan) == "git rev-parse"
    assert paths[1].describe() == "RepositoryPath git_path hooks"
    assert RepositoryPath("git_dir").describe() == "RepositoryPath git_dir"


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
        key, values = rng.choice(
            [("branch.a.merge", ["refs/heads/a", "refs/heads/b"]), ("core.editor", ["ed", "vi"])]
        )
        return WriteConfig(ConfigSet(key, rng.choice(values)))
    if kind < 0.65:
        names = ["HEAD", "a", "main", "refs/heads/b", "t", Upstream("a"), Name("HEAD").parent()]
        names += [commits[1], commits[0][:7]]  # an id, and an abbreviated one
        return RevParse(rng.choice(names), symbolic_full_name=rng.random() < 0.2)
    if kind < 0.85:
        patterns = rng.choice(
            [
                (),
                ("refs/heads/",),
                ("refs/heads/a",),
                ("refs/remotes/", "refs/tags/"),
                ("refs/*/a",),
            ]
        )
        return ForEachRef(
            *patterns,
            track=rng.random() < 0.3,
            short_names=rng.random() < 0.3,
            ahead_behind="main" if rng.random() < 0.2 else None,
        )
    if kind < 0.9:
        return Var("GIT_EDITOR")
    return SymbolicRef("refs/remotes/origin/HEAD", short=rng.random() < 0.5)


def run_random_ref_plan(seed: int, git: Git, optimize: bool) -> list[str]:
    """A random plan of random_ref_node, run, then given more and run again: each node's
    outcome."""
    rng = random.Random(seed)
    commits = [rev(git, "HEAD"), rev(git, "HEAD~1")]
    plan = Plan(git, optimize=optimize)
    nodes: list[Node[object]] = []
    for count in (12, 4):
        nodes += [plan.add(random_ref_node(rng, commits)) for _ in range(count)]
        with contextlib.suppress(ExecutionException):
            plan.execute()
    return [outcome(node) for node in nodes]


# Seeds in parts, which the test runners share out: each a few seconds where processes are slow.
@pytest.mark.parametrize("seeds", [range(15), range(15, 30)], ids=str)
def test_reordering_ref_reads_gives_what_program_order_gives(
    repo_templates: RepoTemplates, tmp_path: Path, seeds: range
) -> None:
    def make(directory: Path) -> None:
        make_repo(directory)
        git = Git(directory / "repo")
        with_remotes(git)
        git.write_configs(ConfigSet("branch.a.remote", "origin"))
        symbolic_ref(git, "refs/remotes/origin/HEAD", "refs/remotes/origin/a")

    repo_templates.build("plan-refs", make)
    for seed in seeds:
        copies = [
            Git(repo_templates.copy("plan-refs", tmp_path / f"{seed}-{optimize}") / "repo")
            for optimize in (True, False)
        ]
        reordered = run_random_ref_plan(seed, copies[0], optimize=True)
        in_order = run_random_ref_plan(seed, copies[1], optimize=False)
        assert reordered == in_order, seed


def test_each_node_answers_as_its_typed_function(remotes: Git) -> None:
    symbolic_ref(remotes, "refs/remotes/origin/HEAD", "refs/remotes/origin/a")
    remotes.write_configs(
        ConfigSet("branch.a.remote", "origin"), ConfigSet("branch.a.merge", "refs/heads/a")
    )
    plan = Plan(remotes)
    names = ["HEAD", "a", "origin", Upstream("a"), Peel("main", "tree"), rev(remotes, "main")[:7]]
    ids = [plan.add(RevParse(name)) for name in names]
    full = [plan.add(RevParse(name, symbolic_full_name=True)) for name in names[:4]]
    lists = [
        plan.add(ForEachRef("refs/heads/", track=True, short_names=True, dates=True)),
        plan.add(ForEachRef("refs/remotes/", "refs/heads/*", ahead_behind="main")),
        plan.add(ForEachRef(contains=Ancestor("main", 1), remotes=True, push_track=True)),
    ]
    head = plan.add(SymbolicRef("refs/remotes/origin/HEAD", short=True))
    checked = plan.add(CheckRefFormat("a"))
    ident = plan.add(Var("GIT_COMMITTER_IDENT"))
    top = plan.add(RepositoryPath("show_toplevel"))

    plan.execute()

    assert [node.get() for node in ids] == rev_parse(remotes, *names)
    assert [node.get() for node in full] == rev_parse(remotes, *names[:4], symbolic_full_name=True)
    assert lists[0].get() == for_each_ref(
        remotes, "refs/heads/", track=True, short_names=True, dates=True
    )
    assert lists[1].get() == for_each_ref(
        remotes, "refs/remotes/", "refs/heads/*", ahead_behind="main"
    )
    assert lists[2].get() == for_each_ref(
        remotes, contains=Ancestor("main", 1), remotes=True, push_track=True
    )
    assert head.get() == symbolic_ref(remotes, "refs/remotes/origin/HEAD", short=True)
    assert checked.get() == check_ref_format(remotes, "a")
    assert (ident.get() or "").split(">")[0] == (remotes.var("GIT_COMMITTER_IDENT") or "").split(
        ">"
    )[0]
    assert top.get() == rev_parse(remotes, show_toplevel=True)


def test_the_plans_ref_nodes_dont_shadow_git_clients_names() -> None:
    for name in ("RevParse", "ForEachRef", "SymbolicRef", "CheckRefFormat", "Var"):
        assert name in git_client.plan.__all__
        assert not hasattr(git_client, name)


def test_budgeted_git_paths_split_without_changing_results(
    repo: Git, monkeypatch: pytest.MonkeyPatch, git_calls: list[GitCall]
) -> None:
    names = ["HEAD", "index", "objects", "hooks"]
    expected = [git_path_alone(repo, name) for name in names]
    git_calls.clear()

    def fits(command: Sequence[str | bytes], _env: Mapping[str, str]) -> bool:
        return sum(os.fsdecode(arg) == "--git-path" for arg in command) <= 2

    monkeypatch.setattr("git_client.client._command_fits", fits)
    plan = Plan(repo)
    nodes = [plan.add(RepositoryPath("git_path", name)) for name in names]
    plan.execute()

    assert [node.get() for node in nodes] == expected
    # git_calls also records the four-path attempt that failed preflight.
    assert [call.count("--git-path") for call in git_calls] == [4, 2, 2]
