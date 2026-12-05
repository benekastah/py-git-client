"""Running git: finding it once, starting it the quickest way each system allows, and passing
text and paths to it as git expects them."""

import contextlib
import enum
import functools
import os
import re
import signal
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from pathlib import Path
from typing import IO, Final, Literal, Self

from git_client.config_file import (
    ConfigAdd,
    ConfigChange,
    ConfigRenameSection,
    ConfigResult,
    ConfigSet,
    ConfigUnset,
)
from git_client.errors import (
    ArgumentListTooLongError,
    ConfigLockedError,
    GitError,
    GitTimeoutError,
    NeedsGitError,
    NotStartedError,
    error_for,
)
from git_client.native import (
    NativeObject,
    Unanswerable,
    is_full_sha1_name,
    is_full_sha256_name,
    object_format,
    read_local_objects,
    read_object_info,
    refuse_sha256,
    write_config,
)
from git_client.performance import (
    WINDOWS_COMMAND_LIMIT,
    PerformanceRecorder,
    measure_detail,
    note_backend_read,
    open_git_process,
    record_read,
    windows_command_units,
)

type Arg = str | bytes
"""An argument to git: text (str), or a path in the filesystem (bytes, in its encoding)."""

type EnvValue = str | bytes
"""A value for git's environment: text (str, e.g. an author's name), or a path in the
filesystem (bytes, in its encoding)."""


# git's exit status for a failure it explains ("fatal: ..."), unlike 129 for a usage error.
FATAL = 128
# git config's exit status for an unset that removes nothing, and what it says first when
# that's because the key has several values.
_NOTHING_SET = 5
_SEVERAL_VALUES = re.compile(r"^warning: .* has multiple values$", re.MULTILINE)

# What a git whose messages the library reads gets: as the directory of its translations, a
# path that's no directory, so git (and its shell and Perl scripts) finds none and speaks
# English, with C's dates, while what git runs (hooks, filters, credential helpers, gpg, ssh)
# keeps the user's locale. Only a git that one of those runs inherits it, and speaks English:
# git takes its messages' language from its environment alone, and passes that on to what it
# runs, so no variable could reach git and not its hooks.
# git itself keeps the user's LC_CTYPE (from 2.39), which its regex matching follows (see
# git_process).
_ENGLISH = {"GIT_TEXTDOMAINDIR": os.devnull}

# What `git var` says when no identity is set for the name or email it's asked for.
_NO_IDENTITY = re.compile(
    "unable to auto-detect email address"
    "|no (email|name) was given and auto-detection is disabled"
    r"|empty ident name \(for <.*>\) not allowed"
)


class ClientTimeout(enum.Enum):
    """CLIENT_TIMEOUT's type: a sentinel, whose one member means "the client's timeout". It's
    an enum so that `Literal[ClientTimeout.CLIENT]` can type it, apart from None (no timeout)."""

    CLIENT = enum.auto()


CLIENT_TIMEOUT: Final = ClientTimeout.CLIENT
"""A command's timeout when it's given none of its own: the client's (see Git)."""

type Timeout = float | None | Literal[ClientTimeout.CLIENT]
"""A command's timeout, in seconds: None for none, or (the default) the client's."""


class Backend(enum.Enum):
    """What answers a client's reads (see ReadOnlyGit): git alone, libgit2 alone, or libgit2
    with git where libgit2 would answer differently. Writes are git processes whatever it
    says, but `Git.write_configs`' sets and unsets of the repository's own config, which it
    says of as of a read."""

    GIT = "git"
    """Every read is a git process, as without libgit2."""

    LIBGIT2 = "libgit2"
    """Each read libgit2 can answer is answered in-process; where libgit2 would answer
    differently from git (e.g. a repository with replace refs), the read raises NeedsGitError,
    saying why, rather than run git. A read, or a mode of one, with no libgit2 path at all
    (e.g. `status`, or `merge_base`'s `fork_point`) still runs git, and its docstring says
    so."""

    SMART = "smart"
    """libgit2, as LIBGIT2, but where it would answer differently, git answers instead: one git
    process for the call. The default."""


class _UseGit(enum.Enum):
    """GIT_NEEDED's type (see libgit2_read)."""

    NEEDED = enum.auto()


GIT_NEEDED: Final = _UseGit.NEEDED
"""What libgit2_read gives where git is to answer."""

type GitNeeded = Literal[_UseGit.NEEDED]
"""GIT_NEEDED's type, for a read that may give it."""


# What Windows runs in cmd.exe.
_BATCH = {".bat", ".cmd"}


@functools.cache
def find_git(env_var: str | None = None) -> str:
    """The git to run: the program `$env_var` names, if that's set; else the git on PATH (a
    wrapper such as git-ai included), by its full path, which posix_spawn needs. Found once per
    process. Raises FileNotFoundError if there's none: running plain "git" would let the OS
    look in the current directory, where a repository could hold a git of its own. On
    Windows, raises ValueError if `$env_var` names a batch file (.bat or .cmd), for the
    reason on_path gives."""
    if env_var and (configured := os.environ.get(env_var)):
        if sys.platform == "win32" and os.path.splitext(configured)[1].lower() in _BATCH:
            raise ValueError(
                f"${env_var} names a batch file, {configured}, which would run in cmd.exe:"
                " it would read &, | and % in git's arguments as its own; name an .exe"
            )
        return configured
    found = on_path("git")
    if found is None:
        raise FileNotFoundError(
            "git isn't in any directory on PATH" + (f"; ${env_var} can name it" if env_var else "")
        )
    return found


def on_path(name: str) -> str | None:
    """The full path of the program `name` in a directory on PATH, or None. Only absolute
    directories count: an empty or relative entry means the current directory, and on Windows
    shutil.which looks there first whatever PATH says, so a repository holding a git.exe
    would be run as git. On Windows, only `<name>.exe`, as Windows itself runs a name: a
    batch file (e.g. an npm shim, git.cmd) runs in cmd.exe, which would read characters in
    git's arguments (&, |, %; a branch name can hold them) as commands of its own."""
    filename = name + ".exe" if sys.platform == "win32" else name
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if not os.path.isabs(directory):
            continue
        candidate = os.path.join(directory, filename)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def decode(output: bytes) -> str:
    """git's output as text: UTF-8, which git writes on every system (not the locale's
    encoding, which on Windows usually isn't), keeping bytes that aren't UTF-8 (e.g. a file's,
    in a diff) as surrogates, so encode gives them back unchanged."""
    return output.decode("utf-8", "surrogateescape")


def encode(text: str) -> bytes:
    """Text, from decode or typed by a user, as the bytes git reads."""
    return text.encode("utf-8", "surrogateescape")


# The surrogates that don't stand for a byte decode couldn't read (e.g. from json.loads).
_NOT_A_BYTE = re.compile("[\ud800-\udc7f\udd00-\udfff]")


def printable(text: str) -> str:
    """Text from decode (as `config_list` and `for_each_ref` give it) with each byte that isn't
    UTF-8 replaced by U+FFFD, and any other surrogate too (`\\ud800`), as a tool that stores
    or shows text needs: decode keeps such bytes as surrogates, which can't be written as
    UTF-8 (to a file, a web page, JSON). Only for what's shown or stored: what printable
    gives can't be given back to git for what git gave."""
    return encode(_NOT_A_BYTE.sub("\ufffd", text)).decode("utf-8", "replace")


OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
"""A full object id: SHA-1 or SHA-256."""

_OBJECT_ID_BYTES = re.compile(OBJECT_ID.pattern.encode())


def batch_line(name: str) -> bytes | None:
    """name as a line for `git cat-file`'s batch modes, or None if it can't name anything
    there: empty, or with a line ending, which would put cat-file out of step with what's
    read back (it would also take a name ending in \r as the name without it), or a NUL, up
    to which alone git would read it."""
    if not name or any(c in name for c in "\n\r\0"):
        return None
    return encode(name) + b"\n"


def object_header(line: bytes) -> tuple[str, str, int] | None:
    """The id, type and size in `git cat-file`'s header for an object (`<id> <type>
    <size>`), or None for its answer for a name that names nothing (`<name> missing`, or
    `ambiguous`, which with spaces in the name can be three words too)."""
    parts = line.split()
    if len(parts) != 3 or not _OBJECT_ID_BYTES.fullmatch(parts[0]) or not parts[2].isdigit():
        return None
    return parts[0].decode(), decode(parts[1]), int(parts[2])


def check_sequence(given: object, of: str) -> None:
    """Raises TypeError unless `given`, the parameter `of` names (e.g. "diff_tree's diffs"),
    is a sequence rather than another iterable: the library reads these more than once (to
    check them, to count git's answers against them, or to ask git twice), which would leave
    an iterator empty the second time, so a generator, a set or a map object is refused here
    rather than quietly giving a wrong answer. A caller gives `list(...)` of one."""
    if not isinstance(given, Sequence):
        raise TypeError(
            f"{of} is read more than once, so it takes a sequence, not a"
            f" {type(given).__name__}: give list(...) of it"
        )


def check_spread(given: Iterable[object], of: str) -> None:
    """Raises TypeError if any of `given`, the variadic parameter `of` names (e.g.
    "merge_base's commits"), is a collection rather than one of its items: a caller who
    passes the collection itself meant to spread it. Without this the collection reaches the
    code that takes each item for one, which says something else entirely — that an
    unreachable branch was reached (`revision_arg`'s `assert_never`), that a list has no
    `encode`, or that it can't be a dict key — and a plan's node keeps it until the plan
    runs, failing far from the call that was wrong. A str or bytes is one item, not a
    collection, however iterable it is."""
    for item in given:
        if _is_collection(item):
            kind = type(item).__name__
            raise TypeError(
                f"{of} takes its items, not a {kind} of them:"
                f" spread it with *, as f(*{kind.lower()})"
            )


def _is_collection(given: object) -> bool:
    """Whether `given` is a collection of things rather than one thing. Asked here rather than
    in check_spread's loop so that `given` stays an `object` there: an isinstance against
    Iterable narrows it to one of unknown items, whose type basedpyright won't read."""
    return isinstance(given, Iterable) and not isinstance(given, (str, bytes))


