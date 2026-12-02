import logging
from pathlib import Path

import pytest

import git_client
import git_client.batch
import git_client.plan
from git_client import (
    Backend,
    ConfigAdd,
    ConfigResult,
    ConfigSet,
    ConfigUnset,
    CreateBranch,
    Git,
    GitError,
    Head,
    branch,
)
from git_client.plan import (
    ConfigColorbool,
    ConfigList,
    ConfigValue,
    ExecutionException,
    Map,
    NotExecuted,
    Plan,
    TypedConfig,
    Value,
    WriteConfig,
)
from git_client.plan import cost as plan_cost
from git_client.testing import GitCall
from tests.oracle import git_result
from tests.plan_helpers import SwitchHead

CONFIG_LIST = ["config", "--list", "-z"]


@pytest.fixture(params=[Backend.SMART, Backend.GIT])
def client(request: pytest.FixtureRequest, repo: Git) -> Git:
    """`repo`'s client under each backend: libgit2's reads in-process, or git's."""
    backend: Backend = request.param
    return Git(repo.directory, backend=backend)


def processes(git: Git, *gits: list[str]) -> list[list[str]]:
    """The processes a plan of `git`'s that reads config with `gits` starts: none where
    libgit2 answers config_list in-process."""
    return [] if git.backend is not Backend.GIT else [*gits]


def test_config_values_are_read_by_one_config_list(client: Git, git_calls: list[GitCall]) -> None:
    client.write_configs(ConfigSet("example.key", "first"), ConfigAdd("example.key", "last"))
    client.write_configs(ConfigSet("example.empty", ""))
    git_calls.clear()
    plan = Plan(client)
    one, again = plan.add(ConfigValue("example.key")), plan.add(ConfigValue("example.key"))
    unset, empty = plan.add(ConfigValue("example.unset")), plan.add(ConfigValue("example.empty"))

    plan.execute()

    assert git_calls == processes(client, CONFIG_LIST)
    assert (one.get(), again.get(), unset.get(), empty.get()) == ("last", "last", None, "")


def test_config_list_keeps_all_values_and_observes_writes(client: Git) -> None:
    client.write_configs(ConfigSet("example.key", "first"), ConfigAdd("example.key", "last"))
    plan = Plan(client)
    before = plan.add(ConfigList())
    plan.add(WriteConfig(ConfigSet("example.other", "after")))
    after = plan.add(ConfigList())

    plan.execute()

    assert before.get()["example.key"] == ["first", "last"]
    assert "example.other" not in before.get()
    assert after.get()["example.other"] == ["after"]


def test_a_key_can_be_a_nodes_value(repo: Git) -> None:
    repo.write_configs(ConfigSet("example.key", "v"))
    plan = Plan(repo)
    named = plan.add(ConfigValue(Map(str.lower, Value("Example.Key"))))

    plan.execute()

    assert named.get() == "v"


@pytest.mark.parametrize(
    "key",
    [
        "init.defaultBranch",
        "INIT.DEFAULTBRANCH",
        "branch.Topic.pushRemote",
        "Branch.Topic.PUSHREMOTE",
        "branch.topic.pushremote",  # another subsection: git keeps its case
        "branch.a.b.c.pushRemote",  # a subsection with dots
        "Branch.A.B.C.pushremote",
    ],
)
def test_a_key_is_found_as_git_config_get_finds_it(client: Git, key: str) -> None:
    client.write_configs(
        ConfigSet("init.defaultBranch", "trunk"),
        ConfigSet("branch.Topic.pushRemote", "topic-remote"),
        ConfigSet("branch.a.b.c.pushRemote", "dotted"),
        ConfigSet("branch.A.B.C.pushRemote", "TRUE"),
    )
    expected = git_result(client.directory, "config", "--get", key)
    plan = Plan(client)
    value = plan.add(ConfigValue(key))
    typed = plan.add(ConfigValue(key).as_type("bool-or-str"))

    plan.execute()

    if expected.returncode == 1:
        assert (value.get(), typed.get()) == (None, None)
    else:
        found = expected.stdout.decode().removesuffix("\n")
        assert value.get() == found
        assert typed.get() == (True if found == "TRUE" else found)


