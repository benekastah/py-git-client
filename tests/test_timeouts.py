"""What a command's timeout, or an interrupt while it runs, stops, and how git gets to clean up
first (e.g. remove index.lock). Whether the tool has a controlling terminal changes what's
stopped (see Git), so on Linux and macOS these tests run a tool, TOOL, in a process of its own:
in a session of its own, which has no terminal, or with a pty as its terminal."""

import copy
import os
import pickle
import select
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from git_client import (
    Backend,
    CatFile,
    ConfigSet,
    Git,
    GitCache,
    GitError,
    GitTimeoutError,
    NotStartedError,
    client,
    commit,
)
from git_client.client import (
    _has_terminal,  # pyright: ignore[reportPrivateUsage]
    _own_process_group,  # pyright: ignore[reportPrivateUsage]
    _stop,  # pyright: ignore[reportPrivateUsage]
    git_popen,
    git_run,
)

NO_TERMINAL_ON_WINDOWS = pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows has no controlling terminal, pty or process group for git to be in or not;"
    " its test is test_a_timeout_stops_git_and_what_it_started_on_windows",
)

HOOK = """\
import pathlib, sys, time
started, release, finished = map(pathlib.Path, sys.argv[1:])
started.touch()
deadline = time.monotonic() + 10
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
finished.touch()
"""


@pytest.fixture(autouse=True)
def gits_take_sigint() -> Iterator[None]:
    """Let the gits these tests start take SIGINT, as a command started from a shell does.
    A process started with SIGINT ignored (e.g. with `&` in a script) passes that on to what
    it starts, and Python then leaves it ignored: git would then take no SIGINT, and stop
    only when killed, after _GRACE. Python's handler is reset to the default in git."""
    if sys.platform == "win32" or threading.current_thread() is not threading.main_thread():
        yield  # Windows stops git without signals; and only the main thread sets handlers.
        return
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


@dataclass(frozen=True)
class Hook:
    """A pre-commit hook's files: it makes `started`, then waits for `release` (at most 10s),
    then makes `finished`."""

    started: Path
    release: Path
    finished: Path

    def wait_until_started(self) -> None:
        deadline = time.monotonic() + 10
        while not self.started.exists():
            assert time.monotonic() < deadline, "the hook didn't start"
            time.sleep(0.01)

    def outlived_git(self) -> bool:
        """Whether the hook still runs, once released."""
        self.release.touch()
        time.sleep(0.3)
        return self.finished.exists()


def write_hook(repo: Git, script: str, *args: Path) -> None:
    """Make repo's pre-commit hook run `script` with Python (through sh, as git runs hooks on
    every system), given `args`.

    Without `site` (-S): under `dev.py coverage`, site would load coverage.py's .pth file, and
    measure the hook, which has nothing to measure, but writes its data as it exits on SIGINT;
    stopping git kills its group right after git exits, and would leave that data file empty,
    which `coverage combine` warns about."""
    hooks = Path(repo.directory) / ".git" / "hooks"
    (hooks / "hook.py").write_text(script, encoding="utf-8")
    paths = " ".join(f'"{path.as_posix()}"' for path in (hooks / "hook.py", *args))
    command = f'"{Path(sys.executable).as_posix()}" -S {paths}'
    (hooks / "pre-commit").write_text(f"#!/bin/sh\n{command}\n", encoding="utf-8")
    (hooks / "pre-commit").chmod(0o755)


@pytest.fixture
def hook(repo: Git, tmp_path: Path) -> Iterator[Hook]:
    """repo with a pre-commit hook that waits (see Hook), which `git commit -a` runs holding
    index.lock; repo's file `a` is changed, for `commit -a` to commit."""
    files = Hook(tmp_path / "started", tmp_path / "release", tmp_path / "finished")
    write_hook(repo, HOOK, files.started, files.release, files.finished)
    (Path(repo.directory) / "a").write_bytes(b"changed\n")
    yield files
    files.release.touch()


