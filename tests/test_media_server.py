"""The client of a run's Jellyfin server, against a fake of its HTTP API."""

from collections.abc import AsyncIterator
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from labctl import media_server
from labctl.media_server import Jellyfin

PASSWORD = "secret-password"
TOKEN = "secret-token"


class FakeJellyfin:
    """A Jellyfin that starts, takes its setup and scans, one step per poll."""

    def __init__(self, tracks: int = 3) -> None:
        """Take how many tracks the scan finds."""
        self.requests: list[str] = []
        self.library: dict[str, str] = {}
        self._user: dict[str, str] = {}
        self._tracks = tracks
        self._health_polls = 0
        self._scan_polls = 0
        self._scanned = False

    async def handle(self, request: web.Request) -> web.Response:
        """Answer a request the way Jellyfin does in the state it is in."""
        path = request.path
        if path == "/health":
            self._health_polls += 1
            return web.Response(text="Degraded" if self._health_polls < 3 else "Healthy")
        self.requests.append(f"{request.method} {path}")
        body: Any = await request.json() if request.can_read_body else None
        if path == "/Startup/User" and body is not None:
            self._user = body
        elif path == "/Users/AuthenticateByName":
            if (body["Username"], body["Pw"]) != (self._user["Name"], self._user["Password"]):
                return web.Response(status=401)
            return web.json_response({"AccessToken": TOKEN})
        elif not path.startswith("/Startup"):
            if f'Token="{TOKEN}"' not in request.headers["Authorization"]:
                return web.Response(status=401)
            return self._library_answer(request)
        return web.Response(status=204)

    def _library_answer(self, request: web.Request) -> web.Response:
        """Answer a request about the library.

        Only a scan asked for on its own finds the tracks: one asked for along with the library is
        dropped while the scan of the setup runs. The tracks show up before the scan ends.
        """
        if request.path == "/Library/VirtualFolders":
            self.library = dict(request.query)
            return web.Response(status=204)
        if request.path == "/Library/Refresh":
            self._scanned = bool(self.library)
            return web.Response(status=204)
        if request.path == "/ScheduledTasks":
            self._scan_polls += 1
            state = "Running" if self._scan_polls < 3 else "Idle"
            return web.json_response([{"Key": "RefreshLibrary", "State": state}])
        if request.path == "/Items":
            items = [{"Id": f"t{n}"} for n in range(self._tracks if self._scanned else 0)]
            return web.json_response({"Items": items, "TotalRecordCount": len(items)})
        return web.Response(status=404)


@pytest.fixture(autouse=True)
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """Poll often and give up soon."""
    monkeypatch.setattr(media_server, "POLL_S", 0.001)
    monkeypatch.setattr(media_server, "SCAN_TIMEOUT_S", 0.2)


@pytest.fixture
async def fake() -> FakeJellyfin:
    """Return a Jellyfin whose scan finds three tracks."""
    return FakeJellyfin()


@pytest.fixture
async def url(fake: FakeJellyfin) -> AsyncIterator[str]:
    """Serve the fake and return its URL."""
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", fake.handle)
    async with TestServer(app) as server:
        yield str(server.make_url("")).rstrip("/")


async def test_prepare(fake: FakeJellyfin, url: str) -> None:
    """The first-run wizard is completed before the library is added, then the scan is awaited."""
    server = Jellyfin(url, PASSWORD)
    await server.prepare(3)
    assert fake.requests[:6] == [
        "GET /Startup/User",
        "POST /Startup/User",
        "POST /Startup/Complete",
        "POST /Users/AuthenticateByName",
        "POST /Library/VirtualFolders",
        "POST /Library/Refresh",
    ]
    assert fake.library["paths"] == media_server.LIBRARY_MOUNT
    # the first two polls saw every track, but a scan that still ran
    assert fake.requests.count("GET /ScheduledTasks") == 3


async def test_prepare_with_tracks_missing(url: str) -> None:
    """A scan that ends without every track fails, with what it did find."""
    with pytest.raises(RuntimeError, match="has 3 of 4 tracks and its scan ended"):
        await Jellyfin(url, PASSWORD).prepare(4)


async def test_get_logs_in_by_itself(fake: FakeJellyfin, url: str) -> None:
    """A client of a server set up earlier logs in once, on its first request."""
    await Jellyfin(url, PASSWORD).prepare(3)
    fake.requests.clear()
    server = Jellyfin(url, PASSWORD)
    for _ in range(2):
        assert list(server.items(await server.get("/Items?limit=5"))) == ["t0", "t1", "t2"]
    assert fake.requests == ["POST /Users/AuthenticateByName", "GET /Items", "GET /Items"]
    assert server.redact(f"{PASSWORD} {TOKEN} other") == "*** *** other"


async def test_refused_request_names_no_secret(url: str) -> None:
    """A refused request fails with its status and path only."""
    server = Jellyfin(url, PASSWORD)
    await server.prepare(3)
    with pytest.raises(RuntimeError, match="^jellyfin answered 404 to GET /nope$"):
        await server.get("/nope")
