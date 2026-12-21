"""Screenshots of a bench device's screen, from the capture card its HDMI goes into.

A session that holds `device:<id>` has the card's video device as `LAB_VIDEO_<ID>`, the id in
capitals with `-` as `_`, when the bench owner maps one to the device in `/etc/lab/devices`.
"""

from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

WIDTH = 1920
HEIGHT = 1080
# a UVC grabber's first frames after the stream starts can be black or garbled
WARMUP_FRAMES = 10
# a card that hands over no frame would keep v4l2-ctl waiting forever
TIMEOUT_S = 15.0


class ScreenError(RuntimeError):
    """A device's screen cannot be captured."""


def screenshot(device: str, out: Path | None = None) -> Path:
    """Write one JPEG frame of `device`'s screen to `out` and return its path.

    Without `out` the frame goes to `<device>-<UTC time>.jpg` in the current directory.
    """
    key = f"LAB_VIDEO_{device.upper().replace('-', '_')}"
    if not (node := os.environ.get(key)):
        msg = (
            f"only a session that holds device:{device}, on a bench that maps a video device"
            f" to it, can take its screenshot (no {key})"
        )
        raise ScreenError(msg)
    if out is None:
        out = Path(f"{device}-{datetime.now(UTC):%Y%m%d-%H%M%S}.jpg")
    try:
        subprocess.run(
            _command(node, out), check=True, capture_output=True, text=True, timeout=TIMEOUT_S
        )
    except FileNotFoundError as err:
        msg = "v4l2-ctl not found: install v4l-utils"
        raise ScreenError(msg) from err
    except subprocess.TimeoutExpired as err:
        msg = f"no frame from {node} within {TIMEOUT_S:.0f} s"
        raise ScreenError(msg) from err
    if not out.is_file() or out.stat().st_size == 0:
        msg = f"{node} gave no frame of {device}"
        raise ScreenError(msg)
    return out.resolve()


def _command(node: str, out: Path) -> list[str]:
    """Return the v4l2-ctl command that writes the first frame after the warm-up to `out`."""
    return [
        "v4l2-ctl",
        f"--device={node}",
        f"--set-fmt-video=width={WIDTH},height={HEIGHT},pixelformat=MJPG",
        "--stream-mmap",
        f"--stream-skip={WARMUP_FRAMES}",
        "--stream-count=1",
        f"--stream-to={out}",
    ]
