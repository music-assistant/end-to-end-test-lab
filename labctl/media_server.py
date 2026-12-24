"""The media servers `--providers` names: a throwaway container per run with the media library."""

from __future__ import annotations

import asyncio
import io
import json
import secrets
import time
import zipfile
from abc import ABC, abstractmethod
from typing import Any, ClassVar

import aiohttp

from labctl.media_library import AUDIOBOOKS_DIR, MUSIC_DIR, MediaAlbum, MediaLibrary

# where a media server's container sees the media library
LIBRARY_MOUNT = "/media"
MUSIC_MOUNT = f"{LIBRARY_MOUNT}/{MUSIC_DIR}"
# environment variable of the container the run keeps the server's generated password in
PASSWORD_ENV = "LAB_MEDIA_PASSWORD"
READY_TIMEOUT_S = 120.0
# Plex reaches plex.tv about 3 s after it is up
ONLINE_TIMEOUT_S = 60.0
SCAN_TIMEOUT_S = 180.0
REQUEST_TIMEOUT_S = 30.0
POLL_S = 0.5


class MediaServer(ABC):
    """A run's media server, talked to over its HTTP API."""

    # Music Assistant's provider for it, also the server's host name in the run
    domain: ClassVar[str]
    # follows the stable releases; `[images] <domain>` in lab.toml overrides it
    image: ClassVar[str]
    port: ClassVar[int]
    # requests whose answers a run saves, by file name: what the server says about the library
    listings: ClassVar[dict[str, str]]

    def __init__(self, url: str, password: str = "") -> None:
        """Take the URL labctl reaches the server on and the password of its user, if it has one."""
        self._url = url
        self._password = password

    @classmethod
    @abstractmethod
    def service(cls) -> dict[str, Any]:
        """Return the compose settings only this server needs."""

    @staticmethod
    @abstractmethod
    def items(listing: Any) -> dict[str, dict[str, Any]]:
        """Return the items of a saved listing by the id Music Assistant knows them under."""

    @abstractmethod
    def setups(self) -> tuple[dict[str, dict[str, Any]], ...]:
        """Return the answers to Music Assistant's setup flow, by step, per provider instance."""

    @abstractmethod
    async def prepare(self, library: MediaLibrary) -> None:
        """Set the empty server up with the media library and wait until it scanned every track."""

    @abstractmethod
    async def version(self) -> str:
        """Return the version the server reports."""

    @classmethod
    def album_artist(cls, album: MediaAlbum) -> str:
        """Return the artist it has an album under."""
        return album.artist

    @classmethod
    def artists(cls, library: MediaLibrary) -> set[str]:
        """Return the artists it lists for the albums of the library."""
        return {cls.album_artist(album) for album in library.albums}

    async def get(self, path: str) -> Any:
        """Return the server's JSON answer to a GET of `path`, a path with its query."""
        return await self._request("GET", path)

    def redact(self, text: str) -> str:
        """Return `text` without the credentials of this client."""
        return text

    def _headers(self) -> dict[str, str]:
        """Return the headers of every request."""
        return {}

    async def _wait_up(self, path: str, answer: bytes = b"") -> None:
        """Wait until the server answers a GET of `path`, with `answer` in it."""
        deadline = time.monotonic() + READY_TIMEOUT_S
        while True:
            try:
                if answer in await self._read("GET", path):
                    return
            except (aiohttp.ClientError, TimeoutError, RuntimeError):
                pass
            if time.monotonic() > deadline:
                raise RuntimeError(f"{self.domain} not up after {READY_TIMEOUT_S:.0f} s")
            await asyncio.sleep(POLL_S)

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        """Return the JSON answer to a request, None for an empty one."""
        answer = await self._read(method, path, **kwargs)
        return json.loads(answer) if answer else None

    async def _read(self, method: str, path: str, **kwargs: Any) -> bytes:
        """Return the body of the answer to a request."""
        async with (
            aiohttp.ClientSession(
                headers=self._headers(),
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S),
            ) as session,
            session.request(method, f"{self._url}{path}", **kwargs) as response,
        ):
            if not response.ok:
                msg = f"{self.domain} answered {response.status} to {method} {path}"
                raise RuntimeError(msg)
            return await response.read()


