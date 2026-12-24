"""The media servers `--providers` names: a throwaway container per run with the media library."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import aiohttp

# where a media server's container sees the media library
LIBRARY_MOUNT = "/media"
# environment variable of the container the run keeps the server's generated password in
PASSWORD_ENV = "LAB_MEDIA_PASSWORD"
READY_TIMEOUT_S = 120.0
SCAN_TIMEOUT_S = 180.0
REQUEST_TIMEOUT_S = 30.0
POLL_S = 0.5


class Jellyfin:
    """A run's Jellyfin server, talked to over its HTTP API."""

    domain = "jellyfin"
    # follows the stable releases; `[images] jellyfin` in lab.toml overrides it
    image = "jellyfin/jellyfin:latest"
    port = 8096
    # requests whose answers a run saves, by file name: what the server says about the library
    listings = {
        "artists": "/Artists?fields=ProviderIds",
        "albums": "/Items?recursive=true&includeItemTypes=MusicAlbum&fields=ProviderIds,Path",
        "tracks": "/Items?recursive=true&includeItemTypes=Audio&fields=ProviderIds,Path",
    }

    _user = "lab"
    _client = 'MediaBrowser Client="ma-lab", Device="ma-lab", DeviceId="ma-lab", Version="1"'

    def __init__(self, url: str, password: str) -> None:
        """Take the URL labctl reaches the server on and the password of its one user."""
        self._url = url
        self._password = password
        self._token: str | None = None

    @staticmethod
    def items(listing: Any) -> dict[str, dict[str, Any]]:
        """Return the items of a saved listing by the id Music Assistant knows them under."""
        return {item["Id"]: item for item in listing["Items"]}

    def setup_values(self) -> dict[str, dict[str, Any]]:
        """Return the answers to Music Assistant's setup flow for this server, by step."""
        return {
            "auth_method": {"auth_method": "password"},
            "user": {
                "url": f"http://{self.domain}:{self.port}",
                "username": self._user,
                "password": self._password,
            },
        }

    async def prepare(self, track_count: int) -> None:
        """Set the empty server up with the media library and wait until it scanned every track."""
        await self._wait_healthy()
        # creates the first user, which the POST below renames
        await self._request("GET", "/Startup/User")
        user = {"Name": self._user, "Password": self._password}
        await self._request("POST", "/Startup/User", json=user)
        await self._request("POST", "/Startup/Complete")
        await self._login()
        await self._request(
            "POST",
            "/Library/VirtualFolders",
            params={"name": "Music", "collectionType": "music", "paths": LIBRARY_MOUNT},
            json={},
        )
        # completing the setup starts a scan, and while one runs Jellyfin drops the scan
        # `refreshLibrary` asks for; this request replaces the running one
        await self._request("POST", "/Library/Refresh")
        await self._wait_scanned(track_count)

    async def version(self) -> str:
        """Return the version the server reports."""
        version: str = (await self._request("GET", "/System/Info/Public"))["Version"]
        return version

    async def get(self, path: str) -> Any:
        """Return the server's JSON answer to a GET of `path`, a path with its query."""
        if self._token is None:
            await self._login()
        return await self._request("GET", path)

    def redact(self, text: str) -> str:
        """Return `text` without the password and access token of this client."""
        for secret in filter(None, (self._password, self._token)):
            text = text.replace(secret, "***")
        return text

    async def _wait_healthy(self) -> None:
        """Wait until the server has started; its API refuses requests before that."""
        try:
            async with aiohttp.ClientSession() as session, asyncio.timeout(READY_TIMEOUT_S):
                while True:
                    try:
                        async with session.get(f"{self._url}/health") as response:
                            if await response.text() == "Healthy":
                                return
                    except aiohttp.ClientError:
                        pass
                    await asyncio.sleep(POLL_S)
        except TimeoutError:
            msg = f"{self.domain} not healthy after {READY_TIMEOUT_S:.0f} s"
            raise RuntimeError(msg) from None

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

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        """Return the JSON answer to a request, None for an empty one."""
        token = f', Token="{self._token}"' if self._token else ""
        async with (
            aiohttp.ClientSession(
                headers={"Authorization": self._client + token},
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S),
            ) as session,
            session.request(method, f"{self._url}{path}", **kwargs) as response,
        ):
            if not response.ok:
                msg = f"{self.domain} answered {response.status} to {method} {path}"
                raise RuntimeError(msg)
            return await response.json(content_type=None) if await response.read() else None


# the media servers by the provider domain --providers takes
MEDIA_SERVERS = {Jellyfin.domain: Jellyfin}