@pytest.mark.parametrize("key", ["nodot", "a.", "a.b.", "a b.c", "a.b_c", ".a", ""])
def test_a_key_that_isnt_one_finds_nothing(client: Git, key: str) -> None:
    # git config --get refuses each (an invalid key), where config_list has none of them.
    plan = Plan(client)
    value = plan.add(ConfigValue(key))
    typed = plan.add(ConfigValue(key).as_bool(default=True))

    plan.execute()

    assert (value.get(), typed.get()) == (None, True)


def test_a_key_with_no_value_reads_empty_as_config_get_gives_it(repo: Git) -> None:
    config = Path(repo.directory) / ".git" / "config"
    with config.open("a", encoding="utf-8") as file:
        file.write("[example]\n\tbare\n")
    plan = Plan(repo)
    bare = plan.add(ConfigValue("example.bare"))

    plan.execute()

    assert bare.get() == git_client.config_get(repo, "example.bare")["example.bare"] == ""


def test_as_bool_is_a_node_that_reads_when_the_plan_runs(
    repo: Git, git_calls: list[GitCall]
) -> None:
    repo.write_configs(ConfigSet("example.flag", "yes"))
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
    client: Git, git_calls: list[GitCall]
) -> None:
    client.write_configs(
        *(
            ConfigSet(f"example.{name}", value)
            for name, value in [("yes", "yes"), ("on", "on"), ("one", "1"), ("true", "true")]
        ),
        ConfigSet("example.off", "off"),
        ConfigSet("example.size", "1k"),
    )
    git_calls.clear()
    plan = Plan(client)
    truths = [
        plan.add(ConfigValue(f"example.{name}").as_bool())
        for name in ("yes", "on", "one", "true", "yes")
    ]
    off = plan.add(ConfigValue("example.off").as_bool(default=True))
    unset = plan.add(ConfigValue("example.unset").as_bool(default=True))
    size = plan.add(ConfigValue("example.size").as_int())

    plan.execute()

    # git reads values as a type, whatever the backend: a process for each type.
    assert [truth.get() for truth in truths] == [True] * 5
    assert (off.get(), unset.get(), size.get()) == (False, True, 1024)
    bools, ints = sorted(git_calls, key=lambda call: call[2])
    assert bools[:4] == ["config", "-z", "--type=bool", "--get-regexp"]
    assert bools[4].count(r"example\.yes") == 1
    assert ints == ["config", "-z", "--type=int", "--get-regexp", r"^.{0}(example\.size).{0}$"]


def test_config_reads_as_every_type_git_reads(repo: Git) -> None:
    repo.write_configs(
        *(
            ConfigSet(f"example.{key}", value)
            for key, value in [("size", "1k"), ("when", "never"), ("both", "7"), ("dir", "~/x")]
        )
    )
    plan = Plan(repo)
    size = plan.add(ConfigValue("example.size").as_type("int"))
    when = plan.add(ConfigValue("example.when").as_type("expiry-date"))
    both = plan.add(ConfigValue("example.both").as_type("bool-or-int"))
    path = plan.add(ConfigValue("example.dir").as_type("path"))
    unset = plan.add(ConfigValue("example.unset").as_type("bool-or-str"))
    text = plan.add(ConfigValue("example.unset").or_default("none"))

    plan.execute()

    assert (size.get(), when.get(), both.get(), unset.get()) == (1024, 0, 7, None)
    assert path.get() == git_client.config_get(repo, "example.dir", type="path")["example.dir"]
    assert text.get() == "none"


def test_typed_config_reads_the_last_value_of_a_key(repo: Git) -> None:
    repo.write_configs(ConfigSet("example.flag", "false"), ConfigAdd("example.flag", "true"))
    plan = Plan(repo)
    flag = plan.add(ConfigValue("example.flag").as_bool())

    plan.execute()

    assert flag.get() is True


