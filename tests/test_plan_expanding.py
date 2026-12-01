"""Maps that add nodes to their plan (Map's `fn` returning nodes): conditions and loops."""

# So the checks fail if a type error a test expects (an ignore below) goes away:
# pyright: reportUnnecessaryTypeIgnoreComment=true
import functools
from collections.abc import Sequence
from typing import Any, assert_type, override

import pytest
from conftest import rev

from git_client import (
    Ancestor,
    Backend,
    CommitPatches,
    Git,
    IndexEntry,
    Peel,
    PushStatus,
    RefUpdate,
    Revisions,
    TemporaryIndex,
    commit_tree,
    hash_object,
    patch_id,
    read_tree,
    rev_parse,
    update_index,
    update_ref,
    write_tree,
)
from git_client.plan import (
    ExecutionException,
    IsAncestor,
    Map,
    Node,
    PatchId,
    Plan,
    PlanError,
    Push,
    RevParse,
    UpdateRef,
    Value,
)
from git_client.testing import GitCall
from tests.plan_helpers import Broken, Put, Take, fail

# A branch's patches past main, as git-stack reads those of a branch that hasn't landed.
Patches = list[tuple[str, str]]


def branch_off_main(git: Git, name: str, path: str) -> None:
    """A branch `name` of one commit on main, adding the file `path`."""
    [main] = rev_parse(git, "main")
    assert main is not None
    [blob] = hash_object(git, [f"{name}\n".encode()], write=True)
    with TemporaryIndex(git) as index:
        read_tree(git, Peel(main, "tree"), index=index)
        update_index(git, [IndexEntry("100644", blob, path)], index=index)
        tree = write_tree(git, index=index)
    update_ref(git, [RefUpdate(f"refs/heads/{name}", commit_tree(git, tree, [main], name))])


def patches_unless_landed(branch: str, landed: bool) -> list[PatchId]:
    """The branch's patches past main, as a PatchId to add, unless it has landed: none."""
    return [] if landed else [PatchId(CommitPatches(Revisions(branch, exclude="main")))]


@pytest.mark.parametrize("backend", [Backend.SMART, Backend.GIT])
def test_a_map_adds_a_node_where_a_read_says_so_and_a_round_batches_them(
    repo: Git, git_calls: list[GitCall], backend: Backend
) -> None:
    for name in ("x", "y"):
        branch_off_main(repo, name, name)
    update_ref(repo, [RefUpdate("refs/heads/landed", "main")])
    git = Git(repo.directory, backend=backend)
    plan = Plan(git)
    patches: dict[str, Map[list[Patches]]] = {}
    for branch in ("landed", "x", "y"):  # as a tool writes it: a branch at a time
        landed = IsAncestor(branch, "main")
        patches[branch] = plan.add(Map(functools.partial(patches_unless_landed, branch), landed))
    git_calls.clear()

    plan.execute()

    # The ancestry reads hoist past the Maps before them, which add only reads; then the
    # Maps run, and the patch ids they add are one round's: one git patch-id.
    ran = [command(call) for call in git_calls]
    assert ran.count("patch-id") == 1
    # A log each walk, or libgit2 walks them, and one diff-tree diffs their commits.
    by_git = backend is Backend.GIT
    assert (ran.count("log"), ran.count("diff-tree")) == ((2, 0) if by_git else (0, 1))
    assert ran.count("merge-base") == (3 if backend is Backend.GIT else 0)
    expected = patch_id(repo, [CommitPatches(Revisions(b, exclude="main")) for b in "xy"])
    assert [node.get() for node in patches.values()] == [[], [expected[0]], [expected[1]]]


@pytest.mark.parametrize("backend", [Backend.SMART, Backend.GIT])
def test_a_branchs_read_that_fails_leaves_only_what_needs_it(
    repo: Git, git_calls: list[GitCall], backend: Backend
) -> None:
    # git-stack's merge checks, a branch at a time: one branch is gone, so its check fails,
    # alone; the other branches' answers stand, and what they add still runs in one round.
    # A write that needs none of the failed check's results runs; one after it doesn't.
    for name in ("x", "y"):
        branch_off_main(repo, name, name)
    git = Git(repo.directory, backend=backend)
    plan = Plan(git)
    checks: dict[str, IsAncestor] = {}
    patches: dict[str, Map[list[Patches]]] = {}
    for branch in ("x", "gone", "y"):
        checks[branch] = IsAncestor(branch, "main")
        adding = functools.partial(patches_unless_landed, branch)
        patches[branch] = plan.add(Map(adding, checks[branch]))
    independent = plan.add(UpdateRef(RefUpdate("refs/heads/kept", "main")))
    needing = plan.add(UpdateRef(RefUpdate("refs/heads/left", "main"), after=[patches["gone"]]))
    git_calls.clear()

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is checks["gone"]
    assert list(raised.value.state.failed) == [checks["gone"]]
    assert raised.value.state.not_run == (patches["gone"], needing)
    ran = [command(call) for call in git_calls]
    assert ran.count("patch-id") == 1
    expected = patch_id(repo, [CommitPatches(Revisions(b, exclude="main")) for b in "xy"])
    assert (patches["x"].get(), patches["y"].get()) == ([expected[0]], [expected[1]])
    assert independent.done
    assert rev_parse(repo, "refs/heads/kept", "refs/heads/left") == [rev(repo, "main"), None]
    assert "IsAncestor gone main: failed: UnknownRevisionError\n" in str(plan)
    assert ": not run, needs IsAncestor gone main\n" in str(plan)
    assert "(it may add reads)" not in str(plan)


