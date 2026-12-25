"""What the multi-channel check makes of the levels it measured per speaker output."""

from dataclasses import replace

import numpy as np
import numpy.typing as npt
import pytest

from labctl.analyze import Capture, Manifest
from scenarios.checks.multi_channel import misplaced, off_tone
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
        name: dict(zip(("front_center", "lfe"), heard, strict=True))
        for name, heard in (("sendspin-2 left", left), ("sendspin-2 right", right))
    }
    assert [line.split(" should")[0] for line in misplaced(levels, EXPECTED)] == wrong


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
    capture = Capture("sendspin-1", RATE, 0.0, signal.astype(np.float32), MANIFEST)
    found = off_tone(capture, "a1t1", 0.5, 3.5)
    assert found is None if heard is None else found is not None and heard in found, found


def _tone(tone_id: str) -> npt.NDArray[np.float64]:
    """Return the first 5 s of a tone track."""
    track = next(track for track in MANIFEST.tracks if track.id == tone_id)
    return synthesize(replace(track, duration_s=5.0), MANIFEST.chirp)
