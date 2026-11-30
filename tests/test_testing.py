import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from conftest import config_value, rev
from oracle import git_output

import git_client.testing
from git_client import (
    Arg,
    Backend,
    CatFile,
    ConfigAdd,
    ConfigSet,
    Git,
    GitCache,
    GitError,
    NotStartedError,
    PushUpdate,
    ReadOnlyGit,
    Revisions,
    add,
    commit,
    config_list,
    find_git,
    hook_run,
    init,
    push,
    remote_add,
    rev_list,
    rev_parse,
    status,
)
from git_client import clone as clone_repo
from git_client.client import git_ok, git_run
from git_client.testing import FakeGit, GitCall, RepoTemplates, UnexpectedCommand, real_git

pytest_plugins = ["pytester"]


def test_git_sees_the_tests_config_not_the_users(repo: Git, git_config: Path) -> None:
    assert config_list(repo)["user.name"] == ["Test"]
    assert git_config.is_file()


def test_git_starts_no_background_maintenance(
    repo: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_TRACE", str(tmp_path / "trace"))
    traced = Git(repo.directory)

    commit(traced, "second", quiet=True, allow_empty=True)

    assert "maintenance" not in (tmp_path / "trace").read_text(encoding="utf-8")


def test_a_session_is_cut_off_from_the_users_git_setup(
    pytester: pytest.Pytester, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    template = tmp_path / "template"
    template.mkdir()
    (template / "from-the-users-template").write_text("", encoding="utf-8")
    (home / ".config" / "git").mkdir(parents=True)
    (home / ".config" / "git" / "ignore").write_text("ignored-by-user\n", encoding="utf-8")
    (home / ".config" / "git" / "attributes").write_text("* diff=mine\n", encoding="utf-8")
    pytester.makepyfile(
        """
        import os
        import subprocess
        from pathlib import Path

        import pytest

        from git_client import (
            Git,
            GitError,
            Revisions,
            Untracked,
            add,
            init,
            ls_remote,
            rev_list,
            status,
        )
        from git_client.testing import real_git


        # git, as a project's test may run it without the library, in English.
        def git(directory: Path, *args: str, input: bytes = b"") -> subprocess.CompletedProcess[bytes]:
            return subprocess.run(
                [real_git(), "-C", str(directory), *args],
                input=input,
                capture_output=True,
                env={**os.environ, "GIT_TEXTDOMAINDIR": os.devnull},
            )


        def test_inside(tmp_path: Path) -> None:
            client = Git(tmp_path)
            init(client, ".")
            (tmp_path / "ignored-by-user").write_text("x", encoding="utf-8")
            assert status(client).entries == (Untracked("ignored-by-user"),)
            assert git(tmp_path, "check-attr", "diff", "--", "a").stdout == b"a: diff: unspecified\\n"
            add(client, ["ignored-by-user"])
            assert (tmp_path / ".git" / "index").is_file()
            assert not (tmp_path / ".git" / "from-the-users-template").exists()
            assert client.object_id_length() == 40
            assert not (tmp_path / ".git" / "reftable").exists()
            # An editor that leaves the message as it is.
            edited = git(tmp_path, "commit", "--quiet", "--allow-empty", "--edit", "-m", "first")
            assert edited.returncode == 0, edited.stderr
            [first] = rev_list(client, Revisions("HEAD"))
            assert (first.author.name, first.committer.name) == ("Test", "Test")
            rebased = git(tmp_path, "rebase", "--quiet", "--interactive", "HEAD")
            assert rebased.returncode == 0, rebased.stderr
            # No network, and no asking for a password.
            with pytest.raises(GitError, match="transport 'https' not allowed"):
                ls_remote(client, "https://example.invalid/repo.git")
            assert os.environ["GIT_TERMINAL_PROMPT"] == "0"
            asked = git(tmp_path, "credential", "fill", input=b"protocol=https\\nhost=example.invalid\\n\\n")
            assert b"terminal prompts disabled" in asked.stderr
        """
    )
    # Which the tests' config doesn't set: commits would fail.
    (tmp_path / "system-config").write_text(
        "[commit]\n\tgpgSign = true\n[gpg]\n\tprogram = no-such-gpg\n", encoding="utf-8"
    )
    # A program that answers a password prompt, as a desktop's (e.g. KDE's ksshaskpass) does.
    askpass = tmp_path / "askpass"
    askpass.write_text(f"#!{sys.executable}\nprint('secret')\n", encoding="utf-8")
    askpass.chmod(0o755)
    init(Git(tmp_path), "hooks-repository")
    for name, value in {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "GIT_DIR": str(tmp_path / "hooks-repository" / ".git"),
        "GIT_AUTHOR_NAME": "From A Hook",
        "GIT_COMMITTER_NAME": "From A Hook",
        "GIT_INDEX_FILE": str(tmp_path / "hooks-index"),
        "GIT_TEMPLATE_DIR": str(template),
        "GIT_CONFIG_PARAMETERS": "'user.name'='From A Hook'",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "user.name",
        "GIT_CONFIG_VALUE_0": "From A Hook",
        "GIT_CONFIG_SYSTEM": str(tmp_path / "system-config"),
        "GIT_EDITOR": "false",
        "GIT_SEQUENCE_EDITOR": "false",
        "GIT_ALLOW_PROTOCOL": "file:https",
        "GIT_TERMINAL_PROMPT": "1",
        "GIT_DEFAULT_HASH": "sha256",
        "GIT_DEFAULT_REF_FORMAT": "reftable",
        "GIT_ASKPASS": str(askpass),
        "SSH_ASKPASS": str(askpass),
    }.items():
        monkeypatch.setenv(name, value)

    result = pytester.runpytest_subprocess("-p", "git_client.testing", "-p", "no:xdist")

    result.assert_outcomes(passed=1)


def test_the_variables_git_names_local_to_a_repository_dont_reach_the_tests(
    pytester: pytest.Pytester, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each variable git says is the repository's, as a hook running the tests would pass on.
    local = git_output(tmp_path, "rev-parse", "--local-env-vars").split()
    pytester.makepyfile(
        f"""
        import os

        def test_inside() -> None:
            assert [name for name in {local!r} if name in os.environ] == []
        """
    )
    for name in local:
        monkeypatch.setenv(name, str(tmp_path / "from-a-hook"))

    result = pytester.runpytest_subprocess("-p", "git_client.testing", "-p", "no:xdist")

    result.assert_outcomes(passed=1)


def test_a_submodules_super_prefix_doesnt_reach_the_tests(
    pytester: pytest.Pytester, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As git before 2.40 gives a submodule's commands, which it then lists among the variables
    # local to a repository, but with which it runs almost no command, the plugin's own
    # `rev-parse --local-env-vars` included: so it's cleared before git is asked.
    pytester.makepyfile(
        """
        import os
        from pathlib import Path

        from git_client import Git, init, rev_parse


        def test_inside(tmp_path: Path) -> None:
            assert "GIT_INTERNAL_SUPER_PREFIX" not in os.environ
            init(Git(tmp_path), ".")
            assert rev_parse(Git(tmp_path), "HEAD") == [None]
        """
    )
    monkeypatch.setenv("GIT_INTERNAL_SUPER_PREFIX", "sub/")

    result = pytester.runpytest_subprocess("-p", "git_client.testing", "-p", "no:xdist")

    result.assert_outcomes(passed=1)


def test_a_projects_own_git_config_fixture_keeps_the_isolation(
    pytester: pytest.Pytester, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytester.makeconftest(
        """
        from pathlib import Path

        import pytest

        from git_client.testing import TEST_GIT_CONFIG


        @pytest.fixture(scope="session")
        def git_config(tmp_path_factory: pytest.TempPathFactory) -> Path:
            config = tmp_path_factory.mktemp("own") / "config"
            config.write_text(TEST_GIT_CONFIG, encoding="utf-8")
            return config
        """
    )
    pytester.makepyfile(
        """
        import os
        from pathlib import Path

        from git_client import Git, init


        def test_inside(tmp_path: Path, git_config: Path) -> None:
            assert "GIT_DIR" not in os.environ
            assert os.environ["GIT_CONFIG_GLOBAL"] == str(git_config)
            init(Git(tmp_path), ".")
        """
    )
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))

    result = pytester.runpytest_subprocess("-p", "git_client.testing", "-p", "no:xdist")

    result.assert_outcomes(passed=1)


def test_each_test_has_a_config_of_its_own_with_the_projects_entries(
    pytester: pytest.Pytester,
) -> None:
    pytester.makeconftest(
        """
        import pytest

        from git_client.testing import TEST_GIT_CONFIG


        @pytest.fixture(scope="session")
        def git_config_text() -> str:
            return TEST_GIT_CONFIG + "[commit]\\n\\tgpgSign = false\\n"
        """
    )
    pytester.makepyfile(
        """
        from pathlib import Path

        from git_client import ConfigSet, Git, config_list, init


        def test_first(tmp_path: Path) -> None:
            Git(tmp_path).write_configs(ConfigSet("leak.x", "1"), scope="global")


        def test_second(tmp_path: Path) -> None:
            init(Git(tmp_path), ".")
            entries = config_list(Git(tmp_path))
            assert "leak.x" not in entries
            assert entries["commit.gpgsign"] == ["false"]
            assert entries["user.name"] == ["Test"]
        """
    )

    result = pytester.runpytest_subprocess("-p", "git_client.testing", "-p", "no:xdist")

    result.assert_outcomes(passed=2)


def test_outside_any_repository_runs_a_test_where_git_finds_none(
    pytester: pytest.Pytester,
) -> None:
    pytester.makepyfile(
        """
        from pathlib import Path

        import pytest

        from git_client import Git, NotARepositoryError, rev_parse


        @pytest.mark.usefixtures("outside_any_repository")
        def test_inside() -> None:
            assert list(Path.cwd().iterdir()) == []
            with pytest.raises(NotARepositoryError):
                rev_parse(Git(), git_dir=True)
        """
    )
    # Its temporary directories in a repository, as they are with --basetemp in a project.
    init(Git(pytester.path), "project")

    result = pytester.runpytest_subprocess(
        "-p",
        "git_client.testing",
        "-p",
        "no:xdist",
        f"--basetemp={pytester.path / 'project' / 'tmp'}",
    )

    result.assert_outcomes(passed=1)


def test_git_finds_no_repository_above_any_temporary_directory(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytester.makepyfile(
        """
        import tempfile
        from pathlib import Path

        import pytest

        from git_client import Git, NotARepositoryError, rev_parse


        def test_in_pytests_temporary_directory(tmp_path: Path) -> None:
            with pytest.raises(NotARepositoryError):
                rev_parse(Git(tmp_path), git_dir=True)


        def test_in_pythons_temporary_directory() -> None:
            with pytest.raises(NotARepositoryError):
                rev_parse(Git(tempfile.mkdtemp()), git_dir=True)


        def test_below_the_users_own_ceiling() -> None:
            with pytest.raises(NotARepositoryError):
                rev_parse(Git(Path("project", "elsewhere", "sub")), git_dir=True)
        """
    )
    # Both kinds of temporary directory in a repository, as a project's tooling may put them.
    init(Git(pytester.path), "project")
    (pytester.path / "project" / "tmp").mkdir()
    monkeypatch.setenv("TMPDIR", str(pytester.path / "project" / "tmp"))
    # A ceiling of the user's own, outside both, which the tests' git keeps.
    (pytester.path / "project" / "elsewhere" / "sub").mkdir(parents=True)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(pytester.path / "project" / "elsewhere"))

    result = pytester.runpytest_subprocess(
        "-p",
        "git_client.testing",
        "-p",
        "no:xdist",
        f"--basetemp={pytester.path / 'project' / 'basetemp'}",
    )

    result.assert_outcomes(passed=3)


def test_templates_build_under_the_sessions_config(
    repo_templates: RepoTemplates, tmp_path: Path
) -> None:
    def make(directory: Path) -> None:
        init(Git(directory), "repo")
        commit(Git(directory / "repo"), "first", quiet=True, allow_empty=True)

    Git(tmp_path).write_configs(ConfigSet("user.name", "Only This Test"), scope="global")
    repo_templates.build("under-session-config", make)

    copy = repo_templates.copy("under-session-config", tmp_path / "copy") / "repo"
    assert rev_list(Git(copy), Revisions("HEAD"), max_count=1)[0].author.name == "Test"


def test_git_calls_records_each_git_process_and_lets_it_run(
    repo: Git, git_calls: list[GitCall]
) -> None:
    git_run(repo, "commit", "--quiet", "--allow-empty", "-m", "second")
    with CatFile(Git(repo.directory, backend=Backend.GIT)) as cat_file:
        cat_file.resolve("HEAD")

    assert git_run(repo, "log", "-1", "--format=%s") == "second"
    assert git_calls == [
        ["commit", "--quiet", "--allow-empty", "-m", "second"],
        ["cat-file", "--batch-command"],
        ["log", "-1", "--format=%s"],
    ]


def test_git_calls_records_a_read_only_clients_processes(
    repo: Git, git_calls: list[GitCall]
) -> None:
    git = ReadOnlyGit(repo.directory, backend=Backend.GIT)
    rev_parse(git, "HEAD")
    with CatFile(git) as cat_file:
        cat_file.resolve("HEAD")

    assert git_calls == [["cat-file", "--batch-check"], ["cat-file", "--batch-command"]]


def test_git_calls_records_no_process_a_stopping_client_doesnt_start(
    repo: Git, git_calls: list[GitCall]
) -> None:
    git = Git(repo.directory, stopping=lambda: True)
    with pytest.raises(NotStartedError):
        git_run(git, "log", "-1")
    with CatFile(git) as cat_file, pytest.raises(NotStartedError):
        cat_file.resolve("HEAD")
    with pytest.raises(NotStartedError):
        rev_parse(ReadOnlyGit(repo.directory, stopping=lambda: True), "HEAD")

    assert git_calls == []


@pytest.mark.usefixtures("fresh_find_git")
def test_git_calls_records_the_git_each_process_ran(
    repo: Git, git_calls: list[GitCall], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The real git, spelled as no search for git would: only the variable can name it so.
    named = os.path.join(os.path.dirname(real_git()), ".", os.path.basename(real_git()))
    monkeypatch.setenv("MY_TOOL_GIT", named)

    git_run(Git(repo.directory, env_var="MY_TOOL_GIT"), "log", "-1")
    with CatFile(Git(repo.directory, program=real_git(), backend=Backend.GIT)) as cat_file:
        cat_file.resolve("HEAD")

    assert [(call.program, call) for call in git_calls] == [
        (named, ["log", "-1"]),
        (real_git(), ["cat-file", "--batch-command"]),
    ]


def test_git_calls_records_the_directory_each_process_ran_in(
    repo: Git, tmp_path: Path, git_calls: list[GitCall]
) -> None:
    sub = Path(repo.directory) / "sub"
    sub.mkdir()
    status(Git(sub))
    status(ReadOnlyGit(repo.directory))

    assert [call.directory for call in git_calls] == [str(sub), repo.directory]


@pytest.fixture
def new_clone(request: pytest.FixtureRequest, repo_templates: RepoTemplates, tmp_path: Path) -> Git:
    """A copy of make_origin_and_clone's clone, from a template built for this test alone, so
    building it, and repointing the copy's remote, happen while this fixture is set up."""
    name = f"new-clone-{request.node.name}"
    repo_templates.build(name, make_origin_and_clone)
    return Git(repo_templates.copy(name, tmp_path / "copy") / "clone")


def test_git_calls_leaves_out_a_template_set_up_after_it(
    git_calls: list[GitCall], new_clone: Git
) -> None:
    git_run(new_clone, "status", "--porcelain")

    assert git_calls == [["status", "--porcelain"]]


def test_git_calls_leaves_out_a_template_set_up_before_it(
    new_clone: Git, git_calls: list[GitCall]
) -> None:
    git_run(new_clone, "status", "--porcelain")

    assert git_calls == [["status", "--porcelain"]]


def test_these_tests_run_the_real_git() -> None:
    assert find_git() == real_git()


def test_real_git_is_the_git_on_path_if_gits_exec_path_has_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_EXEC_PATH", str(tmp_path))
    real_git.cache_clear()
    try:
        assert real_git() == find_git()
    finally:
        real_git.cache_clear()


def test_real_git_is_the_git_in_gits_exec_path() -> None:
    exec_path = Path(git_output(".", "--exec-path"))
    beside = exec_path / ("git.exe" if sys.platform == "win32" else "git")

    if beside.exists():
        assert Path(real_git()) == beside
    assert git_output(".", "--version").startswith("git version")


def make_origin_and_clone(directory: Path) -> None:
    init(Git(directory), str(directory / "origin.git"), bare=True)
    clone_repo(Git(directory), str(directory / "origin.git"), str(directory / "clone"))
    clone = Git(directory / "clone")
    commit(clone, "first", quiet=True, allow_empty=True)
    push(clone, "origin", [PushUpdate("refs/heads/main", "HEAD")])
    clone.write_configs(ConfigSet("remote.origin.pushurl", str(directory / "origin.git")))


def test_a_copy_fetches_and_pushes_its_own_copy_of_each_remote(
    repo_templates: RepoTemplates, tmp_path: Path
) -> None:
    repo_templates.build("origin-and-clone", make_origin_and_clone)
    first = repo_templates.copy("origin-and-clone", tmp_path / "first")
    second = repo_templates.copy("origin-and-clone", tmp_path / "second")

    commit(Git(first / "clone"), "only in first", quiet=True, allow_empty=True)
    push(Git(first / "clone"), "origin", [PushUpdate("refs/heads/main", "HEAD")])

    assert (
        rev_list(Git(first / "origin.git"), Revisions("main"), max_count=1)[0].subject
        == "only in first"
    )
    assert (
        rev_list(Git(second / "origin.git"), Revisions("main"), max_count=1)[0].subject == "first"
    )
    assert (
        rev_list(
            Git(repo_templates.root / "origin-and-clone" / "origin.git"),
            Revisions("HEAD"),
            max_count=1,
        )[0].subject
        == "first"
    )


def traced_commands(trace: Path) -> list[str]:
    """The git commands GIT_TRACE wrote to `trace`, one per git process."""
    if not trace.exists():
        return []
    lines = trace.read_text(encoding="utf-8").splitlines()
    return [line.split("built-in: git ", 1)[1] for line in lines if "built-in: git " in line]


def test_a_copy_takes_one_git_per_url_it_repoints(
    repo_templates: RepoTemplates, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_templates.build("origin-and-clone", make_origin_and_clone)
    monkeypatch.setenv("GIT_TRACE", str(tmp_path / "trace"))

    copy = repo_templates.copy("origin-and-clone", tmp_path / "copy")

    # Only the writes: what to repoint was read once, as the template was built.
    commands = traced_commands(tmp_path / "trace")
    assert [command.split()[:2] for command in commands] == [
        ["config", "--local"],
        ["config", "--local"],
    ]
    assert [command.split()[2] for command in commands] == [
        "remote.origin.url",
        "remote.origin.pushurl",
    ]
    for key in ("remote.origin.url", "remote.origin.pushurl"):
        assert Path(config_value(Git(copy / "clone"), key)) == copy / "origin.git"


@pytest.mark.usefixtures("fresh_find_git")
def test_a_copy_runs_the_real_git_whatever_git_is_on_path(
    repo_templates: RepoTemplates, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_templates.build("origin-and-clone", make_origin_and_clone)
    real_git()  # found once per process, before PATH changes, as in a session
    # A git on PATH that can't run, so that only real_git()'s does.
    name = "git.exe" if sys.platform == "win32" else "git"
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / name).write_bytes(b"")
    (tmp_path / "bin" / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    find_git.cache_clear()

    copy = repo_templates.copy("origin-and-clone", tmp_path / "copy")

    url = config_value(Git(copy / "clone", program=real_git()), "remote.origin.url")
    assert Path(url) == copy / "origin.git"


def make_nested(directory: Path) -> None:
    # A name git quotes in its config file, for its "#".
    init(Git(directory), str(directory / "up #1.git"), bare=True)
    init(Git(directory), str(directory / "deep" / "down" / "work"))
    work = Git(directory / "deep" / "down" / "work")
    remote_add(work, "origin", str(directory / "up #1.git"))
    work.write_configs(ConfigAdd("remote.origin.url", str(directory / "up #1.git")))
    remote_add(work, "elsewhere", "https://example.org/x.git")
    # As a person might write it: the old form of section, and a comment.
    upstream = (directory / "up #1.git").as_posix()
    with (directory / "deep" / "down" / "work" / ".git" / "config").open(
        "a", encoding="utf-8"
    ) as config:
        config.write(f'[remote.ByHand]\n\tURL = "{upstream}" ; written by hand\n')


def test_repoints_every_url_of_a_repository_however_deep(
    repo_templates: RepoTemplates, tmp_path: Path
) -> None:
    repo_templates.build("nested", make_nested)
    copy = repo_templates.copy("nested", tmp_path / "copy")

    work = Git(copy / "deep" / "down" / "work")
    urls = [url for url in config_list(work)["remote.origin.url"] if url is not None]

    assert [Path(url) for url in urls] == [copy / "up #1.git", copy / "up #1.git"]
    assert config_value(work, "remote.elsewhere.url") == "https://example.org/x.git"
    assert Path(config_value(work, "remote.byhand.url")) == copy / "up #1.git"


def make_hand_written_urls(directory: Path) -> None:
    init(Git(directory), "work")
    top = directory.as_posix()
    # What git reads, though it writes none of it so: an entry on its section's line, a value
    # continued on the next line, a backslash, quotes, "#" and spaces in a quoted value.
    with (directory / "work" / ".git" / "config").open("a", encoding="utf-8") as config:
        config.write(
            f'[remote "header"] url = "{top}/up #1.git"\n'
            f'[remote "continued"]\n\turl = {top}/con\\\ntinued.git\n'
            f'\tpushurl = "{top}/a \\"quoted\\" back\\\\slash.git" # a comment\n'
        )


def test_repoints_each_url_as_git_reads_it(repo_templates: RepoTemplates, tmp_path: Path) -> None:
    source = repo_templates.build("hand-written-urls", make_hand_written_urls)
    copy = repo_templates.copy("hand-written-urls", tmp_path / "copy")

    keys = ("remote.header.url", "remote.continued.url", "remote.continued.pushurl")
    for key in keys:
        url = config_value(Git(source / "work"), key)
        assert Path(config_value(Git(copy / "work"), key)) == copy / Path(url).relative_to(source)


def make_unreadable_repositories(directory: Path) -> None:
    # A directory that looks like a bare repository, but whose HEAD git can't read.
    (directory / "fake.git" / "objects").mkdir(parents=True)
    (directory / "fake.git" / "HEAD").write_bytes(b"garbage\n")
    (directory / "fake.git" / "config").write_bytes(b'[remote "o"]\n\turl = x\n')
    # A repository whose config git can't parse.
    init(Git(directory), "broken")
    with (directory / "broken" / ".git" / "config").open("ab") as config:
        config.write(b'[remote "o"]\n\turl = ' + directory.as_posix().encode() + b"\n[bad\n")


def test_a_repository_git_cant_read_is_copied_as_it_is(
    repo_templates: RepoTemplates, tmp_path: Path
) -> None:
    source = repo_templates.build("unreadable", make_unreadable_repositories)
    copy = repo_templates.copy("unreadable", tmp_path / "copy")

    for file in ("fake.git/config", "broken/.git/config"):
        assert (copy / file).read_bytes() == (source / file).read_bytes()


def make_repository_in_a_lookalike(directory: Path) -> None:
    # Laid out as a bare repository is, but git reads none there (its HEAD names nothing).
    (directory / "lookalike" / "objects").mkdir(parents=True)
    (directory / "lookalike" / "HEAD").write_bytes(b"garbage\n")
    (directory / "lookalike" / "config").write_bytes(b"")
    init(Git(directory), str(directory / "origin.git"), bare=True)
    init(Git(directory), str(directory / "lookalike" / "work"))
    remote_add(Git(directory / "lookalike" / "work"), "origin", str(directory / "origin.git"))


def test_repoints_a_repository_inside_a_directory_git_doesnt_read_as_one(
    repo_templates: RepoTemplates, tmp_path: Path
) -> None:
    repo_templates.build("lookalike", make_repository_in_a_lookalike)

    copy = repo_templates.copy("lookalike", tmp_path / "copy")

    work = Git(copy / "lookalike" / "work")
    assert Path(config_value(work, "remote.origin.url")) == copy / "origin.git"


def test_a_build_raises_where_git_fails_on_a_repository_it_reads(
    repo_templates: RepoTemplates, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The plugin's own command gone wrong, not the repository: git can read that.
    monkeypatch.setattr(git_client.testing, "_URL_KEYS", "(")

    with pytest.raises(GitError, match="invalid key pattern"):
        repo_templates.build("bad-pattern", make_origin_and_clone)


def make_file_url_remotes(directory: Path) -> None:
    init(Git(directory), str(directory / "origin.git"), bare=True)
    init(Git(directory), str(directory / "work"))
    work = Git(directory / "work")
    remote_add(work, "origin", (directory / "origin.git").as_uri())
    remote_add(work, "outside", (directory.parent / "elsewhere.git").as_uri())


def test_repoints_a_file_url_into_the_template(
    repo_templates: RepoTemplates, tmp_path: Path
) -> None:
    repo_templates.build("file-urls", make_file_url_remotes)
    copy = repo_templates.copy("file-urls", tmp_path / "copy")

    work = Git(copy / "work")
    assert config_value(work, "remote.origin.url") == (copy / "origin.git").as_uri()
    outside = (repo_templates.root / "elsewhere.git").as_uri()
    assert config_value(work, "remote.outside.url") == outside


def test_a_template_keeps_no_sample_hooks(repo_templates: RepoTemplates, tmp_path: Path) -> None:
    repo_templates.build("origin-and-clone", make_origin_and_clone)

    copy = repo_templates.copy("origin-and-clone", tmp_path / "copy")

    for hooks in (copy / "clone" / ".git" / "hooks", copy / "origin.git" / "hooks"):
        assert hooks.is_dir()
        assert list(hooks.iterdir()) == []


def test_copying_a_repository_without_remotes_starts_no_git(
    repo_templates: RepoTemplates, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def make_plain(directory: Path) -> None:
        init(Git(directory), "repo")

    repo_templates.build("plain", make_plain)
    monkeypatch.setenv("GIT_TRACE", str(tmp_path / "trace"))

    assert (repo_templates.copy("plain", tmp_path / "copy") / "repo" / ".git").is_dir()
    assert traced_commands(tmp_path / "trace") == []


def make_symlink(directory: Path) -> None:
    init(Git(directory), "repo")
    (directory / "repo" / "a").write_bytes(b"a\n")
    (directory / "repo" / "link").symlink_to("a")
    (directory / "repo" / "dangling").symlink_to("no-such-file")
    add(Git(directory / "repo"), all=True)
    commit(Git(directory / "repo"), "links", quiet=True)


def test_a_copy_keeps_symlinks_as_they_are(repo_templates: RepoTemplates, tmp_path: Path) -> None:
    try:
        (tmp_path / "link").symlink_to("target")
    except OSError:
        pytest.skip("symlinks can't be made here (Windows without developer mode)")
    repo_templates.build("symlink", make_symlink)

    copy = repo_templates.copy("symlink", tmp_path / "copy") / "repo"

    assert status(Git(copy)).entries == ()
    assert (copy / "link").readlink() == Path("a")


def test_a_template_is_built_once(repo_templates: RepoTemplates) -> None:
    builds: list[Path] = []

    for _ in range(2):
        repo_templates.build("counted", builds.append)

    assert len(builds) == 1


def test_a_build_that_fails_leaves_nothing_behind(repo_templates: RepoTemplates) -> None:
    def fails(directory: Path) -> None:
        # A commit, so there are read-only objects to delete, which on Windows takes more.
        init(Git(directory), "repo")
        commit(Git(directory / "repo"), "first", quiet=True, allow_empty=True)
        raise RuntimeError("couldn't make it")

    for _ in range(2):
        with pytest.raises(RuntimeError, match="couldn't make it"):
            repo_templates.build("fails", fails)


def test_a_fake_gits_read_only_one_answers_from_its_responses_and_records_in_its_calls() -> None:
    git = FakeGit(object_id_length=40, timeout=3, cache=GitCache())
    git.respond(["var"], stdout="A U Thor <a@example.com> 1 +0000\n")
    git.respond(["rev-parse"], stdout="sub/\n../\ntrue\n/r/.git\n/r/.git\n")
    reader = git.read_only()

    assert reader.var("GIT_AUTHOR_IDENT") == "A U Thor <a@example.com> 1 +0000"
    assert reader.prefix() == "sub/"
    assert (git.cdup(), reader.timeout) == ("../", 3)  # what the reader was told
    assert not isinstance(reader, FakeGit)
    assert git.commands == [
        ["var", "GIT_AUTHOR_IDENT"],
        ["rev-parse", "--path-format=absolute", "--show-prefix", "--show-cdup"]
        + ["--is-inside-work-tree", "--git-dir", "--git-common-dir"],
    ]
    with CatFile(reader) as cat_file, pytest.raises(UnexpectedCommand, match="cat-file"):
        cat_file.resolve("HEAD")


class FakeTimedGit(FakeGit):
    """A faked tool's Git whose `_process` and `_popen` note each command, as one that times
    them would."""

    def __init__(self) -> None:
        super().__init__()
        self.timed: list[str] = []

    def _process(self, *args: Arg, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        self.timed.append(os.fsdecode(args[0]))
        return super()._process(*args, **kwargs)

    def _popen(self, *args: Arg, **kwargs: Any) -> subprocess.Popen[bytes]:
        self.timed.append(os.fsdecode(args[0]))
        return super()._popen(*args, **kwargs)


def test_a_faked_subclass_doesnt_see_its_read_only_ones_reads() -> None:
    # As a real Git's subclass doesn't see those of the plain ReadOnlyGit its read_only() gives.
    git = FakeTimedGit()
    git.respond(["var"], stdout="A U Thor <a@example.com> 1 +0000\n")
    reader = git.read_only()

    reader.var("GIT_AUTHOR_IDENT")
    with CatFile(reader) as cat_file, pytest.raises(UnexpectedCommand):
        cat_file.resolve("HEAD")

    assert git.timed == []
    assert git.commands == [["var", "GIT_AUTHOR_IDENT"]]


def test_fake_git_answers_from_its_responses_and_records_each_command() -> None:
    git = FakeGit()
    git.respond(["rev-parse", "--abbrev-ref"], stdout="main\n")
    git.respond(["merge-base", "--is-ancestor"], returncode=1)

    assert git_run(git, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert not git_ok(git, "merge-base", "--is-ancestor", "a", "b")
    assert git.commands == [
        ["rev-parse", "--abbrev-ref", "HEAD"],
        ["merge-base", "--is-ancestor", "a", "b"],
    ]


def test_fake_git_answers_with_the_first_response_that_matches() -> None:
    git = FakeGit()
    git.respond(["rev-parse", "--verify"], stdout="first\n")
    git.respond(["rev-parse"], stdout="second\n")

    assert git_run(git, "rev-parse", "--verify", "HEAD") == "first"
    assert git_run(git, "rev-parse", "HEAD") == "second"


def test_fake_git_answers_once_with_a_response_given_once() -> None:
    git = FakeGit()
    git.respond(["rev-parse"], stdout="before\n", once=True)
    git.respond(["rev-parse"], stdout="after\n")

    assert git_run(git, "rev-parse", "HEAD") == "before"
    assert git_run(git, "rev-parse", "HEAD") == "after"
    assert git_run(git, "rev-parse", "HEAD") == "after"


def test_fake_git_records_what_was_sent_on_stdin() -> None:
    git = FakeGit()
    git.respond(["update-ref"])

    git_run(git, "update-ref", "--stdin", input="delete refs/heads/old\n")

    assert git.calls[-1].input == b"delete refs/heads/old\n"


def test_fake_git_records_what_each_command_added_to_the_environment() -> None:
    git = FakeGit(git_dir="elsewhere")
    git.respond(["hook", "run"])

    hook_run(git, "pre-commit", env={"MY_VALUE": "given"})

    assert git.calls[-1].env == {
        "GIT_DIR": "elsewhere",  # text, as it is in os.environ, whatever git is given
        "MY_VALUE": "given",
    }


def test_fake_git_cant_start_a_long_lived_git() -> None:
    with CatFile(FakeGit()) as cat_file, pytest.raises(UnexpectedCommand, match="cat-file"):
        cat_file.resolve("HEAD")


def test_fake_git_starts_nothing_once_stopping() -> None:
    stop = threading.Event()
    git = FakeGit(stopping=stop.is_set)
    git.respond(["rev-parse"], stdout="main\n")
    git_run(git, "rev-parse", "HEAD")
    stop.set()

    with pytest.raises(NotStartedError):
        rev(git, "HEAD")
    with CatFile(git) as cat_file, pytest.raises(NotStartedError):
        cat_file.resolve("HEAD")
    assert git.commands == [["rev-parse", "HEAD"]]


def test_fake_git_fails_on_a_command_it_has_no_response_for() -> None:
    git = FakeGit()

    with pytest.raises(UnexpectedCommand, match="git push origin main"):
        git_run(git, "push", "origin", "main")


class StoppingGit(Git):
    """A project's own Git, as move-forward's: its own constructor, which names git through
    its variable (or the program it's given, None if not) and asks its own `stopping`, and a
    method of its own."""

    stopped = False

    def __init__(
        self, directory: Path, *, program: str | None = None, timeout: float | None = 5
    ) -> None:
        super().__init__(
            directory,
            program=program,
            env_var="NO_SUCH_TOOL_GIT",
            timeout=timeout,
            stopping=lambda: self.stopped,
        )

    def author(self) -> str | None:
        return self.var("GIT_AUTHOR_IDENT")


class FakeStoppingGit(StoppingGit, FakeGit):
    pass


def test_fake_git_stands_in_for_a_projects_own_git(tmp_path: Path) -> None:
    git = FakeStoppingGit(tmp_path)
    git.respond(["var"], stdout="A U Thor <a@example.com> 1 +0000\n")

    assert git.author() == "A U Thor <a@example.com> 1 +0000"
    assert git.commands == [["var", "GIT_AUTHOR_IDENT"]]
    assert (git.directory, git.timeout) == (str(tmp_path), 5)
    assert git.program == "git"  # not looked for, though the subclass gave None
    git.stopped = True
    with pytest.raises(NotStartedError):
        git.author()
