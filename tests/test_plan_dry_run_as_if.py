"""A dry run answers the reads after the writes it doesn't make as if they had run, where it
can say exactly what they'd do: a fetch's dry run's report, a switch, a reset (see
plan.would_be)."""

from pathlib import Path

import pytest
from conftest import rev

from git_client import (
    Ancestor,
    CommitPatches,
    CreateBranch,
    CurrentBranch,
    DetachedHeadError,
    Git,
    Head,
    Ref,
    RefUpdate,
    Revisions,
    commit_tree,
    config_list,
    for_each_ref,
    status,
    update_ref,
)
from git_client.plan import (
    Commit,
    ExecutionException,
    Fetch,
    ForEachRef,
    IsAncestor,
    Map,
    MergeTree,
    Node,
    PatchId,
    Plan,
    Push,
    Rebase,
    Reset,
    RevParse,
    Switch,
    UpdateRef,
)
from git_client.testing import GitCall

pytestmark = pytest.mark.needs_git(2, 41, reason="for fetch --porcelain")


def remote_commit(git: Git, remote: str, branch: str, message: str = "new\n") -> str:
    """A commit only `remote` has, on its `branch`, on what the branch was."""
    there = Git(Path(git.directory).parent / f"{remote}.git")
    tip = rev(there, f"refs/heads/{branch}")
    made = commit_tree(there, rev(there, f"{tip}^{{tree}}"), [tip], message)
    update_ref(there, [RefUpdate(f"refs/heads/{branch}", made)])
    return made


def remote_delete(git: Git, remote: str, branch: str) -> None:
    there = Git(Path(git.directory).parent / f"{remote}.git")
    update_ref(there, [RefUpdate(f"refs/heads/{branch}", None)])


def repository(git: Git) -> tuple[object, ...]:
    """What a dry run mustn't change: the refs, the config, FETCH_HEAD, the worktree."""
    fetch_head = Path(git.directory) / ".git" / "FETCH_HEAD"
    return (
        for_each_ref(git),
        rev(git, "HEAD"),
        config_list(git),
        fetch_head.exists(),
        status(git, untracked="all").entries,
    )


def tracked(refs: dict[str, Ref]) -> dict[str, str]:
    """The refs, but a remote's HEAD, which a real fetch may set (followRemoteHEAD)."""
    return {name: ref.object for name, ref in refs.items() if not name.endswith("/HEAD")}


def test_the_reads_after_a_dry_run_fetch_answer_as_after_it(
    remotes: Git, git_calls: list[GitCall]
) -> None:
    # git-stack's sync: a fetch, each branch's checks against its remote's new tip, a Map
    # deciding from them, the writes it decides.
    made = remote_commit(remotes, "mirror", "a")
    before = repository(remotes)
    plan = Plan(remotes)
    plan.add(Fetch("mirror"))
    reads: dict[str, list[Node[object]]] = {}
    for name in "ab":
        local, there = f"refs/heads/{name}", f"refs/remotes/mirror/{name}"
        reads[name] = [
            plan.add(IsAncestor(local, there)),
            plan.add(MergeTree((local, there))),
            plan.add(PatchId(CommitPatches(Revisions(there, exclude=local)))),
            plan.add(RevParse(there)),
        ]
    origin = plan.add(RevParse("refs/remotes/origin/a"))  # a ref the fetch wouldn't move
    decided: list[str] = []

    def decide(a_behind: bool, a_tip: str, b_behind: bool, b_tip: str) -> list[Node[object]]:
        decided.append(a_tip)
        behind = {"a": (a_behind, a_tip), "b": (b_behind, b_tip)}
        return [
            UpdateRef(RefUpdate(f"refs/heads/{name}", tip))
            for name, (is_behind, tip) in behind.items()
            if is_behind and tip != rev(remotes, f"refs/heads/{name}")
        ]

    decision = plan.add(
        Map(decide, reads["a"][0], reads["a"][3], reads["b"][0], reads["b"][3], adds_writes=True)
    )

    git_calls.clear()
    plan.execute(dry_run=True)

    lines = str(plan).splitlines()
    assert lines[1].startswith("  Fetch mirror: would update refs/remotes/mirror/a")
    assert all(node.done for each in reads.values() for node in each)
    assert reads["a"][3].get() == made
    assert reads["a"][0].get() is True
    assert "RevParse refs/remotes/mirror/a: ok (as after Fetch mirror)" in stripped(lines)
    assert origin.get() == rev(remotes, "refs/remotes/origin/a")
    [update] = cast_nodes(decision.added)
    assert update in plan.state().would_run
    assert f"UpdateRef refs/heads/a {made}: would run" in stripped(lines)
    assert repository(remotes) == before
    assert [call for call in git_calls if "update-ref" in call] == []
    dry = {name: [node.get() for node in each] for name, each in reads.items()}

    plan.execute()  # for real: it fetches, and asks the reads again

    assert {name: [node.get() for node in each] for name, each in reads.items()} == dry
    assert decided == [made, made]
    assert rev(remotes, "refs/heads/a") == made