@pytest.mark.parametrize("optimize", [True, False])
def test_a_read_sees_the_writes_added_before_it_and_none_after(
    client: Git, git_calls: list[GitCall], optimize: bool
) -> None:
    client.write_configs(ConfigSet("example.k", "old"))
    git_calls.clear()
    plan = Plan(client, optimize=optimize)
    before = plan.add(ConfigValue("example.k"))
    typed = plan.add(ConfigValue("example.k").as_type("bool-or-str"))
    wrote = plan.add(WriteConfig(ConfigSet("example.k", "new")))
    after = plan.add(ConfigValue("example.k"))
    unset = plan.add(WriteConfig(ConfigUnset("example.unset")))

    plan.execute()

    assert (before.get(), typed.get(), after.get()) == ("old", "old", "new")
    assert (wrote.get(), unset.get()) == (ConfigResult.CHANGED, ConfigResult.NOT_FOUND)
    lists = [call for call in git_calls if call == CONFIG_LIST]
    assert lists == processes(client, CONFIG_LIST, CONFIG_LIST)


def test_reads_between_two_writes_share_one_read(client: Git, git_calls: list[GitCall]) -> None:
    plan = Plan(client)
    plan.add(WriteConfig(ConfigSet("example.a", "1")))
    a, b = plan.add(ConfigValue("example.a")), plan.add(ConfigValue("example.b"))
    plan.add(WriteConfig(ConfigSet("example.b", "2")))
    later = plan.add(ConfigValue("example.b"))
    git_calls.clear()

    plan.execute()

    assert (a.get(), b.get(), later.get()) == ("1", None, "2")
    # A write each (a git config each under Backend.GIT, in-process else), and a read before
    # the second.
    writes = [call for call in git_calls if call != CONFIG_LIST]
    assert len(writes) == len(processes(client, CONFIG_LIST, CONFIG_LIST))
    lists = [call for call in git_calls if call == CONFIG_LIST]
    assert lists == processes(client, CONFIG_LIST, CONFIG_LIST)


def test_a_rounds_writes_are_one_write_configs_in_program_order(
    client: Git, git_calls: list[GitCall]
) -> None:
    client.write_configs(ConfigSet("example.gone", "x"))
    git_calls.clear()
    plan = Plan(client)
    first = plan.add(WriteConfig(ConfigSet("example.k", "1")))
    added = plan.add(WriteConfig(ConfigAdd("example.k", "2")))
    unset = plan.add(WriteConfig(ConfigUnset("example.k", "1")))
    gone = plan.add(WriteConfig(ConfigUnset("example.gone")))
    missing = plan.add(WriteConfig(ConfigUnset("example.missing")))

    plan.execute()

    assert [node.get() for node in (first, added, unset, gone, missing)] == [
        ConfigResult.CHANGED,
        ConfigResult.CHANGED,
        ConfigResult.CHANGED,
        ConfigResult.CHANGED,
        ConfigResult.NOT_FOUND,
    ]
    assert git_client.config_list(client)["example.k"] == ["2"]
    # libgit2 makes the sets and unsets, but the unset of one of two values, which git makes,
    # as it does the add.
    writes = [call for call in git_calls if call != CONFIG_LIST]
    assert len(writes) == (5 if client.backend is Backend.GIT else 2)


def test_a_write_to_another_scope_is_read_too(repo: Git) -> None:
    plan = Plan(repo)
    plan.add(WriteConfig(ConfigSet("example.global", "g"), scope="global"))
    read = plan.add(ConfigValue("example.global"))

    plan.execute()

    assert read.get() == "g"
    assert git_client.config_get(repo, "example.global")["example.global"] == "g"


