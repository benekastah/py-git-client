"""Which GitError each failure raises, from git's real messages: if git rewords one, its test
fails."""

import http.server
import os
import pickle
import socket
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import rev

from git_client import (
    CatFile,
    ConfigLockedError,
    ConfigRenameSection,
    ConfigSet,
    ConflictError,
    CorruptObjectError,
    Git,
    GitError,
    MissingObjectError,
    NeedsGitError,
    NotARepositoryError,
    PushRejectedError,
    PushUpdate,
    RemoteError,
    TreePath,
    UnknownRevisionError,
    WrongTypeError,
    branch,
    clone,
    commit,
    fetch,
    ls_remote,
    ls_tree,
    push,
    remote_add,
    rev_parse,
    status,
    switch,
)
from git_client.client import Arg, git_run


def test_a_directory_with_no_repository(tmp_path: Path) -> None:
    (tmp_path / "plain").mkdir()
    git = Git(tmp_path / "plain", ceiling_directories=[tmp_path])

    with pytest.raises(NotARepositoryError):
        rev(git, "HEAD")


def test_a_directory_that_isnt_there(tmp_path: Path) -> None:
    with pytest.raises(NotARepositoryError):
        status(Git(tmp_path / "missing"))


# A full object id, of an object the repository doesn't have.
MISSING = "0123" * 10


@pytest.mark.parametrize(
    "args",
    [
        ("log", "no-such-branch"),  # ambiguous argument: unknown revision or path
        ("log", "no-such-branch", "--"),  # bad revision
        ("rev-parse", "--verify", "no-such-branch"),  # Needed a single revision
        ("merge-base", "no-such-branch", "HEAD"),  # Not a valid object name
        ("log", MISSING),  # bad object
        ("rev-list", MISSING),
        ("show", MISSING),
        ("diff", MISSING),
        ("branch", "new", "no-such-branch"),  # not a valid object name: '...'
        ("commit-tree", "no-such-branch"),  # not a valid object name
        ("switch", "no-such-branch"),  # invalid reference
        ("worktree", "add", "../worktree", "no-such-branch"),
        ("rebase", "no-such-branch"),  # invalid upstream
        ("merge", "no-such-branch"),  # not something we can merge
        pytest.param(
            ("merge-tree", "--write-tree", "main", "no-such-branch"),
            marks=pytest.mark.needs_git(2, 38, reason="for --write-tree"),
        ),
        ("tag", "new", "no-such-branch"),  # Failed to resolve '...' as a valid ref
        ("merge-base", "HEAD", MISSING),  # Not a valid commit name
        ("merge-base", "--is-ancestor", MISSING, "HEAD"),
        ("merge-base", "--fork-point", "no-such-branch", "HEAD"),  # No such ref
        ("log", f"HEAD..{MISSING}"),  # Invalid revision range
        ("rebase", "--onto", MISSING, "HEAD"),  # Does not point to a valid commit
        ("commit-tree", "-p", MISSING, "HEAD^{tree}"),  # <id> is not a valid object
        ("reset", MISSING),  # Could not parse object
        ("cherry", "HEAD", MISSING),  # unknown commit
    ],
)
def test_a_revision_that_names_nothing(repo: Git, args: tuple[str, ...]) -> None:
    with pytest.raises(UnknownRevisionError) as raised:
        git_run(repo, *args)

    assert raised.value.reason == raised.value.stderr


def test_a_name_that_is_a_revision_and_a_path_is_another_failure(repo: Git) -> None:
    # "ambiguous argument 'a': both revision and filename": it names something.
    branch(repo, create="a")

    with pytest.raises(GitError) as raised:
        git_run(repo, "log", "a")

    assert type(raised.value) is GitError


