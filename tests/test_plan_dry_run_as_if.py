"""A dry run answers the reads after the writes it doesn't make as if they had run, where it
can say exactly what they'd do: a fetch's dry run's report, a switch, a reset (see
plan.would_be)."""

from pathlib import Path
from typing import Literal

import pytest
from conftest import rev

from git_client import (
    Ancestor,
    CommitPatches,
    ConfigSet,
    CreateBranch,
    CurrentBranch,
    DetachedHeadError,
    Git,
    Head,
    Peel,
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
    Merge,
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


@pytest.mark.parametrize("optimize", [False, True])
def test_real_run_discards_writes_expanded_from_preview_reads(remotes: Git, optimize: bool) -> None:
    plan = Plan(remotes, optimize=optimize)
    plan.add(Switch("a"))
    head = plan.add(RevParse(Head()))
    writes: list[UpdateRef] = []

    def expand(tip: str) -> UpdateRef:
        write = UpdateRef(RefUpdate(f"refs/heads/expansion-{len(writes)}", tip))
        writes.append(write)
        return write

    plan.add(Map(expand, head, adds_writes=True))
    plan.execute(dry_run=True)
    assert len(writes) == 1

    plan.execute()

    preview, real = writes
    assert not preview.done
    assert real.done
    assert for_each_ref(remotes, "refs/heads/expansion-0") == {}
    assert rev(remotes, "refs/heads/expansion-1") == head.get()


def stripped(lines: list[str]) -> list[str]:
    return [line.strip() for line in lines]


def cast_nodes(nodes: tuple[Node[object], ...] | None) -> tuple[Node[object], ...]:
    assert nodes is not None
    return nodes


def test_reads_after_a_dry_run_fetch_of_refs_it_prunes_or_may_list_stay_unknown(
    remotes: Git,
) -> None:
    made = remote_commit(remotes, "mirror", "a")
    remote_delete(remotes, "mirror", "b")
    plan = Plan(remotes)
    plan.add(Fetch("mirror", prune=True))
    # Which refs a list's patterns keep is git's to say: one that may keep a ref the fetch
    # writes (a remote's HEAD too, which a fetch may set) is unknown.
    listed = plan.add(ForEachRef("refs/remotes/mirror/a"))
    remote = plan.add(ForEachRef("refs/remotes/mirror/"))
    # git would look for a name it pruned under its other names.
    pruned = plan.add(RevParse("refs/remotes/mirror/b"))
    parent = plan.add(RevParse(Ancestor("refs/remotes/mirror/a", 1)))
    # A list that can't hold one runs as it is.
    branches = plan.add(ForEachRef("refs/heads/"))

    plan.execute(dry_run=True)

    assert plan.state().not_run == (listed, remote, pruned)
    assert str(plan).splitlines()[-3:] == [
        "  ForEachRef refs/remotes/mirror/a: not run, after Fetch mirror --prune",
        "  ForEachRef refs/remotes/mirror/: not run, after Fetch mirror --prune",
        "  RevParse refs/remotes/mirror/b: not run, after Fetch mirror --prune",
    ]
    assert parent.get() == rev(remotes, "refs/remotes/mirror/a")
    assert branches.get() == for_each_ref(remotes, "refs/heads/")
    assert made != rev(remotes, "refs/remotes/mirror/a")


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


def test_dry_run_head_waits_for_a_map_to_add_its_switch(remotes: Git) -> None:
    original = rev(remotes, "HEAD")
    before = repository(remotes)
    plan = Plan(remotes, optimize=False)
    plan.add(Switch(rev(remotes, "HEAD~1"), detach=True))
    plan.add(Map(lambda: Switch(original, detach=True), adds_writes=True))
    head = plan.add(RevParse(Head()))

    plan.execute(dry_run=True)

    assert head.get() == original
    assert repository(remotes) == before


def test_head_after_a_dry_run_switch_to_a_new_branch_is_its_start(remotes: Git) -> None:
    plan = Plan(remotes)
    plan.add(Switch(create=CreateBranch("new", "b")))
    head = plan.add(RevParse(Head()))
    created = plan.add(RevParse("refs/heads/new"))
    named = plan.add(RevParse("refs/heads/new", symbolic_full_name=True))
    plan.add(Push("origin", CurrentBranch()))

    plan.execute(dry_run=True)

    assert "  Push new to origin: would run" in str(plan).splitlines()
    assert named.get() == "refs/heads/new"
    assert head.get() == rev(remotes, "b")
    assert created.get() == rev(remotes, "b")
    assert rev(remotes, "HEAD") == rev(remotes, "main")
    assert for_each_ref(remotes, "refs/heads/new") == {}


def test_a_dry_run_switch_that_detaches_leaves_no_current_branch(remotes: Git) -> None:
    plan = Plan(remotes)
    plan.add(Switch("refs/heads/b", detach=True))
    branch = plan.add(Push("origin", CurrentBranch()))
    head = plan.add(RevParse(Head()))

    with pytest.raises(ExecutionException) as raised:
        plan.execute(dry_run=True)

    assert isinstance(raised.value.__cause__, DetachedHeadError)
    assert branch in plan.state().not_run
    assert head.get() == rev(remotes, "b")


@pytest.mark.parametrize("operation", ["detach", "create", "reset"])
def test_dry_run_cannot_predict_a_tree_as_the_head(
    remotes: Git, operation: Literal["detach", "create", "reset"]
) -> None:
    target = Peel(Head(), "tree")
    plan = Plan(remotes)
    match operation:
        case "detach":
            plan.add(Switch(target, detach=True))
        case "create":
            plan.add(Switch(create=CreateBranch("new", target)))
        case "reset":
            plan.add(Reset(target))
    head = plan.add(RevParse(Head()))

    plan.execute(dry_run=True)

    assert not head.done


def test_fast_forward_merge_predicts_a_fetched_tip(remotes: Git) -> None:
    target = remote_commit(remotes, "origin", "a")
    before = repository(remotes)
    plan = Plan(remotes)
    plan.add(Fetch("origin"))
    plan.add(Merge("refs/remotes/origin/a", ff="only"))
    tip = plan.add(RevParse("refs/heads/main"))
    head = plan.add(RevParse(Head()))

    plan.execute(dry_run=True)

    assert tip.get() == head.get() == target
    assert repository(remotes) == before


def test_head_after_a_dry_run_switch_and_reset_uses_the_last_tip(remotes: Git) -> None:
    start, target = rev(remotes, "main"), rev(remotes, "main~1")
    plan = Plan(remotes)
    plan.add(Switch(start, detach=True))
    plan.add(Reset(target, mode="hard"))
    head = plan.add(RevParse(Head()))

    plan.execute(dry_run=True)

    assert head.get() == target
    assert rev(remotes, "HEAD") == start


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


def test_history_after_a_dry_run_switch_reads_as_after_it_unless_config_follows_branches(
    remotes: Git,
) -> None:
    # git reads config there, which `includeIf "onbranch:"` would make the branch's.
    def plan_of(git: Git) -> tuple[Plan, Node[object]]:
        plan = Plan(git)
        plan.add(Switch("a"))
        return plan, plan.add(IsAncestor("refs/heads/b", "refs/heads/a"))

    plan, read = plan_of(remotes)
    plan.execute(dry_run=True)
    assert read.get() is True
    assert (
        "  IsAncestor refs/heads/b refs/heads/a: ok (as after Switch a)" in str(plan).splitlines()
    )

    remotes.write_configs(ConfigSet("includeIf.onbranch:a.path", "a.config"))
    plan, read = plan_of(remotes)
    plan.execute(dry_run=True)
    assert not read.done
    assert (
        "  IsAncestor refs/heads/b refs/heads/a: not run, after Switch a" in str(plan).splitlines()
    )


def test_a_listing_after_a_dry_run_switch_stays_unknown(remotes: Git) -> None:
    # Its HEAD marker would move.
    plan = Plan(remotes)
    plan.add(Switch("a"))
    listed = plan.add(ForEachRef("refs/heads/"))

    plan.execute(dry_run=True)

    assert not listed.done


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
