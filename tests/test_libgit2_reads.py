"""config_list, config_get and CatFile's names through libgit2: answered in-process as git
answers them, and the cases git answers instead (Backend.SMART) or that raise
(Backend.LIBGIT2)."""

import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pygit2
import pytest
from conftest import rev

from git_client import (
    Backend,
    CatFile,
    ConfigAdd,
    ConfigSet,
    CreateBranch,
    CurrentBranch,
    Git,
    GitError,
    Head,
    IndexPath,
    NeedsGitError,
    Peel,
    Push,
    Reflog,
    RefUpdate,
    Rev,
    SetUpstream,
    TreePath,
    UnknownRevisionError,
    Upstream,
    batch,
    branch,
    config_get,
    config_list,
    ls_tree,
    update_ref,
)
from git_client.testing import GitCall


@pytest.fixture
def configured(repo: Git) -> Git:
    """repo, with a multi-valued key, a key with no value, an empty one and a subsection in
    capitals."""
    repo.write_configs(
        ConfigAdd("test.many", "one"),
        ConfigAdd("test.many", "two"),
        ConfigSet("test.empty", ""),
        ConfigSet("branch.Topic.remote", "origin"),
    )
    with (Path(repo.directory) / ".git" / "config").open("a", encoding="utf-8") as config:
        config.write("[test]\n\tbare\n")  # no value: git reads it as true
    return repo


def test_config_is_read_in_process_as_git_reads_it(
    configured: Git, git_calls: list[GitCall]
) -> None:
    by_git = Git(configured.directory, backend=Backend.GIT)
    keys = (
        "test.many",
        "test.empty",
        "test.bare",
        "branch.Topic.remote",
        "test.unset",
        "nosection",
    )
    expected = (config_list(by_git), config_get(by_git, *keys))
    assert expected[0]["test.bare"] == [None] and expected[0]["test.many"] == ["one", "two"]
    git_calls.clear()

    strict = Git(configured.directory, backend=Backend.LIBGIT2)
    assert (config_list(strict), config_get(strict, *keys)) == expected
    assert not git_calls


@pytest.mark.parametrize("key", ["include.path", "includeIf.onbranch:main.path"])
def test_config_that_includes_others_is_gits(
    configured: Git, tmp_path: Path, git_calls: list[GitCall], key: str
) -> None:
    included = tmp_path / "included"
    included.write_text("[test]\n\tincluded = yes\n", encoding="utf-8")
    configured.write_configs(ConfigSet(key, included.as_posix()))
    with pytest.raises(NeedsGitError, match="config sets include"):
        config_list(Git(configured.directory, backend=Backend.LIBGIT2))
    git_calls.clear()
    assert config_get(configured, "test.included") == {"test.included": "yes"}
    assert len(git_calls) == 1


def test_a_typed_config_value_is_gits(configured: Git, git_calls: list[GitCall]) -> None:
    with pytest.raises(NeedsGitError, match="bool"):
        config_get(Git(configured.directory, backend=Backend.LIBGIT2), "test.bare", type="bool")
    git_calls.clear()
    assert config_get(configured, "test.bare", type="bool") == {"test.bare": True}
    assert len(git_calls) == 1


def test_cat_file_answers_names_in_process(repo: Git, git_calls: list[GitCall]) -> None:
    names: tuple[Rev, ...] = (
        "HEAD", "main", "heads/main", TreePath("HEAD", "a"), Peel("HEAD", "tree"), "no-such",
        TreePath("HEAD", "no-such"),
    )  # fmt: skip
    with CatFile(Git(repo.directory, backend=Backend.GIT)) as objects:
        expected = [objects.info(name) for name in names]
    git_calls.clear()
    with CatFile(Git(repo.directory, backend=Backend.LIBGIT2)) as objects:
        assert [objects.info(name) for name in names] == expected
        assert objects.verify("heads/main") == rev(repo, "HEAD")
        with pytest.raises(UnknownRevisionError, match="bad revision 'heads/no-such'"):
            objects.verify("heads/no-such")
    assert not git_calls