class Jellyfin(MediaServer):
    """A run's Jellyfin server, talked to over its HTTP API."""

    domain = "jellyfin"
    image = "jellyfin/jellyfin:latest"
    port = 8096
    listings: ClassVar[dict[str, str]] = {
        "artists": "/Artists?fields=ProviderIds",
        "albums": "/Items?recursive=true&includeItemTypes=MusicAlbum&fields=ProviderIds,Path",
        "tracks": "/Items?recursive=true&includeItemTypes=Audio&fields=ProviderIds,Path",
    }

    _user = "lab"
    _client = 'MediaBrowser Client="ma-lab", Device="ma-lab", DeviceId="ma-lab", Version="1"'
    _token: str | None = None

    @classmethod
    def service(cls) -> dict[str, Any]:
        """Return a password for the run, and no internet names."""
        return {
            "environment": {PASSWORD_ENV: secrets.token_urlsafe(16)},
            # what it reports then comes from the files alone, and its scan does not wait for the
            # answers of online services
            "dns": ["127.0.0.1"],
        }

    @staticmethod
    def items(listing: Any) -> dict[str, dict[str, Any]]:
        """Return the items of a saved listing by the id Music Assistant knows them under."""
        return {item["Id"]: item for item in listing["Items"]}

    def setups(self) -> tuple[dict[str, dict[str, Any]], ...]:
        """Return the answers of the one provider instance, which logs in with the password."""
        user = {
            "url": f"http://{self.domain}:{self.port}",
            "username": self._user,
            "password": self._password,
        }
        return ({"auth_method": {"auth_method": "password"}, "user": user},)

    async def prepare(self, library: MediaLibrary) -> None:
        """Set the empty server up with the media library and wait until it scanned every track."""
        # its API refuses requests while it starts
        await self._wait_up("/health", b"Healthy")
        # creates the first user, which the POST below renames
        await self._request("GET", "/Startup/User")
        user = {"Name": self._user, "Password": self._password}
        await self._request("POST", "/Startup/User", json=user)
        await self._request("POST", "/Startup/Complete")
        await self._login()
        await self._request(
            "POST",
            "/Library/VirtualFolders",
            params={"name": "Music", "collectionType": "music", "paths": MUSIC_MOUNT},
            json={},
        )
        # completing the setup starts a scan, and while one runs Jellyfin drops the scan
        # `refreshLibrary` asks for; this request replaces the running one
        await self._request("POST", "/Library/Refresh")
        await self._wait_scanned(len(library.tracks))

    async def version(self) -> str:
        """Return the version the server reports."""
        version: str = (await self._request("GET", "/System/Info/Public"))["Version"]
        return version

    @classmethod
    def artists(cls, library: MediaLibrary) -> set[str]:
        """Return the artists of the tracks, the ones Music Assistant takes over from it."""
        return {track.artist for track in library.tracks}

    async def get(self, path: str) -> Any:
        """Return the server's JSON answer to a GET of `path`, a path with its query."""
        if self._token is None:
            await self._login()
        return await super().get(path)

    def redact(self, text: str) -> str:
        """Return `text` without the password and access token of this client."""
        for secret in filter(None, (self._password, self._token)):
            text = text.replace(secret, "***")
        return text

    async def _login(self) -> None:
        """Get the access token the later requests carry."""
        login = {"Username": self._user, "Pw": self._password}
        answer = await self._request("POST", "/Users/AuthenticateByName", json=login)
        self._token = answer["AccessToken"]

    async def _wait_scanned(self, track_count: int) -> None:
        """Wait until the library scan has ended with `track_count` tracks."""
        deadline = time.monotonic() + SCAN_TIMEOUT_S
        while True:
            # the tracks show up early in the scan, their album and artists only once it ends
            tasks = await self.get("/ScheduledTasks")
            idle = all(t["State"] == "Idle" for t in tasks if t["Key"] == "RefreshLibrary")
            count = (await self.get(self.listings["tracks"]))["TotalRecordCount"]
            if idle and count == track_count:
                return
            if time.monotonic() > deadline:
                state = "ended" if idle else "still runs"
                msg = (
                    f"{self.domain} has {count} of {track_count} tracks and its scan {state}"
                    f" after {SCAN_TIMEOUT_S:.0f} s"
                )
                raise RuntimeError(msg)
            await asyncio.sleep(POLL_S)

    def _headers(self) -> dict[str, str]:
        """Name the client, with its access token once it logged in."""
        token = f', Token="{self._token}"' if self._token else ""
        return {"Authorization": self._client + token}


