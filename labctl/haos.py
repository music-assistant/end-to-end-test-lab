"""The HAOS VMs of a session, and the Music Assistant dev app on them.

A session's container has the address of each of its HAOS VMs as `LAB_HAOS_<slot>`. The owner of
the bench's HAOS template has a long-lived access token in `secrets/haos-token` under the lab
root. The dev app runs the server and frontend its `server_repo` and `frontend_repo` options name,
through the Supervisor API that Home Assistant's WebSocket API passes on.

`seed` gives the app a data dir and the tone library through a Supervisor backup, as Home
Assistant's API has no other way into an app's data dir or the media folder: it takes a partial
backup of the app and /media, swaps in our data dir and media, uploads that as a new backup and
restores it. `settings` reads the app's settings back the same way.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import secrets
import tarfile
import time
from pathlib import Path
from types import TracebackType
from typing import IO, Any

import aiohttp

from labctl.config import LabConfig

# the MA dev app, from https://github.com/music-assistant/home-assistant-addon
APP = "d5369777_music_assistant_dev"
# Home Assistant's port under Supervisor
PORT = 80
# the server's own port; the app runs on the VM's network
MA_PORT = 8095
# the folder of /media that holds the tone library, as the app sees it
MEDIA_FOLDER = "lab-tones"
# a partial backup of the app, whose image is built locally, took 63 s on a nested bench
BACKUP_TIMEOUT_S = 900
# the app's start returns before it installs the refs; a restart can take a while to stop it
START_TIMEOUT_S = 300
# a session is ready once its HAOS VMs have an address; Home Assistant and Supervisor come later
BOOT_TIMEOUT_S = 600
BOOT_POLL_S = 5
# one login: the WebSocket handshake and the auth exchange
LOGIN_TIMEOUT_S = 30
# how much longer than Supervisor's own timeout a call may take to come back
CALL_MARGIN_S = 30
# a member of a backup: the app's tar holds `data/` and its image, `media.tar.gz` the folder
APP_TAR = f"{APP}.tar.gz"
MEDIA_TAR = "media.tar.gz"
BACKUP_JSON = "backup.json"
CHUNK = 1 << 20


class HaosError(RuntimeError):
    """A HAOS VM cannot be reached or refused a call."""


def address(slot: int) -> str:
    """Return the address of this session's HAOS VM `slot`."""
    if not (value := os.environ.get(f"LAB_HAOS_{slot}")):
        msg = f"this session has no haos:{slot}"
        raise HaosError(msg)
    return value


def server_repo(ref: str) -> str:
    """Return the dev app's `server_repo` or `frontend_repo` for a ref; `pr/<n>` is `pr-<n>`."""
    return f"pr-{ref.removeprefix('pr/')}" if ref.startswith("pr/") else ref


def token(config: LabConfig) -> str:
    """Return the long-lived access token of the HAOS template's owner."""
    return (config.root / "secrets" / "haos-token").read_text().strip()


