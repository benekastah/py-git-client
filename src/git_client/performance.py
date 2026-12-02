"""In-memory timing for public reads, Git subprocesses, and active CatFile work."""

import errno
import os
import subprocess
import sys
from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import wraps
from threading import Lock, get_ident
from time import monotonic
from typing import IO, Concatenate, Literal, Protocol, TypedDict, Unpack, cast

from git_client.errors import ArgumentListTooLongError

# CreateProcessW includes the terminating NUL in its command-line limit.
WINDOWS_COMMAND_LIMIT = 32_767


def windows_command_units(command: Sequence[str | bytes]) -> int:
    """UTF-16 code units for subprocess's quoted Windows command, including its NUL."""
    quoted = subprocess.list2cmdline(command)
    return len(quoted.encode("utf-16-le", "surrogatepass")) // 2 + 1


type EventKind = Literal["read", "process", "process_work", "plan", "callback", "native"]


@dataclass(frozen=True)
class PerformanceEvent:
    """An interval in monotonic seconds, with process details when applicable.

    A launch that raises has neither a pid nor a returncode. A process whose exit has
    yet to be observed has an open interval (its end is None). A persistent process's
    lifetime includes idle time. CatFile records actual exchanges and shutdown separately.
    """

    kind: EventKind
    name: str
    start: float
    end: float | None
    args: tuple[str, ...] = ()
    pid: int | None = None
    returncode: int | None = None
    persistent: bool = False
    thread_id: int | None = None


class PerformanceRecorder:
    """A caller-owned recorder that can be shared across clients and threads."""

    def __init__(self, *, detailed: bool = False) -> None:
        self.detailed = detailed
        self._lock = Lock()
        self._events: list[PerformanceEvent] = []

    @property
    def events(self) -> tuple[PerformanceEvent, ...]:
        """An immutable snapshot ordered by start time, including still-open processes."""
        with self._lock:
            return tuple(sorted(self._events, key=lambda event: event.start))

    @contextmanager
    def _measure(self, kind: EventKind, name: str, backend: _BackendUse | None) -> Generator[None]:
        start = monotonic()
        try:
            yield
        finally:
            if backend is None or backend.consulted:
                event = PerformanceEvent(kind, name, start, monotonic(), thread_id=get_ident())
                with self._lock:
                    self._events.append(event)

    def _register_process(self, process: _RecordedProcess) -> int:
        event = PerformanceEvent(
            "process",
            "git",
            process.started_at,
            None,
            process.git_args,
            pid=process.pid,
            persistent=process.persistent,
            thread_id=process.thread_id,
        )
        with self._lock:
            index = len(self._events)
            self._events.append(event)
            return index

    def _finish_process(self, process: _RecordedProcess, returncode: int | None) -> None:
        end = monotonic()
        with self._lock:
            if process.recorded:
                return
            index = process.event_index
            if index is None:
                self._events.append(
                    PerformanceEvent(
                        "process",
                        "git",
                        process.started_at,
                        end,
                        process.git_args,
                        persistent=process.persistent,
                        thread_id=process.thread_id,
                    )
                )
            elif self._events[index].end is None:
                self._events[index] = replace(self._events[index], end=end, returncode=returncode)
            process.recorded = True


def measure(
    recorder: PerformanceRecorder | None,
    kind: EventKind,
    name: str,
    *,
    backend: _BackendUse | None = None,
) -> AbstractContextManager[None]:
    """Time an operation when recording is enabled."""
    if recorder is None:
        return nullcontext()
    return recorder._measure(kind, name, backend)  # pyright: ignore[reportPrivateUsage]


class _Measured(Protocol):
    @property
    def performance(self) -> PerformanceRecorder | None: ...


def measure_detail(
    recorder: PerformanceRecorder | None, kind: EventKind, name: str
) -> AbstractContextManager[None]:
    """Time a detailed span when the caller requested one."""
    if recorder is None or not recorder.detailed:
        return nullcontext()
    return measure(recorder, kind, name)


class _PlanMeasured(Protocol):
    @property
    def git(self) -> _Measured: ...


def record_plan_phase[T: _PlanMeasured, **P, R](
    name: str,
) -> Callable[[Callable[Concatenate[T, P], R]], Callable[Concatenate[T, P], R]]:
    """Time a Plan phase against its client's detailed recorder."""

    def decorate(function: Callable[Concatenate[T, P], R]) -> Callable[Concatenate[T, P], R]:
        @wraps(function)
        def recorded(plan: T, /, *args: P.args, **kwargs: P.kwargs) -> R:
            recorder = plan.git.performance
            if recorder is None or not recorder.detailed:
                return function(plan, *args, **kwargs)
            with measure(recorder, "plan", name):
                return function(plan, *args, **kwargs)

        return recorded

    return decorate


