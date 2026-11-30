"""The debug log of the reads nothing used, as a `with Plan(...)` block ends."""

import contextlib
import logging
from collections.abc import Sequence
from typing import override

import pytest

from git_client import Git
from git_client.plan import ExecutionException, Map, Node, Plan, Value
from tests.plan_helpers import Put, Take, fail


class Probe(Take):
    """A read of the plan's own, which the caller can't reach."""

    reported = False


class Kept(Take):
    """A read kept whether or not anything uses it (as ConfigRead(pure=False) is)."""

    @property
    @override
    def logged_if_unused(self) -> bool:
        return False


class Repeat(Take):
    """A Take that settles as an earlier Take of its cell, copying its outcome."""

    @override
    def settle(self, plan: Plan, before: Sequence[Node[object]]) -> bool:
        for earlier in before:
            if isinstance(earlier, Take) and earlier.name == self.name and earlier.done:
                plan.copy_outcome(self, earlier)
                return True
        return False


def unused(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("git_client.plan") and "neither" in record.getMessage()
    ]


@pytest.fixture(autouse=True)
def debug(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="git_client.plan")


def test_a_read_neither_consumed_nor_read_is_logged(
    repo: Git, caplog: pytest.LogCaptureFixture
) -> None:
    cells: dict[str, int] = {}
    with Plan(repo) as plan:
        wasted = plan.add(Take(cells, "a"))
        derived = plan.add(Map(str, Value(1)))  # a derived value is a read too
        plan.execute()
        assert unused(caplog) == []  # the caller may still read them

    [message] = unused(caplog)
    assert repr(wasted) in message
    assert repr(derived) in message
    assert caplog.records[-1].levelno == logging.DEBUG


def test_a_read_consumed_or_read_isnt_logged(repo: Git, caplog: pytest.LogCaptureFixture) -> None:
    cells: dict[str, int] = {}
    with Plan(repo) as plan:
        plan.add(Put(cells, Value("x"), Take(cells, "a")))  # consumed; the write isn't a read
        read = plan.add(Take(cells, "b"))
        plan.add(Probe(cells, "c"))  # the plan's own
        plan.add(Kept(cells, "d"))  # kept, whether or not used
        plan.execute()
        read.get()

    assert unused(caplog) == []


def test_nodes_that_didnt_run_arent_logged(repo: Git, caplog: pytest.LogCaptureFixture) -> None:
    cells: dict[str, int] = {}
    with Plan(repo) as plan:
        failing = plan.add(Map(fail))
        plan.add(Take(cells, "a", after=[failing]))  # not run: the plan halted first
        with contextlib.suppress(ExecutionException):
            plan.execute()

    assert unused(caplog) == []


def test_nothing_is_logged_when_the_block_raises(
    repo: Git, caplog: pytest.LogCaptureFixture
) -> None:
    cells: dict[str, int] = {}
    with pytest.raises(ZeroDivisionError), Plan(repo) as plan:
        plan.add(Take(cells, "a"))
        plan.execute()
        fail()

    assert unused(caplog) == []


def test_copying_an_outcome_isnt_reading_it(repo: Git, caplog: pytest.LogCaptureFixture) -> None:
    cells: dict[str, int] = {}
    with Plan(repo) as plan:
        original = plan.add(Take(cells, "a"))
        repeat = plan.add(Repeat(cells, "a", after=[plan.add(Put(cells, Value("b"), Value(0)))]))
        plan.execute()
        assert repeat.get() == 0

    [message] = unused(caplog)
    assert repr(original) in message