class HomeAssistant:
    """Home Assistant on a HAOS VM as the template's owner: its WebSocket and REST API."""

    def __init__(
        self, host: str, access_token: str, slot: int = 1, boot_timeout: float = 0
    ) -> None:
        """Talk to Home Assistant at `host`, HAOS VM `slot` of the session.

        With `boot_timeout`, entering waits that long for a VM that is still booting.
        """
        self.host = host
        self.slot = slot
        self._token = access_token
        self._boot_timeout = boot_timeout
        self._http: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._call_id = 0

    @property
    def url(self) -> str:
        """Return Home Assistant's base URL."""
        return f"http://{self.host}:{PORT}"

    async def __aenter__(self) -> HomeAssistant:
        """Log in to the WebSocket API, once Home Assistant answers."""
        self._http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, connect=30))
        try:
            await self._connect(time.monotonic() + self._boot_timeout)
        except BaseException:
            if self._ws is not None:
                await self._ws.close()
            await self._http.close()
            raise
        return self

    @property
    def closed(self) -> bool:
        """Return whether the WebSocket is gone, as when Home Assistant restarts."""
        return self._ws is None or self._ws.closed

    async def reconnect(self, timeout: float) -> None:
        """Log in again on a new WebSocket, waiting up to `timeout` for Home Assistant."""
        await self._connect(time.monotonic() + timeout)

    async def _connect(self, deadline: float) -> None:
        """Log in, trying again until `deadline` while Home Assistant does not answer."""
        assert self._http is not None
        while True:
            if self._ws is not None:
                await self._ws.close()
                self._ws = None
            try:
                async with asyncio.timeout(LOGIN_TIMEOUT_S):
                    await self._login(self._http)
            except (aiohttp.ClientError, TypeError, TimeoutError) as err:
                # TypeError: the socket closed before the auth exchange, as during a start
                if time.monotonic() < deadline:
                    await asyncio.sleep(BOOT_POLL_S)
                    continue
                msg = f"cannot reach haos:{self.slot}: {str(err) or type(err).__name__}"
                raise HaosError(msg) from err
            return

    async def _login(self, http: aiohttp.ClientSession) -> None:
        self._ws = await http.ws_connect(f"{self.url}/api/websocket", max_msg_size=0)
        await self._ws.receive_json()
        await self._ws.send_json({"type": "auth", "access_token": self._token})
        if (await self._ws.receive_json())["type"] != "auth_ok":
            msg = f"haos:{self.slot} refused the token"
            raise HaosError(msg)

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Close the connections."""
        if self._ws is not None:
            await self._ws.close()
        if self._http is not None:
            await self._http.close()

    async def supervisor(
        self,
        method: str,
        endpoint: str,
        data: dict[str, Any] | None = None,
        timeout: float = 60,
    ) -> Any:
        """Call the Supervisor API through Home Assistant and return its result."""
        ws = self._ws
        if ws is None or ws.closed:
            msg = f"haos:{self.slot} closed the connection before {method} {endpoint}"
            raise HaosError(msg)
        self._call_id += 1
        try:
            async with asyncio.timeout(timeout + CALL_MARGIN_S):
                return await _supervisor(ws, self._call_id, method, endpoint, data, timeout)
        except (aiohttp.ClientError, TypeError, OSError) as err:
            # TypeError: the socket closed under the call; OSError covers the timeout. Either
            # way the socket is no good any more, so `closed` says to log in again.
            await ws.close()
            reason = str(err) or type(err).__name__
            msg = f"haos:{self.slot} dropped the call {method} {endpoint}: {reason}"
            raise HaosError(msg) from err

    async def download(self, endpoint: str, dest: Path) -> None:
        """Save what Supervisor's REST `endpoint` returns, as Home Assistant passes it on."""
        assert self._http is not None
        url = f"{self.url}/api/hassio{endpoint}"
        async with self._http.get(url, headers=self._auth()) as response:
            if not response.ok:
                msg = f"haos:{self.slot} answered {response.status} to GET {endpoint}"
                raise HaosError(msg)
            with dest.open("wb") as file:
                async for chunk in response.content.iter_chunked(CHUNK):
                    file.write(chunk)

    async def upload_backup(self, path: Path) -> str:
        """Upload a backup file and return the slug Supervisor stored it under."""
        assert self._http is not None
        form = aiohttp.FormData()
        with path.open("rb") as file:
            form.add_field("file", file, filename=path.name, content_type="application/x-tar")
            url = f"{self.url}/api/hassio/backups/new/upload"
            async with self._http.post(url, headers=self._auth(), data=form) as response:
                text = await response.text()
        if not response.ok:
            msg = f"haos:{self.slot} answered {response.status} to the backup upload: {text[:200]}"
            raise HaosError(msg)
        slug: str = json.loads(text)["data"]["slug"]
        return slug

    def _auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}


async def wait_running(home: HomeAssistant, timeout: float = BOOT_TIMEOUT_S) -> None:
    """Wait until Supervisor has started up; it refuses backups and restores before that."""
    deadline = time.monotonic() + timeout
    state = "unknown"
    while time.monotonic() < deadline:
        try:
            info = await home.supervisor("get", "/info")
        except HaosError as err:
            # Home Assistant answers before Supervisor's API is up, and may restart meanwhile
            state = str(err)
            if home.closed:
                await home.reconnect(max(deadline - time.monotonic(), 0))
                continue
        else:
            if (state := info.get("state", "running")) == "running":
                return
        await asyncio.sleep(BOOT_POLL_S)
    msg = f"haos:{home.slot} did not finish starting up within {timeout:g} s: {state}"
    raise HaosError(msg)


