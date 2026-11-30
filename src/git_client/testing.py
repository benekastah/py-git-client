"""For testing tools that run git: a git config of the tests' own, the real git, repositories
built once per session and copied for each test, and a fake `Git` for unit tests of the
commands a tool runs.

Load it as a pytest plugin, in a project's top conftest.py (`pytest_plugins =
["git_client.testing"]`) or with `-p git_client.testing`, for its fixtures (`git_config`,
`git_config_text`, `repo_templates`, `git_calls`, `fresh_find_git`,
`outside_any_repository`). It imports pytest, so only tests should import it.
"""

import contextlib
import contextvars
import functools
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

import pytest

import git_client.client
from git_client.client import (
    CLIENT_TIMEOUT,
    Arg,
    Backend,
    EnvValue,
    Git,
    GitCache,
    ReadOnlyGit,
    Timeout,
    added_environment,
    decode,
    encode,
    error_from,
    find_git,
    git_process,
    git_run,
    git_run_bytes,
    git_succeeds,
    refuse_if_stopping,
)
from git_client.performance import PerformanceRecorder

TEST_GIT_CONFIG = """\
[user]
\tname = Test
\temail = test@example.com
[init]
\tdefaultBranch = main
[maintenance]
\tauto = false
[gc]
\tauto = 0
[core]
\texcludesFile =
\tattributesFile =
"""
"""The tests' git config: an identity, main as the first branch, no background maintenance
(which would start a `git maintenance run --auto` after each commit, fetch and push), and no
global ignore or attributes file (`~/.config/git/ignore` and `attributes` would otherwise
still apply)."""

GIT_ENVIRONMENT_VARIABLES = (
    "GIT_NAMESPACE",
    "GIT_QUARANTINE_PATH",
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_AUTHOR_DATE",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
    "GIT_COMMITTER_DATE",
    "GIT_REFLOG_ACTION",
    "GIT_TEMPLATE_DIR",
    "GIT_DEFAULT_HASH",
    "GIT_DEFAULT_REF_FORMAT",
    "GIT_SEQUENCE_EDITOR",
    "GIT_ASKPASS",
    "SSH_ASKPASS",
    "GIT_INTERNAL_SUPER_PREFIX",
)
"""git's variables that the tests' git mustn't inherit (e.g. from a git hook that runs the
tests), since they win over any config, beyond those `git rev-parse --local-env-vars` lists
(which repository to use and what's in it, and extra config: GIT_DIR, GIT_INDEX_FILE,
GIT_CONFIG_PARAMETERS, ...), which the plugin asks git for: the namespace and quarantine a
hook runs in, who's committing, the reflog's message, GIT_TEMPLATE_DIR, which would copy a
user's hooks into each new repository, the object and ref formats of a new repository
(GIT_DEFAULT_HASH, GIT_DEFAULT_REF_FORMAT: e.g. sha256 ids), the user's editor for `rebase
-i`, and the programs git runs to ask for a username or password (GIT_ASKPASS, then
SSH_ASKPASS, which a desktop may set), even with GIT_TERMINAL_PROMPT=0. And
GIT_INTERNAL_SUPER_PREFIX, the path git before 2.40 gives a submodule's commands, which it
lists among them but with which it runs almost no command, `rev-parse` included: so it's
gone before the plugin asks."""

GIT_SETTINGS = {"GIT_EDITOR": "true", "GIT_ALLOW_PROTOCOL": "file", "GIT_TERMINAL_PROMPT": "0"}
"""What the tests' git gets in its environment: an editor that leaves a message (or `rebase
-i`'s list) as it is, rather than the user's, which would make a test depend on their shell
or wait for them; only local remotes (no network: a test that needs more, e.g. ssh through a
fake ssh, widens GIT_ALLOW_PROTOCOL itself); and no asking for a username or password."""


