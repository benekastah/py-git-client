from pathlib import Path

import pytest

from git_client import (
    ConfigSet,
    Git,
    GitError,
)
from git_client.plan import (
    ConfigValue,
    ExecutionException,
    NotExecuted,
    Plan,
    WriteConfig,
)
from git_client.testing import GitCall
from tests.plan_helpers import (
    SetConfig,
    SwitchHead,
)


def test_config_values_are_read_by_one_process(repo: Git, git_calls: list[GitCall]) -> None:
    repo.run("config", "example.key", "first")
    repo.run("config", "--add", "example.key", "last")
    git_calls.clear()
    plan = Plan(repo)
    one, again = plan.add(ConfigValue("example.key")), plan.add(ConfigValue("example.key"))
    unset = plan.add(ConfigValue("example.unset"))

    plan.execute()

    assert git_calls == [["config", "--list", "-z"]]
    assert (one.get(), again.get(), unset.get()) == ("last", "last", None)


def test_as_bool_is_a_node_that_reads_when_the_plan_runs(
    repo: Git, git_calls: list[GitCall]
) -> None:
    repo.run("config", "example.flag", "yes")
    git_calls.clear()
    flag = ConfigValue("example.flag").as_bool()

    assert git_calls == []
    with pytest.raises(NotExecuted):
        flag.get()
    plan = Plan(repo)
    plan.add(flag)
    plan.execute()
    assert flag.get() is True


def test_git_reads_typed_config_with_one_process_per_type(
    repo: Git, git_calls: list[GitCall]
) -> None:
    for name, value in [("yes", "yes"), ("on", "on"), ("one", "1"), ("true", "true")]:
        repo.run("config", f"example.{name}", value)
    repo.run("config", "example.off", "off")
    repo.run("config", "example.size", "1k")
    git_calls.clear()
    plan = Plan(repo)
    truths = [
        plan.add(ConfigValue(f"example.{name}").as_bool())
        for name in ("yes", "on", "one", "true", "yes")
    ]
    off = plan.add(ConfigValue("example.off").as_bool(default=True))
    unset = plan.add(ConfigValue("example.unset").as_bool(default=True))
    size = plan.add(ConfigValue("example.size").as_int())

    plan.execute()

    assert [truth.get() for truth in truths] == [True] * 5
    assert (off.get(), unset.get(), size.get()) == (False, True, 1024)
    bools, ints = sorted(git_calls, key=lambda call: call[2])
    assert bools[:4] == ["config", "-z", "--type=bool", "--get-regexp"]
    assert bools[4].count(r"example\.yes") == 1
    assert ints == ["config", "-z", "--type=int", "--get-regexp", r"^.{0}(example\.size).{0}$"]


def test_config_reads_as_every_type_git_reads(repo: Git) -> None:
    for key, value in [("size", "1k"), ("when", "never"), ("both", "7"), ("dir", "~/x")]:
        repo.run("config", f"example.{key}", value)
    plan = Plan(repo)
    size = plan.add(ConfigValue("example.size").as_type("int"))
    when = plan.add(ConfigValue("example.when").as_type("expiry-date"))
    both = plan.add(ConfigValue("example.both").as_type("bool-or-int"))
    path = plan.add(ConfigValue("example.dir").as_type("path"))
    unset = plan.add(ConfigValue("example.unset").as_type("bool-or-str"))

    plan.execute()

    assert (size.get(), when.get(), both.get(), unset.get()) == (1024, 0, 7, None)
    assert path.get() == Path(repo.run("config", "--type=path", "example.dir"))


def test_a_read_sees_the_writes_added_before_it_and_none_after(repo: Git) -> None:
    repo.run("config", "example.k", "old")
    plan = Plan(repo)
    before = plan.add(ConfigValue("example.k"))
    plan.add(SetConfig("example.k", "new"))
    after = plan.add(ConfigValue("example.k"))

    plan.execute()

    assert (before.get(), after.get()) == ("old", "new")


def test_typed_config_reads_the_last_value_of_a_key(repo: Git) -> None:
    repo.run("config", "example.flag", "false")
    repo.run("config", "--add", "example.flag", "true")
    plan = Plan(repo)
    flag = plan.add(ConfigValue("example.flag").as_bool())

    plan.execute()

    assert flag.get() is True


@pytest.mark.parametrize("reorder", [True, False])
def test_a_read_after_the_plans_own_write_asks_git(
    repo: Git, tmp_path: Path, git_calls: list[GitCall], reorder: bool
) -> None:
    # The key the plan sets is set again by a file the plan then includes: git reads that.
    included = tmp_path / "included"
    included.write_text("[x]\n\ty = included\n", encoding="utf-8")
    git_calls.clear()
    plan = Plan(repo, reorder=reorder)
    plan.add(WriteConfig(ConfigSet("x.y", "set")))
    plan.add(WriteConfig(ConfigSet("include.path", included.as_posix())))
    read = plan.add(ConfigValue("x.y"))

    plan.execute()

    assert read.get() == "included"
    assert ["config", "--list", "-z"] in git_calls


def test_a_write_under_an_include_is_read_as_git_reads_it(repo: Git, tmp_path: Path) -> None:
    # The repository includes, after its own x.y, a file that sets x.y: a write of x.y
    # changes the first, and git reads the included one.
    included = tmp_path / "included"
    included.write_text("[x]\n\ty = included\n", encoding="utf-8")
    repo.run("config", "x.y", "old")
    repo.run("config", "include.path", included.as_posix())
    plan = Plan(repo)
    plan.add(WriteConfig(ConfigSet("x.y", "new")))
    read = plan.add(ConfigValue("x.y"))

    plan.execute()

    assert read.get() == "included"


@pytest.mark.parametrize("reorder", [True, False])
def test_a_config_read_after_head_moves_reads_the_new_branchs_includes(
    repo: Git, tmp_path: Path, reorder: bool
) -> None:
    included = tmp_path / "on-other"
    included.write_text("[x]\n\ty = other\n", encoding="utf-8")
    repo.run("config", "x.y", "main")
    repo.run("config", "includeIf.onbranch:other.path", included.as_posix())
    repo.run("branch", "other")
    plan = Plan(repo, reorder=reorder)
    plan.add(SwitchHead("other"))
    read = plan.add(ConfigValue("x.y"))
    flag = plan.add(ConfigValue("x.y").as_type("bool-or-str"))

    plan.execute()

    assert (read.get(), flag.get()) == ("other", "other")


def test_a_value_git_cant_type_fails_its_group(repo: Git) -> None:
    # By design: a batched group fails as a whole, where reads one at a time (reorder=False)
    # would fail the bad one alone.
    repo.run("config", "example.bad", "maybe")
    repo.run("config", "example.good", "yes")
    plan = Plan(repo)
    bad = plan.add(ConfigValue("example.bad").as_bool())
    good = plan.add(ConfigValue("example.good").as_bool())

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert set(raised.value.failures) == {bad, good}
    assert isinstance(raised.value.__cause__, GitError)
