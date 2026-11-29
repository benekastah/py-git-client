from pathlib import Path

import pytest

from git_client import ConfigSet, ConfigType, Git, GitError, config_get, config_get_colorbool
from git_client.testing import GitCall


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


def test_config_values_reads_a_key_with_no_value_as_git_does(repo: Git) -> None:
    _set(repo, "[tool]\n\tflag\n")

    assert config_get(repo, "tool.flag", type="bool") == {"tool.flag": True}
    assert config_get(repo, "tool.flag") == {"tool.flag": ""}


def test_config_values_finds_keys_only_as_git_prints_them(repo: Git) -> None:
    repo.write_configs(
        ConfigSet("Commit.gpgSign", "true"),
        ConfigSet("branch.Topic.remote", "origin"),
    )

    # Alone, first, in the middle or last: not one finds a key git prints otherwise.
    for keys in [("commit.gpgSign",), ("commit.gpgSign", "a.b", "Commit.GPGSIGN")]:
        assert config_get(repo, *keys, type="bool") == dict.fromkeys(keys)
    assert config_get(repo, "commit.gpgsign", "branch.Topic.remote") == {
        "commit.gpgsign": "true",
        "branch.Topic.remote": "origin",
    }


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
