"""Tests for the capture writer, the pacer rate limit and its sound card recording."""

from __future__ import annotations

import json
import struct
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from labctl import pacer
from labctl.pacer import CaptureWriter, RateLimiter, pump, record


def test_capture_writer_follows_contract(tmp_path: Path) -> None:
    """Synthetic input produces the pcm, stamps and json the analyzer expects."""
    writer = CaptureWriter(
        "slim-1",
        tmp_path,
        48000,
        2,
        container_started_wall_ns=5,
        monotonic_ns=_counter(1000, 10),
        wall_ns=_counter(2000, 10),
    )
    meta = json.loads((tmp_path / "slim-1.json").read_text())
    assert meta == {
        "role": "slim-1",
        "sample_rate": 48000,
        "channels": 2,
        "bits": 16,
        "encoding": "s16le",
        "started_wall_ns": 2000,
        "started_monotonic_ns": 1000,
        "container_started_wall_ns": 5,
    }

    pump([b"\x01\x00" * 4, b"\x02\x00" * 2], writer, None)
    writer.close()

    assert (tmp_path / "slim-1.pcm").read_bytes() == b"\x01\x00" * 4 + b"\x02\x00" * 2
    assert (tmp_path / "slim-1.stamps").read_text() == "1010 2010 0 8\n1020 2020 8 4\n"
    meta = json.loads((tmp_path / "slim-1.json").read_text())
    assert meta["bytes_total"] == 12
    assert meta["ended_wall_ns"] == 2030


def test_rate_limit_sleeps_to_real_time(tmp_path: Path) -> None:
    """An unpaced burst is consumed at the byte rate, and a pause restarts the schedule."""
    now = [0]
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += int(seconds * 1e9)

    def clock() -> int:
        return now[0]

    limiter = RateLimiter(1000, monotonic_ns=clock, sleep=sleep)
    writer = CaptureWriter(
        "slim-1", tmp_path, 48000, 2, container_started_wall_ns=0, monotonic_ns=clock
    )
    pump([b"\x00" * 100] * 3, writer, limiter)
    assert sleeps == [0.1, 0.1]

    # the source stalls for a second, then bursts again
    now[0] += 1_000_000_000
    pump([b"\x00" * 100] * 2, writer, limiter)
    writer.close()
    assert sleeps == [0.1, 0.1, 0.1]


def test_record_stamps_a_chunk_at_its_first_frame(tmp_path: Path) -> None:
    """A recorded chunk is stamped its length before it was read, when its first frame came in."""
    writer = _writer(tmp_path, "mic-1", 1)
    # 960 bytes are 10 ms of 48 kHz mono
    command = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(bytes(960)); sys.exit(3)"]

    assert record(command, [(writer, None)], 48000, 1, wall_ns=lambda: 9_000_000_000) == 3
    writer.close()

    assert (tmp_path / "mic-1.pcm").read_bytes() == bytes(960)
    assert (tmp_path / "mic-1.stamps").read_text() == "1990000000 8990000000 0 960\n"


def test_record_splits_channels(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each capture gets its channel of every frame, also of frames that reads split."""
    # four frames of three channels, sample 10 * frame + channel
    frames = struct.pack(
        "<12h", *(10 * frame + channel for frame in range(4) for channel in (1, 2, 3))
    )
    reads = [frames[:7], frames[7:17], frames[17:]]
    monkeypatch.setattr(pacer, "_read_fd", lambda fd, size: iter(reads))
    outputs = [
        (_writer(tmp_path, "all", 3), None),
        (_writer(tmp_path, "line-2", 1), 2),
        (_writer(tmp_path, "line-3", 1), 3),
    ]
    assert record([sys.executable, "-c", ""], outputs, 1000, 3, wall_ns=lambda: 9_000_000_000) == 0
    for writer, _ in outputs:
        writer.close()

    assert (tmp_path / "all.pcm").read_bytes() == frames
    assert struct.unpack("<4h", (tmp_path / "line-2.pcm").read_bytes()) == (2, 12, 22, 32)
    assert struct.unpack("<4h", (tmp_path / "line-3.pcm").read_bytes()) == (3, 13, 23, 33)
    # whole frames only, each write stamped at its first frame: what was read, at 6000 bytes/s
    stamps = [line.split() for line in (tmp_path / "line-2.stamps").read_text().splitlines()]
    assert [(int(wall), int(size)) for _, wall, _, size in stamps] == [
        (9_000_000_000 - n * 1_000_000_000 // 6000, size) for n, size in ((7, 2), (11, 2), (12, 4))
    ]


def test_recording_ends_with_arecord(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When arecord exits on its own, the pacer finalizes its captures and exits with an error."""
    script = "import sys; sys.stdout.buffer.write(bytes(8)); sys.exit(1)"
    monkeypatch.setattr(pacer, "arecord", lambda *args: [sys.executable, "-c", script])
    monkeypatch.setattr(pacer, "_container_started_wall_ns", lambda: 0)
    monkeypatch.setattr(pacer.signal, "signal", lambda *args: None)
    args = ["--dir", str(tmp_path), "--channels", "2", "--alsa", "hw:1"]

    with pytest.raises(SystemExit, match="arecord exited with 1"):
        pacer.main([*args, "--capture", "tv-1", "--capture", "mic-1=2"])

    for name, channels, size in (("tv-1", 2, 8), ("mic-1", 1, 4)):
        meta = json.loads((tmp_path / f"{name}.json").read_text())
        assert (meta["channels"], meta["bytes_total"]) == (channels, size)
        assert "ended_wall_ns" in meta


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--capture", "mic-1"],
        ["--alsa", "hw:1"],
        ["--alsa", "hw:1", "--role", "mic-1", "--capture", "mic-1"],
        ["--alsa", "hw:1", "--capture", "mic-1=0"],
        ["--alsa", "hw:1", "--capture", "mic-1=3"],
        ["--alsa", "hw:1", "--capture", "mic-1=x"],
    ],
)
def test_refused_arguments(tmp_path: Path, args: list[str]) -> None:
    """A sound card needs captures in its channels, any other source one role."""
    with pytest.raises(SystemExit, match="2"):
        pacer.main(["--dir", str(tmp_path), "--channels", "2", *args])
    assert not list(tmp_path.iterdir())


def _writer(captures_dir: Path, name: str, channels: int) -> CaptureWriter:
    """Return a capture writer on fake clocks."""
    return CaptureWriter(
        name,
        captures_dir,
        48000,
        channels,
        container_started_wall_ns=0,
        monotonic_ns=lambda: 2_000_000_000,
        wall_ns=lambda: 9_000_000_000,
    )


def _counter(start: int, step: int) -> Callable[[], int]:
    """Return a fake clock that advances by step on every call."""
    value = [start - step]

    def tick() -> int:
        value[0] += step
        return value[0]

    return tick