def index_lock(repo: Git) -> Path:
    return Path(repo.directory) / ".git" / "index.lock"


COMMIT = ("commit", "--quiet", "-a", "-m", "changed")

TOOL = """\
import signal, sys
from git_client import Git, GitTimeoutError
from git_client.client import git_run
# As the README says a tool should, so that git is stopped on the way out.
signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
# As a tool started from a shell gets it, even if pytest was started with SIGINT ignored.
signal.signal(signal.SIGINT, signal.default_int_handler)
directory, timeout, terminal, groups, *args = sys.argv[1:]
if terminal == "terminal":
    import fcntl, termios
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)  # stdin's pty, as this session's terminal
git = Git(directory, timeout=float(timeout), process_groups=groups == "groups")
try:
    print("ok:", git_run(git, *args), flush=True)
except GitTimeoutError:
    print("timed out", flush=True)
except KeyboardInterrupt:
    print("interrupted", flush=True)
"""


def tool_command(
    tmp_path: Path, repo: Git, timeout: float, terminal: bool, *args: str, groups: bool = True
) -> list[str]:
    (tmp_path / "tool.py").write_text(TOOL, encoding="utf-8")
    mode = "terminal" if terminal else "none"
    tool = [sys.executable, str(tmp_path / "tool.py"), repo.directory, str(timeout), mode]
    return [*tool, "groups" if groups else "no-groups", *args]


def without_terminal(
    tmp_path: Path, repo: Git, timeout: float, *args: str, groups: bool = True
) -> subprocess.Popen[str]:
    """TOOL running `git <args>`, in a session of its own, which has no terminal (as in CI, or
    a service), with a client whose `process_groups` is `groups`."""
    return subprocess.Popen(
        tool_command(tmp_path, repo, timeout, False, *args, groups=groups),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        start_new_session=True,
    )


@dataclass
class Terminal:
    """TOOL with a pty as its terminal, and the pty's other end."""

    process: subprocess.Popen[bytes]
    master: int

    def type(self, keys: bytes) -> None:
        os.write(self.master, keys)

    def read_until(self, text: str, seconds: float = 10) -> str:
        """What the terminal shows, up to and including `text`."""
        shown = b""
        deadline = time.monotonic() + seconds
        while text.encode() not in shown:
            left = deadline - time.monotonic()
            assert left > 0, f"{text!r} not shown, only {shown!r}"
            if select.select([self.master], [], [], left)[0]:
                try:
                    shown += os.read(self.master, 1024)
                except OSError:  # Linux, once the tool has exited
                    break
        assert text.encode() in shown, f"{text!r} not shown, only {shown!r}"
        return shown.decode()


@pytest.fixture
def terminal(tmp_path: Path) -> Iterator[list[Terminal]]:
    """Gives started Terminals, and stops what's left of them after the test."""
    started: list[Terminal] = []
    yield started
    for each in started:
        each.process.kill()
        each.process.wait()
        os.close(each.master)


def with_terminal(
    started: list[Terminal], tmp_path: Path, repo: Git, timeout: float, *args: str
) -> Terminal:
    """TOOL running `git <args>` in a session of its own, with a pty as its terminal (as from
    a shell, where it's in the foreground)."""
    master, slave = os.openpty()
    process = subprocess.Popen(
        tool_command(tmp_path, repo, timeout, True, *args),
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
    )
    os.close(slave)
    started.append(Terminal(process, master))
    return started[-1]


@NO_TERMINAL_ON_WINDOWS
def test_without_a_terminal_a_timeout_stops_what_git_started(
    repo: Git, hook: Hook, tmp_path: Path
) -> None:
    # A hook that ignores SIGINT, so only the kill that follows stops it.
    ignoring = "import signal; signal.signal(signal.SIGINT, signal.SIG_IGN)\n" + HOOK
    write_hook(repo, ignoring, hook.started, hook.release, hook.finished)
    tool = without_terminal(tmp_path, repo, 1, *COMMIT)
    hook.wait_until_started()
    assert index_lock(repo).exists()

    output, _ = tool.communicate(timeout=10)

    assert output == "timed out\n"
    assert not index_lock(repo).exists()
    assert not hook.outlived_git()


