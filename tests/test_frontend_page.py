"""The `page` fixture's teardown goes on without a video: the trace and the log still get saved."""

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

from scenarios.frontend import artifacts

if TYPE_CHECKING:
    from playwright.async_api import Page

# the frontend conftest imports Playwright, which only the browser extra installs
async_api = pytest.importorskip("playwright.async_api")


@dataclass
class Video:
    """A page's video, whose path the browser knows or fails to give."""

    path_or_error: str | Exception

    async def path(self) -> str:
        """Return the path the video goes to, or raise."""
        if isinstance(self.path_or_error, Exception):
            raise self.path_or_error
        return self.path_or_error


@dataclass
class FakePage:
    """A page that has a video or not."""

    video: Video | None


async def video(page: FakePage, recording: artifacts.Recording) -> Path | None:
    """Return what the frontend conftest's `_video` makes of `page`."""
    from scenarios.frontend.conftest import _video

    return await _video(cast("Page", page), recording)


async def test_video_path(tmp_path: Path) -> None:
    """A page that films gives the path of its video."""
    recording = artifacts.Recording(tmp_path, "tok")

    assert await video(FakePage(Video("/tmp/v/page@1.webm")), recording) == Path(
        "/tmp/v/page@1.webm"
    )
    assert recording.console == []


async def test_no_video_is_noted(tmp_path: Path) -> None:
    """A page whose video fails is left without one, and the console log says so."""
    recording = artifacts.Recording(tmp_path, "tok")
    error = async_api.Error("Page did not produce any video frames")

    assert await video(FakePage(Video(error)), recording) is None
    assert len(recording.console) == 1
    assert recording.console[0].endswith(" lab: no video: Page did not produce any video frames")


async def test_page_without_video(tmp_path: Path) -> None:
    """A page that does not film has no video and nothing to note."""
    recording = artifacts.Recording(tmp_path, "tok")

    assert await video(FakePage(None), recording) is None
    assert recording.console == []