@pytest.mark.parametrize(
    "name", [Push(CurrentBranch()), Reflog("main", 1), IndexPath("a"), Upstream("heads/main")]
)
def test_cat_file_leaves_syntax_libgit2_reads_unlike_git_to_git(
    repo: Git, git_calls: list[GitCall], name: Rev
) -> None:
    with CatFile(Git(repo.directory, backend=Backend.GIT)) as objects:
        expected = objects.info(name)
    with (
        CatFile(Git(repo.directory, backend=Backend.LIBGIT2)) as objects,
        pytest.raises(NeedsGitError, match="doesn't read|for a branch's name"),
    ):
        objects.info(name)
    git_calls.clear()
    with CatFile(repo) as objects:
        assert objects.info(name) == expected
    assert [call[:2] for call in git_calls] == [["cat-file", "--batch-command"]]


def test_cat_file_leaves_a_name_git_warns_of_to_git(repo: Git) -> None:
    update_ref(repo, [RefUpdate("refs/tags/a/b", "HEAD"), RefUpdate("refs/heads/a/b", "HEAD")])
    with CatFile(repo) as objects:
        found = objects.info("a/b")  # ambiguous
    assert found is not None and found.warnings  # git's warning
    with (
        CatFile(Git(repo.directory, backend=Backend.LIBGIT2)) as objects,
        pytest.raises(NeedsGitError, match="ambiguous"),
    ):
        objects.info("a/b")


def test_worktree_config_is_gits(configured: Git, git_calls: list[GitCall]) -> None:
    configured.write_configs(ConfigSet("extensions.worktreeConfig", "true"))
    with pytest.raises(NeedsGitError, match="worktreeconfig"):
        config_list(Git(configured.directory, backend=Backend.LIBGIT2))
    git_calls.clear()
    assert config_list(configured) == config_list(Git(configured.directory, backend=Backend.GIT))
    assert len(git_calls) == 2


def test_config_in_the_environment_is_gits(
    configured: Git, monkeypatch: pytest.MonkeyPatch, git_calls: list[GitCall]
) -> None:
    for name, value in (("COUNT", "1"), ("KEY_0", "test.fromenv"), ("VALUE_0", "yes")):
        monkeypatch.setenv(f"GIT_CONFIG_{name}", value)
    with pytest.raises(NeedsGitError, match="GIT_CONFIG_COUNT"):
        config_list(Git(configured.directory, backend=Backend.LIBGIT2))
    git_calls.clear()
    assert config_get(configured, "test.fromenv") == {"test.fromenv": "yes"}
    assert len(git_calls) == 1


def test_config_escapes_and_continuations_are_read_as_git_reads_them(
    repo: Git, git_calls: list[GitCall]
) -> None:
    with (Path(repo.directory) / ".git" / "config").open("a", encoding="utf-8") as config:
        config.write(
            '[test]\n\tquoted = "a \\"b\\" ; c" ; a comment\n\ttab = x\\ty\\n'
            "\n\tcontinued = one \\\n  two\n\tspaced =   inner  space   \n"
            '[test "Sub \\"x\\""]\n\tkey = v\n'
        )
    expected = config_list(Git(repo.directory, backend=Backend.GIT))
    assert expected["test.quoted"] == ['a "b" ; c'] and expected["test.continued"] == ["one   two"]
    git_calls.clear()
    assert config_list(Git(repo.directory, backend=Backend.LIBGIT2)) == expected
    assert not git_calls


@pytest.fixture
def system_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[Git, Path | None], None]]:
    """Sets where libgit2 reads the system-wide config (a directory with a gitconfig of one
    entry, test.system) and where git says it reads it (the path given; it's not asked), with
    GIT_CONFIG_NOSYSTEM unset."""
    (tmp_path / "system").mkdir()
    (tmp_path / "system" / "gitconfig").write_text("[test]\n\tsystem = 1\n", encoding="utf-8")
    level = pygit2.enums.ConfigLevel.SYSTEM
    searched = pygit2.settings.search_path[level]
    pygit2.settings.search_path[level] = os.fspath(tmp_path / "system")
    monkeypatch.delenv("GIT_CONFIG_NOSYSTEM", raising=False)

    known = batch._system_configs  # pyright: ignore[reportPrivateUsage]

    def gits(git: Git, path: Path | None) -> None:
        key = (git.program, os.environ.get("PATH"), os.environ.get("GIT_EXEC_PATH"))
        monkeypatch.setitem(known, key, None if path is None else os.fspath(path))

    try:
        yield gits
    finally:
        pygit2.settings.search_path[level] = searched