@functools.cache
def real_git() -> str:
    """git itself, from `git --exec-path`, rather than a wrapper (e.g. git-ai) or Git for
    Windows' launcher on PATH, which start another process for each; else the git on PATH.
    Found once per process. The plugin runs it for its own git; a project points the tool it
    tests at it (see the README)."""
    found = find_git()
    exec_path = git_run_bytes(Git(".", program=found), "--exec-path")
    candidate = Path(os.fsdecode(exec_path.strip())) / (
        "git.exe" if sys.platform == "win32" else "git"
    )
    return str(candidate) if candidate.exists() else found


@pytest.fixture(scope="session")
def git_config_text() -> str:
    """The text of the tests' git config: TEST_GIT_CONFIG. A project overrides this fixture
    to add entries, e.g. `return TEST_GIT_CONFIG + "[commit]\\n\\tgpgSign = false\\n"`."""
    return TEST_GIT_CONFIG


def _temporary_roots(tmp_path_factory: pytest.TempPathFactory) -> list[Path]:
    """The directories temporary ones are made in: pytest's (`tmp_path`, `tmp_path_factory`,
    whatever --basetemp says) and Python's (`tempfile.gettempdir()`, from TMPDIR, TEMP or
    TMP), resolved, for Windows: TEMP is often an 8.3 short name there (`RUNNER~1`), and
    resolving gives the long name a working directory has, whatever Git for Windows makes of
    a short one. git runs with them in GIT_CEILING_DIRECTORIES, so in a directory made in one
    it looks no higher than that directory, even if a tool's TMPDIR, or the project's
    --basetemp, is in a repository: a test that runs git in a directory that isn't a
    repository gets NotARepositoryError, rather than the repository around it (and changing
    its config)."""
    return [
        tmp_path_factory.getbasetemp().resolve(),
        Path(tempfile.gettempdir()).resolve(),
    ]


@pytest.fixture(scope="session", autouse=True)
def git_client_isolation(
    tmp_path_factory: pytest.TempPathFactory, git_config_text: str
) -> Iterator[Path]:
    """Cuts git off from the user's setup for the whole session, session fixtures included:
    its global config is the tests' own (git_config_text, in a file of the session's, which
    each test then swaps for its own: see git_config), with no system config, GIT_SETTINGS,
    and none of the variables `git rev-parse --local-env-vars` lists (asked once per session),
    GIT_ENVIRONMENT_VARIABLES, or any GIT_CONFIG_KEY_n or GIT_CONFIG_VALUE_n.
    And it finds no repository above a temporary directory (see _temporary_roots), even if
    they're in one. libgit2, which reads GIT_CONFIG_GLOBAL and GIT_CONFIG_NOSYSTEM as git does,
    but finds the XDG and ProgramData config files where HOME and the system said as it
    started, looks for them in an empty directory instead. Yields the session's config file."""
    import pygit2  # here: importing it slows every tool's start (see native._pygit2)

    config = tmp_path_factory.mktemp("git-config") / "config"
    config.write_text(git_config_text, encoding="utf-8")
    search_path = pygit2.settings.search_path
    levels = [pygit2.enums.ConfigLevel.XDG, pygit2.enums.ConfigLevel.PROGRAMDATA]
    searched = {level: search_path[level] for level in levels}
    nowhere = os.fspath(tmp_path_factory.mktemp("libgit2-config"))
    counted = [n for n in os.environ if n.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))]
    with pytest.MonkeyPatch.context() as patch:
        for name in [*GIT_ENVIRONMENT_VARIABLES, *counted]:
            patch.delenv(name, raising=False)
        # It needs no repository, and once those are gone, none of the variables it lists
        # keeps it from answering.
        local = git_run(Git(".", program=real_git()), "rev-parse", "--local-env-vars").split()
        for name in local:
            patch.delenv(name, raising=False)
        patch.setenv("GIT_CONFIG_GLOBAL", str(config))
        patch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        # The user's own ceilings, if any, after the temporary roots.
        ceilings = [
            *map(str, _temporary_roots(tmp_path_factory)),
            os.environ.get("GIT_CEILING_DIRECTORIES"),
        ]
        patch.setenv("GIT_CEILING_DIRECTORIES", os.pathsep.join(filter(None, ceilings)))
        for name, value in GIT_SETTINGS.items():
            patch.setenv(name, value)
        try:
            for level in levels:
                search_path[level] = nowhere
            yield config
        finally:
            for level, path in searched.items():
                search_path[level] = path


