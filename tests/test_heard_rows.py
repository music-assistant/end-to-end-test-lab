"""When the bench checks hear a tone: HEARD_ROW windows in a row stand HEARD_DB out."""

import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest

from labctl.analyze import WINDOW, Narrowband
from scenarios.checks.bench import (
    HEARD_ROW,
    START_TIMEOUT_S,
    _until_heard,
    first_heard,
    held,
    last_heard,
)

if TYPE_CHECKING:
    from scenarios.checks.context import CheckContext

STEP_S = WINDOW / 48000
FLOOR = -110.0


def _windows(prominences: list[float]) -> list[Narrowband]:
    return [Narrowband(i * STEP_S, FLOOR + p, FLOOR) for i, p in enumerate(prominences)]


def test_held_is_the_least_of_each_row() -> None:
    """Each window gets the least prominence of itself and the HEARD_ROW - 1 after it."""
    levels = held(_windows([30.0, 30.0, 18.0] + [30.0] * HEARD_ROW))
    assert levels[:3] == [18.0, 18.0, 18.0]
    assert levels[3:] == [30.0] * (len(levels) - 3)
    assert len(levels) == 3 + 1


def test_too_few_windows_hold_nothing() -> None:
    """Fewer than HEARD_ROW windows make no row."""
    assert held(_windows([30.0] * (HEARD_ROW - 1))) == []


def test_a_sound_of_the_room_is_not_heard() -> None:
    """A clink 20 dB out for 3 windows, as 5 s after the stop in run 20261218-063224-e283."""
    windows = _windows([3.0] * 10 + [20.0] * 3 + [3.0] * 10)
    assert first_heard(windows) is None
    assert last_heard(windows) is None


def test_a_tone_is_heard_from_its_first_to_its_last_window() -> None:
    """A tone is heard from the first window of its row to the last."""
    windows = _windows([3.0] * 4 + [30.0] * 20 + [3.0] * 10)
    assert first_heard(windows) == windows[4].t0
    assert last_heard(windows) == windows[23].t0


def test_a_sound_before_the_tone_or_after_its_stop_is_not_heard() -> None:
    """The Nest Hub in run 20261218-090830-fbae: 2 windows out, then its tone 1.9 s later."""
    windows = _windows(
        [3.0] * 4 + [20.0] * 2 + [3.0] * 22 + [25.0] * 15 + [3.0] * 20 + [20.0] * 3 + [3.0] * 17
    )
    assert first_heard(windows) == windows[28].t0
    assert last_heard(windows) == windows[42].t0


def test_a_dip_splits_the_rows_without_losing_the_tone() -> None:
    """A ragged start, as the Music Frame's: the first row long enough is where it is heard."""
    windows = _windows([3.0] * 2 + [20.0] * 5 + [12.0] + [24.0] * 9 + [3.0] * 5)
    assert first_heard(windows) == windows[8].t0
    assert last_heard(windows) == windows[16].t0


class _Recording:
    """A recording written up to now whose windows stand `prominences` out, from `since` on."""

    rate = 48000
    ended = None

    def __init__(self, since: float, prominences: list[float]) -> None:
        self.windows = [
            Narrowband(since + i * STEP_S, FLOOR + p, FLOOR) for i, p in enumerate(prominences)
        ]
        self.written = time.time()

    def narrowband(self, freq_hz: float) -> list[Narrowband]:
        return self.windows


def _ctx(recording: _Recording) -> CheckContext:
    return cast("CheckContext", SimpleNamespace(capture=lambda role, since: recording))


async def test_a_row_that_starts_by_the_deadline_may_end_after_it() -> None:
    """A tone first in the window that starts at the deadline is heard."""
    quiet = round(START_TIMEOUT_S / STEP_S)
    prominences = [3.0] * quiet + [30.0] * (HEARD_ROW + 2)
    since = time.time() - len(prominences) * STEP_S
    recording = _Recording(since, prominences)
    heard = await _until_heard(_ctx(recording), "mic-1", 1324.2, since)
    assert heard == recording.windows[quiet].t0
    assert heard <= since + START_TIMEOUT_S


async def test_a_row_after_the_deadline_or_a_sound_is_not_heard() -> None:
    """Too late or too short: the message gives the loudest row that started by the deadline."""
    quiet = round(START_TIMEOUT_S / STEP_S) + 2
    prominences = [3.0] * 50 + [20.0] * 3 + [3.0] * (quiet - 53) + [30.0] * (HEARD_ROW + 2)
    since = time.time() - len(prominences) * STEP_S
    with pytest.raises(AssertionError, match="at most 3.0 dB above the noise"):
        await _until_heard(_ctx(_Recording(since, prominences)), "mic-1", 1324.2, since)