def test_system_config_git_reads_elsewhere_is_gits(
    repo: Git, tmp_path: Path, system_config: Callable[[Git, Path | None], None]
) -> None:
    strict = Git(repo.directory, backend=Backend.LIBGIT2)
    (tmp_path / "prefix").mkdir()
    (tmp_path / "prefix" / "gitconfig").write_text("", encoding="utf-8")
    system_config(strict, tmp_path / "prefix" / "gitconfig")
    with pytest.raises(NeedsGitError, match="system-wide config"):
        config_list(strict)
    system_config(strict, tmp_path / "missing" / "gitconfig")
    with pytest.raises(NeedsGitError, match="system-wide config from no file"):
        config_list(strict)
    system_config(strict, tmp_path / "system" / "gitconfig")
    assert config_list(strict)["test.system"] == ["1"]


def test_where_git_reads_the_system_config_is_asked_once_per_git(
    repo: Git,
    monkeypatch: pytest.MonkeyPatch,
    git_calls: list[GitCall],
    git_version: tuple[int, int, int],
) -> None:
    monkeypatch.setattr(batch, "_system_configs", {})
    monkeypatch.delenv("GIT_CONFIG_NOSYSTEM", raising=False)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.fspath(Path(repo.directory) / "nowhere"))
    config_list(repo)
    assert not git_calls  # GIT_CONFIG_SYSTEM: both read it
    # Where git reads it, asked of git, which reads this file, not the machine's own system
    # config. Old git says where by listing the file's entries with their origin, so it holds one.
    system = Path(repo.directory) / "system-gitconfig"
    system.write_bytes(b"[test]\n\tx = 1\n")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.fspath(system))
    found = batch._git_system_config(repo, {})  # pyright: ignore[reportPrivateUsage]
    assert found is not None and Path(found).resolve() == system.resolve()
    git_calls.clear()
    assert batch._git_system_config(repo, {}) == found  # pyright: ignore[reportPrivateUsage]
    assert not git_calls
    # Another PATH may find another git: asked again.
    path = os.environ.get("PATH", "") + os.pathsep + os.fspath(Path(repo.directory))
    ask = batch._git_system_config  # pyright: ignore[reportPrivateUsage]
    assert ask(repo, {"PATH": path}) == found
    # Before 2.42, git has no `git var GIT_CONFIG_SYSTEM`: `git config --system` says instead.
    asked = ["var"] if git_version >= (2, 42) else ["var", "config"]
    assert [call[0] for call in git_calls] == asked


def test_where_git_reads_the_system_config_is_read_from_git_config_without_git_var(
    repo: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_calls: list[GitCall]
) -> None:
    """`git var GIT_CONFIG_SYSTEM` doesn't answer on every git: before 2.42 there's no such
    variable, and from 2.42 it fails under GIT_CONFIG_NOSYSTEM, which names no file because
    git reads none. Either way `git config --system --show-origin`, which reads the file it's
    told to whatever NOSYSTEM says, says where that file is."""
    known: dict[tuple[str, str | None, str | None], str | None] = {}
    monkeypatch.setattr(batch, "_system_configs", known)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def asked(system: Path) -> Path | None:
        known.clear()  # asked again: each file is a question of its own
        monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.fspath(system))
        found = batch._git_system_config(repo, {})  # pyright: ignore[reportPrivateUsage]
        return None if found is None else Path(found)

    system = tmp_path / "gitconfig"
    system.write_text("[test]\n\tsystem = 1\n", encoding="utf-8")
    assert asked(system) == system
    assert [call[0] for call in git_calls] == ["var", "config"]  # var didn't answer
    # A file git can't read: git says which, and the caller sees it isn't there (see
    # _libgit2_config).
    missing = tmp_path / "missing" / "gitconfig"
    assert asked(missing) == missing
    # An empty file: git lists nothing, so it names no file either, and git can't tell.
    empty = tmp_path / "empty"
    empty.write_text("", encoding="utf-8")
    assert asked(empty) is None


def test_ls_tree_of_an_upstream_is_answered_as_git_does(repo: Git) -> None:
    branch(repo, create=CreateBranch("feat", Head()))
    branch(repo, set_upstream=SetUpstream("feat", "main"))
    by_git = Git(repo.directory, backend=Backend.GIT)

    assert ls_tree(repo, Upstream("feat")) == ls_tree(by_git, Upstream("feat"))
    # git takes @{u} only after a bare branch name: a qualified one is refused, by both
    # (Upstream refuses a full one, "refs/heads/feat", itself).
    with pytest.raises(GitError):
        ls_tree(by_git, Upstream("heads/feat"))
    with pytest.raises(GitError):
        ls_tree(repo, Upstream("heads/feat"))
