"""When the bench checks hear a tone: HEARD_ROW windows in a row stand HEARD_DB out."""

from labctl.analyze import WINDOW, Narrowband
from scenarios.checks.bench import HEARD_ROW, first_heard, held, last_heard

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
