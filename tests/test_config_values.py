from pathlib import Path

import pytest

from git_client import (
    Backend,
    ConfigSet,
    ConfigType,
    Git,
    GitError,
    config_get,
    config_get_colorbool,
)
from git_client.testing import GitCall
from tests.oracle import git_result


def _set(git: Git, text: str) -> None:
    with (Path(git.directory) / ".git" / "config").open("a", encoding="utf-8") as f:
        f.write(text)


@pytest.mark.parametrize(
    ("type", "written", "read"),
    [
        (None, "Hello", "Hello"),
        ("bool", "yes", True),
        ("bool", "off", False),
        ("int", "7k", 7168),
        ("bool-or-int", "on", True),
        ("bool-or-int", "3", 3),
        ("bool-or-str", "no", False),
        ("bool-or-str", "copies", "copies"),
        ("expiry-date", "never", 0),
        ("color", "red", "\x1b[31m"),
    ],
)
def test_config_values_reads_each_value_as_git_reads_its_type(
    repo: Git, type: ConfigType | None, written: str, read: object
) -> None:
    repo.write_configs(ConfigSet("tool.key", written))

    assert config_get(repo.read_only(), "tool.key", type=type) == {"tool.key": read}


def test_config_values_reads_a_path_as_git_expands_it(
    repo: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    git = Git(repo.directory)
    git.write_configs(ConfigSet("tool.log", "~/logs"))

    assert config_get(git, "tool.log", type="path") == {"tool.log": tmp_path / "logs"}


def test_config_values_reads_many_keys_with_one_git(repo: Git, git_calls: list[GitCall]) -> None:
    _set(repo, "[tool]\n\tlimit = 1\n\tlimit = 2k\n\tother = 3\n")
    git_calls.clear()

    values = config_get(repo, "tool.limit", "tool.missing", "tool.other", type="int")

    # A key's last value, the one git uses.
    assert values == {"tool.limit": 2048, "tool.missing": None, "tool.other": 3}
    assert len(git_calls) == 1


def test_config_values_asks_git_of_no_empty_key(repo: Git, git_calls: list[GitCall]) -> None:
    # An empty alternative in --get-regexp's pattern is an error to macOS' regex library (git
    # fails "invalid key pattern"), though glibc's takes it; "" is no key git prints, so it's
    # left out of the pattern, which is checked here on every system.
    _set(repo, "[tool]\n\tlimit = 1\n")
    git = Git(repo.directory, backend=Backend.GIT)
    git_calls.clear()

    assert config_get(git, "", "tool.limit", "") == {"": None, "tool.limit": "1"}
    assert len(git_calls) == 1
    pattern = git_calls[0][-1]
    assert "||" not in pattern
    assert "(|" not in pattern
    assert "|)" not in pattern

    git_calls.clear()
    assert config_get(git, "") == {"": None}
    assert git_calls == []


def test_config_values_reads_a_key_with_no_value_as_git_does(repo: Git) -> None:
    _set(repo, "[tool]\n\tflag\n")

    assert config_get(repo, "tool.flag", type="bool") == {"tool.flag": True}
    assert config_get(repo, "tool.flag") == {"tool.flag": ""}


# Each written as the config file has it; each looked up in the cases below.
_CASED_CONFIG = (
    "[stack]\n\tperfLogMaxBytes = 1k\n\tkk = 1\n"
    '[branch "Topic"]\n\tpushRemote = 2\n'
    '[branch "a.B.c"]\n\tpushRemote = 3\n'
)

_CASED_KEYS = (
    "stack.perfLogMaxBytes",
    "STACK.PERFLOGMAXBYTES",
    "stack.perflogmaxbytes",
    "branch.Topic.pushRemote",
    "Branch.Topic.PUSHREMOTE",
    "branch.topic.pushremote",  # another subsection: git matches it as written
    "branch.a.B.c.PushRemote",  # a subsection with dots
    "branch.a.b.c.pushremote",
    # Not keys, which git refuses: each finds nothing, with no error.
    "nodot",
    "stack.",
    ".perflogmaxbytes",
    "",
    # A Kelvin sign, which Unicode lowercases to "k", where git lowercases ASCII only.
    "stack.perfLogMa\u212axBytes",
)


def _git_config_get(git: Git, key: str, *options: str) -> str | None:
    """What `git config --get <key>` prints, or None where it finds nothing (or refuses the
    key)."""
    result = git_result(git.directory, "config", *options, "--get", key)
    return result.stdout.decode().removesuffix("\n") if result.returncode == 0 else None


@pytest.mark.parametrize("backend", [Backend.GIT, Backend.SMART, Backend.LIBGIT2])
def test_config_values_finds_a_key_as_git_config_get_finds_it(repo: Git, backend: Backend) -> None:
    _set(repo, _CASED_CONFIG)
    git = Git(repo.directory, backend=backend)
    expected = {key: _git_config_get(git, key) for key in _CASED_KEYS}

    # Each key as the caller gave it, those differing only in case too; one call, or one each.
    assert config_get(git, *_CASED_KEYS) == expected
    assert {key: config_get(git, key)[key] for key in _CASED_KEYS} == expected
    assert expected["stack.perfLogMaxBytes"] == "1k"
    assert expected["branch.topic.pushremote"] is None
    # "stack.Kk" with a Kelvin sign: git refuses it, where Unicode would lowercase it to "kk".
    kelvin = "stack.\u212ak"
    assert _git_config_get(git, kelvin) is None
    assert config_get(git, kelvin) == {kelvin: None}


@pytest.mark.parametrize("backend", [Backend.GIT, Backend.SMART])
def test_config_values_finds_a_key_read_as_a_type_as_git_finds_it(
    repo: Git, backend: Backend
) -> None:
    _set(repo, _CASED_CONFIG)
    git = Git(repo.directory, backend=backend)
    found = {key: _git_config_get(git, key, "--type=int") for key in _CASED_KEYS}
    expected = {key: None if value is None else int(value) for key, value in found.items()}

    assert config_get(git, *_CASED_KEYS, type="int") == expected
    assert expected["stack.perfLogMaxBytes"] == 1024


def test_config_values_takes_a_key_as_it_is_not_as_a_pattern(repo: Git) -> None:
    # Every character a pattern takes as special, and "]" and "}", which it doesn't.
    special = "branch.a b.c(d)[e]{f}|g^$*?+\\é.remote"
    repo.write_configs(
        ConfigSet(special, "special"),
        ConfigSet("branch.x+y.remote", "plus"),
        ConfigSet("branch.xxy.remote", "letters"),
    )

    assert config_get(repo, special, "branch.x+y.remote", "branch.x.y.remote") == {
        special: "special",
        "branch.x+y.remote": "plus",
        "branch.x.y.remote": None,
    }


def test_config_values_raises_for_a_value_git_cant_read_as_the_type(repo: Git) -> None:
    repo.write_configs(ConfigSet("tool.flag", "maybe"))

    with pytest.raises(GitError, match="bad boolean config value 'maybe' for 'tool.flag'"):
        config_get(repo, "tool.flag", type="bool")


def test_config_values_reads_the_users_config_outside_a_repository(tmp_path: Path) -> None:
    assert config_get(Git(tmp_path), "user.name") == {"user.name": "Test"}


def test_config_values_of_no_keys_starts_no_git(repo: Git, git_calls: list[GitCall]) -> None:
    assert config_get(repo, type="bool") == {}
    assert git_calls == []


@pytest.mark.parametrize(
    ("settings", "stdout_is_tty", "enabled"),
    [
        ("", True, True),  # auto, by default
        ("", False, False),
        ("[color]\n\tstack = always\n", False, True),
        ("[color]\n\tstack = false\n", True, False),
        ("[color]\n\tui = never\n", True, False),  # color.ui, where color.stack isn't set
        ("[color]\n\tui = never\n\tstack = auto\n", True, True),
    ],
)
def test_color_enabled_says_what_git_decides(
    repo: Git, monkeypatch: pytest.MonkeyPatch, settings: str, stdout_is_tty: bool, enabled: bool
) -> None:
    _set(repo, settings)
    monkeypatch.setenv("TERM", "xterm")
    git = Git(repo.directory)

    assert (
        config_get_colorbool(git.read_only(), "color.stack", stdout_is_tty=stdout_is_tty) is enabled
    )


def test_color_enabled_is_off_on_a_dumb_terminal_as_git_decides(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TERM", "dumb")
    git = Git(repo.directory)

    assert config_get_colorbool(git, "color.stack", stdout_is_tty=True) is False


def test_color_enabled_raises_for_a_value_git_cant_read(repo: Git) -> None:
    repo.write_configs(ConfigSet("color.stack", "maybe"))

    with pytest.raises(GitError, match="bad boolean config value 'maybe' for 'color.stack'"):
        config_get_colorbool(repo, "color.stack", stdout_is_tty=True)


@pytest.mark.parametrize("key", ["color.myStack", "COLOR.MYSTACK", "color.mystack"])
def test_color_enabled_finds_a_key_as_git_get_colorbool_finds_it(repo: Git, key: str) -> None:
    repo.write_configs(ConfigSet("color.myStack", "always"))
    # git's --get-colorbool finds the key only as git prints it ("color.mystack"), unlike
    # git config --get: config_get_colorbool answers as git does, not as config_get finds keys.
    answer = git_result(repo.directory, "config", "--get-colorbool", key, "false")
    expected = answer.stdout.decode().strip() == "true"

    assert config_get_colorbool(repo, key, stdout_is_tty=False) is expected
    assert expected is (key == "color.mystack")
