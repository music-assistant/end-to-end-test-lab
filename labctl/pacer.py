"""Capture writer and pacer: records the PCM a player or a sound card produces, with timestamps."""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from types import FrameType
from typing import Any

READ_BYTES = 4096
# a pipe's capacity, so one read takes all that arecord handed over
PIPE_BYTES = 65536
SAMPLE_BYTES = 2
# Falling this far behind the byte schedule means the source paused (underrun), so the
# schedule restarts from now instead of letting a burst catch up.
UNDERRUN_NS = 100_000_000
# arecord hands over what it captured in periods of this many microseconds
ALSA_PERIOD_US = 10_000


class CaptureWriter:
    """Writes `<role>.pcm`, `<role>.stamps` and `<role>.json` for one player role."""

    def __init__(
        self,
        role: str,
        captures_dir: Path,
        sample_rate: int,
        channels: int,
        *,
        container_started_wall_ns: int | None = None,
        monotonic_ns: Callable[[], int] = time.monotonic_ns,
        wall_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        """Open the role's capture files and write the initial json."""
        self._monotonic_ns = monotonic_ns
        self._wall_ns = wall_ns
        self._offset = 0
        captures_dir.mkdir(parents=True, exist_ok=True)
        self._json_path = captures_dir / f"{role}.json"
        self._pcm = (captures_dir / f"{role}.pcm").open("wb")
        self._stamps = (captures_dir / f"{role}.stamps").open("w", encoding="ascii")
        self._meta: dict[str, Any] = {
            "role": role,
            "sample_rate": sample_rate,
            "channels": channels,
            "bits": 16,
            "encoding": "s16le",
            "started_wall_ns": wall_ns(),
            "started_monotonic_ns": monotonic_ns(),
            "container_started_wall_ns": (
                container_started_wall_ns
                if container_started_wall_ns is not None
                else _container_started_wall_ns()
            ),
        }
        self._write_json()

    @property
    def bytes_total(self) -> int:
        """Bytes written so far."""
        return self._offset

    def write(self, data: bytes, wall_ns: int | None = None, late_ns: int | None = None) -> None:
        """Append data to the capture, stamped at wall_ns (wall-clock ns), or now when omitted.

        With late_ns the stamp line gets a fifth field: how many ns after wall_ns the data arrived.
        """
        monotonic_ns = self._monotonic_ns()
        now_wall_ns = self._wall_ns()
        if wall_ns is None:
            wall_ns = now_wall_ns
        # both fields describe the same instant
        monotonic_ns += wall_ns - now_wall_ns
        late = "" if late_ns is None else f" {late_ns}"
        self._stamps.write(f"{monotonic_ns} {wall_ns} {self._offset} {len(data)}{late}\n")
        self._pcm.write(data)
        self._offset += len(data)
        # flushed per write so a killed container still leaves a consistent capture
        self._pcm.flush()
        self._stamps.flush()

    def close(self) -> None:
        """Close the files and finalize the json with the totals."""
        self._pcm.close()
        self._stamps.close()
        self._meta["bytes_total"] = self._offset
        self._meta["ended_wall_ns"] = self._wall_ns()
        self._write_json()

    def _write_json(self) -> None:
        """Write the metadata json."""
        self._json_path.write_text(json.dumps(self._meta, indent=2) + "\n", encoding="ascii")


class RateLimiter:
    """Sleeps so bytes are consumed at a fixed rate, like a sound card draining its buffer."""

    def __init__(
        self,
        bytes_per_second: int,
        *,
        monotonic_ns: Callable[[], int] = time.monotonic_ns,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Create a limiter for the given byte rate."""
        self._bytes_per_second = bytes_per_second
        self._monotonic_ns = monotonic_ns
        self._sleep = sleep
        self._due_ns: int | None = None

    def wait(self, nbytes: int) -> None:
        """Block until the next nbytes are due, then account for them."""
        now = self._monotonic_ns()
        if self._due_ns is None or now - self._due_ns > UNDERRUN_NS:
            self._due_ns = now
        elif self._due_ns > now:
            self._sleep((self._due_ns - now) / 1e9)
        self._due_ns += nbytes * 1_000_000_000 // self._bytes_per_second


def pump(chunks: Iterable[bytes], writer: CaptureWriter, limiter: RateLimiter | None) -> None:
    """Write every chunk through the writer, paced by the limiter when given."""
    for chunk in chunks:
        if limiter is not None:
            limiter.wait(len(chunk))
        writer.write(chunk)


def record(
    command: list[str],
    outputs: Sequence[tuple[CaptureWriter, int | None]],
    rate: int,
    channels: int,
    *,
    wall_ns: Callable[[], int] = time.time_ns,
) -> int:
    """Write the S16LE frames `command` prints as they come, until it exits; return its exit code.

    Each output takes one channel (1-based) of the `channels` of every frame, or all of them for
    None. Each chunk is stamped at the time its first frame was captured, as a sound card hands
    over what it captured up to the moment it is read.
    """
    frame_bytes = channels * SAMPLE_BYTES
    pending = b""
    with subprocess.Popen(command, stdout=subprocess.PIPE) as proc:
        assert proc.stdout is not None
        try:
            for chunk in _read_fd(proc.stdout.fileno(), PIPE_BYTES):
                data = pending + chunk
                captured_ns = wall_ns() - len(data) * 1_000_000_000 // (rate * frame_bytes)
                # a read can end inside a frame; its rest comes with the next read
                whole = len(data) - len(data) % frame_bytes
                frames, pending = data[:whole], data[whole:]
                if not frames:
                    continue
                for writer, channel in outputs:
                    mine = frames if channel is None else channel_of(frames, channels, channel)
                    writer.write(mine, captured_ns)
        except BaseException:
            proc.terminate()
            raise
    return proc.returncode


def channel_of(frames: bytes, channels: int, channel: int) -> bytes:
    """Return one channel (1-based) of S16LE `frames` of `channels` channels."""
    return memoryview(frames).cast("h")[channel - 1 :: channels].tobytes()


def arecord(device: str, rate: int, channels: int) -> list[str]:
    """Return the arecord command that prints what an ALSA capture device records, as S16LE."""
    return [
        "arecord",
        "-q",
        "-D",
        device,
        "-t",
        "raw",
        "-f",
        "S16_LE",
        "-r",
        str(rate),
        "-c",
        str(channels),
        f"--period-time={ALSA_PERIOD_US}",
    ]


def main(argv: list[str] | None = None) -> None:
    """Run the `lab-pacer` CLI."""
    parser = argparse.ArgumentParser(prog="lab-pacer", description=__doc__)
    parser.add_argument("--role", help="capture to write, of a FIFO or stdin")
    parser.add_argument("--dir", required=True, type=Path, help="captures directory")
    parser.add_argument("--rate", type=int, default=48000)
    parser.add_argument("--channels", type=int, default=2)
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--input", type=Path, help="FIFO to read, created when missing; stdin without a source"
    )
    source.add_argument("--alsa", metavar="DEVICE", help="ALSA capture device to record")
    parser.add_argument(
        "--capture",
        metavar="NAME[=CHANNEL]",
        action="append",
        type=_capture,
        default=[],
        help="capture to write of --alsa: of one channel (1-based), or of all without one",
    )
    parser.add_argument("--bytes-per-second", type=int, help="pace an unpaced source")
    args = parser.parse_args(argv)
    if bool(args.alsa) == bool(args.role) or bool(args.alsa) != bool(args.capture):
        parser.error("--alsa needs --capture and no --role, a FIFO or stdin --role")
    if any(channel is not None and not 0 < channel <= args.channels for _, channel in args.capture):
        parser.error(f"a --capture channel is none of the {args.channels} --channels")

    signal.signal(signal.SIGTERM, _exit_on_signal)
    signal.signal(signal.SIGINT, _exit_on_signal)
    captures = args.capture if args.alsa else [(args.role, None)]
    outputs = [
        (CaptureWriter(name, args.dir, args.rate, args.channels if ch is None else 1), ch)
        for name, ch in captures
    ]
    try:
        if args.alsa:
            command = arecord(args.alsa, args.rate, args.channels)
            if exit_code := record(command, outputs, args.rate, args.channels):
                # such as a sound card that went away, or one another process holds
                raise SystemExit(f"arecord exited with {exit_code}")
        else:
            limiter = RateLimiter(args.bytes_per_second) if args.bytes_per_second else None
            chunks = _read_fifo(args.input) if args.input else _read_fd(sys.stdin.fileno())
            pump(chunks, outputs[0][0], limiter)
    finally:
        for writer, _ in outputs:
            writer.close()


def _capture(value: str) -> tuple[str, int | None]:
    """Parse a --capture: its name, and its channel when it takes one."""
    name, _, channel = value.partition("=")
    return name, int(channel) if channel else None


def _read_fd(fd: int, size: int = READ_BYTES) -> Iterator[bytes]:
    """Yield reads of up to `size` bytes from fd until EOF."""
    while chunk := os.read(fd, size):
        yield chunk


def _read_fifo(path: Path) -> Iterator[bytes]:
    """Yield reads from the FIFO forever, reopening it whenever its writer closes."""
    if not path.is_fifo():
        os.mkfifo(path)
        # players may run as another user than the pacer
        path.chmod(0o666)
    while True:
        # blocks until a player opens the FIFO for writing
        fd = os.open(path, os.O_RDONLY)
        try:
            yield from _read_fd(fd)
        finally:
            os.close(fd)


def _exit_on_signal(signum: int, frame: FrameType | None) -> None:
    """Turn SIGTERM and SIGINT into a clean exit that finalizes the capture."""
    raise SystemExit(0)


def _container_started_wall_ns() -> int:
    """Wall time PID 1 started, which is when the container started."""
    # field 22 of /proc/<pid>/stat is the start time in clock ticks since boot
    start_ticks = int(Path("/proc/1/stat").read_text().rsplit(")", 1)[1].split()[19])
    uptime_s = float(Path("/proc/uptime").read_text().split()[0])
    boot_wall_ns = time.time_ns() - int(uptime_s * 1e9)
    return boot_wall_ns + start_ticks * 1_000_000_000 // os.sysconf("SC_CLK_TCK")


if __name__ == "__main__":
    main()