def check_names_nothing(git: ReadOnlyGit, name: str, *, timeout: Timeout = CLIENT_TIMEOUT) -> None:
    """After `git cat-file` exited on `name`: return if that's only because the name names
    nothing (cat-file exits on some, e.g. `@{u}` on a branch with no upstream), else raise
    the GitError for what made it exit (e.g. NotARepositoryError, or a broken config), as
    `git rev-parse --verify --quiet` finds it."""
    args = ("rev-parse", "--verify", "--quiet", "--end-of-options", name)
    result = read_process(
        git, *args, capture_output=True, stdout=subprocess.DEVNULL, timeout=timeout
    )
    if result.returncode not in (0, 1) or (result.returncode == 1 and result.stderr):
        raise error_from(args, result)


# How long git, asked to stop, has to clean up (e.g. remove index.lock) and exit before it's
# killed. It usually takes milliseconds, but on a machine busy writing to disk, over a second
# (seen locally; in CI, cut short, it left index.lock behind). Spent only on a git that
# doesn't exit when asked (e.g. one waiting for an editor, which ignores SIGINT).
_GRACE = 5.0

# How long a command that was stopped is given to let go of its output.
_AFTER_STOP = 1.0


def _own_process_group(timeout: float | None, process_groups: bool) -> bool:
    """Whether git starts in a process group of its own, so that past its timeout, or on an
    interrupt, what it started (hooks, ssh, git-remote-https, credential helpers) is stopped
    with it: on Linux and macOS, for a command with a timeout, when the tool has no
    controlling terminal (as in CI, or a service), unless the client's `process_groups` is
    False. With a terminal, git stays in the terminal's foreground group, as from a shell: a
    group of its own would be in the background, where reading the terminal (a password
    prompt, an editor, a pager) stops it until the timeout, and Ctrl-C would reach the tool
    alone. Only with a timeout, as a group keeps Python from using posix_spawn."""
    if timeout is None or not process_groups or sys.platform == "win32":
        return False
    return not _has_terminal(os.getpid(), os.getsid(0))


@functools.cache
def _has_terminal(pid: int, session: int) -> bool:
    """Whether the tool has a controlling terminal: probed once per process (`pid`, so a
    forked child probes again) and session (`session`, which os.setsid, the usual way to lose
    the terminal, changes). Not noticed: a session leader that takes a terminal later, which
    a tool doesn't do once it runs git; and a terminal lost in the same session (closed under
    a tool that ignores SIGHUP, as under nohup, or given up with TIOCNOTTY). Then a command
    with a timeout gets no group of its own, and what git started isn't stopped with it."""
    try:
        os.close(os.open("/dev/tty", os.O_RDWR))
    except OSError:
        return False
    return True


def _stop(process: subprocess.Popen[bytes], own_group: bool, *, interrupted: bool) -> None:
    """Stop git, past its timeout or on an interrupt. On Linux and macOS, ask it to first, with
    SIGINT (to its group, if it has one of its own), as Ctrl-C would, so it removes its lock
    files, and kill it (and its group) after _GRACE, or as soon as the wait is interrupted
    (e.g. by a second Ctrl-C). On Windows, kill its process tree (taskkill /T) and git:
    Windows has no signal to ask a process with no console of its own to stop. On an
    interrupt, though, Ctrl-C reached git too, from the console it shares with the tool, so
    it's given _GRACE to clean up and exit first. taskkill finds what git started through
    git, so once git has exited, what outlived it runs on."""
    if sys.platform == "win32":
        try:
            if interrupted:
                _wait_for_exit(process, _GRACE)
        finally:
            _kill_tree(process)
        return
    try:
        # Gone already, or (on macOS) only zombies left in its group.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            if own_group:
                os.killpg(process.pid, signal.SIGINT)
            else:
                process.send_signal(signal.SIGINT)
        _wait_for_exit(process, _GRACE)
    finally:
        if own_group:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
        process.kill()


def _wait_for_exit(process: subprocess.Popen[bytes], seconds: float) -> None:
    """Wait at most `seconds` for the process to exit, in short sleeps, so that an interrupt
    (e.g. a second Ctrl-C) ends the wait at once on every system: on Windows, Popen.wait
    doesn't wake for Ctrl-C, but time.sleep does."""
    deadline = time.monotonic() + seconds
    while process.poll() is None and (left := deadline - time.monotonic()) > 0:
        time.sleep(min(left, 0.01))