@pytest.mark.parametrize("optimize", [True, False])
def test_a_read_after_the_plans_own_write_asks_git(
    client: Git, tmp_path: Path, git_calls: list[GitCall], optimize: bool
) -> None:
    # The key the plan sets is set again by a file the plan then includes: git reads that,
    # and so does libgit2's backend, which leaves a config with includes to git.
    included = tmp_path / "included"
    included.write_text("[x]\n\ty = included\n", encoding="utf-8")
    git_calls.clear()
    plan = Plan(client, optimize=optimize)
    plan.add(WriteConfig(ConfigSet("x.y", "set")))
    plan.add(WriteConfig(ConfigSet("include.path", included.as_posix())))
    read = plan.add(ConfigValue("x.y"))

    plan.execute()

    assert read.get() == "included"
    assert CONFIG_LIST in git_calls


def test_a_write_under_an_include_is_read_as_git_reads_it(repo: Git, tmp_path: Path) -> None:
    # The repository includes, after its own x.y, a file that sets x.y: a write of x.y
    # changes the first, and git reads the included one.
    included = tmp_path / "included"
    included.write_text("[x]\n\ty = included\n", encoding="utf-8")
    repo.write_configs(ConfigSet("x.y", "old"), ConfigSet("include.path", included.as_posix()))
    plan = Plan(repo)
    plan.add(WriteConfig(ConfigSet("x.y", "new")))
    read = plan.add(ConfigValue("x.y"))

    plan.execute()

    assert read.get() == "included"


@pytest.mark.parametrize("optimize", [True, False])
def test_a_config_read_after_head_moves_reads_the_new_branchs_includes(
    client: Git, tmp_path: Path, optimize: bool
) -> None:
    included = tmp_path / "on-other"
    included.write_text("[x]\n\ty = other\n", encoding="utf-8")
    client.write_configs(
        ConfigSet("x.y", "main"), ConfigSet("includeIf.onbranch:other.path", included.as_posix())
    )
    branch(client, create=CreateBranch("other", Head()))
    plan = Plan(client, optimize=optimize)
    plan.add(SwitchHead("other"))
    read = plan.add(ConfigValue("x.y"))
    flag = plan.add(ConfigValue("x.y").as_type("bool-or-str"))

    plan.execute()

    assert (read.get(), flag.get()) == ("other", "other")


def test_a_value_git_cant_type_fails_its_group(repo: Git) -> None:
    # By design: a batched group fails as a whole, where reads one at a time (optimize=False)
    # would fail the bad one alone.
    repo.write_configs(ConfigSet("example.bad", "maybe"), ConfigSet("example.good", "yes"))
    plan = Plan(repo)
    bad = plan.add(ConfigValue("example.bad").as_bool())
    good = plan.add(ConfigValue("example.good").as_bool())

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert set(raised.value.failures) == {bad, good}
    assert isinstance(raised.value.__cause__, GitError)


def test_a_write_git_refuses_fails_and_halts_the_plan(repo: Git) -> None:
    plan = Plan(repo)
    refused = plan.add(WriteConfig(ConfigSet("nosection", "x")))
    later = plan.add(WriteConfig(ConfigSet("example.later", "x")))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    assert raised.value.node is refused
    assert isinstance(raised.value.__cause__, GitError)
    assert raised.value.state.not_run == (later,)
    assert git_client.config_get(repo, "example.later")["example.later"] is None


def test_a_read_that_must_run_shares_its_group(client: Git, git_calls: list[GitCall]) -> None:
    # pure=False only keeps the read from being dropped: it still groups with the others,
    # so the group's one read answers both.
    client.write_configs(ConfigSet("example.k", "v"))
    git_calls.clear()
    plan = Plan(client)
    wanted = plan.add(ConfigValue("example.k"))
    performed = plan.add(ConfigValue("example.other", pure=False))
    typed = plan.add(performed.as_bool(default=True))

    plan.execute()

    assert (wanted.pure, performed.pure, typed.pure) == (True, False, False)
    assert (wanted.get(), performed.get(), typed.get()) == ("v", None, True)
    assert [call for call in git_calls if call == CONFIG_LIST] == processes(client, CONFIG_LIST)