def stripped(lines: list[str]) -> list[str]:
    return [line.strip() for line in lines]


def cast_nodes(nodes: tuple[Node[object], ...] | None) -> tuple[Node[object], ...]:
    assert nodes is not None
    return nodes


def test_a_listing_after_a_dry_run_fetch_has_its_new_and_pruned_refs(remotes: Git) -> None:
    made = remote_commit(remotes, "mirror", "a")
    there = Git(Path(remotes.directory).parent / "mirror.git")
    update_ref(there, [RefUpdate("refs/heads/c", made)])
    remote_delete(remotes, "mirror", "b")
    patterns = ("refs/remotes/mirror/a", "refs/remotes/mirror/b", "refs/remotes/mirror/c")
    plan = Plan(remotes)
    plan.add(Fetch("mirror", prune=True))
    listed = plan.add(ForEachRef(*patterns))
    pruned = plan.add(RevParse("refs/remotes/mirror/b"))
    parent = plan.add(RevParse(Ancestor("refs/remotes/mirror/a", 1)))

    plan.execute(dry_run=True)

    assert tracked(listed.get()) == {
        "refs/remotes/mirror/a": made,
        "refs/remotes/mirror/c": made,
    }
    # git would look for a name it pruned under its other names: unknown.
    assert pruned in plan.state().not_run
    assert parent.get() == rev(remotes, "refs/remotes/mirror/a")
    dry = listed.get()

    plan.execute()

    assert listed.get() == dry
    assert dry == for_each_ref(remotes, *patterns)


def test_a_listing_that_may_hold_a_remotes_head_stays_unknown(remotes: Git) -> None:
    # A fetch may set a remote's HEAD (followRemoteHEAD), which its dry run doesn't report.
    remote_commit(remotes, "mirror", "a")
    plan = Plan(remotes)
    plan.add(Fetch("mirror"))
    listed = plan.add(ForEachRef("refs/remotes/mirror/"))

    plan.execute(dry_run=True)

    assert str(plan).splitlines()[-1] == (
        "  ForEachRef refs/remotes/mirror/: not run, after Fetch mirror"
    )
    assert not listed.done


def test_head_after_a_dry_run_switch_is_the_branchs(remotes: Git) -> None:
    moved = commit_tree(remotes, rev(remotes, "main^{tree}"), [rev(remotes, "a")], "on a\n")
    update_ref(remotes, [RefUpdate("refs/heads/a", moved)])
    before = repository(remotes)
    plan = Plan(remotes)
    plan.add(Switch("a"))
    push = plan.add(Push("origin", CurrentBranch()))
    head = plan.add(RevParse(Head()))

    plan.execute(dry_run=True)

    assert head.get() == moved
    assert push in plan.state().would_run
    lines = str(plan).splitlines()
    assert "  ReadHead CurrentBranch(): ok (as after Switch a)" in lines
    assert "  Push a to origin: would run" in lines
    assert repository(remotes) == before