async def run_ref(config: LabConfig, slot: int, ref: str) -> dict[str, Any]:
    """Start or restart the dev app on HAOS VM `slot` with the server at `ref`; return its info."""
    async with HomeAssistant(address(slot), token(config), slot) as home:
        return await start(home, ref, None)


async def start(home: HomeAssistant, server: str | None, frontend: str | None) -> dict[str, Any]:
    """Start or restart the dev app on a server and frontend ref; None keeps an option as it is.

    An empty frontend clears that option, so the app runs the frontend the server pins.

    Returns the app's info once Supervisor has started it; the app then installs the refs before
    the server answers.
    """
    info = await home.supervisor("get", f"/addons/{APP}/info")
    options = dict(info["options"])
    if server is not None:
        options["server_repo"] = server_repo(server)
    if frontend == "":
        options.pop("frontend_repo", None)
    elif frontend is not None:
        options["frontend_repo"] = server_repo(frontend)
    await home.supervisor("post", f"/addons/{APP}/options", {"options": options})
    action = "restart" if info["state"] == "started" else "start"
    await home.supervisor("post", f"/addons/{APP}/{action}", timeout=START_TIMEOUT_S)
    result: dict[str, Any] = await home.supervisor("get", f"/addons/{APP}/info")
    return result


async def seed(home: HomeAssistant, work: Path, data_dir: Path, media_dir: Path | None) -> None:
    """Make `data_dir` the app's data dir and `media_dir` /media/MEDIA_FOLDER, the app stopped.

    `work` holds the backup files while this runs.
    """
    await stop(home)
    base_slug = await _backup(home, with_media=True)
    base = work / "base.tar"
    seeded = work / "seeded.tar"
    try:
        await home.download(f"/backups/{base_slug}/download", base)
        repack(base, seeded, data_dir, media_dir)
        base.unlink()
        slug = await home.upload_backup(seeded)
        folders = ["media"] if media_dir is not None else []
        restore = {"addons": [APP], "folders": folders, "homeassistant": False}
        await home.supervisor(
            "post", f"/backups/{slug}/restore/partial", restore, timeout=BACKUP_TIMEOUT_S
        )
        await _remove_backup(home, slug)
    finally:
        base.unlink(missing_ok=True)
        seeded.unlink(missing_ok=True)
        await _remove_backup(home, base_slug)


async def settings(home: HomeAssistant, work: Path) -> dict[str, Any]:
    """Stop the app, so it has saved its settings, and return them."""
    await stop(home)
    slug = await _backup(home, with_media=False)
    path = work / "settings.tar"
    try:
        await home.download(f"/backups/{slug}/download", path)
        return read_settings(path)
    finally:
        path.unlink(missing_ok=True)
        await _remove_backup(home, slug)


def repack(base: Path, out: Path, data_dir: Path, media_dir: Path | None) -> str:
    """Write `out`: the backup `base` under a new slug, with `data_dir` as the app's data dir.

    `media_dir` becomes MEDIA_FOLDER in the backup's media, which then holds nothing else; None
    keeps the media of `base`. The app's image stays out, so the restore keeps the image the app
    has installed. Returns the new slug.
    """
    slug = secrets.token_hex(4)
    with tarfile.open(base) as source, tarfile.open(out, "w") as target:
        for member in source.getmembers():
            name = member.name.removeprefix("./")
            if name == APP_TAR:
                data = _app_tar(_extract(source, member), data_dir)
            elif name == MEDIA_TAR and media_dir is not None:
                data = _media_tar(media_dir)
            elif name == BACKUP_JSON:
                meta = json.loads(_extract(source, member).read())
                meta.update(slug=slug, name="lab-haos")
                data = json.dumps(meta, indent=2).encode()
            else:
                data = _extract(source, member).read()
            info = tarfile.TarInfo(member.name)
            info.mtime, info.mode, info.size = member.mtime, member.mode, len(data)
            target.addfile(info, io.BytesIO(data))
    return slug