@pytest.mark.parametrize("backend", list(Backend))
def test_config_reads_weigh_a_process_only_where_git_answers(repo: Git, backend: Backend) -> None:
    plan = Plan(Git(repo.directory, backend=backend))
    reads = [ConfigValue("example.a"), ConfigValue("example.b")]
    typed = ConfigValue("example.a").as_bool()

    in_process = backend is not Backend.GIT
    assert ConfigValue.starts_process(plan) is not in_process
    assert TypedConfig.starts_process(plan)  # git reads values as a type
    # One read of the config files for the whole group, in-process.
    assert ConfigValue.disk_reads(reads, plan) == ConfigValue.disk_reads(reads[:1], plan)
    assert bool(ConfigValue.disk_reads(reads, plan)) is in_process
    assert TypedConfig.disk_reads([typed], plan) == 0
    assert ConfigValue.group_cost(reads, plan) < 2 * reads[0].weight(plan)


@pytest.mark.parametrize("backend", list(Backend))
def test_config_writes_weigh_a_process_only_where_git_makes_them(
    repo: Git, backend: Backend
) -> None:
    plan = Plan(Git(repo.directory, backend=backend))
    sets = [WriteConfig(ConfigSet("example.a", "1")), WriteConfig(ConfigUnset("example.b"))]
    by_git = [
        WriteConfig(ConfigAdd("example.a", "2")),
        WriteConfig(ConfigSet("a.b", "c"), scope="global"),
    ]

    in_process = backend is not Backend.GIT
    assert WriteConfig.starts_process(plan) is not in_process
    one_git = plan_cost.process_start() + plan_cost.node_base_cost
    assert all(node.weight(plan) == one_git for node in by_git)
    assert all((node.weight(plan) < one_git) is in_process for node in sets)
    assert WriteConfig.group_cost([*sets, *by_git], plan) == sum(
        node.weight(plan) for node in (*sets, *by_git)
    )
    assert WriteConfig.describe_group(sets, plan) == ("in-process" if in_process else "git config")
    assert WriteConfig.describe_group([*sets, *by_git], plan) == "git config"


def test_the_plans_config_nodes_dont_shadow_git_clients_names() -> None:
    # git_client.ConfigValue is a type of value, git_client.plan.ConfigValue a node: the nodes
    # are git_client.plan's alone, and importing it adds nothing to git_client's namespace but
    # `plan`.
    assert git_client.ConfigValue is git_client.batch.ConfigValue
    assert git_client.plan.ConfigValue is not git_client.ConfigValue
    for name in ("ConfigValue", "TypedConfig", "WriteConfig"):
        assert name in git_client.plan.__all__
        assert name not in git_client.__all__ or name == "ConfigValue"
    assert not hasattr(git_client, "WriteConfig")


def test_a_read_that_must_run_isnt_logged_unused(
    repo: Git, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="git_client.plan")
    with Plan(repo) as plan:
        wasted = plan.add(ConfigValue("example.wasted"))
        performed = plan.add(ConfigValue("example.performed", pure=False))
        typed = plan.add(ConfigValue("example.typed", pure=False).as_bool())
        plan.execute()

    [message] = [r.getMessage() for r in caplog.records if "neither" in r.getMessage()]
    assert repr(wasted) in message
    assert repr(performed) not in message
    assert repr(typed) not in message


COLORBOOL = ["config", "--get-colorbool", "--end-of-options"]


