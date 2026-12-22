"""The watchers of the frontend flows and the deadlines after the click judged on what they saw."""

import asyncio
import time

import pytest

from scenarios.frontend import watch
from scenarios.frontend.watch import Timeline, Verdict, Watcher

LIMIT_S = 10.0


def test_timeline_keeps_a_stretch_per_change() -> None:
    """A value seen again extends its stretch; only a change begins a new one."""
    timeline: Timeline[str] = Timeline()
    for at, value in [(1.0, "a"), (1.1, "a"), (1.2, "b"), (1.3, "b"), (1.4, "a")]:
        timeline.saw(at, value)
    assert timeline.stretches == [(1.0, "a"), (1.2, "b"), (1.4, "a")]
    assert timeline.first(lambda value: value == "b") == 1.2
    assert timeline.first(lambda value: value == "c") is None
    # the current stretch, not the first one with the value
    assert timeline.since(lambda value: value == "a") == 1.4
    assert timeline.since(lambda value: value == "b") is None
    assert timeline.describe(1.2) == "a from -0.20 s, b from +0.00 s, a from +0.20 s"


def test_empty_timeline() -> None:
    """A timeline that saw nothing has no first, no current stretch and says so."""
    timeline: Timeline[str] = Timeline()
    assert timeline.first(lambda value: True) is None
    assert timeline.since(lambda value: True) is None
    assert timeline.describe(0.0) == "nothing"


@pytest.mark.parametrize(
    ("took_s", "elapsed_s", "verdict"),
    [
        (3.0, 4.0, Verdict.IN_TIME),
        # seen in time, judged only after a slow step: still in time
        (3.0, 12.0, Verdict.IN_TIME),
        (LIMIT_S, 12.0, Verdict.IN_TIME),
        # seen after the deadline, judged right away or later: late
        (10.5, 10.6, Verdict.LATE),
        (12.0, 15.0, Verdict.LATE),
        (None, 4.0, Verdict.WAIT),
        (None, LIMIT_S, Verdict.MISSED),
        (None, 15.0, Verdict.MISSED),
    ],
)
def test_judge(took_s: float | None, elapsed_s: float, verdict: Verdict) -> None:
    """A time is judged against the deadline after the click, not against when the step looks."""
    assert watch.judge(took_s, LIMIT_S, elapsed_s) is verdict


def test_failure_messages() -> None:
    """A late time is given; a missed deadline says so."""
    assert watch.failure("x out", 12.345, LIMIT_S) == (
        "x out: 12.35 s after the click, later than 10 s"
    )
    assert watch.failure("x out", None, LIMIT_S) == "x out: not within 10 s of the click"


async def test_within_passes_a_time_seen_in_time_after_the_deadline() -> None:
    """Judged 12 s after the click, a time seen 3 s after it passes, without a wait."""
    clicked = time.monotonic() - 12.0
    started = time.monotonic()
    took = await watch.within(lambda: clicked + 3.0, clicked, LIMIT_S, "x", lambda: "seen")
    assert took == pytest.approx(3.0)
    assert time.monotonic() - started < 0.05


async def test_within_fails_a_late_time_with_it() -> None:
    """A time seen 11 s after the click fails, with that time."""
    clicked = time.monotonic() - 12.0
    with pytest.raises(pytest.fail.Exception, match=r"x: 11\.00 s after the click, later than 10"):
        await watch.within(lambda: clicked + 11.0, clicked, LIMIT_S, "x", lambda: "seen")


async def test_within_fails_nothing_seen_by_the_deadline_with_what_was() -> None:
    """Nothing seen once the deadline passed fails at once, with what was seen."""
    clicked = time.monotonic() - 12.0
    message = r"x: not within 10 s of the click; the bar showed a"
    with pytest.raises(pytest.fail.Exception, match=message):
        await watch.within(lambda: None, clicked, LIMIT_S, "x", lambda: "the bar showed a")


async def test_within_waits_only_the_time_left(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a time, it waits for the time left in sleeps of more than zero, then fails."""
    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def sleep(delay: float) -> None:
        sleeps.append(delay)
        await real_sleep(delay)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    clicked = time.monotonic()
    with pytest.raises(pytest.fail.Exception, match="not within 0.2 s"):
        await watch.within(lambda: None, clicked, 0.2, "x", lambda: "nothing")
    assert 0.2 <= time.monotonic() - clicked < 0.5
    assert sleeps and all(0 < delay <= watch.CHECK_S for delay in sleeps)


async def test_within_returns_once_seen() -> None:
    """A time recorded while it waits passes, as the seconds from the click to it."""
    clicked = time.monotonic()
    seen: list[float] = []
    asyncio.get_running_loop().call_later(0.1, lambda: seen.append(time.monotonic()))
    took = await watch.within(lambda: seen[0] if seen else None, clicked, 1.0, "x", lambda: "")
    assert 0.1 <= took < 0.3


async def test_watcher_records_changes_until_stopped() -> None:
    """The first sample is in before `start` returns; changes follow until `stop`."""
    values = iter(["leader", "leader", "member", "member"])
    last = "member"

    async def sample() -> str:
        return next(values, last)

    watcher: Watcher[str] = Watcher(sample, every_s=0.01)
    before = time.monotonic()
    await watcher.start()
    assert [value for _, value in watcher.timeline.stretches] == ["leader"]
    await asyncio.sleep(0.1)
    await watcher.stop()
    assert [value for _, value in watcher.timeline.stretches] == ["leader", "member"]
    leader_at, member_at = (at for at, _ in watcher.timeline.stretches)
    assert before <= leader_at < member_at
    # stopped: no more samples, and stopping again is fine
    last = "other"
    await asyncio.sleep(0.05)
    await watcher.stop()
    assert watcher.timeline.stretches[-1][1] == "member"


async def test_watcher_never_started_stops() -> None:
    """Stopping a watcher that never started does nothing, as a `finally` may."""

    async def sample() -> str:
        return "x"

    watcher: Watcher[str] = Watcher(sample)
    await watcher.stop()
    assert watcher.timeline.stretches == []


async def test_watcher_keeps_going_past_a_failed_sample() -> None:
    """A sample that fails is left out and reported; the next ones are recorded."""
    calls = 0

    async def sample() -> str:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("context destroyed")
        return "leader" if calls == 1 else "member"

    watcher: Watcher[str] = Watcher(sample, every_s=0.01)
    await watcher.start()
    await asyncio.sleep(0.05)
    await watcher.stop()
    assert [value for _, value in watcher.timeline.stretches] == ["leader", "member"]
    assert watcher.error == "RuntimeError: context destroyed"
    assert watcher.describe(watcher.timeline.stretches[0][0]).endswith(
        "(a sample failed: RuntimeError: context destroyed)"
    )
