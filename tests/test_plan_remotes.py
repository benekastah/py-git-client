import contextlib
import os
import random
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Self, override

import pytest
from conftest import git_version_of_tests, make_repo, rev, with_remotes

import git_client.plan.cost
import git_client.plan.remotes
from git_client import (
    Backend,
    ConfigSet,
    FetchRefspec,
    FetchRejectedError,
    Git,
    GitError,
    PushUpdate,
    RefUpdate,
    RemoteError,
    RemoteUrls,
    clone,
    commit,
    for_each_ref,
    push,
    remote_add,
    symbolic_ref,
    update_ref,
)
from git_client.plan import (
    ExecutionException,
    Fetch,
    LsRemote,
    Map,
    Node,
    Plan,
    Push,
    Remote,
    RevParse,
    Value,
    WriteConfig,
)
from git_client.plan.nodes import Effect
from git_client.plan.resources import LocalRef, RemoteRef, RemoteRepository, Resource
from git_client.testing import GitCall, RepoTemplates
from tests.plan_helpers import (
    MoveRef,
    ReadRef,
    git_branch,
    kind_of,
    outcome,
    pushes,
)


def fetch_calls(calls: list[GitCall]) -> list[GitCall]:
    """The fetches among git_calls': each `fetch` once, though git before 2.41 refuses its
    --porcelain, and it runs again without (the refused call left out)."""
    found = [call for call in calls if call[:1] == ["fetch"]]
    if git_version_of_tests() < (2, 41):
        return [call for call in found if "--porcelain" not in call]
    return found


def fetches(calls: list[GitCall]) -> list[list[str]]:
    """The remotes of each fetch among git_calls' (see fetch_calls)."""
    return [call[call.index("--") + 1 :] for call in fetch_calls(calls)]


def ls_remotes(calls: list[GitCall]) -> list[GitCall]:
    """The ls-remotes among git_calls'."""
    return [call for call in calls if call[:1] == ["ls-remote"]]


def at_remote(git: Git, remote: str) -> Git:
    """A client of the bare remote `remote` beside `git`'s repository."""
    return Git(Path(git.directory).parent / f"{remote}.git")


def rewind(git: Git, remote: str, branch: str) -> str:
    """Point `branch` at the bare remote `remote` at main's first commit; its id."""
    first = rev(git, "main~1")
    update_ref(at_remote(git, remote), [RefUpdate(f"refs/heads/{branch}", first)])
    return first


@pytest.fixture(params=[Backend.SMART, Backend.GIT])
def client(request: pytest.FixtureRequest, remotes: Git) -> Git:
    """`remotes`' client under each backend: config (and so the refspecs) read in-process,
    or by git."""
    backend: Backend = request.param
    return Git(remotes.directory, backend=backend)


def test_a_rounds_fetches_alike_are_one_fetch(client: Git, git_calls: list[GitCall]) -> None:
    first = rewind(client, "origin", "a")
    rewind(client, "mirror", "b")
    remote_add(client, "third", "../mirror.git")
    git_calls.clear()
    plan = Plan(client)
    nodes = [plan.add(Fetch(name)) for name in ("origin", "mirror", "third")]

    plan.execute()

    assert fetches(git_calls) == [["origin", "mirror", "third"]]  # in program order
    assert [node.get() for node in nodes] == [None] * 3
    assert rev(client, "refs/remotes/origin/a") == rev(client, "refs/remotes/third/b") == first