def command(call: GitCall) -> str:
    """The git command the call ran: its first argument after any `-c`s."""
    args = list(call)
    while args[0] == "-c":
        args = args[2:]
    return args[0]


def take_from(cells: dict[str, int], name: str, number: int) -> Node[int]:
    """The loop's step: `number` itself, from 3, else a Map of this of cell `name`'s value,
    which the cell at the next name holds."""
    if number >= 3:
        return Value(number)
    return Map(functools.partial(take_from, cells, chr(ord(name) + 1)), Take(cells, name))


def count_up(cells: dict[str, int], number: int) -> Node[int]:
    """A loop that writes: `number`, from 3, else a Map of this of cell n set to it plus one."""
    if number >= 3:
        return Value(number)
    put = Put(cells, Value("n"), Value(number))
    return Map(functools.partial(count_up, cells), put, adds_writes=True)


def test_a_map_that_returns_a_map_loops_till_it_returns_a_value(repo: Git) -> None:
    cells = {"a": 1, "b": 2, "c": 3}
    plan = Plan(repo)
    taken = plan.add(Map(functools.partial(take_from, cells, "a"), Value(0)))
    counted = plan.add(Map(functools.partial(count_up, cells), Value(0), adds_writes=True))
    after = plan.add(Take(cells, "n"))  # after the loop's writes, in program order

    plan.execute()

    assert (taken.get(), counted.get(), after.get(), cells["n"]) == (3, 3, 3, 3)
    # Each Map is in place of the one that added it: the loops' nodes, then the Take.
    assert plan.order()[-1] is after
    assert sum(isinstance(node, Take) for node in plan.order()) == 4


def test_an_empty_list_or_tuple_is_a_maps_result_adding_nothing(repo: Git) -> None:
    plan = Plan(repo)
    empty_list = plan.add(Map(list[int]))
    empty_tuple = plan.add(Map(tuple[int, ...]))

    plan.execute()

    assert (empty_list.get(), empty_tuple.get()) == ([], ())
    assert plan.order() == [empty_list, empty_tuple]


def test_a_node_in_the_plan_already_is_used_not_added_again(repo: Git) -> None:
    cells = {"x": 1, "y": 2}
    ran: list[Take] = []

    class Counted(Take):
        @override
        @classmethod
        def execute_group(cls, nodes: Sequence[Any], plan: Plan) -> None:
            ran.extend(nodes)
            super().execute_group(nodes, plan)

    plan = Plan(repo)
    earlier = plan.add(Counted(cells, "x"))
    later = Counted(cells, "y")
    both = plan.add(Map(lambda: (earlier, later)))
    plan.add(later)

    plan.execute()

    assert both.get() == (1, 2)  # a tuple's results are a tuple
    assert sorted(ran, key=id) == sorted([earlier, later], key=id)  # each ran once
    # The later one took the Map's place, before it, as running it one at a time would.
    assert plan.order() == [earlier, later, both]


def put_x(cells: dict[str, int], _: int) -> list[Put]:
    return [Put(cells, Value("x"), Value(10))]


def take_x(cells: dict[str, int], _: int) -> list[Take]:
    return [Take(cells, "x")]


def test_a_write_after_a_map_waits_for_the_reads_it_adds(repo: Git) -> None:
    cells = {"x": 1}
    plan = Plan(repo)
    y = plan.add(Put(cells, Value("y"), Value(0)))
    # Before it has run, what it adds isn't known: the write after it, which could share the
    # first's group else, mustn't pass it.
    read = plan.add(Map(functools.partial(take_x, cells), y))
    plan.add(Put(cells, Value("x"), Value(5)))

    plan.execute()

    assert (read.get(), cells["x"]) == ([1], 6)


