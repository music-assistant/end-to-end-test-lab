"""The clients of a run's media servers, against fakes of their HTTP APIs."""

import asyncio
import io
import zipfile
from collections.abc import AsyncIterator
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import BaseTestServer, TestServer

from labctl import media_server
from labctl.media_library import MediaAlbum, MediaLibrary, MediaTrack
from labctl.media_server import Jellyfin, Plex

PASSWORD = "secret-password"
TOKEN = "secret-token"
ONLINE_LINE = "DEBUG - cloud provider (Metadata) is online and available"


def library(tracks: int, chapters: int = 2) -> MediaLibrary:
    """Return a library of one album and an audiobook."""

    def album(title: str, count: int) -> MediaAlbum:
        numbers = range(1, count + 1)
        songs = tuple(MediaTrack(1, n, f"{title} {n}", "Artist", "a1t1", 10.0) for n in numbers)
        return MediaAlbum(title, "Artist; Other Artist", "2024", songs)

    return MediaLibrary((album("Album", tracks),), album("Book", chapters))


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


class FakePlex:
    """A Plex that starts, gets online and scans, one step per poll."""

    def __init__(self, gets_online: bool = True) -> None:
        """Take whether plex.tv answers it."""
        # the libraries added, with whether it was online by then
        self.libraries: list[tuple[dict[str, str], bool]] = []
        self._gets_online = gets_online
        self._identity_polls = 0
        self._log_polls = 0
        self._activity_polls = 0

    async def handle(self, request: web.Request) -> web.Response:
        """Answer a request the way Plex does in the state it is in."""
        if request.path == "/identity":
            self._identity_polls += 1
            if self._identity_polls < 3:
                return web.Response(status=503)
            return web.json_response({"MediaContainer": {"version": "1.43"}})
        if request.path == "/diagnostics/logs":
            self._log_polls += 1
            return web.Response(body=self._logs())
        assert request.headers["Accept"] == "application/json"
        if request.path == "/library/sections":
            self.libraries.append((dict(request.query), ONLINE_LINE.encode() in self._log()))
            return web.json_response({"MediaContainer": {}})
        if request.path == "/activities":
            self._activity_polls += 1
            busy = [{"type": "library.update.item.metadata", "title": "Updating Metadata"}]
            other = [{"type": "provider.subscriptions.process", "title": "Processing"}]
            activities = other + (busy if self._activity_polls < 3 else [])
            return web.json_response({"MediaContainer": {"Activity": activities}})
        section = int(request.path.split("/")[3])
        count = {1: 3, 2: 2}[section] if request.query["type"] == "10" else 1
        items = [{"ratingKey": str(section * 100 + n)} for n in range(count)]
        return web.json_response({"MediaContainer": {"Metadata": items}})

    def _log(self) -> bytes:
        """Return the server's log so far."""
        return ONLINE_LINE.encode() if self._gets_online and self._log_polls >= 3 else b"starting"

    def _logs(self) -> bytes:
        """Return the zip archive with its logs."""
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as files:
            files.writestr("Plex Media Server.log", self._log())
        return archive.getvalue()


@pytest.fixture(autouse=True)
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """Poll often and give up soon."""
    monkeypatch.setattr(media_server, "POLL_S", 0.001)
    monkeypatch.setattr(media_server, "SCAN_TIMEOUT_S", 0.2)
    monkeypatch.setattr(media_server, "ONLINE_TIMEOUT_S", 0.2)


@pytest.fixture
async def fake() -> FakeJellyfin:
    """Return a Jellyfin whose scan finds three tracks."""
    return FakeJellyfin()


@pytest.fixture
async def url(fake: FakeJellyfin) -> AsyncIterator[str]:
    """Serve the fake and return its URL."""
    async with _serve(fake) as server:
        yield _url(server)


async def test_prepare(fake: FakeJellyfin, url: str) -> None:
    """The first-run wizard is completed before the library is added, then the scan is awaited."""
    server = Jellyfin(url, PASSWORD)
    await server.prepare(library(3))
    assert fake.requests[:6] == [
        "GET /Startup/User",
        "POST /Startup/User",
        "POST /Startup/Complete",
        "POST /Users/AuthenticateByName",
        "POST /Library/VirtualFolders",
        "POST /Library/Refresh",
    ]
    assert fake.library["paths"] == media_server.MUSIC_MOUNT
    # the first two polls saw every track, but a scan that still ran
    assert fake.requests.count("GET /ScheduledTasks") == 3