class Plex(MediaServer):
    """A run's Plex server, without a Plex account: anyone on the run's network is its owner."""

    domain = "plex"
    image = "plexinc/pms-docker:latest"
    port = 32400
    # a new server numbers its libraries from 1, in the order `prepare` adds them
    listings: ClassVar[dict[str, str]] = {
        "artists": "/library/sections/1/all?type=8&includeGuids=1",
        "albums": "/library/sections/1/all?type=9&includeGuids=1",
        "tracks": "/library/sections/1/all?type=10&includeGuids=1",
        "audiobooks": "/library/sections/2/all?type=9&includeGuids=1",
        "chapters": "/library/sections/2/all?type=10&includeGuids=1",
    }

    # libraries by name: the directory each one scans, also Music Assistant's name for its type
    _sections: ClassVar[dict[str, str]] = {"Music": MUSIC_DIR, "Audiobooks": AUDIOBOOKS_DIR}
    _online_line = b"cloud provider (Metadata) is online and available"

    @classmethod
    def service(cls) -> dict[str, Any]:
        """Return a server that takes the private networks of Docker for its owner."""
        return {
            "environment": {"ALLOWED_NETWORKS": "172.16.0.0/12,192.168.0.0/16,10.0.0.0/8"},
            # the name of the server, which Music Assistant puts before that of a library
            "hostname": cls.domain,
        }

    @staticmethod
    def items(listing: Any) -> dict[str, dict[str, Any]]:
        """Return the items of a saved listing by the id Music Assistant knows them under."""
        items = listing["MediaContainer"].get("Metadata", ())
        return {f"/library/metadata/{item['ratingKey']}": item for item in items}

    def setups(self) -> tuple[dict[str, dict[str, Any]], ...]:
        """Return the answers of a provider instance per library, without signing in."""
        server = {
            "local_server_ip": self.domain,
            "local_server_port": self.port,
            "local_server_ssl": False,
            "local_server_verify_cert": True,
        }
        return tuple(
            {
                "server": server,
                "auth_method": {"auth_method": "local"},
                "library": {"library_id": f"{self.domain} / {name}", "library_type": directory},
            }
            for name, directory in self._sections.items()
        )

    async def prepare(self, library: MediaLibrary) -> None:
        """Set the empty server up with both libraries and wait until it matched them online."""
        await self._wait_online()
        for name, directory in self._sections.items():
            await self._request(
                "POST",
                "/library/sections",
                params={
                    "name": name,
                    "type": "artist",
                    "agent": "tv.plex.agents.music",
                    "scanner": "Plex Music",
                    "language": "en-US",
                    "location": f"{LIBRARY_MOUNT}/{directory}",
                },
            )
        counts = {"tracks": len(library.tracks), "chapters": len(library.audiobook.tracks)}
        await self._wait_scanned(counts)

    async def version(self) -> str:
        """Return the version the server reports."""
        version: str = (await self.get("/identity"))["MediaContainer"]["version"]
        return version

    @classmethod
    def album_artist(cls, album: MediaAlbum) -> str:
        """Return the first of the album's artists, the only one it keeps."""
        return album.artist.split("; ")[0]

    async def _wait_online(self) -> None:
        """Wait until the server can look up music at plex.tv.

        A library added before that keeps what the tags of its files say, without MusicBrainz ids.
        """
        await self._wait_up("/identity")
        deadline = time.monotonic() + ONLINE_TIMEOUT_S
        # only its log tells: the API lists the online agent a few seconds before it works
        while self._online_line not in _unzipped(await self._read("GET", "/diagnostics/logs")):
            if time.monotonic() > deadline:
                msg = (
                    f"{self.domain} got no answer from plex.tv in {ONLINE_TIMEOUT_S:.0f} s; it "
                    "matches its libraries there, so a run needs internet and plex.tv to be up"
                )
                raise RuntimeError(msg)
            await asyncio.sleep(POLL_S)

    async def _wait_scanned(self, counts: dict[str, int]) -> None:
        """Wait until the scans and online lookups have ended with `counts` items by listing."""
        deadline = time.monotonic() + SCAN_TIMEOUT_S
        while True:
            activities = (await self.get("/activities"))["MediaContainer"].get("Activity", ())
            busy = [a["title"] for a in activities if a["type"].startswith("library.update")]
            found = {name: len(self.items(await self.get(self.listings[name]))) for name in counts}
            if not busy and found == counts:
                return
            if time.monotonic() > deadline:
                msg = f"{self.domain} has {found}, not {counts}, after {SCAN_TIMEOUT_S:.0f} s"
                raise RuntimeError(f"{msg}; busy with: {', '.join(busy) or 'nothing'}")
            await asyncio.sleep(POLL_S)

    def _headers(self) -> dict[str, str]:
        """Ask for JSON; the server answers in XML by default."""
        return {"Accept": "application/json"}


def _unzipped(archive: bytes) -> bytes:
    """Return the content of all files of a zip archive."""
    with zipfile.ZipFile(io.BytesIO(archive)) as files:
        return b"".join(files.read(name) for name in files.namelist())


# the media servers by the provider domain --providers takes
MEDIA_SERVERS: dict[str, type[MediaServer]] = {s.domain: s for s in (Jellyfin, Plex)}