@pytest.mark.parametrize(
    ("settings", "stdout_is_tty", "enabled"),
    [
        ([], True, True),  # "auto" by default: on a terminal
        ([], False, False),
        ([ConfigSet("color.stack", "always")], False, True),
        ([ConfigSet("color.ui", "never")], True, False),  # color.ui, where color.stack isn't set
        ([ConfigSet("color.ui", "never"), ConfigSet("color.stack", "auto")], True, True),
    ],
)
def test_config_colorbool_answers_as_config_get_colorbool(
    client: Git,
    monkeypatch: pytest.MonkeyPatch,
    settings: list[ConfigSet],
    stdout_is_tty: bool,
    enabled: bool,
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("GIT_PAGER_IN_USE", raising=False)
    if settings:
        client.write_configs(*settings)
    plan = Plan(client)
    colored = plan.add(ConfigColorbool("color.stack", stdout_is_tty=stdout_is_tty))

    plan.execute()

    expected = git_client.config_get_colorbool(client, "color.stack", stdout_is_tty=stdout_is_tty)
    assert colored.get() is expected is enabled


def test_config_colorbools_of_one_key_and_tty_share_a_git(
    client: Git, monkeypatch: pytest.MonkeyPatch, git_calls: list[GitCall]
) -> None:
    # git takes one key a --get-colorbool, so each key (and tty) is a git of its own, whatever
    # the backend: libgit2 doesn't decide color as git does.
    monkeypatch.setenv("TERM", "xterm")
    client.write_configs(ConfigSet("color.stack", "auto"), ConfigSet("color.other", "never"))
    git_calls.clear()
    plan = Plan(client)
    tty = [plan.add(ConfigColorbool("color.stack", stdout_is_tty=True)) for _ in range(2)]
    piped = plan.add(ConfigColorbool("color.stack", stdout_is_tty=False))
    other = plan.add(ConfigColorbool("color.other", stdout_is_tty=True))

    plan.execute()

    assert [node.get() for node in (*tty, piped, other)] == [True, True, False, False]
    assert sorted(git_calls) == sorted(
        [
            [*COLORBOOL, "color.stack", "true"],
            [*COLORBOOL, "color.stack", "false"],
            [*COLORBOOL, "color.other", "true"],
        ]
    )


@pytest.mark.parametrize("key", ["color.myStack", "COLOR.MYSTACK", "color.mystack"])
def test_config_colorbool_finds_a_key_as_git_get_colorbool_finds_it(repo: Git, key: str) -> None:
    repo.write_configs(ConfigSet("color.myStack", "always"))
    # git matches --get-colorbool's key in lower case only, unlike ConfigValue's.
    answer = git_result(repo.directory, "config", "--get-colorbool", key, "false")
    plan = Plan(repo)
    colored = plan.add(ConfigColorbool(key, stdout_is_tty=False))

    plan.execute()

    assert colored.get() is (answer.stdout.decode().strip() == "true") is (key == "color.mystack")


def test_config_colorbool_reads_the_plans_own_config_write(
    client: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    plan = Plan(client)
    before = plan.add(ConfigColorbool("color.stack", stdout_is_tty=True))
    plan.add(WriteConfig(ConfigSet("color.stack", "never")))
    after = plan.add(ConfigColorbool("color.stack", stdout_is_tty=True))

    plan.execute()

    assert (before.get(), after.get()) == (True, False)


def test_a_colorbool_git_cant_read_fails_alone(repo: Git) -> None:
    repo.write_configs(ConfigSet("color.bad", "maybe"), ConfigSet("color.good", "always"))
    plan = Plan(repo)
    bad = plan.add(ConfigColorbool("color.bad", stdout_is_tty=False))
    good = plan.add(ConfigColorbool("color.good", stdout_is_tty=False))

    with pytest.raises(ExecutionException) as raised:
        plan.execute()

    # Each key is a git of its own: the one git can't read fails, the other answers.
    assert raised.value.node is bad
    assert set(dict(raised.value.state.failed)) == {bad}
    assert isinstance(raised.value.__cause__, GitError)
    assert good.get() is True


@pytest.mark.parametrize("backend", list(Backend))
def test_a_config_colorbool_weighs_a_git_a_key_under_every_backend(
    repo: Git, backend: Backend
) -> None:
    plan = Plan(Git(repo.directory, backend=backend))
    node = ConfigColorbool("color.stack", stdout_is_tty=True)

    assert ConfigColorbool.starts_process(plan)
    assert node.weight(plan) == plan_cost.process_start() + plan_cost.node_base_cost
    assert node.describe() == "ConfigColorbool color.stack --stdout-is-tty"
    assert ConfigColorbool("a.b", stdout_is_tty=False).describe() == "ConfigColorbool a.b"