@pytest.mark.parametrize(
    "args",
    [
        ("merge-base", "HEAD", "HEAD^{tree}"),  # Not a valid commit name
        ("cherry", "HEAD", "HEAD^{tree}"),  # unknown commit
        ("reset", "HEAD^{tree}"),  # Could not parse object
        ("rebase", "--onto", "HEAD^{tree}", "HEAD"),  # Does not point to a valid commit
        # "expected commit type, but the object dereferences to tree type", then "not
        # something we can merge"
        ("merge", "HEAD^{tree}"),
        # Only "object <id> is a tree, not a commit", with exit 1.
        ("merge-base", "--fork-point", "HEAD", "HEAD^{tree}"),
    ],
)
def test_a_name_of_the_wrong_type(repo: Git, args: tuple[str, ...]) -> None:
    # "object <id> is a tree, not a commit", then what git says of a name that names nothing.
    with pytest.raises(WrongTypeError) as raised:
        git_run(repo, *args)

    assert (raised.value.expected, raised.value.found) == ("commit", "tree")


def test_a_wrong_type_git_doesnt_name_has_no_types() -> None:
    # A tool's own, say: it has nothing of git's to read them from.
    error = WrongTypeError(["log"], 1, "not a commit")

    assert (error.expected, error.found) == (None, None)


def test_a_corrupt_object(damaged_repo: Git) -> None:
    # "fatal: loose object <id> (stored in <path>) is corrupt", or "packed object".
    with pytest.raises(CorruptObjectError):
        git_run(damaged_repo, "rev-parse", "--verify", "main^{tree}")


NO_LOCK_WAIT = {"core.configLockTimeout": "0"}
"""A client's config for failing on a locked config file at once, without git's retries for a
second first (git 2.56 and newer)."""


def test_a_locked_config_file(repo: Git) -> None:
    (Path(repo.directory) / ".git" / "config.lock").write_bytes(b"")

    with pytest.raises(ConfigLockedError):
        # Without git's retries for a second first.
        git_run(repo, "-c", "core.configLockTimeout=0", "config", "x.y", "z")


# git 2.56 and newer retry a locked config file for core.configLockTimeout (a second by
# default) before failing. A test that locks a file and wants the failure gives git this, so it
# fails at once rather than adding a second to the suite for each such test.
_NO_LOCK_WAIT = {"core.configLockTimeout": "0"}


