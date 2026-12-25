"""Generate the FLAC tone library described in manifest.json."""

from __future__ import annotations

import argparse
import secrets
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import numpy as np
import numpy.typing as npt

from labctl.analyze import Chirp, Manifest, Track, chirp_template
from labctl.config import tones_version

MANIFEST = Path(__file__).with_name("manifest.json")
RATE = 48000
VERSION_FILE = ".version"
AMPLITUDE = 10 ** (-12 / 20)
FADE_S = 0.005


def main() -> None:
    """Command line entry point: `python -m tones.generate --out <dir>`."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="library root directory")
    out = parser.parse_args().out
    if generate(out):
        print(f"generated {len(Manifest.load(MANIFEST).tracks)} tracks in {out}")
    else:
        print(f"{out} is up to date")


def generate(out: Path) -> bool:
    """Write every manifest track under out; return False when out already holds this version.

    The library appears at out complete or not at all, so several callers may generate one
    version side by side: the first to finish publishes it and the others keep that library.
    """

    def write(build: Path) -> None:
        manifest = Manifest.load(MANIFEST)
        for track in manifest.tracks:
            dest = build / track.path
            dest.parent.mkdir(parents=True, exist_ok=True)
            encode(synthesize_channels(track, manifest.chirp, track.rate_hz), track, dest)

    return publish(out, tones_version(MANIFEST.parents[1]), write)


def publish(out: Path, version: str, write: Callable[[Path], None]) -> bool:
    """Make `out` the library `version` that `write` writes into the directory it is given.

    Returns False when out already holds this version. The library appears at out complete or not
    at all; raises FileExistsError when out holds another library.
    """
    if _holds(out, version):
        return False
    # built aside and renamed, so a run never mounts a half-written library; under a random
    # name, since runs in other containers on the same volume can have the same pid
    build = out.with_name(f".{out.name}.build-{secrets.token_hex(3)}")
    build.mkdir(parents=True)
    try:
        write(build)
        (build / VERSION_FILE).write_text(version + "\n")
        try:
            build.rename(out)
        except OSError:
            # another run published this version first; a different library there is left alone
            if not _holds(out, version):
                msg = f"{out} holds another tone library; remove it first"
                raise FileExistsError(msg) from None
    finally:
        shutil.rmtree(build, ignore_errors=True)
    return True


def synthesize(track: Track, chirp: Chirp, rate: int = RATE) -> npt.NDArray[np.float64]:
    """Return the mono track signal: the tone with a chirp marker over its first and last 200 ms."""
    t = np.arange(round(track.duration_s * rate)) / rate
    signal = _fade(np.sin(2 * np.pi * track.freq_hz * t), rate)
    marker = _fade(chirp_template(chirp, rate), rate)
    signal[: len(marker)] += marker
    signal[-len(marker) :] += marker
    result: npt.NDArray[np.float64] = signal * AMPLITUDE
    return result


def synthesize_channels(track: Track, chirp: Chirp, rate: int = RATE) -> npt.NDArray[np.float64]:
    """Return the track as `encode` takes it: mono, or a surround track's frames by channel."""
    if track.channel_freqs_hz is None:
        return synthesize(track, chirp, rate)
    tones = [replace(track, freq_hz=freq) for freq in track.channel_freqs_hz.values()]
    return np.stack([synthesize(tone, chirp, rate) for tone in tones], axis=1)


def encode(signal: npt.NDArray[np.float64], track: Track, dest: Path) -> None:
    """Encode a signal as tagged FLAC through the ffmpeg CLI.

    A mono signal goes on both channels of a stereo file; frames by channel keep their channels,
    six of them as 5.1.
    """
    frames = np.repeat(signal[:, np.newaxis], 2, axis=1) if signal.ndim == 1 else signal
    pcm = np.round(frames * 32767).astype("<i2").tobytes()
    tags = {
        "title": track.title,
        "artist": track.artist,
        "album": track.album,
        "album_artist": track.artist,
        "track": str(track.track),
        "date": track.date,
    }
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    cmd += ["-f", "s16le", "-ar", str(track.rate_hz), "-ac", str(frames.shape[1])]
    cmd += ["-i", "pipe:0"]
    for key, value in tags.items():
        cmd += ["-metadata", f"{key}={value}"]
    cmd += ["-c:a", "flac", str(dest)]
    subprocess.run(cmd, input=pcm, check=True)


def _holds(out: Path, version: str) -> bool:
    """Whether out is a complete library of this version."""
    version_file = out / VERSION_FILE
    return version_file.is_file() and version_file.read_text().strip() == version


def _fade(x: npt.NDArray[np.float64], rate: int) -> npt.NDArray[np.float64]:
    """Apply raised-cosine fade in and out."""
    n = round(FADE_S * rate)
    ramp = 0.5 - 0.5 * np.cos(np.pi * np.arange(n) / n)
    x[:n] *= ramp
    x[-n:] *= ramp[::-1]
    return x


if __name__ == "__main__":
    main()
