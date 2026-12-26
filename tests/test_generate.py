"""Tone library generator: one complete library per version, published in one step."""

import struct
import subprocess
from pathlib import Path

import numpy as np
import numpy.typing as npt
import pytest
from mutagen.flac import FLAC

from labctl.analyze import Manifest, Track
from labctl.config import media_version, tones_version
from labctl.media_library import MediaLibrary
from tones import generate as tones
from tones import media

MANIFEST = Manifest.load(tones.MANIFEST)


@pytest.fixture
def encoded(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Write each track as a small file instead of FLAC; return the signal lengths by tone id."""
    lengths: dict[str, int] = {}

    def encode(signal: npt.NDArray[np.float64], track: Track, dest: Path) -> None:
        lengths[track.id] = len(signal)
        dest.write_text(track.id)

    monkeypatch.setattr(tones, "encode", encode)
    return lengths


def test_library_holds_every_track_and_its_version(tmp_path: Path, encoded: dict[str, int]) -> None:
    """Every manifest track is written at its own sample rate, under the version it belongs to."""
    out = tmp_path / "library"
    assert tones.generate(out)
    written = sorted(path.relative_to(out).as_posix() for path in out.rglob("*.flac"))
    assert written == sorted(track.path for track in MANIFEST.tracks)
    assert encoded == {
        track.id: round(track.duration_s * track.rate_hz) for track in MANIFEST.tracks
    }
    assert (out / tones.VERSION_FILE).read_text() == f"{tones_version()}\n"
    assert [path.name for path in tmp_path.iterdir()] == [out.name]


def test_surround_track_has_a_tone_per_channel() -> None:
    """Every channel of a surround track holds its own tone; other tracks are mono signals."""
    surround = next(track for track in MANIFEST.tracks if track.channel_freqs_hz)
    assert surround.channel_freqs_hz is not None
    signal = tones.synthesize_channels(surround, MANIFEST.chirp)
    # the last second before the closing marker, so a bin is 1 Hz wide
    spectrum = np.abs(np.fft.rfft(signal[-2 * tones.RATE : -tones.RATE], axis=0))
    assert spectrum.argmax(axis=0) == pytest.approx([*surround.channel_freqs_hz.values()], abs=1.0)
    assert tones.synthesize_channels(MANIFEST.tracks[0], MANIFEST.chirp).ndim == 1


def test_published_version_is_kept(tmp_path: Path, encoded: dict[str, int]) -> None:
    """A library that already holds this version is not generated again."""
    out = tmp_path / "library"
    tones.generate(out)
    encoded.clear()
    assert not tones.generate(out)
    assert not encoded


def test_first_published_library_stays(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller that finishes second keeps the library published first and drops its build."""
    out = tmp_path / "library"
    builds: list[str] = []

    def encode(signal: npt.NDArray[np.float64], track: Track, dest: Path) -> None:
        build = dest.relative_to(tmp_path).parts[0]
        if not builds:
            builds.append(build)
            # another caller generates the same version from start to finish meanwhile
            assert tones.generate(out)
        dest.write_text(build)

    monkeypatch.setattr(tones, "encode", encode)
    assert tones.generate(out)
    published = {path.read_text() for path in out.rglob("*.flac")}
    assert len(published) == 1
    assert builds[0] not in published
    assert [path.name for path in tmp_path.iterdir()] == [out.name]


def test_failed_build_leaves_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An encode that fails leaves neither a library nor its build behind."""

    def encode(signal: npt.NDArray[np.float64], track: Track, dest: Path) -> None:
        raise subprocess.CalledProcessError(1, ["ffmpeg"])

    monkeypatch.setattr(tones, "encode", encode)
    with pytest.raises(subprocess.CalledProcessError):
        tones.generate(tmp_path / "library")
    assert not list(tmp_path.iterdir())


def test_other_library_is_left_alone(tmp_path: Path, encoded: dict[str, int]) -> None:
    """A directory with another version is neither replaced nor changed."""
    out = tmp_path / "library"
    out.mkdir()
    (out / tones.VERSION_FILE).write_text("other\n")
    with pytest.raises(FileExistsError, match="another tone library"):
        tones.generate(out)
    assert [path.name for path in out.iterdir()] == [tones.VERSION_FILE]
    assert [path.name for path in tmp_path.iterdir()] == [out.name]


def test_media_library_carries_its_tags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every media track is written once, tagged with its disc and its own MusicBrainz ids."""

    def encode(signal: npt.NDArray[np.float64], track: Track, dest: Path) -> None:
        # the smallest FLAC mutagen opens: only a stream info block
        info = struct.pack(">HH", 4096, 4096) + bytes(6)
        info += ((48000 << 44) | (1 << 41) | (15 << 36) | len(signal)).to_bytes(8) + bytes(16)
        dest.write_bytes(b"fLaC" + b"\x80" + len(info).to_bytes(3) + info)

    monkeypatch.setattr(media, "encode", encode)
    out = tmp_path / "media"
    assert media.generate(out)
    assert not media.generate(out)
    library = MediaLibrary.load(media.MEDIA)
    paths = [f"music/{album.path(track)}" for album in library.albums for track in album.tracks]
    # apart, so a server's music library does not get the audiobook
    paths += [f"audiobooks/{library.audiobook.path(track)}" for track in library.audiobook.tracks]
    assert len(set(paths)) == len(library.tracks) + 3
    assert {p.relative_to(out).as_posix() for p in out.rglob("*.flac")} == set(paths)
    assert (out / tones.VERSION_FILE).read_text() == f"{media_version()}\n"

    goldberg, netbloc, plain = library.albums
    tags = FLAC(out / "music" / goldberg.path(goldberg.tracks[16]))
    assert (tags["discnumber"], tags["tracknumber"], tags["disctotal"]) == (["2"], ["1"], ["2"])
    assert tags["musicbrainz_trackid"] == [goldberg.tracks[16].recording_id]
    assert tags["musicbrainz_releasetrackid"] == [goldberg.tracks[16].track_id]
    # a track credited to two artists keeps both ids
    assert len(FLAC(out / "music" / netbloc.path(netbloc.tracks[1]))["musicbrainz_artistid"]) == 2
    without_ids = FLAC(out / "music" / plain.path(plain.tracks[0]))
    assert not [key for key in without_ids if key.startswith("musicbrainz")]


def test_media_library_can_tell_its_ids_apart() -> None:
    """No recording id is also a release track id, so a check sees which of the two it got."""
    library = MediaLibrary.load(media.MEDIA)
    recordings = {track.recording_id for track in library.tracks if track.recording_id}
    releases = {track.track_id for track in library.tracks if track.track_id}
    assert len(recordings) == len(releases) == 44
    assert not recordings & releases
    assert {track.tone for track in library.tracks} <= {tone.id for tone in MANIFEST.tracks}
