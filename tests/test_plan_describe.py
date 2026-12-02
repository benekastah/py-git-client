import functools
import re
import time
from pathlib import PureWindowsPath

import pytest

from git_client import (
    Ancestor,
    Backend,
    ConfigSet,
    ConfigUnset,
    CreateBranch,
    CurrentBranch,
    Git,
    Head,
    MoveBranch,
    RefUpdate,
    SetUpstream,
    Upstream,
)
from git_client.plan import (
    BranchCreate,
    BranchDelete,
    BranchMove,
    BranchSetUpstream,
    Commit,
    ConfigValue,
    ExecutionException,
    Fetch,
    ForEachRef,
    LsRemote,
    Map,
    Node,
    Plan,
    Push,
    ReadObject,
    Rebase,
    Reset,
    RevParse,
    Sequence,
    Status,
    Switch,
    SymbolicRef,
    SymbolicRefWrite,
    UpdateRef,
    WorktreeAdd,
    WorktreeRemove,
    WriteConfig,
)
from git_client.plan.nodes import shown
from git_client.testing import GitCall
from tests.plan_helpers import (
    PUSH,
    Interrupting,
    Take,
    git_branch,
    interleaved_pushes,
    known_inputs_plan,
)


def pushes_plan(git: Git) -> Plan:
    """Pushes of x, y and z to origin, and an atomic one of a to mirror."""
    for name in "xyza":
        git_branch(git, name)
    plan = Plan(git)
    for name in "xyz":
        plan.add(Push("origin", name))
    plan.add(Push("mirror", "a", atomic=True))
    return plan


def ran(plan: Plan) -> str:
    """What the plan says it ran, as it would have said it before: without outcomes."""
    found = re.sub(r": (ok|not run|interrupted|failed: \w+)$", "", str(plan), flags=re.MULTILINE)
    return found.replace("Plan\n", "Plan (predicted)\n", 1)


def test_a_plan_shows_what_it_will_run_then_what_it_ran(remotes: Git) -> None:
    plan = pushes_plan(remotes)

    before = str(plan)
    plan.execute()

    assert before == (
        "Plan (predicted)\n"
        "  Batch: git push origin\n"
        "    Push x to origin\n"
        "    Push y to origin\n"
        "    Push z to origin\n"
        "  Push a to mirror --atomic"
    )
    assert str(plan) == (
        "Plan\n"
        "  Batch: git push origin\n"
        "    Push x to origin: ok\n"
        "    Push y to origin: ok\n"
        "    Push z to origin: ok\n"
        "  Push a to mirror --atomic: ok"
    )


@pytest.mark.parametrize("described", [True, False])
def test_describing_a_plan_runs_no_git_and_changes_nothing_it_runs(
    remotes: Git, git_calls: list[GitCall], described: bool
) -> None:
    plan = pushes_plan(remotes)
    git_calls.clear()

    if described:
        str(plan)
        assert git_calls == []
    plan.execute()

    assert [call[len(PUSH) :] for call in git_calls] == [
        ["--", "origin", *(f"refs/heads/{name}:refs/heads/{name}" for name in "xyz")],
        ["--atomic", "--", "mirror", "refs/heads/a:refs/heads/a"],
    ]


def test_groups_run_at_once_in_threads_are_shown_in_parallel(remotes: Git) -> None:
    # Which pushes may run at once depends on the remotes' refspecs, a probe reads first:
    # the prediction can't know, and says so.
    plan = interleaved_pushes(remotes)

    before = str(plan)
    plan.execute()

    assert before == (
        "Plan (predicted)\n"
        "  Push c to origin\n"
        "  Push x to mirror\n"
        "  Push d to origin\n"
        "  Push y to mirror\n"
        "  Push e to origin\n"
        "  (it may run more at once: what its probes read may let it)"
    )
    assert str(plan) == (
        "Plan\n"
        "  Parallel\n"
        "    Batch: git push origin\n"
        "      Push c to origin: ok\n"
        "      Push d to origin: ok\n"
        "      Push e to origin: ok\n"
        "    Batch: git push mirror\n"
        "      Push x to mirror: ok\n"
        "      Push y to mirror: ok"
    )


def name_copy(head: str) -> RefUpdate:
    return RefUpdate("refs/heads/copy", head)


def test_a_value_from_a_result_is_a_placeholder_and_runs_alone_in_the_prediction(
    repo: Git,
) -> None:
    plan = Plan(repo)
    head = plan.add(RevParse("HEAD"))
    plan.add(UpdateRef(Map(name_copy, head)))
    plan.add(ConfigValue("user.name"))
    plan.add(ConfigValue("user.email"))

    before = str(plan)
    plan.execute()

    # Not known till the RevParse has run, the update may conflict with anything after it.
    assert before == (
        "Plan (predicted)\n"
        "  RevParse HEAD\n"
        "  Map name_copy(<RevParse HEAD>)  (it may add reads)\n"
        "  UpdateRef <Map name_copy(<RevParse HEAD>)>  (alone: its inputs haven't run)\n"
        "  Batch: in-process\n"
        "    ConfigValue user.name\n"
        "    ConfigValue user.email"
    )
    # Once it is, the reads go first, and each value is shown as it was.
    assert str(plan) == (
        "Plan\n"
        "  RevParse HEAD: ok\n"
        f"  Map name_copy({head.get()}): ok\n"
        "  Batch: in-process\n"
        "    ConfigValue user.name: ok\n"
        "    ConfigValue user.email: ok\n"
        f"  UpdateRef refs/heads/copy {head.get()}: ok"
    )