def test_a_locked_config_file_for_a_client_that_reports_one_command_line(repo: Git) -> None:
    class OneCommandLine(Git):
        """A client whose processes report their command line as one string, as subprocess
        does for a command given as one, rather than as the arguments git was started with."""

        def _process(self, *args: Arg, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            done = super()._process(*args, **kwargs)
            line = " ".join(os.fsdecode(arg) for arg in self._command(*args))
            return subprocess.CompletedProcess(line, done.returncode, done.stdout, done.stderr)

    # The library has no arguments to tell git's own diagnostic from a performance summary's
    # command line, and takes what git said whole.
    git = OneCommandLine(repo.directory, config=_NO_LOCK_WAIT)
    (Path(repo.directory) / ".git" / "config.lock").write_bytes(b"")

    with pytest.raises(ConfigLockedError):
        git.write_configs(ConfigSet("x.y", "z"), wait=0)


_TRACE2_TARGETS = ("GIT_TRACE2", "GIT_TRACE2_EVENT", "GIT_TRACE2_PERF")
_TRACING_OFF: dict[str, str] = dict.fromkeys(("GIT_TRACE_PERFORMANCE", *_TRACE2_TARGETS), "0")
_PERFORMANCE_SHAPED_LINE = "01:23:45.123456 trace.c:412 performance: 0.12345 s: git command: config"
# The same line with no command after it, which a config path can end with.
_PERFORMANCE_SHAPED_PREFIX = _PERFORMANCE_SHAPED_LINE.removesuffix("config")


def _setenv(monkeypatch: pytest.MonkeyPatch, variables: dict[str, str]) -> None:
    """Give the test's git these variables, through ours."""
    for name, value in variables.items():
        monkeypatch.setenv(name, value)


@pytest.mark.parametrize("trace2", ["0", "1"])
def test_write_configs_recognizes_busy_locks_with_bare_performance_traces(
    repo: Git, monkeypatch: pytest.MonkeyPatch, trace2: str
) -> None:
    repo.write_configs(ConfigSet("core.configLockTimeout", "0"))
    (Path(repo.directory) / ".git" / "config.lock").touch()
    _setenv(
        monkeypatch,
        dict.fromkeys(_TRACE2_TARGETS, trace2)
        | {"GIT_TRACE_PERFORMANCE": "1", "GIT_TRACE_BARE": "1"},
    )

    with pytest.raises(ConfigLockedError):
        repo.write_configs(ConfigSet("x.y", "z"), wait=0)


@pytest.mark.parametrize("trace2", ["0", "1"])
@pytest.mark.parametrize("bare", ["0", "1"])
def test_a_config_alias_reports_a_busy_lock_with_performance_traces(
    repo: Git, trace2: str, bare: str
) -> None:
    (Path(repo.directory) / ".git" / "config.lock").touch()

    with pytest.raises(ConfigLockedError):
        git_run(
            repo,
            "-c",
            "core.configLockTimeout=0",
            "-c",
            "alias.cx=config",
            "cx",
            "x.y",
            "z",
            env=dict.fromkeys(_TRACE2_TARGETS, trace2)
            | {"GIT_TRACE_PERFORMANCE": "1", "GIT_TRACE_BARE": bare},
        )


def test_a_config_alias_that_cant_lock_for_another_reason_is_another_failure(repo: Git) -> None:
    # The alias's child says why in a diagnostic of its own, between the two performance
    # summaries: "could not lock config file no-such-directory/x: No such file or directory".
    with pytest.raises(GitError) as raised:
        git_run(
            repo,
            "-c",
            "alias.cx=config",
            "cx",
            "--file",
            "no-such-directory/x",
            "x.y",
            "z",
            env=_TRACING_OFF | {"GIT_TRACE_PERFORMANCE": "1"},
        )

    assert type(raised.value) is GitError


@pytest.mark.skipif(sys.platform == "win32", reason="Windows paths cannot contain newlines")
@pytest.mark.parametrize(
    "trace_env",
    [
        pytest.param({}, id="none"),
        pytest.param({"GIT_TRACE_PERFORMANCE": "1"}, id="performance"),
        pytest.param({"GIT_TRACE2": "1"}, id="trace2"),
        pytest.param({"GIT_TRACE2_EVENT": "1"}, id="trace2-event"),
        pytest.param(
            {"GIT_TRACE2_EVENT": "1", "GIT_TRACE2_EVENT_BRIEF": "1"}, id="trace2-event-brief"
        ),
        pytest.param({"GIT_TRACE2_PERF": "1"}, id="trace2-perf"),
        pytest.param({"GIT_TRACE2": "1", "GIT_TRACE2_BRIEF": "1"}, id="trace2-brief"),
        pytest.param(
            {"GIT_TRACE2_PERF": "1", "GIT_TRACE2_PERF_BRIEF": "1"}, id="trace2-perf-brief"
        ),
        pytest.param(dict.fromkeys(_TRACING_OFF, "1"), id="all-traces"),
    ],
)
def test_a_locked_config_file_with_a_newline_in_its_path(
    repo: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trace_env: dict[str, str]
) -> None:
    config_path = tmp_path / "real busy\nexit elapsed:0.1 code:3\nconfig"
    config_path.with_name(config_path.name + ".lock").write_bytes(b"")
    _setenv(monkeypatch, _TRACING_OFF | trace_env)

    with pytest.raises(ConfigLockedError):
        Git(repo.directory, config=_NO_LOCK_WAIT).write_configs(
            ConfigSet("x.y", "z"), file=config_path, wait=0
        )


@pytest.mark.skipif(sys.platform == "win32", reason="Windows paths cannot contain newlines")
@pytest.mark.parametrize("trace", ["0", "1"])
def test_a_locked_config_path_can_contain_a_performance_summary(
    repo: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trace: str
) -> None:
    config_path = tmp_path / f"real busy\n{_PERFORMANCE_SHAPED_LINE}\nconfig 'name!\té'"
    config_path.with_name(config_path.name + ".lock").write_bytes(b"")
    _setenv(monkeypatch, _TRACING_OFF | {"GIT_TRACE_PERFORMANCE": trace})

    with pytest.raises(ConfigLockedError) as raised:
        Git(repo.directory, config=_NO_LOCK_WAIT).write_configs(
            ConfigSet("x.y", ""), file=config_path, wait=0
        )

    assert raised.value.stderr.count(_PERFORMANCE_SHAPED_LINE) >= (2 if trace == "1" else 1)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows paths cannot contain newlines")
def test_a_locked_config_path_whose_quote_isnt_closed_is_a_busy_lock(
    repo: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The path looks like the beginning of a performance summary whose command line leaves a
    # quote open, so it can't be read as one: git's diagnostic is taken whole.
    config_path = tmp_path / f"real busy\n{_PERFORMANCE_SHAPED_LINE} 'unclosed"
    config_path.with_name(config_path.name + ".lock").write_bytes(b"")
    _setenv(monkeypatch, _TRACING_OFF)

    with pytest.raises(ConfigLockedError):
        Git(repo.directory, config=NO_LOCK_WAIT).write_configs(
            ConfigSet("x.y", "z"), file=config_path, wait=0
        )


@pytest.mark.skipif(sys.platform == "win32", reason="Windows paths cannot contain newlines")
def test_a_locked_config_path_that_ends_a_performance_summary_is_another_failure(
    repo: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The path ends where a performance summary's command line would begin, so the summary
    # names no command; git gave no reason for the lock (a rename of a section), so it's no
    # busy lock.
    config_path = tmp_path / f"real busy\n{_PERFORMANCE_SHAPED_PREFIX}"
    config_path.with_name(config_path.name + ".lock").write_bytes(b"")
    _setenv(monkeypatch, _TRACING_OFF)

    with pytest.raises(GitError) as raised:
        Git(repo.directory, config=NO_LOCK_WAIT).write_configs(
            ConfigRenameSection("x", "renamed"), file=config_path, wait=0
        )

    assert type(raised.value) is GitError


@pytest.mark.skipif(sys.platform == "win32", reason="Windows paths cannot contain newlines")
@pytest.mark.parametrize("trace", ["0", "1"])
@pytest.mark.parametrize(
    "directory",
    [
        "missing: File exists\nsegment",
        "missing\nsegment: File exists\nsegment",
        "missing\nerror: could not lock config file other: File exists\nsegment",
        "missing: File exists\nexit elapsed:0.1 code:3\nsegment",
        f"missing: File exists\n{_PERFORMANCE_SHAPED_LINE}\nsegment",
    ],
)
def test_a_config_path_that_contains_the_lock_error_is_not_a_busy_lock(
    repo: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory: str, trace: str
) -> None:
    config_path = tmp_path / directory / "config"
    _setenv(monkeypatch, _TRACING_OFF | {"GIT_TRACE_PERFORMANCE": trace})
    with pytest.raises(GitError) as raised:
        Git(repo.directory).write_configs(ConfigSet("x.y", "z"), file=config_path, wait=0)

    assert type(raised.value) is GitError


def test_a_locked_config_file_is_another_failure_when_git_gives_no_reason(repo: Git) -> None:
    # "could not lock config file .git/config", with no reason, as for a missing directory.
    repo.write_configs(ConfigSet("x.y", "z"))
    (Path(repo.directory) / ".git" / "config.lock").write_bytes(b"")

    with pytest.raises(GitError) as raised:
        Git(repo.directory, config=_NO_LOCK_WAIT).write_configs(


        Git(repo.directory, config=_NO_LOCK_WAIT).write_configs(
            ConfigRenameSection("x", "renamed"), wait=0
        )

    assert type(raised.value) is GitError


def test_a_config_file_git_cant_lock_for_another_reason_is_another_failure(repo: Git) -> None:
    # "could not lock config file no-such-directory/x: No such file or directory"
    with pytest.raises(GitError) as raised:
        repo.write_configs(ConfigSet("x.y", "z"), file="no-such-directory/x", wait=0)

    assert type(raised.value) is GitError


def test_a_local_file_git_cant_read_is_no_remote(repo: Git, tmp_path: Path) -> None:
    # "unable to access '<path>'", as git says of a remote's URL it can't reach.
    (tmp_path / "a-directory").mkdir()

    with pytest.raises(GitError) as raised:
        status(Git(repo.directory, global_config=tmp_path / "a-directory"))

    assert type(raised.value) is GitError


def test_a_remote_that_isnt_a_repository(repo: Git, tmp_path: Path) -> None:
    (tmp_path / "plain").mkdir()

    with pytest.raises(RemoteError):
        ls_remote(repo, str(tmp_path / "plain"))


def test_a_remote_that_cant_be_read_from(repo: Git, monkeypatch: pytest.MonkeyPatch) -> None:
    # An ssh that fails, as one that can't connect does: git says only that it couldn't read.
    ssh = f'"{Path(sys.executable).as_posix()}" -c "import sys; sys.exit(255)"'
    _setenv(monkeypatch, {"GIT_SSH_COMMAND": ssh, "GIT_ALLOW_PROTOCOL": "ssh"})

    with pytest.raises(RemoteError):
        ls_remote(repo, "ssh://example.invalid/repo.git")


@pytest.fixture
def not_found() -> Iterator[str]:
    """The URL of a server on this machine that has no repositories."""

    class NotFound(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_error(404)

        def log_message(self, format: str, *args: object) -> None:
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), NotFound) as server:
        # Checking often whether it's been shut down, so the test ends soon after.
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}/repo.git"
        finally:
            server.shutdown()
            thread.join()


# For a server on this machine: over HTTP, which the tests' git doesn't allow by default, and
# with no proxy, which would answer for it.
LOCAL_HTTP = {"GIT_ALLOW_PROTOCOL": "http", "no_proxy": "*", "NO_PROXY": "*"}


def test_a_remote_with_no_such_repository(
    repo: Git, not_found: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setenv(monkeypatch, LOCAL_HTTP)
    with pytest.raises(RemoteError):
        ls_remote(repo, not_found)


def test_a_remote_that_cant_be_reached(repo: Git, monkeypatch: pytest.MonkeyPatch) -> None:
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]

    _setenv(monkeypatch, LOCAL_HTTP)
    with pytest.raises(RemoteError):
        ls_remote(repo, f"http://127.0.0.1:{port}/repo.git")


# The repo_from fixture's type (see conftest.py).
RepoFrom = Callable[[str, Callable[[Git], None]], Git]


def fall_behind(repo: Git) -> None:
    """Give repo origin, a bare clone of it, to which another clone has pushed a commit, and
    a commit of its own."""
    origin, other = (
        Path(repo.directory).parent / "origin.git",
        Path(repo.directory).parent / "other",
    )
    clone(repo, repo.directory, str(origin), bare=True)
    clone(repo, str(origin), str(other))
    commit(Git(other), "theirs", quiet=True, allow_empty=True)
    push(Git(other), "origin", [PushUpdate("refs/heads/main", "main")])
    remote_add(repo, "origin", str(origin))
    commit(repo, "ours", quiet=True, allow_empty=True)


@pytest.fixture
def behind(repo_from: RepoFrom) -> Git:
    """A repository whose origin has a commit it doesn't (see fall_behind)."""
    return repo_from("behind", fall_behind)


def test_a_push_that_needs_a_fetch_first(behind: Git) -> None:
    with pytest.raises(PushRejectedError) as raised:
        push(behind, "origin", [PushUpdate("refs/heads/main", "main")], dry_run=True)
    assert "(fetch first)" in raised.value.stdout


def test_a_push_that_isnt_a_fast_forward(behind: Git) -> None:
    fetch(behind, ["origin"])

    with pytest.raises(PushRejectedError) as raised:
        push(behind, "origin", [PushUpdate("refs/heads/main", "main")])
    assert "non-fast-forward" in raised.value.stdout


def test_a_push_the_remote_refuses(repo: Git, tmp_path: Path) -> None:
    # A push to the branch checked out in a repository with a worktree: " ! [remote rejected]".
    other = Git(tmp_path / "other")
    clone(repo, repo.directory, other.directory)
    commit(other, "theirs", quiet=True, allow_empty=True)

    with pytest.raises(PushRejectedError) as raised:
        push(other, "origin", [PushUpdate("refs/heads/main", "main")])
    assert "[remote rejected]" in raised.value.stdout


def diverge(repo: Git) -> None:
    """Give repo a branch, topic, that changes `a` as main does too."""
    switch(repo, create="topic", quiet=True)
    (Path(repo.directory) / "a").write_bytes(b"topic\n")
    commit(repo, "topic", quiet=True, all=True)
    switch(repo, "main", quiet=True)
    (Path(repo.directory) / "a").write_bytes(b"main\n")
    commit(repo, "main", quiet=True, all=True)


@pytest.fixture
def diverged(repo_from: RepoFrom) -> Git:
    """A repository whose main and topic change `a` each (see diverge)."""
    return repo_from("diverged", diverge)


@pytest.mark.parametrize(
    "args", [("merge", "topic"), ("cherry-pick", "topic"), ("rebase", "topic")]
)
def test_a_conflict(diverged: Git, args: tuple[str, ...]) -> None:
    with pytest.raises(ConflictError):
        git_run(diverged, *args)


def make_partial_clone(origin: Git) -> None:
    """Give make_repo's repository a second commit, changing `a`, and clone it beside it, as
    `clone`, without blobs: a partial clone, whose promisor remote is the repository."""
    origin.write_configs(ConfigSet("uploadpack.allowFilter", "true"))
    (Path(origin.directory) / "a").write_bytes(b"b\n")
    commit(origin, "second", quiet=True, all=True)
    url = Path(origin.directory).as_uri()
    clone(Git(Path(origin.directory).parent), url, "clone", no_checkout=True, filter="blob:none")


@pytest.fixture
def partial_clone(repo_from: RepoFrom) -> Git:
    """A client of make_partial_clone's clone."""
    return Git(Path(repo_from("partial-clone", make_partial_clone).directory).parent / "clone")


@pytest.fixture
def unfetchable(partial_clone: Git) -> Git:
    """partial_clone, its promisor remote gone, so it can't fetch the blobs it lacks."""
    partial_clone.write_configs(
        ConfigSet("remote.origin.url", str(Path(partial_clone.directory) / "gone"))
    )
    return partial_clone


# Before 2.45 (but for 2.39.4 to 2.44.1), git ignores GIT_NO_LAZY_FETCH, and fetches.
NEEDS_NO_LAZY_FETCH = pytest.mark.needs_git(2, 45, reason="for GIT_NO_LAZY_FETCH")


# Older git says only why the fetch failed, not which object it couldn't fetch.
@pytest.mark.needs_git(2, 39, reason="for its 'could not fetch <id> from promisor remote'")
def test_an_object_a_partial_clone_cant_fetch(unfetchable: Git) -> None:
    [entry] = ls_tree(unfetchable, "HEAD", ["a"])  # which reads only the tree
    blob = entry.id

    with pytest.raises(MissingObjectError):
        git_run(unfetchable, "log", "-p", "-1")
    with pytest.raises(MissingObjectError):
        rev_parse(unfetchable, blob)
    with CatFile(unfetchable) as cat_file:
        with pytest.raises(MissingObjectError):
            cat_file.info(blob)
        with pytest.raises(MissingObjectError):
            cat_file.read(blob)


@NEEDS_NO_LAZY_FETCH
def test_a_read_only_client_takes_a_blob_a_partial_clone_lacks_as_naming_nothing(
    partial_clone: Git,
) -> None:
    # cat-file says only that it's missing, as of a name that names nothing: git doesn't say
    # why, so neither can the library, short of a process of its own per name.
    reader = partial_clone.read_only()
    [entry] = ls_tree(partial_clone, "HEAD", ["a"])  # which reads only the tree
    blob = entry.id

    assert rev_parse(reader, blob)[0] is None
    with CatFile(reader) as cat_file:
        assert cat_file.info(TreePath("HEAD", "a")) is None
        with pytest.raises(UnknownRevisionError):
            cat_file.read(blob)


def test_needs_git_error_crosses_a_process_as_it_is() -> None:
    error = NeedsGitError("it's a shallow clone")

    copy = pickle.loads(pickle.dumps(error))

    assert (type(copy), copy.reason, str(copy)) == (NeedsGitError, error.reason, str(error))
