"""Screenshots of a bench device's screen with `lab hw screenshot`, against a fake v4l2-ctl."""

import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

from labctl import cli, screen

FRAME = b"\xff\xd8 a frame \xff\xd9"


class V4l2Ctl:
    """A v4l2-ctl that records its calls and writes `frame`, if any, to its --stream-to."""

    def __init__(self, frame: bytes | None = FRAME) -> None:
        """Write `frame`."""
        self.frame = frame
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str]) -> None:
        """Run `cmd`."""
        self.calls.append(cmd)
        if self.frame is not None:
            Path(cmd[-1].removeprefix("--stream-to=")).write_bytes(self.frame)


def screenshot(
    monkeypatch: pytest.MonkeyPatch, v4l2_ctl: Callable[[list[str]], None], *args: str
) -> Result:
    """Run `hw screenshot appletv-1 <args>` in a session where v4l2-ctl is `v4l2_ctl`."""

    def run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs["timeout"] == screen.TIMEOUT_S
        v4l2_ctl(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setenv("LAB_VIDEO_APPLETV_1", "/dev/video0")
    monkeypatch.setattr(subprocess, "run", run)
    return CliRunner().invoke(cli.hw_screenshot, ["appletv-1", *args])


def test_screenshot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """One MJPG frame at 1080p after the warm-up frames goes to --out, whose path it prints."""
    out = tmp_path / "tv.jpg"
    v4l2_ctl = V4l2Ctl()
    result = screenshot(monkeypatch, v4l2_ctl, "--out", str(out))
    assert result.exit_code == 0, result.output
    assert result.output == f"{out.resolve()}\n"
    assert out.read_bytes() == FRAME
    assert v4l2_ctl.calls == [
        [
            "v4l2-ctl",
            "--device=/dev/video0",
            "--set-fmt-video=width=1920,height=1080,pixelformat=MJPG",
            "--stream-mmap",
            "--stream-skip=10",
            "--stream-count=1",
            f"--stream-to={out}",
        ]
    ]


def test_screenshot_named_by_time(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Without --out the frame goes to `<device>-<UTC time>.jpg` in the current directory."""
    monkeypatch.chdir(tmp_path)
    result = screenshot(monkeypatch, V4l2Ctl())
    assert result.exit_code == 0, result.output
    [written] = tmp_path.iterdir()
    assert re.fullmatch(r"appletv-1-\d{8}-\d{6}\.jpg", written.name)
    assert result.output == f"{written.resolve()}\n"


def test_screenshot_outside_its_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a session whose bench maps a video device to the device can take its screenshot."""
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("v4l2-ctl ran"))
    result = CliRunner().invoke(cli.hw_screenshot, ["appletv-1"])
    assert result.exit_code == 1
    assert "Error: only a session that holds device:appletv-1" in result.output
    assert "LAB_VIDEO_APPLETV_1" in result.output


def timeout(cmd: list[str]) -> None:
    """Stand in for a v4l2-ctl that waits for a frame past the timeout."""
    raise subprocess.TimeoutExpired(cmd, screen.TIMEOUT_S)


def missing(cmd: list[str]) -> None:
    """Stand in for a session without v4l2-ctl."""
    raise FileNotFoundError(2, "No such file or directory", "v4l2-ctl")


def failing(cmd: list[str]) -> None:
    """Stand in for a v4l2-ctl that cannot open the device."""
    raise subprocess.CalledProcessError(1, cmd, "", "Cannot open device /dev/video0\n")


@pytest.mark.parametrize(
    ("v4l2_ctl", "error"),
    [
        (V4l2Ctl(b""), "Error: /dev/video0 gave no frame of appletv-1"),
        (V4l2Ctl(None), "Error: /dev/video0 gave no frame of appletv-1"),
        (timeout, "Error: no frame from /dev/video0 within 15 s"),
        (missing, "Error: v4l2-ctl not found: install v4l-utils"),
        (failing, "--stream-to=tv.jpg failed: Cannot open device /dev/video0"),
    ],
)
def test_screenshot_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    v4l2_ctl: Callable[[list[str]], None],
    error: str,
) -> None:
    """No frame, an empty one, a missing v4l2-ctl or a failing one fail the command."""
    monkeypatch.chdir(tmp_path)
    result = screenshot(monkeypatch, v4l2_ctl, "--out", "tv.jpg")
    assert result.exit_code == 1
    assert error in result.output