# On Windows, an interrupt is Ctrl-C, which reaches every process on the console, git too, and
# _stop gives git _GRACE to handle it before taskkill. A test would need a console of its own
# for the tool, and a process attached to it to send Ctrl-C (sending it from the tests'
# console would interrupt them too); and whether git leaves index.lock without the wait is a
# race between its own handler and taskkill's start, which such a test couldn't lose reliably.
NO_INTERRUPT_TEST_ON_WINDOWS = pytest.mark.skipif(
    sys.platform == "win32",
    reason="Ctrl-C reaches every process on a Windows console, so a test would need a console"
    " of its own, and couldn't reliably show that git is given time to clean up (see above)",
)


@NO_INTERRUPT_TEST_ON_WINDOWS
def test_without_a_terminal_an_interrupt_stops_git_and_lets_it_clean_up(
    repo: Git, hook: Hook, tmp_path: Path
) -> None:
    tool = without_terminal(tmp_path, repo, 60, *COMMIT)
    hook.wait_until_started()

    tool.send_signal(signal.SIGINT)  # to the tool alone, as `kill -INT` sends it
    output, _ = tool.communicate(timeout=10)

    assert output == "interrupted\n"
    assert not index_lock(repo).exists()
    assert not hook.outlived_git()


@NO_TERMINAL_ON_WINDOWS
@pytest.mark.parametrize("groups", [True, False])
def test_without_a_terminal_process_groups_says_whether_git_gets_its_own(
    repo: Git, tmp_path: Path, groups: bool
) -> None:
    # TOOL leads its session's process group: is what git runs in another?
    own = f'"{Path(sys.executable).as_posix()}" -c "import os; print(os.getpgrp() != os.getsid(0))"'
    repo.write_configs(ConfigSet("alias.own", f"!{own}"))
    tool = without_terminal(tmp_path, repo, 60, "own", groups=groups)

    output, _ = tool.communicate(timeout=10)

    assert output == f"ok: {groups}\n"


@NO_TERMINAL_ON_WINDOWS
def test_without_a_terminal_sigterm_to_the_tools_group_stops_git_on_the_way_out(
    repo: Git, hook: Hook, tmp_path: Path
) -> None:
    tool = without_terminal(tmp_path, repo, 60, *COMMIT)
    hook.wait_until_started()

    # As `timeout` or a CI runner sends it: to the tool's group, which git, in a group of its
    # own, isn't in. TOOL turns it into SystemExit.
    os.killpg(tool.pid, signal.SIGTERM)
    tool.communicate(timeout=10)

    assert tool.returncode == 143
    assert not index_lock(repo).exists()
    assert not hook.outlived_git()


@NO_TERMINAL_ON_WINDOWS
def test_with_a_terminal_git_can_read_it_under_a_timeout(
    repo: Git, tmp_path: Path, terminal: list[Terminal]
) -> None:
    ask = f'"{Path(sys.executable).as_posix()}" -c "print(open(\'/dev/tty\').readline().strip())"'
    repo.write_configs(ConfigSet("alias.ask", f"!{ask}"))
    tool = with_terminal(terminal, tmp_path, repo, 5, "ask")

    tool.type(b"typed\n")

    assert "ok: typed" in tool.read_until("ok: ")


@NO_TERMINAL_ON_WINDOWS
def test_with_a_terminal_a_timeout_lets_git_clean_up(
    repo: Git, hook: Hook, tmp_path: Path, terminal: list[Terminal]
) -> None:
    tool = with_terminal(terminal, tmp_path, repo, 1, *COMMIT)
    hook.wait_until_started()

    tool.read_until("timed out")

    assert not index_lock(repo).exists()