def test_a_map_that_may_add_only_reads_fails_adding_a_write(repo: Git) -> None:
    cells = {"x": 1}
    plan = Plan(repo)
    first = plan.add(Map(functools.partial(put_x, cells), Value(0)))
    later = plan.add(Take(cells, "x"))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    # The write fails before it runs, and so does the Map, with its error.
    assert first.added is not None
    [put] = first.added
    assert raised.value.node is put
    assert isinstance(first.error, PlanError)
    assert first.error is put.error
    assert "adds_writes=True" in str(first.error)
    assert cells == {"x": 1}
    # A read after it may pass it (it may add only reads), but not past what fails, here.
    assert later.done or plan.state().not_run == (later,)


def test_an_added_node_failing_fails_the_map_and_a_retry_resumes(repo: Git) -> None:
    calls: list[int] = []

    def add_broken(value: int) -> Broken:
        calls.append(value)
        return Broken("settle", once=True)  # fails the first time

    plan = Plan(repo)
    mapped = plan.add(Map(add_broken, Value(1)))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert mapped.added is not None
    [broken] = mapped.added
    assert raised.value.node is broken
    assert isinstance(mapped.error, ZeroDivisionError)
    assert mapped.error is broken.error
    assert plan.state().failed.keys() == {broken, mapped}
    plan.execute()  # the added node runs again; the Map's function doesn't
    assert (mapped.get(), calls) == (0, [1])


def test_a_map_whose_function_raises_fails(repo: Git) -> None:
    plan = Plan(repo)
    failing = plan.add(Map(fail))

    with pytest.raises(ExecutionException):
        plan.execute()

    assert isinstance(failing.error, ZeroDivisionError)
    assert failing.added is None


def test_a_map_adding_a_node_that_reads_it_fails(repo: Git) -> None:
    plan = Plan(repo)
    looping: Map[str] = plan.add(Map(lambda: Map(str, looping)))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is looping
    assert "added a node that reads it" in str(looping.error)
    assert plan.order() == [looping]


def name_copy(head: str | None) -> list[UpdateRef]:
    return [UpdateRef(RefUpdate("refs/heads/copy", head or ""))]


def read_name(head: str | None) -> RevParse:
    return RevParse(head or "")


def test_a_map_is_shown_till_it_runs_then_with_what_it_added(repo: Git) -> None:
    plan = Plan(repo)
    head = plan.add(RevParse("HEAD"))
    plan.add(Map(read_name, head))

    before = str(plan)
    plan.execute()

    assert before == (
        "Plan (predicted)\n  RevParse HEAD\n  Map read_name(<RevParse HEAD>)  (it may add reads)"
    )
    [main] = rev_parse(repo, "main")
    assert str(plan) == (
        "Plan\n"
        "  RevParse HEAD: ok\n"
        f"  Map read_name({main}): 1 node: ok\n"
        f"    RevParse {main}\n"
        f"  RevParse {main}: ok"
    )


def nothing(_: object) -> list[Node[object]]:
    return []


def test_a_dry_run_runs_a_map_whose_inputs_it_knows(repo: Git) -> None:
    plan = Plan(repo)
    head = plan.add(RevParse("HEAD"))
    read = plan.add(Map(read_name, head))
    write = plan.add(Map(name_copy, head, adds_writes=True))
    unknown = plan.add(Map(nothing, write))

    plan.execute(dry_run=True)

    # Its reads run, its writes would; a Map that needs what a write would give isn't run.
    [main] = rev_parse(repo, "main")
    assert str(plan) == (
        "Plan (dry run)\n"
        "  RevParse HEAD: ok\n"
        f"  Map read_name({main}): 1 node: ok\n"
        f"    RevParse {main}\n"
        f"  Map name_copy({main}): 1 node: not run, needs UpdateRef refs/heads/copy {main}\n"
        f"    UpdateRef refs/heads/copy {main}\n"
        f"  RevParse {main}: ok\n"
        f"  UpdateRef refs/heads/copy {main}: would run\n"
        f"  Map nothing(<Map name_copy({main})>): not run, needs Map name_copy({main})"
        "  (it may add reads)"
    )
    assert read.get() == main
    assert not (write.done or unknown.done)
    assert rev_parse(repo, "refs/heads/copy") == [None]


def test_a_maps_type_follows_what_its_function_returns() -> None:
    cells: dict[str, int] = {}

    def one() -> Take:
        return Take(cells, "x")

    def maybe() -> Take | None:
        return None

    assert_type(Map(one), Map[int])
    assert_type(Map(lambda: [Take(cells, "x")]), Map[list[int]])
    assert_type(Map(lambda: (Take(cells, "x"),)), Map[tuple[int, ...]])
    assert_type(Map(maybe), Map[int | None])
    assert_type(Map(str, Value(1)), Map[str])
    Map(one, adds_writes="yes")  # pyright: ignore[reportArgumentType, reportCallIssue]