def test_a_failure_shows_its_error_and_what_didnt_run(remotes: Git) -> None:
    plan = Plan(remotes)
    plan.add(ConfigValue("user.name"))
    missing = plan.add(Push("origin", "missing"))
    plan.add(Push("mirror", "a", after=[missing]))

    with pytest.raises(ExecutionException):
        plan.execute()

    assert str(plan) == (
        "Plan\n"
        "  ConfigValue user.name: ok\n"
        "  Push missing to origin: failed: GitError\n"
        "  Push a to mirror: not run"
    )


def test_a_retry_adds_what_it_ran(remotes: Git) -> None:
    plan = Plan(remotes)
    missing = plan.add(Push("origin", "missing"))
    with pytest.raises(ExecutionException):
        plan.execute()
    git_branch(remotes, "missing")

    plan.execute()

    assert str(plan) == (
        "Plan\n  Push missing to origin: failed: GitError\n  Push missing to origin: ok"
    )
    assert missing.done


def test_an_interrupted_node_says_so(repo: Git) -> None:
    cells: dict[str, int] = {}
    plan = Plan(repo)
    plan.add(Take(cells, "x"))
    plan.add(Interrupting())
    plan.add(Take(cells, "y"))

    with pytest.raises(KeyboardInterrupt):
        plan.execute()

    assert str(plan) == "Plan\n  Take: ok\n  Interrupting: interrupted\n  Take: not run"


def test_a_settled_node_says_it_didnt_run(remotes: Git) -> None:
    plan = pushes_plan(remotes)
    plan.add(Push("origin", "x"))  # the same push again: it settles as the first

    plan.execute()

    assert str(plan).endswith("\n  Push x to origin: ok (without running)")


@pytest.mark.parametrize("optimize", [True, False])
@pytest.mark.parametrize("seed", range(20))
def test_a_plan_runs_what_it_predicted_where_the_inputs_are_known(
    repo: Git, seed: int, optimize: bool
) -> None:
    # The prediction is the plan's own choice of rounds, groups and threads, made ahead.
    plan = known_inputs_plan(seed, repo, optimize)
    before = str(plan)

    plan.execute()

    assert ran(plan) == before, seed


HEAD = RevParse("HEAD")


@pytest.mark.parametrize(
    ("node", "text"),
    [
        (
            Rebase("main", CurrentBranch(), update_refs=True),
            "Rebase <ReadHead CurrentBranch()> onto main --update-refs",
        ),
        (Rebase("main", "topic", onto=Ancestor("main", 2)), "Rebase topic onto main~2 from main"),
        (Fetch("origin", prune=True, tags=False), "Fetch origin --prune --no-tags"),
        (
            RevParse(Upstream("main"), symbolic_full_name=True),
            "RevParse main@{upstream} --symbolic-full-name",
        ),
        (ConfigValue("commit.gpgsign").as_bool(), "TypedConfig commit.gpgsign --type=bool"),
        (UpdateRef(RefUpdate("refs/heads/a", "main")), "UpdateRef refs/heads/a main"),
        (
            UpdateRef(RefUpdate("refs/heads/a", None, "main"), Map(name_copy, HEAD)),
            "UpdateRef -d refs/heads/a main <Map name_copy(<RevParse HEAD>)>",
        ),
        (Push("origin", "a", force=True, atomic=True), "Push a to origin --force --atomic"),
        (
            Push("origin", Map(str.lower, HEAD), lease=HEAD),
            "Push <Map str.lower(<RevParse HEAD>)> to origin --force-with-lease=<RevParse HEAD>",
        ),
        (WriteConfig(ConfigSet("a.b", "c")), "WriteConfig a.b=c"),
        (WriteConfig(ConfigUnset("a.b"), scope="global"), "WriteConfig --unset a.b --global"),
        (BranchCreate(CreateBranch("topic", "main")), "BranchCreate topic main"),
        (BranchDelete("topic", force=True), "BranchDelete topic --force"),
        (Switch(create=CreateBranch("topic", Head())), "Switch --create topic"),
        (Reset("main", mode="hard"), "Reset main --hard"),
        (Commit("message", amend=True), "Commit --amend"),
        (ForEachRef("refs/heads/", merged="main"), "ForEachRef refs/heads/ --merged=main"),
        (SymbolicRef("HEAD", short=True), "SymbolicRef HEAD --short"),
        (Status(), "Status"),
        (Sequence("rebase", "continue"), "Sequence rebase --continue"),
        (WorktreeAdd("../wt", "main"), "WorktreeAdd ../wt main"),
        (WorktreeRemove("../wt", force=True), "WorktreeRemove ../wt --force"),
        (BranchMove(MoveBranch("old", "new")), "BranchMove old new"),
        (BranchSetUpstream(SetUpstream("topic", None)), "BranchSetUpstream topic --unset"),
        (SymbolicRefWrite("HEAD", "refs/heads/main"), "SymbolicRefWrite HEAD refs/heads/main"),
        (LsRemote("origin", ["refs/heads/*"]), "LsRemote origin refs/heads/*"),
        (Switch("main", detach=True), "Switch main --detach"),
        (
            Switch("main", warn_ambiguous_refs=False),
            "Switch main -c core.warnAmbiguousRefs=false",
        ),
    ],
)
def test_a_node_says_what_it_does_in_gits_terms(node: Node[object], text: str) -> None:
    assert str(node) == text