def _kill_tree(process: subprocess.Popen[bytes]) -> None:
    """On Windows, kill git and what it started (taskkill /F /T), or git alone if taskkill
    can't run (what it started then runs on)."""
    # By its full path, as find_git finds git's: not from the current directory.
    taskkill = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "taskkill.exe")
    try:
        with contextlib.suppress(OSError):
            subprocess.run(
                [taskkill, "/F", "/T", "/PID", str(process.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
    finally:
        process.kill()


def _let_go_of_output(process: subprocess.Popen[bytes]) -> None:
    """Stop reading git's output, which something it started may still hold open. On Windows,
    leave the pipes to communicate's reader threads, which end when the pipes do: closing one
    would wait for its thread's read, and so for whatever holds it."""
    for pipe in (process.stdout, process.stderr):
        if pipe is not None and sys.platform != "win32":
            pipe.close()
    process.stdout = process.stderr = None


def _remaining_output(process: subprocess.Popen[bytes]) -> tuple[bytes | None, bytes | None]:
    """What a stopped git printed, waiting at most _AFTER_STOP for the rest: something it
    started that outlived it could hold its output open."""
    try:
        return process.communicate(timeout=_AFTER_STOP)
    except subprocess.TimeoutExpired as expired:
        _let_go_of_output(process)
        return expired.stdout, expired.stderr


def _stdin(input: bytes | None, capture_output: bool) -> int | None:
    """git's stdin: a pipe for `input`; else nothing (DEVNULL) for a command whose output is
    captured, so one that would read stdin (e.g. `shortlog` with no revision, or
    `hash-object --stdin`) doesn't wait on, or take, the tool's; else the tool's, for a
    command run for the user (`git_passthrough`)."""
    if input is not None:
        return subprocess.PIPE
    return subprocess.DEVNULL if capture_output else None


# How many environments _environments keeps at most: one per mix of what a command adds.
_MOST_ENVIRONMENTS = 64


class _Environments:
    """The environments built for git (see Git._environment), per what was added to
    ours: copying os.environ for every command costs about 50 µs, much of what starting git
    costs. They're dropped once os.environ changes, which comparing it with a copy of what it
    was then tells in about a microsecond."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seen: dict[object, object] | None = None
        self._built: dict[object, dict[str, str]] = {}

    def get(self, key: object, build: Callable[[], dict[str, str]]) -> dict[str, str]:
        """The environment for `key`, built with `build` from os.environ unless one was
        already, since os.environ last changed. It's shared: don't change it."""
        # os.environ's own dict, looked up each time, as os.environ can be replaced (e.g. by
        # mock.patch); not there (e.g. a plain dict in its place): built anew every time.
        data: Mapping[object, object] | None = getattr(os.environ, "_data", None)
        with self._lock:
            if data is None:
                return build()
            if self._seen != data:
                self._seen = dict(data)
                self._built.clear()
            if key not in self._built:
                if len(self._built) >= _MOST_ENVIRONMENTS:
                    self._built.clear()
                self._built[key] = build()
            return self._built[key]


_environments = _Environments()


def error_from(args: Sequence[Arg], result: subprocess.CompletedProcess[bytes]) -> GitError:
    """The GitError for a command that failed: a subclass for a failure the library knows from
    what git said (see errors.py)."""
    stderr, stdout = decode(result.stderr), decode(result.stdout or b"")
    command: object = result.args
    return error_for(stderr, stdout, command=command)(args, result.returncode, stderr, stdout)


# What a ReadOnlyGit's git gets, last: no fetching a missing object in a partial clone (which
# writes a pack; git before 2.45 ignores this, and fetches, but for the security releases
# 2.39.4 to 2.44.1). Not GIT_OPTIONAL_LOCKS=0: status, its one read that would refresh the
# index, is given --no-optional-locks itself, as a Git's is too.
_READ_ONLY_ENVIRONMENT = {"GIT_NO_LAZY_FETCH": "1"}

# What a ReadOnlyGit gives git before each command but `config --list` (whose entries it would
# join): no core.fsmonitor hook, a program the repository's config names, which git runs as it
# reads the index for a name such as `:path` (in `rev_parse`, CatFile and check_names_nothing).
_NO_FSMONITOR = ("-c", "core.fsmonitor=false")


def command_line(git: ReadOnlyGit, args: Sequence[Arg]) -> list[str] | list[bytes]:
    """git's command line for `args` (see Git._command)."""
    if sys.platform == "win32":
        return [git.program, "-C", git.directory, *map(os.fsdecode, args)]
    return [
        os.fsencode(git.program),
        b"-C",
        os.fsencode(git.directory),
        *(arg if isinstance(arg, bytes) else encode(arg) for arg in args),
    ]


def environment_for(
    git: ReadOnlyGit, env: Mapping[str, EnvValue] | None, *, english: bool, read_only: bool
) -> dict[str, str]:
    """git's environment (see Git._environment), and, if `read_only`, _READ_ONLY_ENVIRONMENT
    last. What it builds is kept, for the next command given the same, until os.environ
    changes."""
    added = {**git._variables, **(env or {})}  # pyright: ignore[reportPrivateUsage]
    config = git._config  # pyright: ignore[reportPrivateUsage]

    def build() -> dict[str, str]:
        built = {
            **os.environ,
            **(_ENGLISH if english else {}),
            **{key: _environment_value(value) for key, value in added.items()},
        }
        built.update(_config_variables(built.get("GIT_CONFIG_COUNT"), config))
        built.update(_READ_ONLY_ENVIRONMENT if read_only else {})
        return built

    # A copy of the one kept (see _Environments), which costs little: a dict's, not
    # os.environ's, which decodes each variable.
    return dict(_environments.get((english, read_only, tuple(added.items()), config), build))


_limit_batch_arguments: ContextVar[bool] = ContextVar("limit_batch_arguments", default=False)


@contextlib.contextmanager
def limit_batch_arguments(enabled: bool) -> Generator[None]:
    """Apply the launch budget inside a batch that can retry in smaller groups."""
    token = _limit_batch_arguments.set(enabled)
    try:
        yield
    finally:
        _limit_batch_arguments.reset(token)


def _check_batch_launch(
    args: Sequence[Arg], command: Sequence[Arg], environment: Mapping[str, str]
) -> None:
    if _limit_batch_arguments.get() and not _command_fits(command, environment):
        raise ArgumentListTooLongError(args, None, "the batch exceeds Git's launch budget")


def read_arguments_fit(
    git: ReadOnlyGit, args: Sequence[Arg], env: Mapping[str, EnvValue] | None
) -> bool:
    """Conservatively estimate whether a captured read's command fits its launch budget.

    This is a cue for the caller to compact or split its own operation. The OS still
    decides whether a process can start.
    """
    read_only = not isinstance(git, Git)
    actual = (*_NO_FSMONITOR, *args) if read_only and args[0] != "config" else args
    command = command_line(git, actual)
    environment = environment_for(git, env, english=True, read_only=read_only)
    return _command_fits(command, environment)


def _command_fits(command: Sequence[Arg], environment: Mapping[str, str]) -> bool:
    if sys.platform == "win32":
        return windows_command_units(command) <= WINDOWS_COMMAND_LIMIT - 1024

    # The POSIX limit includes argv and envp together. Leave space for alignment,
    # pointers, executable metadata and any launcher overhead the estimate missed.
    argv_bytes = sum(len(os.fsencode(arg)) + 1 for arg in command)
    env_bytes = sum(
        len(os.fsencode(key)) + len(os.fsencode(value)) + 2 for key, value in environment.items()
    )
    pointers = (len(command) + len(environment) + 2) * struct.calcsize("P")
    try:
        limit = os.sysconf("SC_ARG_MAX")
    except OSError, ValueError:
        limit = -1
    if limit <= 0:
        # A conservative budget for a platform that does not report ARG_MAX.
        limit = 32 * 1024
    return argv_bytes + env_bytes + pointers <= limit - 4096


# A count git takes in GIT_CONFIG_COUNT: as strtoul reads it in base 10, all of it.
_CONFIG_COUNT = re.compile(r"[ \t\n\v\f\r]*\+?[0-9]+", re.ASCII)
_MAX_CONFIG_COUNT = 2**31 - 1


def _config_variables(inherited: str | None, config: tuple[tuple[str, str], ...]) -> dict[str, str]:
    """The variables that give git `config` (a client's), after the `inherited` count of
    entries the environment already gives it (GIT_CONFIG_COUNT), which they keep. Raises
    ValueError for a count git refuses, as git would die on it."""
    if not config:
        return {}
    if not inherited:
        count = 0  # git reads an empty count as none
    elif _CONFIG_COUNT.fullmatch(inherited):
        count = int(inherited)
    else:
        count = None
    # git takes no more entries than an int counts ("too many entries").
    if count is None or count + len(config) > _MAX_CONFIG_COUNT:
        raise ValueError(
            f"GIT_CONFIG_COUNT in the environment is {inherited!r}, which git refuses with"
            f" {len(config)} more: it's the number of config entries the environment gives"
            f" (GIT_CONFIG_KEY_<n>), at most {_MAX_CONFIG_COUNT} in all"
        )
    variables = {"GIT_CONFIG_COUNT": str(count + len(config))}
    for index, (key, value) in enumerate(config, count):
        variables[f"GIT_CONFIG_KEY_{index}"] = _environment_value(key)
        variables[f"GIT_CONFIG_VALUE_{index}"] = _environment_value(value)
    return variables


def added_environment(git: ReadOnlyGit) -> dict[str, EnvValue]:
    """What `git`'s settings add to the environment its git gets (GIT_DIR for `git_dir`, ...),
    as of now, for what reads a repository without git (native.py) to see what git would."""
    config = git._config  # pyright: ignore[reportPrivateUsage]
    return {
        **git._variables,  # pyright: ignore[reportPrivateUsage]
        **_config_variables(os.environ.get("GIT_CONFIG_COUNT"), config),
    }


def _path_value(path: str | os.PathLike[str]) -> EnvValue:
    """A path for git's environment: in the filesystem's encoding (see _environment_value)."""
    return os.fspath(path) if sys.platform == "win32" else os.fsencode(path)


def client_variables(
    *,
    git_dir: str | os.PathLike[str] | None,
    work_tree: str | os.PathLike[str] | None,
    object_directory: str | os.PathLike[str] | None,
    ceiling_directories: Sequence[str | os.PathLike[str]],
    global_config: str | os.PathLike[str] | None,
    literal_history: bool,
) -> dict[str, EnvValue]:
    """The variables a client's settings give git (see ReadOnlyGit)."""
    # Read twice below: each path checked, then all of them joined.
    check_sequence(ceiling_directories, "a client's ceiling_directories")
    variables: dict[str, EnvValue] = {}
    for name, path in (
        ("GIT_DIR", git_dir),
        ("GIT_WORK_TREE", work_tree),
        ("GIT_OBJECT_DIRECTORY", object_directory),
        ("GIT_CONFIG_GLOBAL", global_config),
    ):
        if path is not None:
            variables[name] = _path_value(path)
    for path in ceiling_directories:
        if not os.path.isabs(path):
            raise ValueError(f"a ceiling directory is an absolute path, not {path!r}")
        if os.pathsep in os.fspath(path):
            raise ValueError(
                f"a ceiling directory holds no path separator ({os.pathsep!r}): {path!r}"
            )
    if ceiling_directories:
        joined = os.pathsep.join(os.fspath(path) for path in ceiling_directories)
        variables["GIT_CEILING_DIRECTORIES"] = _path_value(joined)
    if literal_history:
        # An empty file name is none: git reads no grafts, and no shallow boundary.
        variables |= {"GIT_NO_REPLACE_OBJECTS": "1", "GIT_GRAFT_FILE": "", "GIT_SHALLOW_FILE": ""}
    return variables


def _environment_value(value: EnvValue) -> str:
    if isinstance(value, bytes):
        return os.fsdecode(value)
    return value if sys.platform == "win32" else os.fsdecode(encode(value))


def start_process(
    git: ReadOnlyGit,
    args: Sequence[Arg],
    command: list[str] | list[bytes],
    environment: dict[str, str],
    *,
    capture_output: bool,
    input: bytes | None,
    stdout: int | IO[bytes] | IO[str] | None,
    timeout: Timeout,
) -> subprocess.CompletedProcess[bytes]:
    """Run `command` (git's, for `args`) to its end, as git_process says: where every git
    process but a long-lived one starts, a ReadOnlyGit's and a Git's (git_calls wraps it)."""
    refuse_if_stopping(git, args)
    _check_batch_launch(args, command, environment)
    seconds = git.timeout if timeout is CLIENT_TIMEOUT else timeout
    own_group = _own_process_group(seconds, git.process_groups)
    stops = git._starting()  # pyright: ignore[reportPrivateUsage]
    with open_git_process(
        command,
        git.performance,
        args,
        persistent=False,
        stdin=_stdin(input, capture_output),
        stdout=subprocess.PIPE if capture_output and stdout is None else stdout,
        stderr=subprocess.PIPE if capture_output else None,
        env=environment,
        process_group=0 if own_group else None,
    ) as process:
        try:
            # Inside the try, so a second Ctrl-C as it waits for git still lets go of it.
            if git._started(process, own_group, stops):  # pyright: ignore[reportPrivateUsage]
                _stop(process, own_group, interrupted=True)  # stopped while it was launching
            output, errors = process.communicate(input, timeout=seconds)
        except subprocess.TimeoutExpired:
            _stop(process, own_group, interrupted=False)
            output, errors = _remaining_output(process)
            raise GitTimeoutError(
                args, None, decode(errors or b""), decode(output or b"")
            ) from None
        except BaseException:  # e.g. KeyboardInterrupt
            _stop(process, own_group, interrupted=True)
            _let_go_of_output(process)
            raise
        finally:
            git._ended(process, own_group)  # pyright: ignore[reportPrivateUsage]
    return subprocess.CompletedProcess(process.args, process.returncode, output, errors)


def start_popen(
    git: ReadOnlyGit,
    args: Sequence[Arg],
    command: list[str] | list[bytes],
    environment: dict[str, str],
    stderr: int | IO[bytes],
) -> subprocess.Popen[bytes]:
    """Start `command` (git's, for `args`) as git_popen says: where every long-lived git
    process starts, a ReadOnlyGit's and a Git's (git_calls wraps it)."""
    refuse_if_stopping(git, args)
    _check_batch_launch(args, command, environment)
    stops = git._starting()  # pyright: ignore[reportPrivateUsage]
    process = open_git_process(
        command,
        git.performance,
        args,
        persistent=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=stderr,
        env=environment,
    )
    # It outlives this call, so nothing takes it out again: a later launch drops it once it
    # has exited, and stop_running reaches it until then.
    if git._started(process, False, stops):  # pyright: ignore[reportPrivateUsage]
        _stop(process, False, interrupted=True)  # stopped while it was launching
    return process


def stdout_of(args: Sequence[Arg], result: subprocess.CompletedProcess[bytes]) -> bytes:
    """What git printed to stdout, if it succeeded. Raises GitError if it failed."""
    if result.returncode != 0:
        raise error_from(args, result)
    return result.stdout


def read_process(
    git: ReadOnlyGit,
    *args: Arg,
    capture_output: bool = False,
    input: bytes | None = None,
    stdout: int | IO[bytes] | IO[str] | None = None,
    env: Mapping[str, EnvValue] | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> subprocess.CompletedProcess[bytes]:
    """Run one of the library's reads, a command it fixes, through `git`'s `_process`: the
    way every typed read (e.g. `for_each_ref`, `config_list`, `rev_parse`) starts a process. A
    Git's `_process` runs it as git_process does, and a ReadOnlyGit's with its variables and
    `-c` (see ReadOnlyGit). `env` is added to the client's environment."""
    return git._process(  # pyright: ignore[reportPrivateUsage]
        *args, capture_output=capture_output, input=input, stdout=stdout, env=env, timeout=timeout
    )


def read_popen(
    git: ReadOnlyGit, *args: Arg, stderr: int | IO[bytes] = subprocess.DEVNULL
) -> subprocess.Popen[bytes]:
    """Start one of the library's long-lived reads (CatFile's) through `git`'s `_popen`, as
    read_process runs the others."""
    return git._popen(*args, stderr=stderr)  # pyright: ignore[reportPrivateUsage]


def read_output(
    git: ReadOnlyGit,
    *args: Arg,
    input: bytes | None = None,
    env: Mapping[str, EnvValue] | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> bytes:
    """What one of the library's reads printed, as git_run_bytes gives it, run as
    read_process runs it."""
    result = read_process(git, *args, capture_output=True, input=input, env=env, timeout=timeout)
    return stdout_of(args, result)


type Location = tuple[str, str, str, tuple[tuple[str, EnvValue], ...]]


def location(git: ReadOnlyGit) -> Location:
    """The git program, directory and client environment that identify cached answers.

    Keep '..' in the absolute path so Git can resolve it after traversing symlinks.
    Include the current directory for relative programs, which can resolve differently
    even when the repository's path is absolute.
    """
    directory = git.directory
    program_dir = os.getcwd() if git.cache is not None and not os.path.isabs(git.program) else ""
    if not os.path.isabs(directory):
        directory = os.path.join(program_dir or os.getcwd(), directory)
    return git.program, program_dir, directory, tuple(sorted(added_environment(git).items()))


class AskingFormat:
    """One thread's request for the object format and the answer awaited by its peers."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.format: bytes | None = None


class GitCache:
    """Optional, thread-safe cache of repository locations and object formats.

    Share it across clients in one refresh or command. Answers are kept until the
    caller clears or discards the cache. Keep the process environment stable during
    that lifetime, and clear the cache if a worktree or repository moves.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._answers: dict[tuple[Location, str], bytes] = {}
        self._generation = 0
        self._asking_format: dict[tuple[Location, int], AskingFormat] = {}

    def clear(self) -> None:
        """Discard stored answers and prevent earlier queries from repopulating the cache."""
        with self._lock:
            self._answers.clear()
            self._generation += 1

    def _recall_locked(self, where: Location, questions: Sequence[str]) -> dict[str, bytes] | None:
        """Return the answers if all are known, while holding the lock."""
        found: dict[str, bytes] = {}
        for question in questions:
            if (known := self._answers.get((where, question))) is None:
                return None
            found[question] = known
        return found

    def _recall(self, where: Location, questions: Sequence[str]) -> dict[str, bytes] | None:
        with self._lock:
            return self._recall_locked(where, questions)

    def _asking(self) -> int:
        with self._lock:
            return self._generation

    def _remember(self, where: Location, answers: Mapping[str, bytes], asked: int) -> None:
        """Store the batch atomically unless it began before the cache was cleared."""
        with self._lock:
            if asked == self._generation:
                self._answers.update(
                    ((where, question), answer) for question, answer in answers.items()
                )

    def _questions(self, where: Location, needed: Sequence[str], format_given: bool) -> list[str]:
        """Get the metadata options for a batch based on one snapshot of the cache."""
        questions: list[str] = []
        with self._lock:
            if TOP_QUESTIONS[0] in needed or self._recall_locked(where, TOP_QUESTIONS[:2]) is None:
                questions += TOP_QUESTIONS
            if not format_given and (where, _FORMAT_QUESTION) not in self._answers:
                questions.append(_FORMAT_QUESTION)
            if DIR_QUESTIONS[0] in needed or self._recall_locked(where, DIR_QUESTIONS) is None:
                questions += DIR_QUESTIONS
        return questions

    def _object_format(self, where: Location, ask: Callable[[], bytes]) -> bytes:
        """Share the answer of a concurrent object-format query for this location."""
        while True:
            with self._lock:
                known = self._recall_locked(where, [_FORMAT_QUESTION])
                if known is not None:
                    return known[_FORMAT_QUESTION]
                generation = self._generation
                key = where, generation
                pending = self._asking_format.get(key)
                mine = pending is None
                if pending is None:
                    pending = self._asking_format[key] = AskingFormat()
            if not mine:
                pending.done.wait()
                if pending.format is not None:
                    return pending.format
                continue
            try:
                pending.format = ask()
                self._remember(where, {_FORMAT_QUESTION: pending.format}, generation)
                return pending.format
            finally:
                with self._lock:
                    del self._asking_format[key]
                pending.done.set()


def git_path_question(name: str) -> str:
    """What `GitCache` keeps `--git-path name`'s answer under: a name holds no line ending (see
    `rev_parse`'s git_path), so nothing else is kept under it."""
    return f"--git-path\n{name}"


def recall_where(git: ReadOnlyGit, where: Location, *questions: str) -> dict[str, bytes] | None:
    """Look up the requested answers if this client has a cache."""
    cache = git.cache
    return None if cache is None else cache._recall(where, questions)  # pyright: ignore[reportPrivateUsage]


def asking(git: ReadOnlyGit) -> int:
    """The cache generation at the start of a query."""
    cache = git.cache
    return 0 if cache is None else cache._asking()  # pyright: ignore[reportPrivateUsage]


def remember_where(
    git: ReadOnlyGit, where: Location, answers: Mapping[str, bytes], asked: int
) -> None:
    """Store answers if this client has a cache."""
    cache = git.cache
    if cache is not None:
        cache._remember(where, answers, asked)  # pyright: ignore[reportPrivateUsage]


# What asks for prefix() and cdup(). Where git knows no worktree (in a bare repository, or a
# git directory), it prints no cdup at all, not even an empty line (where it knows the top but
# the directory is outside it, it prints the top's absolute path). --is-inside-work-tree's
# "true" or "false" after it tells the two apart (see read_where).
TOP_QUESTIONS = ("--show-prefix", "--show-cdup", "--is-inside-work-tree")
_INSIDE_WORK_TREE = (b"true", b"false")
# What asks for rev_parse's git_dir and git_common_dir, absolute paths (see where_command).
DIR_QUESTIONS = ("--git-dir", "--git-common-dir")
_FORMAT_QUESTION = "--show-object-format"


class LinesUnfit(ValueError):
    """rev-parse's lines can't be told apart: there are more than the answers asked of it, or
    as many with "true" or "false" after the prefix (no cdup, and a line more). A path it
    printed holds a newline. The caller then asks each question in a process of its own (see
    `ask_where_alone`)."""


def where_questions(git: ReadOnlyGit, where: Location, needed: Sequence[str] = ()) -> list[str]:
    """The `rev-parse` options that ask git what the client doesn't know yet at `where` (its
    `location`), and those of `needed` (TOP_QUESTIONS or DIR_QUESTIONS, which the caller
    wants answered whatever is known), in this order: `--show-prefix` and `--show-cdup` (with
    `--is-inside-work-tree`) for `prefix()` and `cdup()`, `--show-object-format` for
    `object_id_length()` (unless the client was given it), and `--git-dir` and
    `--git-common-dir` for rev_parse's `git_dir` and `git_common_dir`. A function that runs
    `rev-parse` anyway runs `where_command(questions)`, then its own options, so they cost no
    process of their own, then reads the lines git printed with `read_where`."""
    cache = git.cache
    if cache is None:
        return list(needed)
    format_given = git._object_id_length is not None  # pyright: ignore[reportPrivateUsage]
    return cache._questions(where, needed, format_given)  # pyright: ignore[reportPrivateUsage]


def where_command(questions: Sequence[str]) -> list[str]:
    """The `rev-parse` that asks `questions` (from `where_questions`), to which a caller adds
    its own options: every path it prints is absolute (which changes neither the prefix nor
    the cdup, nor a `--git-path` given after it)."""
    return ["rev-parse", "--path-format=absolute", *questions]


def read_where(
    questions: Sequence[str], lines: list[bytes], rest: int
) -> tuple[dict[str, bytes], list[bytes]]:
    """git's answers to `questions` (from `where_questions`), by question, from the first of
    `lines`, what `rev-parse` printed, and the `rest` lines after them, the caller's answers
    (each one line, unless it's a path with a newline in it). Raises ValueError where there
    are too few lines (e.g. a FakeGit's answer a line short), and LinesUnfit where a line's
    answer can't be told (then the caller asks each question in a process of its own).

    Each answer is one line, but a path's (the prefix, an absolute cdup, the git directories,
    a `--git-path`), which is one more line for each newline in it, and the cdup's, which is
    none where git knows no worktree (and its prefix is then "", so the next line is
    --is-inside-work-tree's "true" or "false"). A missing cdup is the only answer short of a
    line, so with `n` lines asked for in all: n - 1 lines is one each but no cdup; n lines
    is either one each, or no cdup and one newline, told apart by the line after the prefix,
    "true" or "false" only after no cdup (a cdup is "", "../" repeated or an absolute path);
    more, or n with no cdup, is newlines that could be anywhere: LinesUnfit."""
    asked = len(questions) + rest
    cdup = "--show-cdup" in questions
    if len(lines) == asked and not (cdup and lines[1] in _INSIDE_WORK_TREE):
        answers = dict(zip(questions, lines, strict=False))
    elif cdup and len(lines) == asked - 1:
        answers = dict(zip([q for q in questions if q != "--show-cdup"], lines, strict=False))
        answers["--show-cdup"] = b""  # git printed none
    elif len(lines) < asked - cdup:
        raise ValueError(f"rev-parse printed {len(lines)} lines, too few for {asked}")
    else:
        raise LinesUnfit(f"rev-parse printed {len(lines)} lines for {asked}")
    if answers.get("--is-inside-work-tree", b"true") not in _INSIDE_WORK_TREE:
        # Not git's answer (e.g. a FakeGit's, made for another question).
        raise ValueError(f"rev-parse's lines don't answer {questions}")
    return answers, lines[len(lines) - rest :]


def ask_where_alone(
    git: ReadOnlyGit, questions: Sequence[str], *, timeout: Timeout = CLIENT_TIMEOUT
) -> dict[str, bytes]:
    """git's answers to `questions` (from `where_questions`), each asked in a `rev-parse` of
    its own, each its whole output but the newline that ends it: for where their answers in
    one `rev-parse` couldn't be told apart (LinesUnfit), as a path with a newline in it makes
    them."""
    return {
        question: read_output(git, *where_command([question]), timeout=timeout).removesuffix(b"\n")
        for question in questions
        if question != "--is-inside-work-tree"
    }


def ask_where(
    git: ReadOnlyGit, where: Location, needed: Sequence[str], timeout: Timeout
) -> dict[str, bytes]:
    """git's answers to `needed` (TOP_QUESTIONS or DIR_QUESTIONS) at `where`, from memory or
    else from one `rev-parse` that asks whatever else isn't known too, and remembers it all."""
    found = recall_where(git, where, *needed[:2])
    if found is None:
        asked = asking(git)
        questions = where_questions(git, where, needed)
        # Not run's, which would strip a directory's leading space.
        output = read_output(git, *where_command(questions), timeout=timeout)
        try:
            found, _ = read_where(questions, rev_parse_lines(output), 0)
        except LinesUnfit:
            found = ask_where_alone(git, questions, timeout=timeout)
        remember_where(git, where, found, asked)
    return found


def rev_parse_lines(output: bytes) -> list[bytes]:
    """The lines of rev-parse's output. Not splitlines(): an answer can be an empty line (e.g.
    the prefix's at the top), and only "\\n" ends one. A path git prints can hold a newline
    (off Windows), which makes it two lines: `read_where` tells."""
    return output.removesuffix(b"\n").split(b"\n") if output else []


def object_id_length_of(format: bytes) -> int:
    """The length of an object id in the object format `rev-parse --show-object-format`
    names."""
    return 64 if format == b"sha256" else 40


class _InFlight:
    """A client's git processes still running, and whether its `with` block is over: one of
    these is shared by a client and its read_only() view (see ReadOnlyGit.__exit__)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.processes: set[tuple[subprocess.Popen[bytes], bool]] = set()
        self.closed = False
        self.stops = 0  # how many times stop_running has run (see ReadOnlyGit._started)


def refuse_if_stopping(git: ReadOnlyGit, args: Sequence[Arg]) -> None:
    """Raise NotStartedError if `git`'s `with` block is over, or its `stopping` says the tool
    is stopping: checked before each git process starts (FakeGit's too)."""
    if git._flight.closed:  # pyright: ignore[reportPrivateUsage]
        raise NotStartedError(args, None, "the client's with block is over")
    if git.stopping is not None and git.stopping():
        raise NotStartedError(args, None, "the tool is stopping")


def libgit2_read[T](
    git: ReadOnlyGit, args: Sequence[Arg], read: Callable[[], T]
) -> T | Literal[_UseGit.NEEDED]:
    """`read()`'s answer, from libgit2, or GIT_NEEDED where git is to answer instead: always
    for a client whose backend is Backend.GIT, and for Backend.SMART where `read` raises
    Unanswerable. A config write through libgit2 (native.write_config) comes here too. Backend.LIBGIT2 raises NeedsGitError then, with Unanswerable's reason.
    `args` are the command git would run, for NotStartedError: an in-process read starts
    nothing once the client's `stopping` says so either. A timeout bounds git processes only:
    an in-process read takes none. A PerformanceRecorder sees the read as libgit2's only once
    libgit2 has answered it: one git answers instead is seen as that git's."""
    if git.backend is Backend.GIT:
        return GIT_NEEDED
    refuse_if_stopping(git, args)
    try:
        with measure_detail(git.performance, "native", "libgit2"):
            found = read()
    except Unanswerable as why:
        if git.backend is Backend.LIBGIT2:
            raise NeedsGitError(why.reason) from None
        return GIT_NEEDED
    note_backend_read()
    return found


type LocalObject = NativeObject | None | Literal[_UseGit.NEEDED]
"""What local_object answers."""


def local_object(
    git: ReadOnlyGit,
    name: str,
    args: Sequence[Arg],
    *,
    contents: bool = False,
    replace_refs_checked: bool = False,
) -> LocalObject:
    """The object `name` names, from libgit2 (see libgit2_read), or None if it names nothing;
    or GIT_NEEDED where git is to answer. With `contents` (its content too), only a full SHA-1
    id, maybe with `^{<type>}`, is libgit2's (read_local_objects'), and any other name is
    git's whatever the backend; without, any name (read_object_info's). An answer that isn't
    GIT_NEEDED found no replace refs, unless `replace_refs_checked` said not to look (see
    read_local_objects)."""
    if not contents:
        return libgit2_read(
            git,
            args,
            lambda: read_object_info(
                git.directory,
                added_environment(git),
                name,
                replace_refs_checked=replace_refs_checked,
            ),
        )
    if is_full_sha256_name(name):
        # Which libgit2 can't read: Backend.LIBGIT2 raises NeedsGitError, as it never runs git.
        return libgit2_read(git, args, refuse_sha256)
    if not is_full_sha1_name(name):
        return GIT_NEEDED
    found = libgit2_read(
        git,
        args,
        lambda: read_local_objects(
            git.directory,
            added_environment(git),
            [name],
            contents=True,
            replace_refs_checked=replace_refs_checked,
        ),
    )
    return found if found is GIT_NEEDED else found[0]


class ReadOnlyGit:
    """Reads a repository with git in `directory`, as `git -C <directory>` does, offering the
    library's reads alone, each a command the library fixes: `var`, `prefix`, `cdup` and
    `object_id_length`, and the functions that take a ReadOnlyGit (`rev_parse`, `for_each_ref`,
    `config_list`, `config_get`, `config_get_colorbool`, `rev_list`, `reflog`, `merge_base`,
    `diff_tree`, `patch_id`, `ls_tree`, `status`, `worktree_list`, `repository_state`,
    `in_progress`, the `*_in_progress` of each operation, `stripspace` and `CatFile`).
    Neither it nor a Git runs a command line of the caller's: every operation is a typed
    function. A function that only reads takes a ReadOnlyGit, and is given either; one that
    writes takes a Git. So a tool that only reads can show that it does by making a
    ReadOnlyGit: what it isn't given, it can't be asked to run (the library's private helpers
    can, as anything private can be misused). A Git's `read_only()` gives a ReadOnlyGit of its
    own.

    Its git gets GIT_NO_LAZY_FETCH=1, so in a partial clone a missing object isn't fetched (git
    2.45 and newer, and 2.39.4 to 2.44.1; older git fetches it): `rev_parse` and CatFile take it
    as a name that names nothing. Each command but `config --list` gets `-c
    core.fsmonitor=false`, so no core.fsmonitor hook runs as git reads the index for a name
    such as `:path`. They keep its reads from writing; they're not a promise that git writes
    nothing: the tool's environment reaches git as it is (e.g. GIT_TRACE*, which write where
    they name).

    `program` is the git to run, or else `find_git(env_var)`'s: a project names its own
    variable (e.g. `GIT_STACK_GIT`) so its users can choose. Without `program`, it raises
    FileNotFoundError if there's no git to find (see find_git).

    These apply to every command the client runs, and reach what git runs (hooks, and the
    git a hook or git itself runs), as the variables git reads for them do (the tool's
    environment, which git gets as it is, sets them too, unless the client does):
    - `git_dir` is the repository (GIT_DIR), and `work_tree` its worktree's top
      (GIT_WORK_TREE), for a client outside them (a relative path is from `directory`, as git
      reads it after `-C`); with `git_dir` alone, `directory` is the top, as for git.
    - `object_directory` is where git reads and writes objects (GIT_OBJECT_DIRECTORY).
    - `ceiling_directories`, absolute paths, are where git stops looking up for a repository
      (GIT_CEILING_DIRECTORIES): it doesn't look in them, or above them. ValueError for a
      relative one (git would ignore it), or one holding `os.pathsep` (it would split it);
      TypeError for an iterable that isn't a sequence (see `check_sequence`).
    - `config` is config that every command reads, after all the files git reads: as `git -c
      key=value` gives it, but in the environment (GIT_CONFIG_COUNT, GIT_CONFIG_KEY_<n> and
      GIT_CONFIG_VALUE_<n>, after the ones the tool's environment gives), so the command lines
      stay the same. Taken as given at the client's making. A command raises ValueError if
      the environment's GIT_CONFIG_COUNT is one git refuses (git would fail).
    - `global_config` is the file git reads and writes as the user's global config
      (GIT_CONFIG_GLOBAL; `os.devnull` for none) in place of `~/.gitconfig` and the XDG one.
    - `literal_history` has git read history as the commits record it: no replace refs
      (GIT_NO_REPLACE_OBJECTS), no grafts and no shallow boundary (an empty GIT_GRAFT_FILE and
      GIT_SHALLOW_FILE), so a commit's parents are what it names (past a shallow clone's
      boundary, missing: git fails there).

    `timeout` is how many seconds a command may run (None: as
    long as it takes), unless given its own; one that runs longer is stopped, and raises
    GitTimeoutError. `stopping`, if given, is asked before each git process starts (e.g.
    `threading.Event().is_set`, or a function of the tool's): once it says True, every
    command raises NotStartedError rather than start git, so a tool that's shutting down
    winds down fast, whichever thread runs them. It doesn't stop a git that's already running: a
    command runs on until it finishes or times out (or the thread running it is
    interrupted), and a CatFile's process keeps answering until it's closed, though one
    that has to start (again) raises. `object_id_length` (40 for SHA-1, 64 for SHA-256), if
    given, is the repository's, which `object_id_length()` then returns without starting git:
    for a tool that knows it some other way than asking git. It's trusted, not checked (that
    would start the process it saves): a wrong one makes what reads ids by it (e.g.
    `patch_id`) fail.

    Give `cache` a GitCache to reuse repository locations and object formats across calls.
    A Git and its `read_only()` view share that cache. It keeps answers until cleared
    or discarded, so use a fresh cache for each refresh in a long-lived tool.

    Past its timeout, or when the tool is interrupted (KeyboardInterrupt) while it runs, git is
    first asked to stop, so it can remove its lock files (e.g. index.lock), and killed if it
    hasn't exited 5 seconds later, or at once if the tool is interrupted again meanwhile; the
    call then waits at most a second more for its output. On Linux and macOS it's asked with
    SIGINT, as Ctrl-C asks it. When the tool has no controlling terminal (as in CI, or a
    service), a command with a timeout runs in a process group of its own, so what git started
    (hooks, ssh, credential helpers) is stopped with it. With a terminal, git stays in its
    foreground, as from a shell, so it can ask for a password and open an editor, and Ctrl-C
    reaches it; only git is stopped then. On Windows, git and what it started are killed
    (taskkill /T): past a timeout at once, with no chance to clean up, and on an interrupt once
    git has exited, or had 5 seconds to handle the Ctrl-C that reached it too, from the tool's
    console. taskkill finds what git started through git, so what outlives git's own exit (e.g.
    a hook that ignores Ctrl-C) runs on.

    A git in a group of its own doesn't get a signal sent to the tool's group (e.g. SIGTERM
    from `timeout` or a CI runner cancelling a job), and Python's default SIGTERM ends the
    tool without stopping it, so git and its hooks run on. A tool should turn SIGTERM into
    an exception in its main thread, e.g. `signal.signal(signal.SIGTERM, lambda *_:
    sys.exit(143))`: any exception that reaches a running command stops git as an interrupt
    does. Like Ctrl-C's KeyboardInterrupt, it's raised in the main thread alone, so it stops
    only a git the main thread runs. A git another thread runs goes on until it finishes or
    times out, and is orphaned if the tool is killed first; to have it stopped with the
    tool, give those commands no timeout, so git stays in the tool's group and gets the
    signal itself.

    With `process_groups=False`, git never gets a group of its own: past a timeout, or on an
    interrupt, only git is stopped, and what it started (hooks, ssh, credential helpers) runs
    on, as with a terminal. In exchange, starting git costs less: on macOS, a group of its own
    keeps Python from using posix_spawn, and on Linux it costs about 50 µs a command (a
    twentieth of what starting git costs). It suits a tool that runs many short commands
    with a timeout and without a terminal, whose git starts nothing that could outlive it.

    Git commands start with only their standard streams.

    `backend` says what answers its reads (see Backend): by default (Backend.SMART) libgit2,
    in-process, wherever it answers as git does, else one git process for the call; each read
    says what it costs. Backend.GIT runs git for every read, and Backend.LIBGIT2 raises
    NeedsGitError where libgit2 can't answer as git would; a read, or a mode of one, whose
    docstring names no in-process answer is a git process under every backend. Each in-process
    read opens the repository afresh, so it sees what git wrote before it. libgit2 reads only
    the process's environment, so a client whose settings (`git_dir`, `global_config`, ...) set
    a variable that affects what git reads (e.g. GIT_DIR, GIT_CONFIG_GLOBAL, HOME) has git
    answer. A timeout bounds git processes only.

    Give `performance` a PerformanceRecorder to time the client's public reads and
    subprocesses. A Git and its `read_only()` share the recorder.

    Every command is given its directory with `-C` rather than as a working directory, which
    would keep Python from using posix_spawn.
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
        backend: Backend = Backend.SMART,
        performance: PerformanceRecorder | None = None,
    ) -> None:
        if object_id_length not in (None, 40, 64):
            raise ValueError(f"object_id_length is 40 or 64, not {object_id_length}")
        self.directory = os.fspath(directory)
        self.program = program or find_git(env_var)
        # What the settings above give git, as variables (see environment_for).
        self._variables = client_variables(
            git_dir=git_dir,
            work_tree=work_tree,
            object_directory=object_directory,
            ceiling_directories=ceiling_directories,
            global_config=global_config,
            literal_history=literal_history,
        )
        self._config = tuple((config or {}).items())
        self.timeout = timeout
        self.stopping = stopping
        self.process_groups = process_groups
        self._object_id_length = object_id_length
        self._cache = cache
        self.backend = backend
        self.performance = performance
        # The git processes this client has in flight, and whether its `with` block is over
        # (see stop_running): shared with the read_only() view, so one `with` covers both.
        self._flight = _InFlight()

    def _uncopyable(self, how: str) -> TypeError:
        return TypeError(
            f"a {type(self).__name__} can't be {how}: a client holds a lock and the gits it"
            " has in flight, which neither crosses. Share it across threads as it is (every"
            " client is thread-safe), and in another process make one of the same arguments"
        )

    def __reduce__(self) -> tuple[object, ...]:
        """Refuse to be pickled (see _uncopyable). Only pickle asks this: copy.copy and
        copy.deepcopy ask __copy__ and __deepcopy__, below."""
        raise self._uncopyable("pickled")

    def __copy__(self) -> Self:
        """A shallow copy, which shares this client's cache, recorder and gits in flight, as
        `read_only()` does. It takes no lock of its own, so there's nothing to refuse; the
        README says shallow copies share the cache, and they do."""
        twin = object.__new__(type(self))
        twin.__dict__.update(self.__dict__)
        return twin

    def __deepcopy__(self, memo: dict[int, object]) -> Self:
        """Refuse to be deep-copied (see _uncopyable). Defined rather than left to __reduce__
        so that refusing a deep copy doesn't also refuse a shallow one: copy.copy falls back
        to __reduce__ when a class has no __copy__."""
        raise self._uncopyable("deep-copied")

    def __enter__(self) -> Self:
        """The client itself: `with Git(...) as git` bounds the gits it starts (see
        __exit__)."""
        return self

    def __exit__(self, *_: object) -> None:
        """Stop the gits still in flight (stop_running), and start no more: every command
        from here on raises NotStartedError, as it does under a `stopping` that says so. So a
        tool that leaves the block, by its own way out or by an exception, leaves no git of
        this client running, whichever thread started it. The read_only() view shares this:
        one `with` covers both."""
        self._flight.closed = True
        self.stop_running()

    def _starting(self) -> int:
        """How many times this client has been stopped, read before a launch: see _started."""
        with self._flight.lock:
            return self._flight.stops

    def _started(self, process: subprocess.Popen[bytes], own_group: bool, stops: int) -> bool:
        """Note a git this client started, for stop_running, and say whether the caller must
        stop it itself: a stop that ran while it was launching (`stops` has moved on since
        _starting, or the `with` block ended) couldn't see it, since there was nothing to see
        between the launch and this call. The launching thread stops its own git, as it does
        for a timeout or an interrupt, rather than the stopping thread waiting for a launch
        it can't observe.

        Drops the processes that have exited, so a long-lived one started again and again
        leaves nothing behind. A process that outlives its call (start_popen's) is dropped
        only by a later launch on this client, or by stop_running passing over it."""
        with self._flight.lock:
            self._flight.processes = {
                kept for kept in self._flight.processes if kept[0].poll() is None
            }
            self._flight.processes.add((process, own_group))
            return self._flight.stops != stops or self._flight.closed

    def _ended(self, process: subprocess.Popen[bytes], own_group: bool) -> None:
        """Forget a git that has finished (see _started)."""
        with self._flight.lock:
            self._flight.processes.discard((process, own_group))

    def stop_running(self) -> None:
        """Stop every git this client has in flight, from any thread, as a timeout or an
        interrupt stops one: git is asked to stop first, so it can remove its lock files, and
        killed if it hasn't exited 5 seconds later (see above for each system's way).

        It's for the gits a thread can't reach: KeyboardInterrupt, and an exception from a
        SIGTERM handler, are raised in the main thread alone, so a git another thread waits on
        runs on until it finishes or times out. A tool that runs commands in threads stops them
        with this; `Plan` does it for a round's groups. It leaves the client usable, unlike
        leaving its `with` block (see __exit__). The command whose git is stopped raises
        GitError, as it does for a git any other process killed, so a caller that means to stop
        work tells its threads so itself rather than reading the error; `stopping` is what keeps
        the next command from starting. A CatFile's process is stopped too, and started again by
        its next request; the request whose process it stops as it starts raises GitError. With
        nothing running, it does nothing. A git being launched right now is stopped too, by the
        thread launching it (see _started), since there is nothing here to see until it's
        registered."""
        with self._flight.lock:
            self._flight.stops += 1  # so a launch in flight stops its own git (see _started)
            # A copy, so stopping one doesn't hold the lock against a thread finishing
            # another, in a settled order rather than the set's.
            running = sorted(self._flight.processes, key=lambda started: started[0].pid)
        for process, own_group in running:
            if process.poll() is None:
                _stop(process, own_group, interrupted=True)

    @property
    def cache(self) -> GitCache | None:
        """The caller's cache, if one was supplied."""
        return self._cache

    def _share_settings(self, other: ReadOnlyGit) -> None:
        """Take `other`'s settings that reach git through its environment (`git_dir`,
        `config`, ...): for a client made from another (see Git.read_only)."""
        self._variables = other._variables
        self._config = other._config

    def read_only(self) -> ReadOnlyGit:
        """This client itself, which is read-only already (a Git's gives a ReadOnlyGit), so
        that code given either can ask any client for one."""
        return self

    def forget(self) -> None:
        """Clear the attached cache, including answers shared with other clients."""
        if self.cache is not None:
            self.cache.clear()

    @record_read()
    def object_id_length(self) -> int:
        """Return the repository's object ID length, 40 for SHA-1 or 64 for SHA-256.

        An explicit `object_id_length` takes precedence. Otherwise the caller's cache answers,
        or else libgit2, in-process (see `libgit2_read`; `native.object_format`), or one `git
        rev-parse --show-object-format` where libgit2 can't read the repository (e.g. a
        SHA-256 one) or the backend is Backend.GIT; the cache keeps the answer, sharing a
        concurrent query for the same location. The format can differ from an ID printed
        with `extensions.compatObjectFormat`.
        """
        if self._object_id_length is not None:
            return self._object_id_length

        def ask() -> bytes:
            args = ("rev-parse", _FORMAT_QUESTION)
            found = libgit2_read(
                self, args, lambda: object_format(self.directory, added_environment(self))
            )
            return read_output(self, *args).strip() if found is GIT_NEEDED else found

        cache = self.cache
        if cache is None:
            return object_id_length_of(ask())
        return object_id_length_of(cache._object_format(location(self), ask))  # pyright: ignore[reportPrivateUsage]

    @record_read()
    def prefix(self, *, timeout: Timeout = CLIENT_TIMEOUT) -> str:
        """The path from the top of the worktree down to the client's directory, with a slash
        after each directory (e.g. "src/app/"), as `git rev-parse --show-prefix` gives it: ""
        at the top, and outside a worktree (e.g. in a bare repository or a git directory).
        Put it before a path from the directory to name that path from the top. Raises
        GitError if git fails (e.g. NotARepositoryError).

        Asked of Git with `cdup()`. With a cache, the same process also fills in
        uncached repository metadata."""
        return self._top(timeout)[0]

    @record_read()
    def cdup(self, *, timeout: Timeout = CLIENT_TIMEOUT) -> str:
        """The path from the client's directory up to the top of the worktree, as `git
        rev-parse --show-cdup` gives it: "../" for each directory of `prefix()` ("" at the
        top), or the top's absolute path where the directory is outside a worktree whose top
        git knows (e.g. GIT_WORK_TREE names it); "" where git knows none (in a bare
        repository, or a git directory), and prints nothing. Put it before a path from the top
        to name that path from the directory. Raises GitError if git fails (e.g.
        NotARepositoryError). Asked of Git with `prefix()` and cached when a cache is attached."""
        return self._top(timeout)[1]

    def _top(self, timeout: Timeout) -> tuple[str, str]:
        """`prefix()` and `cdup()`."""
        found = ask_where(self, location(self), TOP_QUESTIONS, timeout)
        return decode(found["--show-prefix"]), decode(found["--show-cdup"])

    @record_read()
    def var(self, name: str, *, timeout: Timeout = CLIENT_TIMEOUT) -> str | None:
        """git's value for one of its variables (as `git var`, e.g. GIT_AUTHOR_IDENT), or None
        if no identity is set for it. Raises GitError for an unknown variable, or another
        failure (e.g. a broken config). One process per variable, as `git var` takes one: its
        `-l` isn't the same answer (it gives an identity where `git var` refuses one, e.g.
        with user.useConfigOnly, and lists config lines a value's newline could forge).
        Raises ValueError, starting no git, for a name starting with "-", which git would read
        as an option (`git var` has no `--end-of-options`)."""
        if name.startswith("-"):
            raise ValueError(f"not a variable's name: {name!r}")
        result = self._process("var", name, capture_output=True, timeout=timeout)
        if result.returncode == FATAL and _NO_IDENTITY.search(decode(result.stderr)):
            return None
        return decode(stdout_of(("var", name), result)).strip()

    def _process(
        self,
        *args: Arg,
        capture_output: bool = False,
        input: bytes | None = None,
        stdout: int | IO[bytes] | IO[str] | None = None,
        env: Mapping[str, EnvValue] | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> subprocess.CompletedProcess[bytes]:
        """Run one of the library's reads (see read_process), as Git._process runs a command,
        with ReadOnlyGit's environment and `-c` (see the class)."""
        command = args if args[0] == "config" else (*_NO_FSMONITOR, *args)
        return start_process(
            self,
            args,
            command_line(self, command),
            environment_for(self, env, english=capture_output, read_only=True),
            capture_output=capture_output,
            input=input,
            stdout=stdout,
            timeout=timeout,
        )

    def _popen(
        self, *args: Arg, stderr: int | IO[bytes] = subprocess.DEVNULL
    ) -> subprocess.Popen[bytes]:
        """Start one of the library's long-lived reads (see read_popen), as Git._popen starts
        a command, with ReadOnlyGit's environment and `-c` (see the class)."""
        return start_popen(
            self,
            args,
            command_line(self, (*_NO_FSMONITOR, *args)),
            environment_for(self, None, english=True, read_only=True),
            stderr,
        )


class Git(ReadOnlyGit):
    """Runs git in `directory`, as `git -C <directory>` does: a ReadOnlyGit that the
    functions that write take too, without the variables and `-c` a ReadOnlyGit gives git.
    How it finds git, and stops one past its timeout, is ReadOnlyGit's (see there).

    Every process it starts, its reads' too (`rev_parse`, `for_each_ref`, `config_list`,
    `CatFile`, ...) and its writes', starts through its private `_process` or `_popen` (the
    private runners in this module, `git_process` and the rest, call them), which FakeGit
    overrides; but not those of the ReadOnlyGit its `read_only()`
    gives, a client of its own. Reads libgit2 answers in-process (see `backend`), and config
    writes it makes (see `write_configs`), start no process. A tool times them with a
    PerformanceRecorder."""

    def read_only(self) -> ReadOnlyGit:
        """A new ReadOnlyGit with this client's current settings (its backend too), cache and
        recorder. Its processes start through its own launch path, not through overrides of
        this client's `_process` and `_popen`."""
        reader = ReadOnlyGit(
            self.directory,
            program=self.program,
            timeout=self.timeout,
            stopping=self.stopping,
            object_id_length=self._object_id_length,
            process_groups=self.process_groups,
            cache=self.cache,
            backend=self.backend,
            performance=self.performance,
        )
        reader._share_settings(self)
        # One `with`, and one stop_running, covers the view's gits as well as this client's.
        reader._flight = self._flight
        return reader

    def _command(self, *args: Arg) -> list[str] | list[bytes]:
        """git's command line. On Windows, as str, as the OS keeps it. Elsewhere, as bytes:
        text as git wrote it (whatever the locale's encoding, which in the C locale can't hold
        a name that isn't ASCII), and paths in the filesystem's encoding."""
        return command_line(self, args)

    def _environment(
        self, env: Mapping[str, EnvValue] | None = None, *, english: bool = False
    ) -> dict[str, str]:
        """The environment for a command: ours, then (if `english`) _ENGLISH, so git's
        messages are in English for the library to read (what git runs keeps the user's
        locale), then the variables this client's settings give git (`git_dir`, ...), then
        `env` (a command's own, from the library's functions, e.g. `hook_run`'s), then
        `config`'s entries, after any GIT_CONFIG_COUNT those gave. A tool's variables for
        every command are the client's settings (see ReadOnlyGit). Off Windows, git gets each
        value as bytes, like `_command`: text as UTF-8 (whatever the locale's encoding), and a path
        given as bytes as it is. Each is given here as the str that os.fsdecode makes of
        those bytes, which Python turns back into them as it starts git. What it builds is
        kept, for the next command given the same, until os.environ changes."""
        return environment_for(self, env, english=english, read_only=False)

    def _process(
        self,
        *args: Arg,
        capture_output: bool = False,
        input: bytes | None = None,
        stdout: int | IO[bytes] | IO[str] | None = None,
        env: Mapping[str, EnvValue] | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> subprocess.CompletedProcess[bytes]:
        """Run git (see git_process): every process the client starts but a long-lived one,
        its reads' too, starts here, so a subclass that overrides it (FakeGit) sees them all,
        calling `super()._process`."""
        return start_process(
            self,
            args,
            self._command(*args),
            self._environment(env, english=capture_output),
            capture_output=capture_output,
            input=input,
            stdout=stdout,
            timeout=timeout,
        )

    def _popen(
        self,
        *args: Arg,
        env: Mapping[str, EnvValue] | None = None,
        stderr: int | IO[bytes] = subprocess.DEVNULL,
    ) -> subprocess.Popen[bytes]:
        """Start a long-lived git (see git_popen): every one the client starts, its reads'
        too (CatFile's), starts here. A subclass that overrides it must take `stderr` and pass
        it on to `super()._popen`: CatFile reads git's reasons there."""
        return start_popen(
            self, args, self._command(*args), self._environment(env, english=True), stderr
        )

    def write_configs(
        self,
        *changes: ConfigChange,
        file: str | os.PathLike[str] | None = None,
        scope: Literal["local", "global", "system", "worktree"] | None = None,
        wait: float = 5.0,
    ) -> list[ConfigResult]:
        """Make each change (a ConfigSet, ConfigUnset, ConfigAdd or ConfigRenameSection) to the
        config file `git config` writes, in order, as `git config` makes it, and say what each
        did: the repository's, or `file` (`--file`; a relative one is from the client's
        directory, as git reads it), or the one of a `scope` (`--global`, `--system`,
        `--local`, `--worktree`; give one or the other). An unset that
        removes nothing doesn't fail: it's NOT_FOUND, or SEVERAL_VALUES for a key with several
        values unset without the one to remove (git config's exit status 5). Anything else git
        rejects (e.g. a set of a key with several values, or a key that isn't valid) raises
        GitError, the changes before it made: they're made one at a time, not all or nothing.
        Called with no changes, it starts no process. Raises TypeError, making no change, if
        an argument isn't one of those changes, and ValueError for both a file and a scope,
        or a scope that isn't one of those.

        In-process (see the client's `backend`), a set or an unset of the repository's own
        config (no `file`, no scope but `local`): libgit2 writes it as git would, but where
        it would write otherwise (native.write_config says where: e.g. a key with several
        values, an include in the file, a value with a carriage return, the file's permissions
        not libgit2's, or its lock held), then one `git config` makes it (Backend.LIBGIT2
        raises NeedsGitError). Finding the file takes one `git rev-parse` per call from a
        linked worktree (see rev_parse's `git_common_dir`). Every other change, an add, a
        section's rename, or a write to a file or another scope, is one `git config` each,
        whatever the backend.

        While another process has the config file locked, each change is tried again,
        starting no try after `wait` seconds, then raises ConfigLockedError (a write is made
        whole or not at all, so trying again is safe). Each try can take as long as git's own
        wait for the lock and the client's timeout allow: git 2.56 and newer wait
        core.configLockTimeout (a second by default; -1: for as long as it's locked) on each
        try, so a change can run that much past `wait`. Older git fails at once, so without
        this, any write racing another process's (e.g. an editor's git) would fail."""
        # No check_spread here: a collection given as a change is more often a change of the
        # wrong shape (a ("key", "value") tuple) than one to spread, and the check below says
        # what a change is, which spreading a tuple of strings wouldn't satisfy either.
        return list(write_config_changes(self, changes, file=file, scope=scope, wait=wait))

    def _config_write(self, *args: Arg, wait: float) -> None:
        """Run `git config <args>`, a write, trying it again while the file is locked (see
        write_configs)."""
        deadline = time.monotonic() + wait
        delay = 0.01
        while True:
            try:
                git_run(self, "config", *args)
                return
            except ConfigLockedError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(delay, remaining))
                delay = min(delay * 2, 0.5)

    def _write_config_change(
        self, change: ConfigChange, where: list[str], wait: float
    ) -> ConfigResult:
        """Make `change` with one `git config` (see write_configs)."""
        args = config_args(change)
        try:
            self._config_write(*where, *args, wait=wait)
        except GitError as error:
            if not isinstance(change, ConfigUnset) or error.returncode != _NOTHING_SET:
                raise
            if _SEVERAL_VALUES.search(error.stderr):
                return ConfigResult.SEVERAL_VALUES
            return ConfigResult.NOT_FOUND
        return ConfigResult.CHANGED


def config_args(change: ConfigChange) -> list[str]:
    """The arguments of the `git config` that makes `change` (but where it writes)."""
    # --end-of-options before the keys and names, so one starting with "-" is a key git
    # refuses, not an option (ConfigSet("--unset", "a.b") would remove a.b).
    end = "--end-of-options"
    match change:
        case ConfigSet(key, value):
            return [end, key, value]
        case ConfigAdd(key, value):
            return ["--add", end, key, value]
        case ConfigRenameSection(old, new):
            return ["--rename-section", end, old, new]
        case ConfigUnset(key, None):
            return ["--unset", end, key]
        case ConfigUnset(key, value):
            return ["--unset", "--fixed-value", end, key, str(value)]


def write_config_changes(
    git: Git,
    changes: Sequence[ConfigChange],
    *,
    file: str | os.PathLike[str] | None = None,
    scope: Literal["local", "global", "system", "worktree"] | None = None,
    wait: float = 5.0,
) -> Iterator[ConfigResult]:
    """Git.write_configs' work, giving what each change did as it's made, for a caller that
    must know which change a failure stopped at (the Plan's WriteConfig). It checks the
    arguments, all the changes too, as the first result is asked for, before making any."""
    if file is not None and scope is not None:
        raise ValueError("write_configs takes a file or a scope, not both")
    if scope not in (None, "local", "global", "system", "worktree"):
        raise ValueError(f"write_configs takes no scope {scope!r}")
    kinds = (ConfigSet, ConfigUnset, ConfigAdd, ConfigRenameSection)
    for change in changes:
        # Before any is made: git config's own arguments come here too.
        wrong = not isinstance(change, kinds)  # pyright: ignore[reportUnnecessaryIsInstance]
        if wrong:
            raise TypeError(
                "write_configs takes a ConfigSet, ConfigUnset, ConfigAdd or"
                f" ConfigRenameSection for each change, not {change!r}:"
                ' write_configs(ConfigSet("k", "v")) sets a key'
            )
    where: list[str] = []
    if file is not None:
        where = ["--file", os.fspath(file)]
    elif scope is not None:
        where = [f"--{scope}"]
    own_config = file is None and scope in (None, "local")
    config_file = functools.cache(functools.partial(_own_config_file, git))
    for change in changes:
        if own_config and isinstance(change, (ConfigSet, ConfigUnset)):
            env = added_environment(git)
            made = libgit2_read(
                git,
                ("config", *config_args(change)),
                functools.partial(write_config, git.directory, env, config_file, change),
            )
            if made is not GIT_NEEDED:
                yield made
                continue
        yield git._write_config_change(change, where, wait)  # pyright: ignore[reportPrivateUsage]


def _own_config_file(git: Git) -> Path | None:
    """The repository's own config file, `config` in its common directory (rev_parse's
    `git_common_dir`: in-process but for a linked worktree, see native.git_common_dir), or
    None where git can't tell (it says why as it writes, if it can't write either)."""
    from git_client.batch import rev_parse  # which imports this module

    try:
        return rev_parse(git, git_common_dir=True) / "config"
    except GitError:
        return None


def writer(git: ReadOnlyGit) -> Git:
    """`git`, which a write needs to be a `Git`: TypeError for a `ReadOnlyGit`, as an object
    holding one (a `Stopped*`, a `Bisect`) may be given where type checking would refuse it."""
    if not isinstance(git, Git):
        raise TypeError(f"writing needs a Git, not a {type(git).__name__}")
    return git


def git_process(
    git: Git,
    *args: Arg,
    capture_output: bool = False,
    input: bytes | None = None,
    stdout: int | IO[bytes] | IO[str] | None = None,
    env: Mapping[str, EnvValue] | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> subprocess.CompletedProcess[bytes]:
    """Run git through `git` (its `_process`, which FakeGit overrides) and return the finished
    process, whatever its exit status: the private runner of the library's own writes, and
    of a read it fixes that takes a Git. Raises GitTimeoutError if it runs past its timeout
    (see ReadOnlyGit). With `capture_output`, its stderr is captured, and its stdout too
    unless `stdout` says where it goes (e.g. subprocess.DEVNULL); git's messages are then in
    English whatever the user's language, while what git runs (hooks, filters, credential
    helpers, gpg, ssh) keeps the user's locale (see Git._environment). git's own pattern
    matching then follows the user's LC_CTYPE from git 2.39 (`log --grep`, `--author`, `-G`,
    `-i`, `git grep`), and C's before, and `-P` patterns are UTF-8 on every version.
    Otherwise its output is the user's to read, in theirs. Raises NotStartedError, starting
    nothing, once `stopping` says so.

    git reads `input`, if given; else, with `capture_output`, nothing (as from /dev/null), so
    a command that reads stdin when given no input (e.g. `shortlog` with no revision) neither
    waits on the tool's stdin nor takes it; without, the tool's stdin, as from a shell."""
    return read_process(
        git,
        *args,
        capture_output=capture_output,
        input=input,
        stdout=stdout,
        env=env,
        timeout=timeout,
    )


def git_popen(
    git: Git,
    *args: Arg,
    env: Mapping[str, EnvValue] | None = None,
    stderr: int | IO[bytes] = subprocess.DEVNULL,
) -> subprocess.Popen[bytes]:
    """Start git through `git` (its `_popen`) with pipes for its stdin and stdout, for a
    process that answers requests until its stdin closes (e.g. `update-ref --stdin`). Its
    stderr goes nowhere, or to `stderr`: a file, say, not a pipe, which nothing would read
    until it filled and git stopped. It has no timeout, and its messages are in English (see
    git_process). Raises NotStartedError, starting nothing, once `stopping` says so."""
    return git._popen(*args, env=env, stderr=stderr)  # pyright: ignore[reportPrivateUsage]


def git_run_bytes(
    git: Git,
    *args: Arg,
    input: bytes | None = None,
    env: Mapping[str, EnvValue] | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> bytes:
    """Run git and return its stdout as it is (e.g. a file's content, or a patch). Raises
    GitError if it fails: a subclass (e.g. UnknownRevisionError) for a failure the library
    knows from what git said."""
    result = git_process(git, *args, capture_output=True, input=input, env=env, timeout=timeout)
    return stdout_of(args, result)


def git_run(
    git: Git,
    *args: Arg,
    input: str | None = None,
    env: Mapping[str, EnvValue] | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
    strip: bool = True,
) -> str:
    """Run git and return its stdout as text (see decode), stripped of ASCII space and
    newlines (" \\t\\r\\n") at both ends, not of other characters a name can end in (e.g.
    U+2028), unless `strip` is False: then as git wrote it, for output whose edges matter
    (e.g. `status --porcelain`'s " M file", or a name that starts or ends with a space).
    Raises GitError if it fails, as `git_run_bytes` does.

    Input and output pass as bytes, so line endings stay as they are: text mode would write
    each \\n as \\r\\n on Windows.
    """
    encoded = None if input is None else encode(input)
    output = decode(git_run_bytes(git, *args, input=encoded, env=env, timeout=timeout))
    return output.strip(" \t\r\n") if strip else output


def git_ok(
    git: Git,
    *args: Arg,
    env: Mapping[str, EnvValue] | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> bool:
    """Run a git command whose exit status is a yes-or-no answer, discarding its output: True
    for 0, False for 1, which is git's no (e.g. `merge-base --is-ancestor`, `diff --quiet`,
    `config --get` of a key that isn't set). Raises GitError for any other exit status, as
    `git_run` does (e.g. UnknownRevisionError for a revision that names nothing), and
    GitTimeoutError if it runs past its timeout. Where any failure means no, use
    `git_succeeds`."""
    result = git_process(
        git, *args, capture_output=True, stdout=subprocess.DEVNULL, env=env, timeout=timeout
    )
    if result.returncode not in (0, 1):
        raise error_from(args, result)
    return result.returncode == 0


def git_succeeds(
    git: Git,
    *args: Arg,
    env: Mapping[str, EnvValue] | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> bool:
    """Run git, discarding its output, and say whether it succeeded: True for exit status 0,
    False for any other (e.g. a revision that names nothing, or no repository). It still
    raises when git gives no answer: GitTimeoutError past its timeout, NotStartedError once
    `stopping` says so, and an OSError if git can't be started."""
    result = git_process(
        git, *args, capture_output=True, stdout=subprocess.DEVNULL, env=env, timeout=timeout
    )
    return result.returncode == 0


def git_passthrough(
    git: Git,
    *args: Arg,
    stdout: int | IO[bytes] | IO[str] | None = None,
    env: Mapping[str, EnvValue] | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> bool:
    """Run git with its input and output ours (stdout to `stdout`, if given, e.g. stderr when
    ours is for JSON), and say whether it succeeded. Raises GitTimeoutError, rather than say
    no, if it runs past its timeout."""
    return git_process(git, *args, stdout=stdout, env=env, timeout=timeout).returncode == 0
