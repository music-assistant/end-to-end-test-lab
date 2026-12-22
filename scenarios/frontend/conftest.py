"""Fixtures of the browser tests: one Chromium per session, a fresh page logged in per test.

The browser lives in the session's event loop, so the tests here run in it as well: every test
module marks itself `pytest.mark.asyncio(loop_scope="session")`, and `client` and `players` are
those of every scenario, set up in that loop.
"""

from __future__ import annotations

import json
import tempfile
import time
from collections.abc import AsyncIterator, Callable, Generator
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import pytest
import pytest_asyncio
from playwright.async_api import (
    Browser,
    BrowserContext,
    ConsoleMessage,
    Error,
    Locator,
    Page,
    ViewportSize,
    async_playwright,
    expect,
)

from scenarios.conftest import EventRecorder, LabRun, connect, wait_players
from scenarios.frontend import artifacts

if TYPE_CHECKING:
    from music_assistant_client import MusicAssistantClient

VIEWPORT = ViewportSize(width=1280, height=800)
LOCALE = "en-US"
TIMEZONE = "UTC"
# where the frontend keeps the token it logs in with
TOKEN_KEY = "ma_access_token"
# the reports of a test's phases, by phase
REPORTS = pytest.StashKey[dict[str, pytest.TestReport]]()
# how long a web-first assertion waits for the UI: the first one waits for the frontend to load,
# connect to the server and log in, which takes about a second
EXPECT_TIMEOUT_MS = 15_000

expect.set_options(timeout=EXPECT_TIMEOUT_MS)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item,
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Keep the reports of a test, so its `page` knows at teardown whether the test failed."""
    report = yield
    item.stash.setdefault(REPORTS, {})[report.when] = report
    return report


def origin(run: LabRun) -> str:
    """Return the origin the browser opens the run's server at: that of LAB_MA_URL."""
    url = urlsplit(run.ma_url)
    return f"{url.scheme}://{url.netloc}"


@pytest_asyncio.fixture(loop_scope="session")
async def client(run: LabRun, events: EventRecorder) -> AsyncIterator[MusicAssistantClient]:
    """Yield the `client` of every scenario, in the session's event loop."""
    async with connect(run, events) as ma:
        yield ma


@pytest_asyncio.fixture(loop_scope="session")
async def players(run: LabRun, client: MusicAssistantClient) -> dict[str, str]:
    """Return the `players` of every scenario, in the session's event loop, for no role."""
    return await wait_players(run, client, "")


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def browser(run: LabRun) -> AsyncIterator[Browser]:
    """Launch Chromium once per session, with the run's server as a secure context.

    The tests container reaches the server at its compose service name over plain HTTP, which is
    no secure context: the frontend would go without `crypto.subtle`, `crypto.randomUUID` and its
    service worker. The switch makes it one; the full Chromium's headless mode honours it, the
    headless shell Playwright launches by default does not.
    """
    secure = f"--unsafely-treat-insecure-origin-as-secure={origin(run)}"
    async with async_playwright() as playwright:
        chromium = await playwright.chromium.launch(channel="chromium", args=[secure])
        try:
            yield chromium
        finally:
            await chromium.close()


@pytest.fixture
def page_errors() -> list[str]:
    """Collect the uncaught errors of the test's page, which `page` records."""
    return []


@pytest_asyncio.fixture(loop_scope="session")
async def page(
    browser: Browser,
    run: LabRun,
    page_errors: list[str],
    record_property: Callable[[str, object], None],
    request: pytest.FixtureRequest,
) -> AsyncIterator[Page]:
    """Yield a page logged in as `lab` at 1280x800, en-US, in UTC, that records the test.

    It traces and films the test and logs its console. A failed test keeps the trace, a
    screenshot, the video and the console log in the run dir and names them in JUnit
    properties, see `artifacts`; a green one keeps nothing.
    """
    video_dir = Path(tempfile.mkdtemp(prefix="lab-video-"))
    context = await browser.new_context(
        base_url=origin(run),
        viewport=VIEWPORT,
        locale=LOCALE,
        timezone_id=TIMEZONE,
        record_video_dir=video_dir,
    )
    # before the trace starts, so its calls leave the token out; the frontend's `auth` command
    # still carries it, which `artifacts.settle` takes out of a kept trace
    token = f"localStorage.setItem({json.dumps(TOKEN_KEY)}, {json.dumps(run.token)})"
    await context.add_init_script(token)
    await context.tracing.start(screenshots=True, snapshots=True)
    page = await context.new_page()
    # a toast asks a user of some weeks to take a survey; it covers the bottom right, where the
    # player list opens, so it is closed whenever it shows, as a user would
    survey = page.get_by_role("listitem").filter(has=page.get_by_role("button", name="Take survey"))
    await page.add_locator_handler(survey, _close_toast)
    console: list[str] = []

    def on_console(message: ConsoleMessage) -> None:
        console.append(f"{time.time():.3f} {message.type}: {message.text}")

    def on_error(error: Error) -> None:
        page_errors.append(f"{error.name}: {error.message}")
        console.append(f"{time.time():.3f} pageerror: {error.stack or error.message}")

    page.on("console", on_console)
    page.on("pageerror", on_error)
    try:
        yield page
    finally:
        reports = request.node.stash.get(REPORTS, {})
        failed = any(report.failed for report in reports.values())
        node = request.node
        kept = artifacts.kept_dir(artifacts.RUN_DIR, node.path.stem, node.name) if failed else None
        video = await page.video.path() if page.video else None
        try:
            await _stop_tracing(context, page, kept, console)
            # this writes the video
            await context.close()
        finally:
            settled = artifacts.settle(
                kept, video_dir, video, console, artifacts.RUN_DIR, run.token
            )
            for name, path in settled.items():
                record_property(name, path)


async def _close_toast(toast: Locator) -> None:
    """Close a toast with its own close button."""
    await toast.get_by_role("button", name="Close toast").click()


async def _stop_tracing(
    context: BrowserContext, page: Page, kept: Path | None, console: list[str]
) -> None:
    """Stop the trace; for a failed test save a screenshot and the trace into `kept`.

    What fails to save, as of a page or browser that crashed, goes in the console log instead of
    masking the test's own failure.
    """
    if kept is None:
        await context.tracing.stop()
        return
    kept.mkdir(parents=True, exist_ok=True)
    try:
        await page.screenshot(path=kept / artifacts.SCREENSHOT)
    except Error as err:
        console.append(f"{time.time():.3f} lab: no screenshot: {err.message}")
    try:
        await context.tracing.stop(path=kept / artifacts.TRACE)
    except Error as err:
        console.append(f"{time.time():.3f} lab: no trace: {err.message}")
