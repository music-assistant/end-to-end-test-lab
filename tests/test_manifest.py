"""Tone manifest: every tone stays identifiable next to every other."""

import itertools
from pathlib import Path

from labctl.analyze import SOURCE_TONE_HZ, WINDOW, Manifest
from tones.generate import RATE

MANIFEST = Path(__file__).parents[1] / "tones" / "manifest.json"
MIN_SPACING_HZ = 70.0


def test_tones_are_spaced_and_bin_aligned() -> None:
    """Tone frequencies, the source's too, are at least 70 Hz apart and sit on a window bin."""
    freqs = [SOURCE_TONE_HZ]
    for track in Manifest.load(MANIFEST).tracks:
        freqs += (track.channel_freqs_hz or {"both": track.freq_hz}).values()
    close = [(a, b) for a, b in itertools.combinations(freqs, 2) if abs(a - b) < MIN_SPACING_HZ]
    assert not close, f"tones closer than {MIN_SPACING_HZ} Hz: {close}"
    off_bin = [freq for freq in freqs if (freq * WINDOW / RATE) % 1]
    assert not off_bin, f"tones off a {RATE / WINDOW} Hz bin: {off_bin}"


def test_surround_track_is_known_by_its_first_channel() -> None:
    """A surround track's own frequency is that of its first channel."""
    surround = [track for track in Manifest.load(MANIFEST).tracks if track.channel_freqs_hz]
    assert surround
    for track in surround:
        assert track.channel_freqs_hz is not None
        assert next(iter(track.channel_freqs_hz.values())) == track.freq_hz