@pytest.fixture
def git_config(tmp_path_factory: pytest.TempPathFactory, git_config_text: str) -> Path:
    """This test's git config file (its global config), written from git_config_text, so
    what one test writes there (`git config --global`) no other test sees."""
    config = tmp_path_factory.mktemp("git-config") / "config"
    config.write_text(git_config_text, encoding="utf-8")
    return config


@pytest.fixture(autouse=True)
def git_client_test_config(git_config: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Gives each test's git its own config, git_config's file: a project that overrides
    git_config changes only the file."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(git_config))


# Whether the plugin is setting up repositories (building or copying a template), whose git
# processes git_calls leaves out.
_setting_up: contextvars.ContextVar[bool] = contextvars.ContextVar("_setting_up", default=False)


@contextlib.contextmanager
def _unrecorded() -> Generator[None]:
    """Leaves the git processes started in the block out of git_calls."""
    token = _setting_up.set(True)
    try:
        yield
    finally:
        _setting_up.reset(token)


class RepoTemplates:
    """Repositories built once per session, by name, and copied for each test that wants one:
    copying a directory is much quicker than the git processes that built it.

    `build(name, make)` calls `make(directory)` the first time, to fill an empty directory
    with one or more repositories (e.g. `origin.git` and a clone of it), with `config` as
    git's global config, whichever test asks first; `copy(name, dest)` copies them for a
    test.

    A name is one template for the whole session (in each xdist worker), whichever module
    asks: `build` calls a `make` only for a name not yet built, and never looks at it again,
    so two tests that each build a name their own way share whichever built it first, and
    one of them fails under some orders alone. Give each template a name no other test's
    template has: a fixture that builds templates for many modules (one taking the `make` as
    an argument, say) can put its test's module in the name (`request.module.__name__`).
    """

    def __init__(self, root: Path, config: Path) -> None:
        self.root = root
        self.config = config
        # Each template built, by name: its repositories' remote URLs (see _remote_urls).
        self._built: dict[str, dict[Path, dict[str, list[str]]]] = {}

    def build(self, name: str, make: Callable[[Path], None]) -> Path:
        """The directory `make` filled, making it the first time `name` is asked for, then
        deleting git's sample hooks (`hooks/*.sample`), and reading its remotes' URLs, for
        `copy` to repoint. If `make` fails, nothing is kept, so the next build tries again and
        fails as it did. Once `name` is built, `make` isn't called or compared: the name is
        the template (see RepoTemplates)."""
        directory = self.root / name
        if name not in self._built:
            directory.mkdir(parents=True)
            try:
                with pytest.MonkeyPatch.context() as patch, _unrecorded():
                    patch.setenv("GIT_CONFIG_GLOBAL", str(self.config))
                    make(directory)
                    urls = _remote_urls(directory)
            except BaseException:
                _remove(directory)
                raise
            # Fewer files to copy; the hooks directories stay, for a test to add a hook to.
            for sample in directory.glob("**/hooks/*.sample"):
                sample.unlink()
            self._built[name] = urls
        return directory

    def copy(self, name: str, dest: Path) -> Path:
        """Copy the repositories `build` made for `name` to `dest` (symlinks as symlinks),
        pointing remotes that named one of them at its copy. Returns `dest`.

        A copy's index keeps the template's stat data, which no longer matches its files: the
        first command that refreshes the index (e.g. `git status`, `git diff`) makes it match,
        but plumbing that doesn't (`git diff-index HEAD`, `git diff-files`) reports every file
        as modified until then. A test of a tool that uses such plumbing runs `git
        update-index -q --refresh` first."""
        source = self.root / name
        shutil.copytree(source, dest, symlinks=True)
        with _unrecorded():
            _repoint_remotes(self._built[name], source, dest)
        return dest


def _remove(directory: Path) -> None:
    """Delete directory and what's in it, read-only files included: git makes its objects
    read-only, which on Windows keeps rmtree from deleting them."""

    def make_writable_and_retry(remove: Callable[[str], object], path: str, *_: object) -> None:
        os.chmod(path, stat.S_IWRITE)
        remove(path)

    shutil.rmtree(directory, onexc=make_writable_and_retry)


# The keys of remotes' URLs, as `git config --get-regexp` takes them.
_URL_KEYS = r"^remote\..*\.(push)?url$"


def _remote_urls(root: Path) -> dict[Path, dict[str, list[str]]]:
    """The remotes' URLs (`url` and `pushurl`) in the config file of each repository under
    root, root included (not files it includes), by its git directory, relative to root, then
    by key, in order, as git reads them.

    git decides which directories are repositories: each `.git` directory, and each directory
    with a `HEAD` file (a bare repository's, if it is one), is asked, with one `git config
    --get-regexp` (which reads only a repository's git directory), and is one if git reads it.
    One git can't read (`rev-parse --git-dir` fails too) has none, and the walk goes on into
    it; raises GitError where git fails otherwise (e.g. killed, or a usage error). A `.git`
    file (a submodule's, or a linked worktree's) isn't followed, so a submodule's own
    repository (under `.git/modules/`) isn't asked."""
    found: dict[Path, dict[str, list[str]]] = {}
    for directory, subdirectories, files in os.walk(root):
        if ".git" in subdirectories:
            subdirectories.remove(".git")
            git_dir = Path(directory) / ".git"
        elif "HEAD" in files:
            git_dir = Path(directory)
        else:
            continue
        urls = _config_urls(root, git_dir)
        if urls is None:
            continue
        if git_dir == Path(directory):
            subdirectories.clear()  # a bare repository's own directories
        if urls:
            found[git_dir.relative_to(root)] = urls
    return found


def _config_urls(root: Path, git_dir: Path) -> dict[str, list[str]] | None:
    """The remotes' URLs in git_dir's config file, by key, in order, or None if git reads no
    repository there (see _remote_urls)."""
    args = (f"--git-dir={git_dir}", "config", "--local", "-z", "--get-regexp", _URL_KEYS)
    git = Git(root, program=real_git())
    result = git_process(git, *args, capture_output=True)
    if result.returncode == 1:
        return {}  # a repository, with no URL
    if result.returncode != 0:
        if not git_succeeds(git, f"--git-dir={git_dir}", "rev-parse", "--git-dir"):
            # git reads no repository there (e.g. a bad config line, or none at all), so a
            # copy can't run git either: it's left as it is, for git to say so there.
            return None
        raise error_from(args, result)
    urls: dict[str, list[str]] = {}
    for entry in decode(result.stdout).split("\0"):
        # A key, then its value after a newline; a key with no value has no newline.
        key, newline, url = entry.partition("\n")
        if newline:
            urls.setdefault(key, []).append(url)
    return urls


def _repoint_remotes(urls: dict[Path, dict[str, list[str]]], source: Path, dest: Path) -> None:
    """In each repository copied from `source` to `dest`, point every remote URL in `urls`
    (from `_remote_urls(source)`) that's a path under `source`, or a `file://` URL of one, at
    the same path under `dest`. Each that moves is set through `git config`, which writes it
    as git reads it (e.g. escaping Windows' backslashes): one process for a key with one
    value, and for one with several, one to clear it and one per value. Submodules aren't
    repointed (their remote, in `.git/modules/<name>/config`, and the superproject's
    `submodule.<name>.url` still name the template), nor linked worktrees (whose `gitdir:` is
    an absolute path into the template)."""
    for git_dir, keys in urls.items():
        git = Git(dest, program=real_git())
        local = (f"--git-dir={dest / git_dir}", "config", "--local")
        for key, values in keys.items():
            moved = [_moved(url, source, dest) for url in values]
            if moved == values:
                continue
            if len(moved) == 1:
                git_run(git, *local, key, moved[0])
            else:
                git_run(git, *local, "--unset-all", key)
                for url in moved:
                    git_run(git, *local, "--add", key, url)


def _moved(url: str, source: Path, dest: Path) -> str:
    """url, if it's a path under source, or a `file://` URL of one, as the same path (or URL)
    under dest; else url as it is."""
    parsed = urllib.parse.urlsplit(url)
    is_file_url = parsed.scheme.lower() == "file"
    path = Path(urllib.request.url2pathname(parsed.path)) if is_file_url else Path(url)
    try:
        moved = dest / path.relative_to(source)
    except ValueError:
        return url
    return moved.as_uri() if is_file_url else moved.as_posix()


@pytest.fixture(scope="session")
def repo_templates(
    tmp_path_factory: pytest.TempPathFactory, git_client_isolation: Path
) -> RepoTemplates:
    """Repositories built once per session, under the session's git config, and copied for
    each test (see RepoTemplates)."""
    return RepoTemplates(tmp_path_factory.mktemp("repo-templates"), git_client_isolation)


@pytest.fixture
def outside_any_repository(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Runs the test from an empty directory where git finds no repository, even if pytest's
    temporary directories are in one (see _temporary_roots), so a git run without a directory
    (e.g. a `Git()` the code under test forgot to give one) fails rather than change the
    repository the tests were started in. Opt-in: a project makes it automatic with an
    autouse fixture of its own that asks for it. Returns the directory."""
    directory = tmp_path_factory.mktemp("outside-any-repository")
    monkeypatch.chdir(directory)
    return directory


@pytest.fixture
def fresh_find_git() -> Iterator[None]:
    """find_git as if nothing had called it yet, for a test that changes what it would find
    (e.g. PATH, or a project's variable); after the test, it forgets that test's answer
    too."""
    find_git.cache_clear()
    yield
    find_git.cache_clear()


class GitCall(list[str]):
    """A git process git_calls recorded: git's arguments, as a list (equal to a plain list of
    the same arguments), `program`, the git it ran (the client's `program`: e.g. what a
    project's variable named, through `find_git(env_var)`), and `directory`, the client's,
    which git ran in (`git -C <directory>`)."""

    def __init__(self, args: Sequence[str], program: str, directory: str = ".") -> None:
        super().__init__(args)
        self.program = program
        self.directory = directory


@pytest.fixture
def git_calls(monkeypatch: pytest.MonkeyPatch) -> list[GitCall]:
    """Each git process a client (a `Git`, a `ReadOnlyGit`, or a subclass of either) starts
    during the test, in order, while git runs as it would: to count a tool's processes, or
    check the ones it starts. Each is a GitCall: git's arguments as the client was given them
    (without `git -C <directory>`, or a ReadOnlyGit's `-c`), and the git it ran in `program`.
    It leaves out the plugin's own, building and copying templates (see RepoTemplates),
    whichever fixture is set up first."""
    calls: list[GitCall] = []
    start_process, start_popen = git_client.client.start_process, git_client.client.start_popen

    def record(git: ReadOnlyGit, args: Sequence[Arg]) -> None:
        refuse_if_stopping(git, args)  # which starts nothing
        if not _setting_up.get():
            calls.append(GitCall([os.fsdecode(arg) for arg in args], git.program, git.directory))

    def recording_process(
        git: ReadOnlyGit, args: Sequence[Arg], *rest: Any, **kwargs: Any
    ) -> subprocess.CompletedProcess[bytes]:
        record(git, args)
        return start_process(git, args, *rest, **kwargs)

    def recording_popen(
        git: ReadOnlyGit, args: Sequence[Arg], *rest: Any
    ) -> subprocess.Popen[bytes]:
        record(git, args)
        return start_popen(git, args, *rest)

    # Where every git process of every client starts.
    monkeypatch.setattr(git_client.client, "start_process", recording_process)
    monkeypatch.setattr(git_client.client, "start_popen", recording_popen)
    return calls


class UnexpectedCommand(AssertionError):
    """FakeGit was asked to run a command no response matches."""


@dataclass(frozen=True)
class Call:
    """A command FakeGit was asked to run: git's arguments, what was sent on its stdin, and
    the environment it added to ours: the client's settings' (e.g. GIT_DIR for `git_dir`,
    GIT_CONFIG_COUNT and the like for `config`) and the command's own (e.g. a hook_run's
    `env`), each value text, as os.environ has it (a path given as bytes through
    `os.fsdecode`)."""

    args: list[str]
    input: bytes | None
    env: dict[str, str]


class FakeGit(Git):
    """A Git that starts no process, for unit tests of the git commands a tool runs: it
    records each command in `calls` (its arguments alone in `commands`), and answers with the
    first response whose arguments begin the command's. A command no response matches fails
    the test.

        git = FakeGit()
        git.respond(["rev-parse", "--abbrev-ref", "HEAD"], stdout="main\\n")
        git.respond(["merge-base", "--is-ancestor"], returncode=1)
        ... run the code under test with git ...
        assert git.commands[-1] == ["push", "origin", "main"]

    Assert the commands where they're the behavior (what's pushed, deleted or rewritten;
    `calls` also has what was sent on stdin, e.g. to `update-ref --stdin`); otherwise give
    realistic output and assert the result. Its backend is Backend.GIT, so every read is a
    command it answers (libgit2's in-process answers couldn't be faked). It can't start
    long-lived processes, so CatFile and `ref_transaction` need a real Git. Like Git, it raises
    NotStartedError, recording nothing, once its `stopping` says so. Its `read_only()` is a
    ReadOnlyGit (not a FakeGit) that answers from the fake's responses and records in its `calls`
    (through FakeGit's own `_process`, not a faked subclass's, as with a real Git): give that to
    code that only reads, so it has no public way to run a command of its own.

    To fake a project's own subclass of Git, put that class first, so FakeGit stands where
    Git was beneath it: its methods, and its own `_process` (which calls
    `super()._process`), if it has one, run over FakeGit's, which stands in for every
    process the client starts (Git's `_process` and `_popen`). Its constructor's arguments
    reach FakeGit's, Git's own, but FakeGit runs `program`, or "git" if that's None, without
    looking for one (`env_var` is ignored).

        class FakeMyGit(MyGit, FakeGit):
            pass
    """

    def __init__(
        self,
        directory: str | os.PathLike[str] = ".",
        *,
        program: str | None = None,
        env_var: str | None = None,
        git_dir: str | os.PathLike[str] | None = None,
        work_tree: str | os.PathLike[str] | None = None,
        object_directory: str | os.PathLike[str] | None = None,
        ceiling_directories: Sequence[str | os.PathLike[str]] = (),
        config: Mapping[str, str] | None = None,
        global_config: str | os.PathLike[str] | None = None,
        literal_history: bool = False,
        timeout: float | None = None,
        stopping: Callable[[], bool] | None = None,
        object_id_length: int | None = None,
        process_groups: bool = True,
        cache: GitCache | None = None,
        performance: PerformanceRecorder | None = None,
    ) -> None:
        # Backend.GIT: what libgit2 would answer in-process, a fake couldn't.
        super().__init__(
            directory,
            program=program or "git",
            env_var=env_var,
            git_dir=git_dir,
            work_tree=work_tree,
            object_directory=object_directory,
            ceiling_directories=ceiling_directories,
            config=config,
            global_config=global_config,
            literal_history=literal_history,
            timeout=timeout,
            stopping=stopping,
            object_id_length=object_id_length,
            process_groups=process_groups,
            cache=cache,
            backend=Backend.GIT,
            performance=performance,
        )
        self.calls: list[Call] = []
        self._responses: list[tuple[list[str], subprocess.CompletedProcess[bytes], bool]] = []

    @property
    def commands(self) -> list[list[str]]:
        """Each command's arguments, in the order they were run."""
        return [call.args for call in self.calls]

    def respond(
        self,
        args: Sequence[str],
        stdout: str | bytes = b"",
        stderr: str | bytes = b"",
        returncode: int = 0,
        *,
        once: bool = False,
    ) -> None:
        """Answer each command whose arguments begin with `args` with this output and exit
        status. Earlier responses win. With `once`, only the next such command, after which a
        later response answers them: e.g. a write's read of HEAD before it, then after."""
        completed = subprocess.CompletedProcess(
            list(args),
            returncode,
            stdout if isinstance(stdout, bytes) else encode(stdout),
            stderr if isinstance(stderr, bytes) else encode(stderr),
        )
        self._responses.append((list(args), completed, once))

    def _process(
        self,
        *args: Arg,
        capture_output: bool = False,
        input: bytes | None = None,
        stdout: int | IO[bytes] | IO[str] | None = None,
        env: Mapping[str, EnvValue] | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> subprocess.CompletedProcess[bytes]:
        refuse_if_stopping(self, args)  # as a git process would
        command = [os.fsdecode(arg) for arg in args]
        added = {**added_environment(self), **(env or {})}
        self.calls.append(Call(command, input, {k: os.fsdecode(v) for k, v in added.items()}))
        for index, (prefix, completed, once) in enumerate(self._responses):
            if command[: len(prefix)] == prefix:
                if once:
                    del self._responses[index]
                return completed
        raise UnexpectedCommand(f"no response for git {' '.join(command)}")

    def _popen(
        self,
        *args: Arg,
        env: Mapping[str, EnvValue] | None = None,
        stderr: int | IO[bytes] = subprocess.DEVNULL,
    ) -> subprocess.Popen[bytes]:
        refuse_if_stopping(self, args)
        raise UnexpectedCommand(
            f"FakeGit can't start a long-lived git {' '.join(map(os.fsdecode, args))}"
        )

    def read_only(self) -> ReadOnlyGit:
        """A ReadOnlyGit whose processes are the fake's, sharing what it was told of where
        things are (see Git.read_only), and its backend, Backend.GIT."""
        return _FakeReadOnlyGit(self)


class _FakeReadOnlyGit(ReadOnlyGit):
    """A FakeGit's `read_only()`: a ReadOnlyGit with the fake's settings and memory (as
    Git.read_only gives them) that answers each read through FakeGit's own `_process` and
    `_popen`, recording it in the fake's `calls`, but not through a faked subclass's override
    of them, as a real Git's subclass doesn't see what its read_only() starts."""

    def __init__(self, fake: FakeGit) -> None:
        super().__init__(
            fake.directory,
            program=fake.program,
            timeout=fake.timeout,
            stopping=fake.stopping,
            object_id_length=fake._object_id_length,
            process_groups=fake.process_groups,
            cache=fake.cache,
            backend=fake.backend,
            performance=fake.performance,
        )
        self._share_settings(fake)
        self._fake = fake

    def _process(
        self,
        *args: Arg,
        capture_output: bool = False,
        input: bytes | None = None,
        stdout: int | IO[bytes] | IO[str] | None = None,
        env: Mapping[str, EnvValue] | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> subprocess.CompletedProcess[bytes]:
        # FakeGit's own, not a faked subclass's override, which a real Git's read_only() doesn't
        # reach either.
        return FakeGit._process(  # pyright: ignore[reportPrivateUsage]
            self._fake,
            *args,
            capture_output=capture_output,
            input=input,
            stdout=stdout,
            env=env,
            timeout=timeout,
        )

    def _popen(
        self, *args: Arg, stderr: int | IO[bytes] = subprocess.DEVNULL
    ) -> subprocess.Popen[bytes]:
        return FakeGit._popen(self._fake, *args, stderr=stderr)  # pyright: ignore[reportPrivateUsage]
