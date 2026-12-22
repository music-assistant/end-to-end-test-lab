"""What a failed browser test keeps in the run dir: its trace, screenshot, video and console log.

The `page` fixture records every test into a scratch directory of the tests container, outside
the run dir: the trace and a screenshot, which it saves as it closes the page, the video and the
console log. Whether the test failed is known only from the report of its teardown, after every
fixture, so `finish` settles the recording there: a failed test keeps its files in the run dir
and names them in JUnit properties, a green one keeps nothing. The scratch directory goes either
way.

A trace records the page's WebSocket frames, among them the frontend's `auth` command with the
run's token, so the trace is masked in the scratch directory and only the masked copy enters the
run dir; the console log is masked as it is written: a trace gets shared, as in a PR. A trace
that fails to mask stays out of the run dir, and the console log says why.
"""

from __future__ import annotations

import re
import shutil
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import pytest

# the run dir in the tests container
RUN_DIR = Path("/run")
# below the run dir, a directory per module and in it one per failed test
KEPT_DIR = "browser"
TRACE = "trace.zip"
SCREENSHOT = "screenshot.png"
VIDEO = "video.webm"
CONSOLE = "console.log"
# what a kept trace and console log hold instead of the run's token
TOKEN_MASK = "<LAB_MA_TOKEN>"
# the JUnit property that names each file a failed test kept, by its path in the run dir
PROPERTIES = {
    "browser_trace": TRACE,
    "browser_screenshot": SCREENSHOT,
    "browser_video": VIDEO,
    "browser_console": CONSOLE,
}


@dataclass
class Recording:
    """What the `page` fixture recorded of a test, in the scratch directory `scratch`."""

    scratch: Path
    # the run's token, which a kept file holds as TOKEN_MASK
    token: str
    # console messages and uncaught page errors, and what the lab failed to save
    console: list[str] = field(default_factory=list)
    # the video, in `video_dir`, once the page knows its path
    video: Path | None = None

    @property
    def trace(self) -> Path:
        """Return where the page saves the trace, unmasked."""
        return self.scratch / TRACE

    @property
    def screenshot(self) -> Path:
        """Return where the page saves its screenshot."""
        return self.scratch / SCREENSHOT

    @property
    def video_dir(self) -> Path:
        """Return the directory the browser records the video into."""
        return self.scratch / "video"

    def note(self, line: str) -> None:
        """Add a line to the console log, with the epoch time its lines carry."""
        self.console.append(f"{time.time():.3f} {line}")


# the recording of a test, from its page's setup until its teardown report settles it
RECORDING = pytest.StashKey[Recording]()
# the reports of a test's phases, by phase
REPORTS = pytest.StashKey[dict[str, pytest.TestReport]]()


def finish(item: pytest.Item, report: pytest.TestReport, run_dir: Path = RUN_DIR) -> None:
    """Take the report of a phase of `item`; at teardown settle its recording, if it has one.

    A fixture can still fail at teardown after the page closed, so only then is it known whether
    the test failed. The properties that name the kept files go on the teardown report as well,
    the one JUnit XML takes them from. Files that cannot be kept never hide the test's outcome:
    the failed reports get a section that says why, which pytest prints with the failure.
    """
    reports = item.stash.setdefault(REPORTS, {})
    reports[report.when] = report
    if report.when != "teardown" or RECORDING not in item.stash:
        return
    recording = item.stash[RECORDING]
    del item.stash[RECORDING]
    failed = any(phase.failed for phase in reports.values())
    kept = kept_dir(run_dir, item.path.stem, item.name) if failed else None
    try:
        settled = settle(recording, kept, run_dir)
    except Exception as err:  # whatever went wrong, the test's own outcome stands
        for phase in reports.values():
            if phase.failed:
                phase.sections.append(("lab: browser files not kept", repr(err)))
        return
    for name, path in settled.items():
        item.user_properties.append((name, path))
        report.user_properties.append((name, path))


def kept_dir(run_dir: Path, module: str, test: str) -> Path:
    """Return where a failed test keeps its files: `browser/<module>/<test>`."""
    # a parametrized test's name carries brackets and whatever its ids hold
    return run_dir / KEPT_DIR / module / re.sub(r"[^\w.-]+", "_", test).strip("_")


def settle(recording: Recording, kept: Path | None, run_dir: Path) -> dict[str, str]:
    """Finish a test's recording: a failed test's goes into `kept`, None for a green test.

    The scratch directory goes either way. For a failed test this masks the token in the trace,
    puts the masked trace, the screenshot and the video in `kept`, writes the console log there
    and returns the properties that name what `kept` holds, by its path relative to `run_dir`.
    A file it fails to keep stays out, and the console log says why.
    """
    try:
        if kept is None:
            return {}
        kept.mkdir(parents=True, exist_ok=True)
        _keep_trace(recording, kept / TRACE)
        for source, target in ((recording.screenshot, SCREENSHOT), (recording.video, VIDEO)):
            if source is not None and source.is_file():
                _keep(recording, source, kept / target)
        _keep_console(recording, kept / CONSOLE)
        return {
            name: str((kept / file).relative_to(run_dir))
            for name, file in PROPERTIES.items()
            if (kept / file).is_file()
        }
    finally:
        shutil.rmtree(recording.scratch, ignore_errors=True)


def mask(source: Path, target: Path, token: str) -> None:
    """Write the zip `source` to `target` with `token` replaced in every file."""
    with zipfile.ZipFile(source) as raw, zipfile.ZipFile(target, "w") as masked:
        for info in raw.infolist():
            masked.writestr(info, raw.read(info).replace(token.encode(), TOKEN_MASK.encode()))


def _keep_trace(recording: Recording, target: Path) -> None:
    """Mask the trace in the scratch directory, then keep the masked copy as `target`."""
    if not recording.trace.is_file():
        return
    masked = recording.scratch / f"masked-{TRACE}"
    try:
        mask(recording.trace, masked, recording.token)
    except Exception as err:  # a broken zip as much as a full disk: no trace then
        recording.note(f"lab: no trace, masking it failed: {err!r}")
        return
    _keep(recording, masked, target)


def _keep_console(recording: Recording, target: Path) -> None:
    """Write the masked console log in the scratch directory, then keep it as `target`.

    It is the file the lab notes its own failures in, so one it fails to write goes unnoted.
    """
    console = recording.scratch / CONSOLE
    try:
        lines = "".join(f"{line}\n" for line in recording.console)
        console.write_text(lines.replace(recording.token, TOKEN_MASK))
    except OSError:
        return
    _keep(recording, console, target)


def _keep(recording: Recording, source: Path, target: Path) -> None:
    """Copy `source` to `target` whole or not at all; note in the console log what failed."""
    # a copy, as the scratch directory is on another filesystem; a partial copy has a name of its
    # own until it is complete
    partial = target.with_name(f".{target.name}")
    try:
        shutil.copyfile(source, partial)
        partial.replace(target)
    except OSError as err:
        partial.unlink(missing_ok=True)
        recording.note(f"lab: no {target.name}: {err!r}")