@NO_TERMINAL_ON_WINDOWS
def test_with_a_terminal_ctrl_c_lets_git_clean_up(
    repo: Git, hook: Hook, tmp_path: Path, terminal: list[Terminal]
) -> None:
    tool = with_terminal(terminal, tmp_path, repo, 60, *COMMIT)
    hook.wait_until_started()

    tool.type(b"\x03")
    tool.read_until("interrupted")

    assert not index_lock(repo).exists()


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="Windows' own: Linux and macOS have a test with a terminal and one without",
)
def test_a_timeout_stops_git_and_what_it_started_on_windows(repo: Git, hook: Hook) -> None:
    with pytest.raises(GitTimeoutError):
        git_run(repo, *COMMIT, timeout=1)

    assert not hook.outlived_git()


ORPHAN = """\
import subprocess, sys, time
release = sys.argv[1]
# A process that holds git's stderr (a hook's stdout and stderr), but that stopping git's tree
# doesn't stop: its parent has exited, and on Linux and macOS it's in a session of its own, as
# a daemon would be, so it isn't in git's process group either.
orphan = (
    "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)'],"
    " stderr=sys.stderr, start_new_session=sys.platform != 'win32')"
)
subprocess.run([sys.executable, "-c", orphan], stderr=sys.stderr, check=True)
deadline = time.monotonic() + 10
while not __import__("os").path.exists(release) and time.monotonic() < deadline:
    time.sleep(0.01)
"""


def test_a_timeout_returns_soon_though_something_git_started_holds_its_output(
    repo: Git, tmp_path: Path
) -> None:
    write_hook(repo, ORPHAN, tmp_path / "release")
    (Path(repo.directory) / "a").write_bytes(b"changed\n")
    started = time.monotonic()

    try:
        with pytest.raises(GitTimeoutError):
            git_run(repo, *COMMIT, timeout=1)
    finally:
        (tmp_path / "release").touch()

    # The timeout, git's chance to stop, and at most a second for its output.
    assert time.monotonic() - started < 3.5


@pytest.mark.skipif(sys.platform != "win32", reason="taskkill is Windows'")
def test_a_timeout_stops_git_when_taskkill_cant_run(
    repo: Git, hook: Hook, monkeypatch: pytest.MonkeyPatch
) -> None:
    # git gets the real SYSTEMROOT, and the library, looking for taskkill, a wrong one.
    systemroot = {"SYSTEMROOT": os.environ["SYSTEMROOT"]}
    monkeypatch.setenv("SYSTEMROOT", str(Path(repo.directory) / "no-such-windows"))
    started = time.monotonic()

    with pytest.raises(GitTimeoutError):
        git_run(repo, *COMMIT, env=systemroot, timeout=1)

    # Not the hook's 10 seconds, which git, if it weren't killed, would wait out.
    assert time.monotonic() - started < 3.5


SLOW_CLEANUP = """\
import pathlib, signal, sys, time
started, cleaned = map(pathlib.Path, sys.argv[1:])
def clean_up(*_):
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # git passes the SIGINT on, too
    time.sleep(1)
    cleaned.touch()
    sys.exit(130)
signal.signal(signal.SIGINT, clean_up)
started.touch()
time.sleep(10)
"""