def test_head_after_a_dry_run_switch_to_a_new_branch_is_its_start(remotes: Git) -> None:
    plan = Plan(remotes)
    plan.add(Switch(create=CreateBranch("new", "b")))
    branch = plan.add(RevParse("HEAD", symbolic_full_name=True))
    head = plan.add(RevParse(Head()))
    created = plan.add(RevParse("refs/heads/new"))

    plan.execute(dry_run=True)

    assert branch.get() == "refs/heads/new"
    assert head.get() == rev(remotes, "b")
    assert created.get() == rev(remotes, "b")
    assert rev(remotes, "HEAD") == rev(remotes, "main")
    assert for_each_ref(remotes, "refs/heads/new") == {}


def test_a_dry_run_switch_that_detaches_leaves_no_current_branch(remotes: Git) -> None:
    plan = Plan(remotes)
    plan.add(Switch("refs/heads/b", detach=True))
    branch = plan.add(Push("origin", CurrentBranch()))
    symbolic = plan.add(RevParse("HEAD", symbolic_full_name=True))
    head = plan.add(RevParse(Head()))

    with pytest.raises(ExecutionException) as raised:
        plan.execute(dry_run=True)

    assert isinstance(raised.value.__cause__, DetachedHeadError)
    assert branch in plan.state().not_run
    assert symbolic.get() == "HEAD"
    assert head.get() == rev(remotes, "b")


def test_head_after_a_dry_run_reset_is_its_commit(remotes: Git) -> None:
    first = rev(remotes, "main~1")
    plan = Plan(remotes)
    plan.add(Reset(first, mode="hard"))
    head = plan.add(RevParse(Head()))
    main = plan.add(RevParse("refs/heads/main"))

    plan.execute(dry_run=True)

    assert (head.get(), main.get()) == (first, first)
    assert rev(remotes, "main") != first


def test_after_a_dry_run_commit_only_the_branch_is_known(remotes: Git) -> None:
    plan = Plan(remotes)
    plan.add(Commit("planned", allow_empty=True))
    push = plan.add(Push("origin", CurrentBranch()))
    head = plan.add(RevParse(Head()))

    plan.execute(dry_run=True)

    lines = str(plan).splitlines()
    assert push in plan.state().would_run
    assert "  Push main to origin: would run" in lines
    assert not head.done
    assert "  ReadHead Head(): not run, after Commit --allow-empty" in lines


def test_a_listing_after_a_dry_run_switch_marks_the_branch_switched_to(remotes: Git) -> None:
    plan = Plan(remotes)
    plan.add(Switch("a"))
    listed = plan.add(ForEachRef("refs/heads/"))

    plan.execute(dry_run=True)

    assert [name for name, ref in listed.get().items() if ref.head] == ["refs/heads/a"]
    assert tracked(listed.get()) == tracked(for_each_ref(remotes, "refs/heads/"))


def test_head_after_a_dry_run_switch_git_would_make_a_branch_for_stays_unknown(
    remotes: Git,
) -> None:
    # No branch "c": git would make one of a remote's (checkout.guess), or fail.
    plan = Plan(remotes)
    plan.add(Switch("c"))
    head = plan.add(RevParse(Head()))

    plan.execute(dry_run=True)

    assert not head.done
    assert "  ReadHead Head(): not run, after Switch c" in str(plan).splitlines()


def test_the_branch_after_a_dry_run_rebase_is_the_one_rebased(remotes: Git) -> None:
    plan = Plan(remotes)
    plan.add(Rebase("main", "b"))
    push = plan.add(Push("origin", CurrentBranch()))
    head = plan.add(RevParse(Head()))

    plan.execute(dry_run=True)

    assert "  Push b to origin: would run" in str(plan).splitlines()
    assert push in plan.state().would_run
    assert not head.done  # the rebase would move b to commits it would make
