"""Tone library generator: one complete library per version, published in one step."""

import subprocess
from pathlib import Path

import numpy as np
import numpy.typing as npt
import pytest

from labctl.analyze import Manifest, Track
from labctl.config import tones_version
from tones import generate as tones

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