def test_fetches_with_refspecs_fetch_head_or_by_url_run_alone_in_program_order(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    symbolic_ref(at_remote(remotes, "mirror"), "HEAD", "refs/heads/a")  # what a URL fetches
    git_calls.clear()
    plan = Plan(remotes)
    plan.add(Fetch("origin"))
    plan.add(Fetch("origin"))  # alike: one fetch of origin
    plan.add(Fetch("mirror", [FetchRefspec("refs/heads/a", "refs/heads/fetched")]))
    plan.add(Fetch("origin", write_fetch_head=True))
    plan.add(Fetch("mirror", write_fetch_head=True))  # FETCH_HEAD: one at a time
    plan.add(Fetch("../mirror.git"))  # which --multiple refuses
    plan.add(Fetch("mirror"))

    plan.execute()

    assert fetches(git_calls) == [
        ["origin"],
        ["mirror", "refs/heads/a:refs/heads/fetched"],
        ["origin"],
        ["mirror"],
        ["../mirror.git"],
        ["mirror"],
    ]
    assert rev(remotes, "refs/heads/fetched") == rev(remotes, "main")


def test_options_are_passed_and_set_their_group(remotes: Git, git_calls: list[GitCall]) -> None:
    update_ref(at_remote(remotes, "origin"), [RefUpdate("refs/heads/a", None)])
    git_calls.clear()
    plan = Plan(remotes)
    plan.add(Fetch("origin", prune=True, tags=False))
    plan.add(Fetch("mirror", tags=True))

    plan.execute()

    calls = fetch_calls(git_calls)
    assert len(calls) == 2
    assert {"--prune", "--no-tags", "--no-write-fetch-head"} <= set(calls[0])
    assert {"--tags", "--no-write-fetch-head"} <= set(calls[1])
    found = RevParse("refs/remotes/origin/a")
    check = Plan(remotes)
    check.add(found)
    check.execute()
    assert found.get() is None  # pruned


@pytest.mark.parametrize("failure", ["unreachable", "rejected"])
def test_a_remote_that_fails_a_batched_fetch_fails_alone(
    remotes: Git, git_calls: list[GitCall], failure: str
) -> None:
    first = rewind(remotes, "origin", "a")
    if failure == "unreachable":
        remote_add(remotes, "bad", "../nowhere.git")
        culprit, error = "bad", RemoteError
    else:  # mirror's tracking refs fast-forward only, and its b went back
        remotes.write_configs(
            ConfigSet("remote.mirror.fetch", "refs/heads/*:refs/remotes/mirror/*")
        )
        rewind(remotes, "mirror", "b")
        # git before 2.41 reports no refs (fetch --porcelain's), so no rejection, but fails.
        culprit, error = (
            "mirror",
            FetchRejectedError if git_version_of_tests() >= (2, 41) else GitError,
        )
    git_calls.clear()
    plan = Plan(remotes)
    good = plan.add(Fetch("origin"))
    bad = plan.add(Fetch(culprit))
    again = plan.add(Fetch("origin"))  # in the group, a run of its own after the culprit's
    later = plan.add(Fetch("origin", after=[bad]))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    # One fetch of both, then each again alone: only the culprit fails, and the plan halts
    # there, so origin's second run doesn't start.
    assert fetches(git_calls) == [["origin", culprit], ["origin"], [culprit]]
    assert raised.value.node is bad
    assert isinstance(raised.value.__cause__, error)
    assert good.get() is None
    assert outcome(again) == outcome(later) == "not run"
    assert raised.value.state.not_run == (again, later)
    assert rev(remotes, "refs/remotes/origin/a") == first

    git_calls.clear()
    if failure == "unreachable":
        remotes.write_configs(ConfigSet("remote.bad.url", "../mirror.git"))
    else:
        remotes.write_configs(
            ConfigSet("remote.mirror.fetch", "+refs/heads/*:refs/remotes/mirror/*")
        )

    plan.execute()  # a retry runs what failed, and what was left

    assert fetches(git_calls) == [[culprit, "origin"], ["origin"]]  # later, after the culprit
    assert again.get() is None and later.get() is None


def test_a_run_of_one_whose_git_fails_fails_its_node(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    remote_add(remotes, "bad", "../nowhere.git")
    git_calls.clear()
    plan = Plan(remotes)
    bad = plan.add(Fetch("bad"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is bad
    assert isinstance(raised.value.__cause__, RemoteError)
    assert fetches(git_calls) == [["bad"]]  # not again: it was alone


def test_a_group_starts_no_run_once_the_plan_aborts(
    remotes: Git, git_calls: list[GitCall], monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = Plan(remotes)
    nodes = [plan.add(Fetch(name)) for name in ("mirror", "origin", "mirror")]
    real = git_client.plan.remotes.fetch

    def aborting(*args: Any, **kwargs: Any) -> Any:
        found = real(*args, **kwargs)
        monkeypatch.setattr(Plan, "aborting", property(lambda self: True))
        return found

    monkeypatch.setattr(git_client.plan.remotes, "fetch", aborting)
    git_calls.clear()

    with contextlib.suppress(ExecutionException):
        plan.execute()

    assert fetches(git_calls) == [["mirror", "origin"]]
    assert [node.done for node in nodes] == [True, True, False]


def test_a_fetch_group_weighs_a_git_a_run(remotes: Git) -> None:
    plan = Plan(remotes)
    start, base = git_client.plan.cost.process_start(), git_client.plan.cost.node_base_cost

    def weight(*remotes: str | Node[str]) -> float:
        return Fetch.group_cost([Fetch(remote) for remote in remotes], plan)

    assert weight("mirror", "origin") == start + 2 * base
    assert weight("mirror", "mirror", "origin") == start + 3 * base
    assert weight("mirror", "origin", "mirror") == 2 * start + 3 * base
    unknown = Map(str, Value(1))  # not run: its remote isn't known
    assert weight("mirror", unknown, "mirror") == start + 3 * base
    assert weight("", "") == 2 * base  # fails before any git starts
    assert weight("mirror", "", "mirror") == start + 3 * base


def tag_only_another_remote_follows(git: Git) -> None:
    """A commit X the repository doesn't have, origin's branch x, and mirror's tag ts, which
    no branch of mirror's reaches: a fetch of mirror follows ts only once X is here (a fetch
    of origin first)."""
    parent = Path(git.directory).parent
    clone(git, str(parent / "origin.git"), parent / "other")
    other = Git(parent / "other")
    commit(other, "X", allow_empty=True, quiet=True)
    push(other, "origin", [PushUpdate("refs/heads/x", "HEAD")])
    push(other, str(parent / "mirror.git"), [PushUpdate("refs/tags/ts", "HEAD")])


@pytest.mark.parametrize("options", ["alike", "unlike"])
@pytest.mark.parametrize("optimize", [True, False])
def test_fetches_that_follow_tags_keep_program_order(
    remotes: Git, options: str, optimize: bool
) -> None:
    tag_only_another_remote_follows(remotes)
    plan = Plan(remotes, optimize=optimize)
    # A write origin's fetch waits for, and mirror's doesn't: so mirror's may run first.
    plan.add(MoveRef("refs/remotes/origin/a", "HEAD~1"))
    plan.add(Fetch("origin"))
    plan.add(Fetch("mirror", prune=options == "unlike"))
    tag = plan.add(ReadRef("refs/tags/ts"))

    plan.execute()

    assert tag.get() is not None  # origin first: X was here when mirror's tags were followed


def test_fetches_alike_that_follow_tags_still_share_a_git(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    tag_only_another_remote_follows(remotes)
    git_calls.clear()
    plan = Plan(remotes)
    plan.add(Fetch("origin"))
    plan.add(Fetch("mirror"))
    tag = plan.add(ReadRef("refs/tags/ts"))

    plan.execute()

    assert fetches(git_calls) == [["origin", "mirror"]]  # in program order
    assert tag.get() is not None


@pytest.mark.parametrize("optimize", [True, False])
def test_a_remote_fetched_again_after_another_is_fetched_again(
    remotes: Git, git_calls: list[GitCall], optimize: bool
) -> None:
    tag_only_another_remote_follows(remotes)
    git_calls.clear()
    plan = Plan(remotes, optimize=optimize)
    plan.add(Fetch("mirror"))
    plan.add(Fetch("mirror"))  # right after: nothing new to fetch
    plan.add(Fetch("origin"))
    plan.add(Fetch("mirror"))  # follows ts, now that origin's fetch brought its commit
    tag = plan.add(ReadRef("refs/tags/ts"))

    plan.execute()

    # A git for each run of remotes none of which repeats one an earlier fetched.
    expected = (
        [["mirror", "origin"], ["mirror"]]
        if optimize
        else [["mirror"]] * 2
        + [
            ["origin"],
            ["mirror"],
        ]
    )
    assert fetches(git_calls) == expected
    assert tag.get() is not None


def test_a_fetch_with_an_empty_remote_fails_alone(remotes: Git) -> None:
    plan = Plan(remotes)
    good = plan.add(Fetch("origin"))
    bad = plan.add(Fetch(""))
    plan.add(Fetch("mirror"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is bad
    assert isinstance(raised.value.__cause__, ValueError)
    assert good.get() is None


def test_a_fetch_waits_for_a_push_to_any_remote_and_reads_after_it_wait_for_it(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    git_branch(remotes, "c")
    update_ref(remotes, [RefUpdate("refs/remotes/mirror/a", rev(remotes, "main~1"))])
    plan = Plan(remotes)
    # The push to origin, which mirror may be, comes first; the fetch then sets mirror's a
    # back, which the read after it sees.
    plan.add(Push("origin", "c"))
    plan.add(Fetch("mirror"))
    tracking = plan.add(ReadRef("refs/remotes/mirror/a"))
    git_calls.clear()

    plan.execute()

    assert [
        call[:1] == ["fetch"]
        for call in git_calls
        if call in pushes(git_calls) + fetch_calls(git_calls)
    ] == [False, True]
    assert tracking.get() == rev(remotes, "main")


def test_a_rounds_ls_remotes_alike_are_one_and_wait_for_a_push(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    git_branch(remotes, "c")
    plan = Plan(remotes)
    before = plan.add(LsRemote("origin", heads=True))
    plan.add(Push("origin", "c"))
    after = [plan.add(LsRemote("origin", heads=True)) for _ in range(2)]
    other = plan.add(LsRemote("mirror", ["a"]))
    symrefs = plan.add(LsRemote(".", ["HEAD"], symrefs=True))  # this repository
    git_calls.clear()

    plan.execute()

    assert len(ls_remotes(git_calls)) == 4  # before; and after the push, three questions
    assert "refs/heads/c" not in before.get().refs
    assert all(node.get().refs["refs/heads/c"] == rev(remotes, "c") for node in after)
    assert after[0].get() == after[1].get() and after[0].get() is not after[1].get()
    assert list(other.get().refs) == ["refs/heads/a"]
    assert symrefs.get().symrefs == {"HEAD": "refs/heads/main"}


def test_an_ls_remote_isnt_ordered_by_a_fetch(remotes: Git, git_calls: list[GitCall]) -> None:
    plan = Plan(remotes)
    plan.add(Fetch("origin", write_fetch_head=True))
    listed = plan.add(LsRemote("origin"))
    git_calls.clear()

    plan.execute()

    kinds = [
        call[0] for call in git_calls if call in ls_remotes(git_calls) + fetch_calls(git_calls)
    ]
    assert kinds == ["ls-remote", "fetch"]  # hoisted: a fetch changes nothing at the remote
    assert "refs/heads/a" in listed.get().refs


def test_a_round_of_remotes_names_asks_each_name_once(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    remotes.write_configs(ConfigSet("remote.mirror.pushurl", "../origin.git"))
    git_calls.clear()
    plan = Plan(remotes)
    origin = plan.add(Remote("origin", fetch_urls=True, push_urls=False))
    both = plan.add(Remote(Value("mirror"), "origin", "mirror", push_urls=False))
    pushing = plan.add(Remote("mirror", fetch_urls=False))
    every = [plan.add(Remote()) for _ in range(2)]
    names = plan.add(Remote(fetch_urls=False, push_urls=False))

    plan.execute()

    get_urls = [call for call in git_calls if call[:2] == ["remote", "get-url"]]
    # Fetch URLs of origin and mirror once; mirror's push URL; every remote's both, once.
    assert len(get_urls) == 2 + 1 + 4
    assert origin.get() == {"origin": RemoteUrls(("../origin.git",), ())}
    assert list(both.get()) == ["mirror", "origin"]
    assert pushing.get() == {"mirror": RemoteUrls((), ("../origin.git",))}
    assert every[0].get() == every[1].get()
    assert every[0].get()["mirror"] == RemoteUrls(("../mirror.git",), ("../origin.git",))
    assert list(names.get()) == ["mirror", "origin"]


def test_a_remote_that_doesnt_exist_fails_its_node_alone(remotes: Git) -> None:
    plan = Plan(remotes)
    good = plan.add(Remote("origin"))
    bad = plan.add(Remote("nowhere"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is bad
    assert list(good.get()) == ["origin"]


def test_a_remote_with_names_needs_urls_to_ask() -> None:
    with pytest.raises(ValueError, match="no URLs"):
        Remote("origin", fetch_urls=False, push_urls=False)


def test_a_remote_read_waits_for_a_config_write(remotes: Git) -> None:
    plan = Plan(remotes)
    plan.add(WriteConfig(ConfigSet("remote.origin.url", "../mirror.git")))
    read = plan.add(Remote("origin", push_urls=False))

    plan.execute()

    assert read.get() == {"origin": RemoteUrls(("../mirror.git",), ())}


def test_what_a_remote_has_any_push_writes() -> None:
    # A name and a URL, or two names, may be one repository.
    assert RemoteRepository("origin").overlaps(RemoteRef("../mirror.git", "refs/heads/a"))
    assert not RemoteRepository("origin").overlaps(LocalRef("refs/remotes/origin/a"))


def test_which_nodes_run_hooks() -> None:
    assert Fetch.runs_hooks
    assert not (LsRemote.runs_hooks or Remote.runs_hooks)
    assert Fetch.commute_class != Push.commute_class


def test_fetches_batch_whatever_the_hooks(remotes: Git, git_calls: list[GitCall]) -> None:
    git_calls.clear()
    plan = Plan(remotes, safe_hooks=False)
    for name in ("origin", "mirror"):
        plan.add(Fetch(name))

    plan.execute()

    assert fetches(git_calls) == [["origin", "mirror"]]


def random_remote_node(rng: random.Random, nodes: list[Node[object]]) -> Node[object]:
    """A random fetch (of origin, mirror, or both their names; with a refspec, prune or tags at
    times), ls-remote, read of the remotes, push, move of a remote's or the repository's
    branch, change of a refspec, or read of a ref the fetches write (after an earlier node, at
    times)."""
    after = [n for n in nodes if rng.random() < 0.1]
    name = rng.choice(["origin", "mirror"])
    kind = rng.random()
    if kind < 0.45:
        refspecs = (
            [FetchRefspec("refs/heads/b", "refs/heads/fetched")] if rng.random() < 0.1 else []
        )
        return Fetch(
            name,
            refspecs,
            prune=rng.random() < 0.2,
            tags=rng.choice([None, None, None, None, True, False]),
            write_fetch_head=rng.random() < 0.1,
            after=after,
        )
    if kind < 0.52:
        return LsRemote(name, heads=rng.random() < 0.5)
    if kind < 0.56:
        return Remote(name)
    if kind < 0.6:
        return Push(name, rng.choice("ac"), force=True, after=after)
    if kind < 0.68:
        return MoveRemote(name, rng.choice("abd"), rng.choice(["main", "main~1", None]))
    if kind < 0.72:
        return MoveRef("refs/heads/c", rng.choice(["HEAD", "HEAD~1"]), after=after)
    if kind < 0.76:
        spec = rng.choice(["+refs/heads/*:refs/remotes/mirror/*", "+refs/heads/a:refs/remotes/m/a"])
        return WriteConfig(ConfigSet("remote.mirror.fetch", spec), after=after)
    ref = rng.choice(
        [
            "refs/remotes/origin/a",
            "refs/remotes/mirror/b",
            "refs/remotes/mirror/d",
            "refs/remotes/m/a",
            "refs/heads/fetched",
            "refs/tags/v1",
            "FETCH_HEAD",
        ]
    )
    return ReadRef(ref, after=after)


class MoveRemote(Effect[None]):
    """Points a branch at a bare remote beside the repository at what a name of the
    repository's (git's syntax) names, or deletes it: as someone else's push would, declared as
    a push."""

    def __init__(self, remote: str, branch: str, to: str | None) -> None:
        super().__init__()
        self.remote, self.ref, self.to = remote, f"refs/heads/{branch}", to

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return (RemoteRef(self.remote, self.ref),)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node in nodes:
            target = rev(plan.git, node.to) if node.to else None
            update_ref(at_remote(plan.git, node.remote), [RefUpdate(node.ref, target)])
            plan.set_result(node, None)


def local_refs(git: Git) -> list[tuple[str, str]]:
    """Each of the repository's refs, and where it points."""
    return [(name, ref.object) for name, ref in for_each_ref(git).items()]


# Seeds in parts, which the test runners share out: each a few seconds where processes are slow.
@pytest.mark.parametrize("seeds", [range(15), range(15, 30)], ids=str)
@pytest.mark.parametrize("backend", [Backend.SMART, Backend.GIT])
def test_reordering_fetches_gives_what_program_order_gives(
    repo_templates: RepoTemplates,
    tmp_path: Path,
    backend: Backend,
    git_calls: list[GitCall],
    seeds: range,
) -> None:
    def make(directory: Path) -> None:
        make_repo(directory)
        git = Git(directory / "repo")
        with_remotes(git)
        git_branch(git, "c", "HEAD~1")
        for name in ("origin", "mirror"):
            update_ref(at_remote(git, name), [RefUpdate("refs/tags/v1", rev(git, "main"))])

    repo_templates.build("plan-fetch-remotes", make)
    compared = together = 0
    for seed in seeds:
        results: list[tuple[list[str], list[tuple[str, str]]]] = []
        for optimize in (False, True):
            copy = repo_templates.copy("plan-fetch-remotes", tmp_path / f"{seed}-{optimize}")
            git = Git(copy / "repo", backend=backend)
            rng = random.Random(seed)
            plan = Plan(git, optimize=optimize)
            git_calls.clear()
            nodes: list[Node[object]] = []
            for _ in range(14):
                nodes.append(plan.add(random_remote_node(rng, nodes)))
            failed = False
            try:
                plan.execute()
            except ExecutionException:
                failed = True
            results.append(([outcome(node) for node in nodes], local_refs(git)))
            assert plan.optimized_cost <= plan.initial_cost, seed
            if optimize and not failed:
                together += any("--multiple" in call for call in git_calls)
            if failed:
                break
        else:
            in_order, reordered = results
            assert reordered[1] == in_order[1], seed
            for node, got, expected in zip(nodes, reordered[0], in_order[0], strict=True):
                if isinstance(node, Push):  # a repeat reports the first's report
                    assert kind_of(got) == kind_of(expected), seed
                else:
                    assert got == expected, seed
            compared += 1
    assert compared >= len(seeds) // 2
    assert together  # fetches of two remotes in one git, in some


@pytest.mark.parametrize("invalid", [False, True])
def test_budgeted_fetches_split_the_remote_list(
    remotes: Git, monkeypatch: pytest.MonkeyPatch, git_calls: list[GitCall], invalid: bool
) -> None:
    def fits(command: Sequence[str | bytes], _env: Mapping[str, str]) -> bool:
        return "--multiple" not in map(os.fsdecode, command)

    monkeypatch.setattr("git_client.client._command_fits", fits)
    plan = Plan(remotes)
    first = plan.add(Fetch("origin"))
    second = plan.add(Fetch("mirror"))

    if invalid:
        blank = plan.add(Fetch(""))
        with pytest.raises(ExecutionException) as caught:
            plan.execute()
        assert set(caught.value.failures) == {blank}
        assert isinstance(blank.error, ValueError)
    else:
        plan.execute()

    assert (first.get(), second.get()) == (None, None)
    # On 2.41+, fetches includes the oversized --porcelain attempt before launch.
    assert [names for names in fetches(git_calls) if len(names) == 1] == [["origin"], ["mirror"]]