def test_a_dry_run_leaves_unknown_a_read_after_a_map_it_cant_run(repo: Git) -> None:
    plan = Plan(repo)
    write = plan.add(UpdateRef(RefUpdate("refs/heads/copy", "main")))
    # Not run (it needs what the update would give), what it may add, a write, is unknown:
    # a read after it can't be told.
    plan.add(Map(nothing, write, adds_writes=True))
    after = plan.add(RevParse("main"))  # after nothing else the run doesn't make
    beside = plan.add(Map(str, Value(1)))  # reads and writes nothing: it may run

    plan.execute(dry_run=True)

    assert str(plan).splitlines()[-2:] == [
        (
            "  Map nothing(<UpdateRef refs/heads/copy main>): not run, needs UpdateRef"
            " refs/heads/copy main  (it may add nodes)"
        ),
        "  RevParse main: not run, after Map nothing(<UpdateRef refs/heads/copy main>)",
    ]
    assert (after.done, beside.get()) == (False, "1")


def move_a(_: int) -> list[UpdateRef]:
    return [UpdateRef(RefUpdate("refs/heads/a", Ancestor("HEAD", 1)))]


def test_a_push_isnt_a_repeat_of_one_before_a_map_that_may_add_writes(remotes: Git) -> None:
    plan = Plan(remotes)
    plan.add(Push("origin", "a"))
    plan.add(Map(move_a, Value(0), adds_writes=True))
    again = plan.add(Push("origin", "a", force=True))  # after the move it adds

    plan.execute()  # no ConflictingPushes: the Map moved the branch between them

    assert [ref.status for d in again.get().destinations for ref in d.refs] == [PushStatus.FORCED]


def test_a_map_that_may_add_only_reads_fails_returning_a_later_write(repo: Git) -> None:
    cells = {"x": 1}
    plan = Plan(repo)
    write = Put(cells, Value("x"), Value(10))
    first = plan.add(Map(lambda: write))
    read = plan.add(Take(cells, "x"))
    plan.add(write)  # after the Map: returned, it would move before it

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is first
    assert isinstance(first.error, PlanError)
    assert "adds_writes=True" in str(first.error)
    # A PlanError, the plan's bug, halts it: nothing moved, nothing written.
    assert (first.added, read.done, cells) == (None, False, {"x": 1})


def test_a_map_that_may_add_writes_moves_a_later_one_before_what_follows_it(repo: Git) -> None:
    cells = {"x": 1}
    plan = Plan(repo)
    first, second = Put(cells, Value("x"), Value(10)), Put(cells, Value("x"), Value(20))
    mapped = plan.add(Map(lambda: second, adds_writes=True))
    plan.add(first)
    plan.add(second)
    read = plan.add(Take(cells, "x"))

    plan.execute()

    # As one at a time: the second put in the Map's place, then the first, then the read.
    assert [n for n in plan.order() if not isinstance(n, Value)] == [second, mapped, first, read]
    assert (mapped.get(), cells["x"], read.get()) == (21, 11, 11)
    # Shown beneath the Map as the plan's own node, which runs where it's shown.
    assert str(plan).splitlines()[2:] == [
        "    <Put x 20>",
        "  Put x 20: ok",
        "  Put x 10: ok",
        "  Take: ok",
    ]


def test_a_map_that_may_add_only_reads_fails_adding_one_that_may_add_writes(repo: Git) -> None:
    cells = {"x": 1}
    plan = Plan(repo)
    first = plan.add(Map(lambda: Map(functools.partial(put_x, cells), Value(0), adds_writes=True)))

    with pytest.raises(ExecutionException):
        plan.execute()

    assert isinstance(first.error, PlanError)
    assert "adds_writes=True" in str(first.error)
    assert cells == {"x": 1}


def test_a_map_that_may_add_only_reads_fails_returning_a_read_after_a_later_write(
    repo: Git,
) -> None:
    cells = {"x": 1}
    plan = Plan(repo)
    write = Put(cells, Value("x"), Value(10))
    read = Take(cells, "x", after=[write])  # moved before the Map, it brings the write
    first = plan.add(Map(lambda: read))
    plan.add(write)
    plan.add(read)

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is first
    assert isinstance(first.error, PlanError)
    # A PlanError, the plan's bug, halts it: nothing moved, nothing written.
    assert (first.added, read.done, cells) == (None, False, {"x": 1})


def test_a_map_that_may_add_writes_moves_what_a_later_node_reads_with_it(repo: Git) -> None:
    cells = {"x": 1}
    plan = Plan(repo)
    write = Put(cells, Value("x"), Value(10))
    read = Take(cells, "x", after=[write])
    mapped = plan.add(Map(lambda: read, adds_writes=True))
    plan.add(write)
    plan.add(read)

    plan.execute()

    assert [n for n in plan.order() if not isinstance(n, Value)] == [write, read, mapped]
    assert (mapped.get(), cells["x"]) == (11, 11)
