"""What the multi-channel check makes of the levels it measured per speaker output."""

from dataclasses import replace

import numpy as np
import numpy.typing as npt
import pytest

from labctl.analyze import Capture, Manifest
from scenarios.checks.multi_channel import (
    as_loud,
    describe_levels,
    misplaced,
    off_silence,
    off_tone,
    tone_levels,
)
from tones.generate import MANIFEST as MANIFEST_FILE
from tones.generate import RATE, synthesize

MANIFEST = Manifest.load(MANIFEST_FILE)
EXPECTED = {"sendspin-2 left": "front_center", "sendspin-2 right": "lfe"}


@pytest.mark.parametrize(
    ("left", "right", "wrong"),
    [
        ((-12.0, -140.0), (-90.0, -8.4), []),
        # swapped
        ((-140.0, -8.0), (-12.0, -140.0), ["sendspin-2 left", "sendspin-2 right"]),
        # the right output also plays the center, or nothing at all
        ((-12.0, -140.0), (-40.0, -8.0), ["sendspin-2 right"]),
        ((-12.0, -140.0), (-200.0, -200.0), ["sendspin-2 right"]),
        # a channel at the wrong level
        ((-18.0, -140.0), (-90.0, -8.0), ["sendspin-2 left"]),
        # the LFE without the gain of a subwoofer
        ((-12.0, -140.0), (-90.0, -12.0), ["sendspin-2 right"]),
    ],
)
def test_misplaced(left: tuple[float, float], right: tuple[float, float], wrong: list[str]) -> None:
    """An output is wrong without its own tone at its level, and with another channel's tone."""
    levels = {
        name: {"front_center": [heard[0]] * 3, "lfe": [heard[1]] * 3}
        for name, heard in (("sendspin-2 left", left), ("sendspin-2 right", right))
    }
    assert [line.split(" should")[0] for line in misplaced(levels, EXPECTED)] == wrong


@pytest.mark.parametrize(
    ("front_center", "lfe", "heard"),
    [
        ([-12.0] * 5, [-140.0, -130.0, -140.0, -120.0, -140.0], None),
        # the own tone drops out, or another channel leaks in, for two of five windows
        (
            [-12.0, -12.0, -200.0, -200.0, -12.0],
            [-140.0] * 5,
            "front_center -12.0 (-200.0 to -12.0), lfe -140.0",
        ),
        (
            [-12.0] * 5,
            [-140.0, -8.0, -8.0, -140.0, -140.0],
            "front_center -12.0, lfe -140.0 (-140.0 to -8.0)",
        ),
    ],
)
def test_misplaced_for_part_of_the_span(
    front_center: list[float], lfe: list[float], heard: str | None
) -> None:
    """A fault in fewer than half the windows, which leaves the medians right, is one."""
    output = "sendspin-2 left"
    levels = {output: {"front_center": front_center, "lfe": lfe}}
    wrong = [] if heard is None else [f"{output} should play only front_center at -12.0: {heard}"]
    assert misplaced(levels, {output: "front_center"}) == wrong


def test_tone_levels_of_a_part_played_tone() -> None:
    """Every window of the span has a level, and a capture that ends in the span has none."""
    signal = _tone("a1t1")
    signal[2 * RATE : 3 * RATE] = 0.0
    levels = tone_levels(_capture(signal), MANIFEST.tracks[0].freq_hz, 0.5, 3.5)
    assert len(levels) == 36
    assert (np.median(levels), min(levels)) == pytest.approx((-12.0, -200.0), abs=0.1)
    with pytest.raises(AssertionError, match="sendspin-1 is captured for 1.5 s only"):
        tone_levels(_capture(signal[: 2 * RATE]), MANIFEST.tracks[0].freq_hz, 0.5, 3.5)


@pytest.mark.parametrize(
    ("sound_s", "captured_s", "heard"),
    [
        (0.0, 5.0, None),
        # less than half of the span, so its median is silent
        (1.0, 5.0, "sound in 13 of 35 windows, up to -12.0 dBFS"),
        (0.0, 2.0, "a capture of 1.5 s only"),
    ],
)
def test_off_silence(sound_s: float, captured_s: float, heard: str | None) -> None:
    """Only a span that is silent and captured from start to end passes."""
    signal = np.zeros(round(captured_s * RATE))
    sound = slice(RATE, RATE + round(sound_s * RATE))
    signal[sound] = _tone("a1t1")[sound]
    assert off_silence(_capture(signal), 0.5, 3.5) == heard


@pytest.mark.parametrize(
    ("then", "heard"),
    [
        (("a1t1", 1.0), None),
        (("a1t1", 0.0), "a1t1 0.0-1.5, silence 1.5-3.0 of 3.0 s"),
        (("a1t2", 1.0), "a1t2 1.5-3.0 of 3.0 s"),
        # the right tone, quieter from halfway
        (("a1t1", 0.5), "a1t1 0.0-3.0 of 3.0 s, a1t1 at -18.0 to -12.0 dBFS"),
        # the capture stops halfway
        (None, "a1t1 0.0-1.5 of 3.0 s"),
    ],
)
def test_off_tone(then: tuple[str, float] | None, heard: str | None) -> None:
    """Only a span that holds the tone at its level from start to end passes."""
    signal = _tone("a1t1")[: 2 * RATE]
    if then is not None:
        tone_id, gain = then
        signal = np.concatenate([signal, gain * _tone(tone_id)[2 * RATE :]])
    found = off_tone(_capture(signal), "a1t1", 0.5, 3.5)
    assert found is None if heard is None else found is not None and heard in found, found


@pytest.mark.parametrize(
    ("on_set", "on_stereo", "expected"),
    [
        ([-19.7] * 3, [-19.66] * 3, True),
        # not turned down: a 5.1 set, and a 4.0 set, whose own mix takes a part of it
        ([-12.0] * 3, [-19.66] * 3, False),
        ([-16.65] * 3, [-19.66] * 3, False),
        # turned down too far
        ([-27.32] * 3, [-19.66] * 3, False),
        # equally silent, all the time or for one window
        ([-200.0] * 3, [-200.0] * 3, False),
        ([-19.66, -200.0, -19.66], [-19.66] * 3, False),
    ],
)
def test_as_loud(on_set: list[float], on_stereo: list[float], expected: bool) -> None:
    """A tone is as loud on both players only when it is heard on both, at one level."""
    assert as_loud(on_set, on_stereo) is expected


def test_describe_levels() -> None:
    """The levels of both players and how much louder the set is."""
    assert describe_levels([-12.0, -12.0, -12.1], [-19.66] * 3) == (
        "set -12.00 (-12.10 to -12.00), stereo -19.66 (-19.66 to -19.66), difference +7.66"
    )


def _capture(signal: npt.NDArray[np.float64]) -> Capture:
    """Return a signal as the capture of a speaker's output, from time 0."""
    return Capture("sendspin-1", RATE, 0.0, signal.astype(np.float32), MANIFEST)


def _tone(tone_id: str) -> npt.NDArray[np.float64]:
    """Return the first 5 s of a tone track."""
    track = next(track for track in MANIFEST.tracks if track.id == tone_id)
    return synthesize(replace(track, duration_s=5.0), MANIFEST.chirp)