def test_a_path_is_described_with_slashes_on_every_system() -> None:
    # As Windows' paths would show otherwise: the description reads the same everywhere.
    assert shown(PureWindowsPath(r"..\wt")) == "../wt"
    assert str(WorktreeRemove(PureWindowsPath(r"..\wt"))) == "WorktreeRemove ../wt"


@pytest.mark.parametrize(
    ("nodes", "backend", "text"),
    [
        (
            [Fetch("origin"), Fetch("upstream")],
            Backend.SMART,
            "git fetch --multiple origin upstream",
        ),
        (
            [BranchDelete("a", force=True), BranchDelete("b", force=True)],
            Backend.SMART,
            "git branch -D",
        ),
        (
            [ConfigValue("a.b").as_bool(), ConfigValue("c.d").as_bool()],
            Backend.SMART,
            "git config --get --type=bool",
        ),
        ([LsRemote("origin"), LsRemote("origin")], Backend.SMART, "git ls-remote origin"),
        ([RevParse("HEAD"), RevParse("main")], Backend.GIT, "git rev-parse"),
        ([RevParse("HEAD"), RevParse("main")], Backend.SMART, "in-process"),
    ],
)
def test_a_batch_says_what_it_runs(
    repo: Git, nodes: list[Node[object]], backend: Backend, text: str
) -> None:
    plan = Plan(Git(repo.directory, backend=backend))

    assert type(nodes[0]).describe_group(nodes, plan) == text


def chains(git: Git, count: int) -> Plan:
    """A plan of `count` chains of a read, an update of a ref to its result and a push of
    the ref: each node of an update and a push alone, after the one before it, in the
    prediction (what it touches isn't known till its read has run)."""
    plan = Plan(git)
    for number in range(count):
        head = plan.add(RevParse("HEAD"))
        update = plan.add(UpdateRef(Map(functools.partial(name_branch, number), head)))
        plan.add(Push("origin", f"chain{number}", after=[update]))
    return plan


def name_branch(number: int, head: str) -> RefUpdate:
    return RefUpdate(f"refs/heads/chain{number}", head)


def test_a_large_plan_is_quick_to_estimate_and_describe(repo: Git) -> None:
    plan = chains(repo, 150)  # 600 nodes, the Maps included: about 450 rounds
    start = time.perf_counter()

    plan.report()
    str(plan)

    # About 0.03s; 1.6s when each round scanned the plan, and each probe ordered it.
    assert time.perf_counter() - start < 2  # generous: Windows' runners are slow


def test_a_plan_with_nothing_to_run_says_so(repo: Git) -> None:
    plan = Plan(repo)

    assert str(plan) == "Plan (predicted)\n  (nothing to run)"
    plan.execute()
    assert str(plan) == "Plan (predicted)\n  (nothing to run)"


def test_a_batch_of_objects_read_by_git_is_a_cat_file(repo: Git) -> None:
    plan = Plan(Git(repo.directory, backend=Backend.GIT))
    nodes = [ReadObject("HEAD"), ReadObject("HEAD~1")]

    assert ReadObject.describe_group(nodes, plan) == "git cat-file --batch-command"


def test_a_node_added_after_describing_is_in_the_next_description(remotes: Git) -> None:
    plan = pushes_plan(remotes)
    str(plan)

    plan.add(Push("origin", "a"))

    assert "\n  Push a to mirror --atomic\n  Push a to origin\n" in str(plan)


def test_a_description_follows_the_plans_settings(remotes: Git) -> None:
    plan = pushes_plan(remotes)
    batched, cost = str(plan), plan.optimized_cost

    plan.optimize = False

    assert str(plan) != batched
    assert "Batch" not in str(plan)
    assert plan.optimized_cost > cost


def test_a_description_follows_an_order_added_to_a_node(remotes: Git) -> None:
    for name in "xy":
        git_branch(remotes, name)
    plan = Plan(remotes)
    x, y = plan.add(Push("origin", "x")), plan.add(Push("origin", "y"))
    batched = str(plan)

    Plan(remotes).sequence(x, y)  # another plan's: y now waits for x in this one too

    assert "Batch" in batched
    assert str(plan) == "Plan (predicted)\n  Push x to origin\n  Push y to origin"
