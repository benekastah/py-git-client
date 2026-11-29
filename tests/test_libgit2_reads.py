"""config_list, config_get and CatFile's names through libgit2: answered in-process as git
answers them, and the cases git answers instead (Backend.SMART) or that raise
(Backend.LIBGIT2)."""

from pathlib import Path

import pytest
from conftest import rev

from git_client import (
    Backend,
    CatFile,
    ConfigAdd,
    ConfigSet,
    Git,
    NeedsGitError,
    RefUpdate,
    UnknownRevisionError,
    config_get,
    config_list,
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
    names = ("HEAD", "main", "HEAD:a", "HEAD^{tree}", "no-such", "HEAD:no-such")
    with CatFile(Git(repo.directory, backend=Backend.GIT)) as objects:
        expected = [objects.info(name) for name in names]
    git_calls.clear()
    with CatFile(Git(repo.directory, backend=Backend.LIBGIT2)) as objects:
        assert [objects.info(name) for name in names] == expected
        assert objects.verify("main") == rev(repo, "HEAD")
        with pytest.raises(UnknownRevisionError, match="bad revision 'no-such'"):
            objects.verify("no-such")
    assert not git_calls


@pytest.mark.parametrize("name", ["@{push}", "main@{1}", ":a", "HEAD^{/first}"])
def test_cat_file_leaves_syntax_libgit2_reads_unlike_git_to_git(
    repo: Git, git_calls: list[GitCall], name: str
) -> None:
    with CatFile(Git(repo.directory, backend=Backend.GIT)) as objects:
        expected = objects.info(name)
    with (
        CatFile(Git(repo.directory, backend=Backend.LIBGIT2)) as objects,
        pytest.raises(NeedsGitError, match="doesn't read"),
    ):
        objects.info(name)
    git_calls.clear()
    with CatFile(repo) as objects:
        assert objects.info(name) == expected
    assert [call[:2] for call in git_calls] == [["cat-file", "--batch-command"]]


def test_cat_file_leaves_a_name_git_warns_of_to_git(repo: Git) -> None:
    update_ref(repo, [RefUpdate("refs/tags/main", "HEAD")])  # "main" is ambiguous
    with CatFile(repo) as objects:
        found = objects.info("main")
    assert found is not None and found.warnings  # git's warning
    with (
        CatFile(Git(repo.directory, backend=Backend.LIBGIT2)) as objects,
        pytest.raises(NeedsGitError, match="ambiguous"),
    ):
        objects.info("main")