async def test_prepare_with_tracks_missing(url: str) -> None:
    """A scan that ends without every track fails, with what it did find."""
    with pytest.raises(RuntimeError, match="has 3 of 4 tracks and its scan ended"):
        await Jellyfin(url, PASSWORD).prepare(library(4))


async def test_get_logs_in_by_itself(fake: FakeJellyfin, url: str) -> None:
    """A client of a server set up earlier logs in once, on its first request."""
    await Jellyfin(url, PASSWORD).prepare(library(3))
    fake.requests.clear()
    server = Jellyfin(url, PASSWORD)
    for _ in range(2):
        assert list(server.items(await server.get("/Items?limit=5"))) == ["t0", "t1", "t2"]
    assert fake.requests == ["POST /Users/AuthenticateByName", "GET /Items", "GET /Items"]
    assert server.redact(f"{PASSWORD} {TOKEN} other") == "*** *** other"


async def test_refused_request_names_no_secret(url: str) -> None:
    """A refused request fails with its status and path only."""
    server = Jellyfin(url, PASSWORD)
    await server.prepare(library(3))
    with pytest.raises(RuntimeError, match="^jellyfin answered 404 to GET /nope$"):
        await server.get("/nope")


async def test_plex_prepare() -> None:
    """Both libraries are added once plex.tv answers, then the scans and lookups are awaited."""
    fake = FakePlex()
    async with _serve(fake) as server:
        plex = Plex(_url(server))
        await plex.prepare(library(3))
        assert await plex.version() == "1.43"
        assert list(plex.items(await plex.get(plex.listings["chapters"]))) == [
            "/library/metadata/200",
            "/library/metadata/201",
        ]
    assert [(query["name"], query["location"]) for query, _ in fake.libraries] == [
        ("Music", "/media/music"),
        ("Audiobooks", "/media/audiobooks"),
    ]
    assert all(online for _, online in fake.libraries)


async def test_wait_up_after_a_request_without_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """A request the starting server leaves without an answer is sent again."""
    monkeypatch.setattr(media_server, "REQUEST_TIMEOUT_S", 0.05)
    requests = []

    async def handle(request: web.Request) -> web.Response:
        requests.append(request.path)
        if len(requests) == 1:
            await asyncio.sleep(0.5)
        return web.json_response({})

    app = web.Application()
    app.router.add_get("/identity", handle)
    async with TestServer(app) as server:
        await Plex(_url(server))._wait_up("/identity")
    assert len(requests) == 2


async def test_plex_without_plex_tv() -> None:
    """A server that never gets online fails by naming plex.tv, before it scans anything."""
    fake = FakePlex(gets_online=False)
    async with _serve(fake) as server:
        with pytest.raises(RuntimeError, match=r"plex got no answer from plex\.tv"):
            await Plex(_url(server)).prepare(library(3))
    assert not fake.libraries


async def test_plex_with_chapters_missing() -> None:
    """A scan that ends without every chapter fails, with what each library has."""
    async with _serve(FakePlex()) as server:
        with pytest.raises(RuntimeError, match=r"'chapters': 2}, not .*'chapters': 3}.*nothing$"):
            await Plex(_url(server)).prepare(library(3, chapters=3))


def test_artists() -> None:
    """Plex lists one artist per album, Jellyfin the artists of the tracks."""
    assert Plex.artists(library(3)) == {"Artist"}
    assert Plex.album_artist(library(3).albums[0]) == "Artist"
    assert Jellyfin.artists(library(3)) == {"Artist"}
    assert Jellyfin.album_artist(library(3).albums[0]) == "Artist; Other Artist"


def _serve(fake: FakeJellyfin | FakePlex) -> TestServer:
    """Return a server on this machine that answers as the fake."""
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", fake.handle)
    return TestServer(app)


def _url(server: BaseTestServer) -> str:
    """Return the URL of a started server."""
    return str(server.make_url("")).rstrip("/")