@NO_INTERRUPT_TEST_ON_WINDOWS
def test_an_interrupted_git_has_a_second_or_more_to_clean_up(repo: Git, tmp_path: Path) -> None:
    # On a busy machine git can take that long to remove its lock files and exit. Here it waits
    # for an alias's command, as git does on SIGINT, which takes a second to clean up. The
    # alias names a script on PATH, which git runs without a shell, and which execs Python: so
    # git's child is the command itself.
    (tmp_path / "slow.py").write_text(SLOW_CLEANUP, encoding="utf-8")
    paths = (Path(sys.executable), tmp_path / "slow.py", tmp_path / "started", tmp_path / "cleaned")
    script = tmp_path / "slow-cleanup"
    script.write_text(
        "#!/bin/sh\nexec " + " ".join(f'"{path.as_posix()}"' for path in paths) + "\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    path = f"{tmp_path}{os.pathsep}{os.environ['PATH']}"
    process = git_popen(repo, "-c", "alias.slow=!slow-cleanup", "slow", env={"PATH": path})
    deadline = time.monotonic() + 10
    while not (tmp_path / "started").exists():
        assert time.monotonic() < deadline, "the alias didn't start"
        time.sleep(0.01)

    with process:
        _stop(process, False, interrupted=True)

    assert process.returncode == -signal.SIGINT  # it exited as asked, rather than killed
    assert (tmp_path / "cleaned").exists()


def interrupt_main_thread() -> None:
    """Ctrl-C's SIGINT, for the main thread, as a thread can send it: on Linux and macOS to the
    main thread itself (else another thread could take it); on Windows raised, which runs
    Python's handler, and wakes the main thread's time.sleep as Ctrl-C would."""
    if sys.platform == "win32":
        signal.raise_signal(signal.SIGINT)
    else:
        signal.pthread_kill(threading.main_thread().ident or 0, signal.SIGINT)


def test_a_second_interrupt_while_git_cleans_up_kills_it_at_once(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert threading.current_thread() is threading.main_thread()  # where SIGINT raises
    # A git that waits for its stdin, and ignores SIGINT (as one waiting for an editor does),
    # so _stop waits for it the whole grace, but for the second Ctrl-C.
    ignoring = signal.signal(signal.SIGINT, signal.SIG_IGN)  # what git inherits
    try:
        process = git_popen(repo, "cat-file", "--batch")
    finally:
        signal.signal(signal.SIGINT, ignoring)
    killed: list[bool] = []
    kill = process.kill
    monkeypatch.setattr(process, "kill", lambda: (killed.append(True), kill()))
    second = threading.Timer(0.2, interrupt_main_thread)
    started = time.monotonic()

    try:
        with process, pytest.raises(KeyboardInterrupt):
            second.start()
            _stop(process, False, interrupted=True)
    finally:
        second.cancel()  # Else, if _stop returned first, its SIGINT would hit the next test.
        second.join()

    assert time.monotonic() - started < 2  # not the grace's 5 seconds
    assert killed


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no fork, sessions or groups")
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
def test_whether_there_is_a_terminal_is_asked_again_after_a_fork_or_a_new_session() -> None:
    def probes() -> int:
        _own_process_group(1, True)
        return _has_terminal.cache_info().misses

    first = probes()
    assert probes() == first  # asked once
    pid = os.fork()
    if pid == 0:  # the child: exits at once, with no cleanup of pytest's
        forked = probes()
        os.setsid()
        os._exit(0 if (forked, probes()) == (first + 1, first + 2) else 1)
    _, status = os.waitpid(pid, 0)

    assert os.waitstatus_to_exitcode(status) == 0


# stop_running: a git a worker thread waits on can be stopped only from outside that thread,
# since an interrupt reaches the main thread alone (the Plan runs a round's groups in threads).


def _in_a_thread(call: Callable[[], object]) -> tuple[threading.Thread, list[BaseException]]:
    """Start `call` in a thread; the thread, and the list its failure lands in."""
    failures: list[BaseException] = []

    def run() -> None:
        try:
            call()
        except BaseException as error:  # noqa: BLE001
            failures.append(error)

    worker = threading.Thread(target=run, name="stop_running test")
    worker.start()
    return worker, failures


def test_stop_running_stops_a_git_another_thread_is_waiting_on(repo: Git, hook: Hook) -> None:
    worker, failures = _in_a_thread(lambda: commit(repo, "changed", all=True))
    hook.wait_until_started()

    repo.stop_running()

    # The hook git started outlives it (this commit has no timeout, so git got no process
    # group of its own) and holds git's stdout open, which the commit waits for: release it,
    # rather than wait out its own 10s, once stop_running has stopped git itself.
    hook.release.touch()
    worker.join(timeout=10)
    assert not worker.is_alive(), "the commit ran on after stop_running"
    assert failures and isinstance(failures[0], GitError)
    # Windows has no signal to ask git to stop: it's killed (see client._stop and
    # docs/issues.md), and its index.lock stays.
    if sys.platform != "win32":
        assert not index_lock(repo).exists(), "git got no chance to remove index.lock"


def test_stop_running_leaves_another_clients_git_alone(repo: Git, hook: Hook) -> None:
    worker, failures = _in_a_thread(lambda: commit(repo, "changed", all=True))
    hook.wait_until_started()

    Git(repo.directory).stop_running()  # a client of its own, running nothing

    assert not failures
    assert worker.is_alive()
    repo.stop_running()
    hook.release.touch()  # as above
    worker.join(timeout=10)


def test_stop_running_with_nothing_running_does_nothing(repo: Git) -> None:
    repo.stop_running()

    assert git_run(repo, "rev-parse", "HEAD").strip()  # the client still works
    repo.stop_running()


def test_leaving_a_clients_with_block_stops_its_gits_and_starts_no_more(
    repo: Git, hook: Hook
) -> None:
    git = Git(repo.directory)
    with git:
        worker, failures = _in_a_thread(lambda: commit(git, "changed", all=True))
        hook.wait_until_started()

    hook.release.touch()  # the hook outlives git and holds its stdout (see above)
    worker.join(timeout=10)
    assert not worker.is_alive(), "the commit ran on past the with block"
    assert failures and isinstance(failures[0], GitError)
    with pytest.raises(NotStartedError):
        git_run(git, "rev-parse", "HEAD")


def test_an_exception_leaving_the_with_block_stops_its_gits_too(repo: Git, hook: Hook) -> None:
    git = Git(repo.directory)
    worker, _ = (None, None)

    with pytest.raises(ZeroDivisionError), git:
        worker, _ = _in_a_thread(lambda: commit(git, "changed", all=True))
        hook.wait_until_started()
        _ = 1 / 0

    hook.release.touch()
    assert worker is not None
    worker.join(timeout=10)
    assert not worker.is_alive()


def test_a_read_only_view_shares_its_clients_with_block(repo: Git) -> None:
    git = Git(repo.directory)
    reader = git.read_only()
    with git:
        assert reader.prefix() == ""

    with pytest.raises(NotStartedError):
        reader.prefix()


def test_stop_running_stops_a_long_lived_read(repo: Git) -> None:
    git = Git(repo.directory, backend=Backend.GIT)  # else libgit2 answers, with no process
    with CatFile(git) as cat_file:
        assert cat_file.info("HEAD") is not None  # its process is running

        git.stop_running()

        assert cat_file.info("HEAD") is not None  # started again for the next request


def test_a_long_lived_read_stopped_while_it_was_launching_raises(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A CatFile whose process a stop raced (see the test below) says so, rather than take
    the process that never answered for one that exited on a name that names nothing."""
    real_started = Git._started  # pyright: ignore[reportPrivateUsage]
    raced: list[bool] = []

    def once(self: Git, process: subprocess.Popen[bytes], own_group: bool, stops: int) -> bool:
        stopped = real_started(self, process, own_group, stops)
        if raced:
            return stopped
        raced.append(True)
        return True  # as if stop_running had run while it launched

    monkeypatch.setattr(Git, "_started", once)
    with CatFile(Git(repo.directory, backend=Backend.GIT)) as cat_file:  # not in-process
        with pytest.raises(GitError, match="stopped"):
            cat_file.info("HEAD")

        assert cat_file.info("HEAD") is not None  # started again for the next request


def test_a_git_stopped_while_it_was_launching_is_stopped_too(
    repo: Git, hook: Hook, monkeypatch: pytest.MonkeyPatch
) -> None:
    """stop_running can't see a git between its launch and its registration, so the thread
    launching it stops its own (see ReadOnlyGit._started). Without that, a stop racing a
    launch returns having stopped nothing, and the command runs to the end."""
    registering = threading.Event()
    stopped = threading.Event()
    stopped_late = threading.Event()
    real_started = Git._started  # pyright: ignore[reportPrivateUsage]
    real_stop = client._stop  # pyright: ignore[reportPrivateUsage]

    def late(self: Git, process: object, own_group: bool, stops: int) -> bool:
        """Register only once the test has called stop_running: the window itself."""
        registering.set()
        assert stopped.wait(10)
        return real_started(self, process, own_group, stops)  # pyright: ignore[reportArgumentType]

    def stop(process: subprocess.Popen[bytes], own_group: bool, *, interrupted: bool) -> None:
        real_stop(process, own_group, interrupted=interrupted)
        stopped_late.set()

    monkeypatch.setattr(Git, "_started", late)
    monkeypatch.setattr(client, "_stop", stop)
    worker, failures = _in_a_thread(lambda: commit(repo, "changed", all=True))
    assert registering.wait(10)

    repo.stop_running()  # the process exists, but nothing has registered it
    stopped.set()

    # Only once the launching thread has stopped git: released sooner, the hook could let
    # the commit finish first. The hook outlives git and holds its stdout, which the commit
    # waits for (see test_stop_running_stops_a_git_another_thread_is_waiting_on).
    assert stopped_late.wait(10), "the launching thread didn't stop its git"
    hook.release.touch()
    worker.join(timeout=10)
    assert not worker.is_alive()
    assert failures and isinstance(failures[0], GitError), "the commit was not stopped"


def test_an_interrupt_while_stopping_a_git_caught_launching_still_forgets_it(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second Ctrl-C as the launching thread stops its git (see the test above) still lets
    go of git's output and of the process, as one while git runs does."""
    real_started = Git._started  # pyright: ignore[reportPrivateUsage]
    real_wait = client._wait_for_exit  # pyright: ignore[reportPrivateUsage]
    launched: list[subprocess.Popen[bytes]] = []
    waits: list[None] = []

    def raced(self: Git, process: subprocess.Popen[bytes], own_group: bool, stops: int) -> bool:
        launched.append(process)
        real_started(self, process, own_group, stops)
        return True  # as if stop_running had run while it launched

    def interrupted_once(process: subprocess.Popen[bytes], seconds: float) -> None:
        if not waits:
            waits.append(None)
            raise KeyboardInterrupt
        real_wait(process, seconds)

    monkeypatch.setattr(Git, "_started", raced)
    monkeypatch.setattr(client, "_wait_for_exit", interrupted_once)

    with pytest.raises(KeyboardInterrupt):
        git_run(repo, "rev-parse", "HEAD")

    [process] = launched
    assert process.poll() is not None
    assert process.stdout is None  # let go of
    assert not repo._flight.processes  # pyright: ignore[reportPrivateUsage]


def test_a_client_can_be_copied_shallowly_and_shares_what_it_shares(repo: Git) -> None:
    """copy.copy keeps working: only pickling and deep copies are refused. A shallow copy
    shares the cache, as the README says, and the gits in flight."""
    git = Git(repo.directory, cache=GitCache())
    twin = copy.copy(git)

    assert isinstance(twin, Git) and twin is not git
    assert twin.cache is git.cache
    assert twin.prefix() == ""
    with pytest.raises(TypeError, match="deep-copied"):
        copy.deepcopy(git)
    with pytest.raises(TypeError, match="pickled"):
        pickle.dumps(git)
