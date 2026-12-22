"""Watchers that record, from a click on, what the page or the server shows and since when.

A step after the click judges the time a watcher recorded against its deadline after the click, so
a step that only comes after a slow one still judges when things happened, not when it looked:

- seen by the deadline: it passes;
- not seen yet and time left: it waits, only for the time left;
- seen after the deadline, or not by then: it fails, with the time seen or with what was seen.

A watcher samples on the monotonic clock and records the time each sample came back, so a time it
records is late by at most a sample interval and a round trip, never early. Nothing here hands
Playwright or `until` a timeout, so none can be zero or less.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum

import pytest

# how often a watcher samples, and how often a step looks at what its watcher recorded
SAMPLE_S = 0.1
CHECK_S = 0.05


@dataclass
class Timeline[T]:
    """The values a watcher saw, each with the monotonic time it first saw it: one per stretch."""

    stretches: list[tuple[float, T]] = field(default_factory=list)

    def saw(self, at: float, value: T) -> None:
        """Record the value seen at `at`; a stretch begins only where the value changes."""
        if not self.stretches or self.stretches[-1][1] != value:
            self.stretches.append((at, value))

    def first(self, matches: Callable[[T], bool]) -> float | None:
        """Return when a matching value was first seen, None if never."""
        return next((at for at, value in self.stretches if matches(value)), None)

    def since(self, matches: Callable[[T], bool]) -> float | None:
        """Return when the current stretch began if its value matches, None otherwise."""
        if not self.stretches or not matches(self.stretches[-1][1]):
            return None
        return self.stretches[-1][0]

    def describe(self, origin: float) -> str:
        """Return the stretches as `<value> from <s> s`, in seconds after `origin`."""
        stretches = [f"{value} from {at - origin:+.2f} s" for at, value in self.stretches]
        return ", ".join(stretches) or "nothing"


class Watcher[T]:
    """Sample a value into a timeline every `every_s`, from `start` until `stop`."""

    def __init__(self, sample: Callable[[], Awaitable[T]], every_s: float = SAMPLE_S) -> None:
        """Watch what `sample` returns; it is not sampled before `start`."""
        self.timeline: Timeline[T] = Timeline()
        self.error: str | None = None
        self._sample = sample
        self._every_s = every_s
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Take the first sample, then go on sampling in the background."""
        await self._take()
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """Stop sampling, also when it never started; the timeline stays."""
        if self._task is None:
            return
        self._task.cancel()
        # waits for the task to end without raising its cancellation, and is cancellable itself
        await asyncio.wait([self._task])
        self._task = None

    def describe(self, origin: float) -> str:
        """Return what the watcher saw, in seconds after `origin`, and its last failed sample."""
        seen = self.timeline.describe(origin)
        return f"{seen} (a sample failed: {self.error})" if self.error else seen

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self._every_s)
            await self._take()

    async def _take(self) -> None:
        try:
            value = await self._sample()
        except Exception as error:  # noqa: BLE001 - the step that judges the timeline reports it
            self.error = f"{type(error).__name__}: {error}"
            return
        # when the sample came back: the value held by then at the latest
        self.timeline.saw(time.monotonic(), value)


class Verdict(Enum):
    """What a time seen after a click says about a deadline after the click."""

    IN_TIME = "in time"
    WAIT = "wait"
    LATE = "late"
    MISSED = "missed"


def judge(took_s: float | None, limit_s: float, elapsed_s: float) -> Verdict:
    """Judge a time seen `took_s` after the click, None while unseen, `elapsed_s` after it."""
    if took_s is not None:
        return Verdict.IN_TIME if took_s <= limit_s else Verdict.LATE
    return Verdict.WAIT if elapsed_s < limit_s else Verdict.MISSED


def failure(what: str, took_s: float | None, limit_s: float) -> str:
    """Return the message of a deadline missed: when `what` was seen, or that it was not by then."""
    if took_s is None:
        return f"{what}: not within {limit_s:g} s of the click"
    return f"{what}: {took_s:.2f} s after the click, later than {limit_s:g} s"


async def within(
    seen: Callable[[], float | None],
    clicked: float,
    limit_s: float,
    what: str,
    observed: Callable[[], str],
) -> float:
    """Wait at most until `limit_s` after the click for `seen`; return its seconds after the click.

    `seen` returns the monotonic time a watcher recorded, None while it has none. A time after the
    deadline fails the test with that time, and so does none by the deadline, with `observed`.
    """
    while True:
        elapsed_s = time.monotonic() - clicked
        at = seen()
        took_s = None if at is None else at - clicked
        verdict = judge(took_s, limit_s, elapsed_s)
        if verdict is Verdict.WAIT:
            # time is left, so the sleep is longer than zero
            await asyncio.sleep(min(CHECK_S, limit_s - elapsed_s))
        elif verdict is Verdict.IN_TIME and took_s is not None:
            return took_s
        else:
            pytest.fail(f"{failure(what, took_s, limit_s)}; {observed()}")