@dataclass
class _BackendUse:
    owner: _Measured | None = None
    consulted: bool = False


_current_read: ContextVar[_BackendUse | None] = ContextVar("git_client_current_read", default=None)
_current_request: ContextVar[_BackendUse | None] = ContextVar(
    "git_client_current_request", default=None
)


def note_backend_read() -> None:
    """Mark that the current read or batch request reached a backend."""
    if (read := _current_read.get()) is not None:
        read.consulted = True
    if (request := _current_request.get()) is not None:
        request.consulted = True


@contextmanager
def measure_request(recorder: PerformanceRecorder | None) -> Generator[None]:
    """Measure CatFile request work only if Git was contacted or a launch attempted."""
    if recorder is None:
        yield
        return
    request = _BackendUse()
    token = _current_request.set(request)
    try:
        with measure(recorder, "process_work", "CatFile.request", backend=request):
            yield
    finally:
        _current_request.reset(token)


def record_read[**P, R](
    parameter: str = "self",
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Time a public read that needs a backend, including same-client calls it delegates."""

    def decorate(function: Callable[P, R]) -> Callable[P, R]:
        name = function.__qualname__

        @wraps(function)
        def recorded(*args: P.args, **kwargs: P.kwargs) -> R:
            if not args and parameter not in kwargs:
                return function(*args, **kwargs)
            owner = cast(_Measured, args[0] if args else kwargs[parameter])
            recorder = owner.performance
            current = _current_read.get()
            if recorder is None or (current is not None and current.owner is owner):
                return function(*args, **kwargs)
            read = _BackendUse(owner)
            token = _current_read.set(read)
            try:
                with measure(recorder, "read", name, backend=read):
                    return function(*args, **kwargs)
            finally:
                _current_read.reset(token)

        return recorded

    return decorate


class _ProcessOptions(TypedDict, total=False):
    stdin: int | None
    stdout: int | IO[bytes] | IO[str] | None
    stderr: int | IO[bytes] | None
    env: dict[str, str]
    process_group: int | None


class _RecordedProcess(subprocess.Popen[bytes]):
    """A Popen that records its exit once, whenever a caller first observes it."""

    def __init__(
        self,
        command: list[str] | list[bytes],
        recorder: PerformanceRecorder,
        args: Sequence[str | bytes],
        persistent: bool,
        **options: Unpack[_ProcessOptions],
    ) -> None:
        self.recorder = recorder
        self.git_args = tuple(map(os.fsdecode, args))
        self.persistent = persistent
        self.recorded = False
        self.event_index: int | None = None
        self.thread_id = get_ident()
        self.started_at = monotonic()
        try:
            super().__init__(command, **options)
        except BaseException:
            self._finish(None)
            raise
        self.event_index = recorder._register_process(self)  # pyright: ignore[reportPrivateUsage]

    def _finish(self, returncode: int | None) -> None:
        self.recorder._finish_process(self, returncode)  # pyright: ignore[reportPrivateUsage]

    def poll(self) -> int | None:
        returncode = super().poll()
        if returncode is not None and not self.recorded:
            self._finish(returncode)
        return returncode

    def wait(self, timeout: float | None = None) -> int:
        returncode = super().wait(timeout)
        if not self.recorded:
            self._finish(returncode)
        return returncode


def open_git_process(
    command: list[str] | list[bytes],
    recorder: PerformanceRecorder | None,
    args: Sequence[str | bytes],
    *,
    persistent: bool,
    **options: Unpack[_ProcessOptions],
) -> subprocess.Popen[bytes]:
    """Start a Git process, tracking launch and observed exit when requested.

    Popen closes extra inheritable descriptors and handles by default. This prevents
    one Git process from holding open a pipe that another thread is setting up.
    """
    try:
        if recorder is None:
            return subprocess.Popen(command, **options)
        note_backend_read()
        return _RecordedProcess(command, recorder, args, persistent, **options)
    except OSError as error:
        # Windows uses ERROR_FILENAME_EXCED_RANGE for an oversized command line, and
        # also for long executable paths. Classify it only when the line exceeds the limit.
        if error.errno == errno.E2BIG or (
            sys.platform == "win32"
            and getattr(error, "winerror", None) == 206
            and windows_command_units(command) > WINDOWS_COMMAND_LIMIT
        ):
            raise ArgumentListTooLongError(
                args, None, "the operating system rejected the argument list as too long"
            ) from error
        raise
