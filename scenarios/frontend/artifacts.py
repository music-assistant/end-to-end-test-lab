"""What a failed browser test keeps in the run dir: its trace, screenshot, video and console log.

A green test keeps nothing. The `page` fixture records a video of every test in a directory of
its own and saves the trace and the screenshot only for a failed test; `settle` then moves the
video next to them, writes the console log and removes the video's directory either way.

A trace records the page's WebSocket frames, among them the frontend's `auth` command with the
run's token, so `settle` replaces the token in the trace: a trace gets shared, as in a PR.
"""

from __future__ import annotations

import re
import shutil
import zipfile
from collections.abc import Iterable
from pathlib import Path

# the run dir in the tests container
RUN_DIR = Path("/run")
# below the run dir, a directory per module and in it one per failed test
KEPT_DIR = "browser"
TRACE = "trace.zip"
SCREENSHOT = "screenshot.png"
VIDEO = "video.webm"
CONSOLE = "console.log"
# what a kept trace holds instead of the run's token
TOKEN_MASK = "<LAB_MA_TOKEN>"
# the JUnit property that names each file a failed test kept, by its path in the run dir
PROPERTIES = {
    "browser_trace": TRACE,
    "browser_screenshot": SCREENSHOT,
    "browser_video": VIDEO,
    "browser_console": CONSOLE,
}


def kept_dir(run_dir: Path, module: str, test: str) -> Path:
    """Return where a failed test keeps its files: `browser/<module>/<test>`."""
    # a parametrized test's name carries brackets and whatever its ids hold
    return run_dir / KEPT_DIR / module / re.sub(r"[^\w.-]+", "_", test).strip("_")


def settle(
    kept: Path | None,
    video_dir: Path,
    video: Path | None,
    console: Iterable[str],
    run_dir: Path,
    token: str,
) -> dict[str, str]:
    """Finish a test's files: a failed test's in `kept`, None for a green one, which keeps none.

    `video` is the test's recording in `video_dir`, which goes either way. For a failed test this
    takes the run's `token` out of the trace, moves the video into `kept`, writes the `console`
    lines there and returns the properties that name what `kept` holds, by its path relative to
    `run_dir`.
    """
    try:
        if kept is None:
            return {}
        kept.mkdir(parents=True, exist_ok=True)
        if (kept / TRACE).is_file():
            mask(kept / TRACE, token)
        if video is not None and video.is_file():
            shutil.move(video, kept / VIDEO)
        (kept / CONSOLE).write_text(
            "".join(f"{line}\n" for line in console).replace(token, TOKEN_MASK)
        )
        return {
            name: str((kept / file).relative_to(run_dir))
            for name, file in PROPERTIES.items()
            if (kept / file).is_file()
        }
    finally:
        shutil.rmtree(video_dir, ignore_errors=True)


def mask(trace: Path, token: str) -> None:
    """Replace `token` in every file of the zip `trace`, through a copy renamed over it."""
    masked = trace.with_name(f".{trace.name}")
    with zipfile.ZipFile(trace) as source, zipfile.ZipFile(masked, "w") as target:
        for info in source.infolist():
            data = source.read(info).replace(token.encode(), TOKEN_MASK.encode())
            target.writestr(info, data)
    masked.replace(trace)