def read_settings(backup: Path) -> dict[str, Any]:
    """Return the app's settings from a backup of it."""
    with tarfile.open(backup) as outer:
        member = next(m for m in outer.getmembers() if m.name.removeprefix("./") == APP_TAR)
        with tarfile.open(fileobj=_extract(outer, member), mode="r|gz") as inner:
            for entry in inner:
                if entry.name.removeprefix("./") == "data/settings.json":
                    file = inner.extractfile(entry)
                    assert file is not None
                    result: dict[str, Any] = json.loads(file.read())
                    return result
    msg = "the app's backup holds no data/settings.json"
    raise HaosError(msg)


def _app_tar(source: IO[bytes], data_dir: Path) -> bytes:
    """Return the app's tar of a backup with `data_dir` for `data/` and without its image."""
    buffer = io.BytesIO()
    with (
        tarfile.open(fileobj=source, mode="r|gz") as inner,
        tarfile.open(fileobj=buffer, mode="w:gz", compresslevel=1) as target,
    ):
        for entry in inner:
            name = entry.name.removeprefix("./")
            if name in ("data", "image.tar") or name.startswith("data/"):
                continue
            target.addfile(entry, inner.extractfile(entry) if entry.isfile() else None)
        target.add(data_dir, arcname="data", filter=_as_root)
    return buffer.getvalue()


def _media_tar(media_dir: Path) -> bytes:
    """Return a media tar of a backup that holds `media_dir` as MEDIA_FOLDER."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", compresslevel=1, dereference=True) as target:
        root = tarfile.TarInfo(".")
        root.type, root.mode, root.mtime = tarfile.DIRTYPE, 0o755, int(time.time())
        target.addfile(root)
        target.add(media_dir, arcname=f"./{MEDIA_FOLDER}", filter=_as_root)
    return buffer.getvalue()


def _as_root(info: tarfile.TarInfo) -> tarfile.TarInfo:
    """Own a member by root, as the app's files are."""
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    return info


def _extract(tar: tarfile.TarFile, member: tarfile.TarInfo) -> IO[bytes]:
    """Return a member's content; a backup's members are files."""
    file = tar.extractfile(member)
    if file is None:
        msg = f"backup member {member.name} is no file"
        raise HaosError(msg)
    return file


async def stop(home: HomeAssistant) -> None:
    """Stop the dev app if it runs; it saves its settings as it stops."""
    info = await home.supervisor("get", f"/addons/{APP}/info")
    if info["state"] == "started":
        await home.supervisor("post", f"/addons/{APP}/stop", timeout=START_TIMEOUT_S)


async def _backup(home: HomeAssistant, with_media: bool) -> str:
    """Take a partial backup of the app, with /media if asked; return its slug."""
    request = {
        "name": "lab-haos",
        "addons": [APP],
        "folders": ["media"] if with_media else [],
        "homeassistant": False,
        "compressed": True,
    }
    result = await home.supervisor(
        "post", "/backups/new/partial", request, timeout=BACKUP_TIMEOUT_S
    )
    slug: str = result["slug"]
    return slug


async def _remove_backup(home: HomeAssistant, slug: str) -> None:
    """Delete a backup; one left behind goes with the VM."""
    try:
        await home.supervisor("delete", f"/backups/{slug}")
    except HaosError:
        pass


async def _supervisor(
    ws: aiohttp.ClientWebSocketResponse,
    call_id: int,
    method: str,
    endpoint: str,
    data: dict[str, Any] | None = None,
    timeout: float = 60,
) -> Any:
    """Call the Supervisor API through Home Assistant and return its result."""
    message = {
        "id": call_id,
        "type": "supervisor/api",
        "endpoint": endpoint,
        "method": method,
        "timeout": timeout,
    }
    await ws.send_json(message if data is None else {**message, "data": data})
    while (reply := await ws.receive_json()).get("id") != call_id:
        pass
    if not reply["success"]:
        msg = f"{method} {endpoint} failed: {reply['error']['message']}"
        raise HaosError(msg)
    return reply["result"]
