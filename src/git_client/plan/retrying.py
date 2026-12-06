"""How a `Retry` runs its body again: the errors it may retry, how often, and how long it
waits between attempts.

The library ships no policy of its own, and no node declares one. The case that asks for one,
lock contention, is answered lower down and better: git waits `core.configLockTimeout` for the
config lock itself (a second by default since 2.56, `-1` for as long as it's held), and
`Git.write_configs` retries each change with its own backoff until a deadline, raising
`ConfigLockedError` only once that gives up (a config write is made whole or not at all, so
trying again there is safe). Retrying such a write from a plan would run a command that has
already retried. So which errors are worth retrying stays the caller's, as `Retry` says.
"""

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import cast

ATTEMPTS = 2
"""How many runs of a body a `Retry` makes where its caller names no number: one retry."""

LONGEST_WAIT = 86_400.0
"""The longest a `Retry` will wait between attempts, in seconds (a day). Past this a wait is
taken for a caller's arithmetic having gone wrong, not for a wait: `time.sleep` itself refuses
some of what lies beyond, with an OverflowError that names nothing."""

type Wait = Callable[[int], float]
"""How long to wait before another attempt, given the attempts made so far (1 for the first
wait). Seconds; the plan sleeps that long in the thread running the retry."""


def linear_backoff(seconds: float, *, maximum: float | None = None) -> Wait:
    """Wait `seconds` after the first failure, twice that after the second, and so on, up to
    `maximum` if it's given."""
    return _backoff(lambda attempt: seconds * attempt, seconds, maximum)


def exponential_backoff(
    seconds: float, *, factor: float = 2.0, maximum: float | None = None
) -> Wait:
    """Wait `seconds` after the first failure, then `factor` times as long after each failure
    after that, up to `maximum` if it's given."""
    if factor < 1:
        raise ValueError("exponential_backoff's factor must be 1 or more")
    return _backoff(lambda attempt: seconds * factor ** (attempt - 1), seconds, maximum)


def _backoff(wait: Wait, seconds: float, maximum: float | None) -> Wait:
    if seconds < 0:
        raise ValueError("a backoff's seconds must be 0 or more")
    if maximum is not None and maximum < seconds:
        raise ValueError("a backoff's maximum must be at least its seconds")
    if maximum is None:
        return wait
    return lambda attempt: min(wait(attempt), maximum)


@dataclass(frozen=True)
class RetryPolicy:
    """What a `Retry` does: which errors may be retried (`on`), how many runs of the body in
    all (`attempts`), and how long to wait between them (`wait`, none by default: it runs
    again at once).

    One object, so a tool settles its retries once and shares the policy across its plans,
    as git's option groups are one object shared by the commands that take them
    (`CreateBranch`, `Message`). `Retry(body, on=...)` takes the parts directly for a one-off.

    The library ships none: see this module's docstring for why the obvious candidate,
    lock contention, is handled below a plan instead."""

    on: type[Exception] | tuple[type[Exception], ...]
    """The errors to retry, one class or several. One is kept as a one-tuple, so `errors` is
    what to read from then on."""

    attempts: int = ATTEMPTS
    wait: Wait | None = field(default=None)

    def __post_init__(self) -> None:
        # One error reads as well here as it does to `Retry(on=...)`, so take it and keep the
        # tuple: `errors` is read as one from then on, and `describe` can join it.
        if isinstance(self.on, type):
            object.__setattr__(self, "on", (self.on,))
        # Checked here, though the types say as much, because what gets through reaches
        # `isinstance` only when the body first fails, inside the handling of that failure:
        # the TypeError would be reported in place of what git did. The cast is so the checker
        # doesn't call the check unnecessary and leave it out of the untyped caller's way.
        given = cast("object", self.on)
        if not isinstance(given, tuple):
            raise TypeError("a RetryPolicy's on takes exception classes, or one of them")
        members = cast("tuple[object, ...]", given)
        if not all(isinstance(error, type) for error in members):
            raise TypeError("a RetryPolicy's on takes exception classes, or one of them")
        # Cast again: the isinstance above narrows only within its own comprehension.
        if not all(issubclass(cast("type[object]", error), Exception) for error in members):
            # Not BaseException: PlanState.failed holds Exceptions, so naming a
            # KeyboardInterrupt or a BaseExceptionGroup would be a policy that never matched.
            raise TypeError("a RetryPolicy's on takes Exceptions, which is what a plan reports")
        if not members:
            raise ValueError("a RetryPolicy must name an error to retry")
        if self.attempts < 1:
            raise ValueError("a RetryPolicy's attempts must be 1 or more")
        if self.wait is not None and not callable(self.wait):
            raise TypeError("a RetryPolicy's wait takes a callable of the attempts so far")

    @property
    def errors(self) -> tuple[type[Exception], ...]:
        """The errors to retry, as a tuple: `on` is one by the time anything reads this."""
        return cast("tuple[type[Exception], ...]", self.on)

    def seconds_before(self, attempt: int) -> float:
        """How long to wait before attempt `attempt` + 1, having made `attempt` already. A
        wait the plan can't sleep for is the caller's error, named here rather than left to
        come out of `time.sleep` as an OverflowError: not a number (nan or an infinity), or
        longer than LONGEST_WAIT, which no retry of a plan's wants to be."""
        if self.wait is None:
            return 0.0
        seconds = self.wait(attempt)
        if not math.isfinite(seconds):
            raise ValueError(f"a RetryPolicy's wait gave {seconds}, which is no time to wait")
        if seconds > LONGEST_WAIT:
            raise ValueError(
                f"a RetryPolicy's wait gave {seconds} seconds, longer than LONGEST_WAIT"
            )
        return max(0.0, seconds)
