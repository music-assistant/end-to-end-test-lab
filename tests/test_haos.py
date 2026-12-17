"""The MA dev app on a session's HAOS VMs, against a fake Home Assistant API."""

import asyncio
import io
import json
import socket
import tarfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from labctl import haos
from labctl.config import BrokerConfig, LabConfig

TOKEN = "lab-token"
# the dev app's options as it comes
DEFAULTS = {"log_level": "info", "server_repo": "", "safe_mode": False}
IMAGE = b"the app's image"


def _tar(files: dict[str, bytes | None], compressed: bool = True) -> bytes:
    """Return a tar of `files`, path to content, None for a directory."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz" if compressed else "w") as tar:
        for path, data in files.items():
            info = tarfile.TarInfo(path)
            if data is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _untar(data: bytes) -> dict[str, bytes | None]:
    """Return the members of a tar, as `_tar` takes them."""
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        return {
            m.name: (f.read() if (f := tar.extractfile(m)) is not None else None)
            for m in tar.getmembers()
        }


def backup(slug: str, app_data: dict[str, bytes], media: dict[str, bytes]) -> bytes:
    """Return a partial backup of the app and /media as Supervisor writes one."""
    meta = {"slug": slug, "name": "x", "type": "partial", "protected": False, "compressed": True}
    app_files: dict[str, bytes | None] = {".": None, "./addon.json": b"{}", "./image.tar": IMAGE}
    app_files["data"] = None
    app_files.update({f"data/{name}": content for name, content in app_data.items()})
    media_files: dict[str, bytes | None] = {".": None}
    media_files.update({f"./{name}": content for name, content in media.items()})
    outer: dict[str, bytes | None] = {
        f"{haos.APP}.tar.gz": _tar(app_files),
        "media.tar.gz": _tar(media_files),
        "./backup.json": json.dumps(meta).encode(),
    }
    return _tar(outer, compressed=False)


class FakeHomeAssistant:
    """Home Assistant with the dev app installed, stopped: WebSocket and REST, with backups."""

    def __init__(self) -> None:
        """Start with the app's default options, an old data dir and nothing in /media."""
        self.options: dict[str, Any] = dict(DEFAULTS)
        self.state = "stopped"
        # the Supervisor calls it got, as (method, endpoint)
        self.calls: list[tuple[str, str]] = []
        self.app_data: dict[str, bytes] = {"settings.json": b'{"old": true}'}
        self.media: dict[str, bytes] = {"holiday.jpg": b"jpg"}
        self.backups: dict[str, bytes] = {}
        self.restored: list[tuple[str, dict[str, Any]]] = []
        # Supervisor's /info says "startup" this many times before "running"
        self.startup_infos = 0
        # this many /info calls close the socket instead, as a restarting Home Assistant does
        self.drop_infos = 0

    async def handle(self, request: web.Request) -> web.WebSocketResponse:
        """Log the client in with TOKEN, then answer each Supervisor call."""
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"type": "auth_required"})
        if (await ws.receive_json())["access_token"] != TOKEN:
            await ws.send_json({"type": "auth_invalid"})
            return ws
        await ws.send_json({"type": "auth_ok"})
        async for msg in ws:
            call = msg.json()
            self.calls.append((call["method"], call["endpoint"]))
            if call["endpoint"] == "/info" and self.drop_infos > 0:
                self.drop_infos -= 1
                await ws.close()
                return ws
            result = self._call(call["method"], call["endpoint"], call.get("data"))
            await ws.send_json(
                {"id": call["id"], "type": "result", "success": True, "result": result}
            )
        return ws

    def _call(self, method: str, endpoint: str, data: dict[str, Any] | None) -> Any:
        if endpoint == "/info":
            self.startup_infos -= 1
            return {
                "supervisor": "2026.12.1",
                "state": "startup" if self.startup_infos >= 0 else "running",
            }
        if endpoint == "/backups/new/partial":
            slug = f"base{len(self.backups)}"
            media = self.media if "media" in data["folders"] else {}  # type: ignore[index]
            self.backups[slug] = backup(slug, self.app_data, media)
            return {"slug": slug}
        if endpoint.startswith("/backups/") and endpoint.endswith("/restore/partial"):
            slug = endpoint.split("/")[2]
            self.restored.append((slug, dict(data or {})))
            outer = _untar(self.backups[slug])
            app = _untar(outer[f"{haos.APP}.tar.gz"] or b"")
            self.app_data = {
                name.removeprefix("data/"): content
                for name, content in app.items()
                if name.startswith("data/") and content is not None
            }
            if "media" in (data or {}).get("folders", []):
                self.media = {
                    name.removeprefix("./"): content
                    for name, content in _untar(outer["media.tar.gz"] or b"").items()
                    if content is not None
                }
            return None
        if method == "delete" and endpoint.startswith("/backups/"):
            self.backups.pop(endpoint.split("/")[2], None)
            return None
        if endpoint == f"/addons/{haos.APP}/options":
            self.options = data["options"]  # type: ignore[index]
        elif endpoint == f"/addons/{haos.APP}/stop":
            self.state = "stopped"
        elif method == "post":
            self.state = "started"
        info = {"name": "Music Assistant DEV SERVER", "version": "2.11.0"}
        return {**info, "state": self.state, "options": self.options}

    async def download(self, request: web.Request) -> web.Response:
        """Serve a backup file."""
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        return web.Response(body=self.backups[request.match_info["slug"]])

    async def upload(self, request: web.Request) -> web.Response:
        """Store an uploaded backup under the slug in its backup.json."""
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        field = await (await request.multipart()).next()
        data = await field.read()  # type: ignore[union-attr]
        slug = json.loads(_untar(data)["./backup.json"] or b"")["slug"]
        self.backups[slug] = data
        return web.json_response({"result": "ok", "data": {"slug": slug}})


@pytest.fixture
async def home_assistant(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[FakeHomeAssistant]:
    """Serve a fake Home Assistant as this session's haos:1."""
    fake = FakeHomeAssistant()
    app = web.Application(client_max_size=1 << 30)
    app.router.add_get("/api/websocket", fake.handle)
    app.router.add_get("/api/hassio/backups/{slug}/download", fake.download)
    app.router.add_post("/api/hassio/backups/new/upload", fake.upload)
    async with TestServer(app) as server:
        monkeypatch.setenv("LAB_HAOS_1", "127.0.0.1")
        monkeypatch.setattr(haos, "PORT", server.port)
        yield fake


@pytest.fixture
def config(tmp_path: Path) -> LabConfig:
    """Return a lab rooted in a temp dir, with the HAOS token."""
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "haos-token").write_text(f"{TOKEN}\n")
    broker = BrokerConfig(tmp_path / "sock", tmp_path / "state.json", 1, 120, 30)
    return LabConfig(tmp_path, broker, tmp_path / "server.git", "upstream", {})


async def test_run_ref(home_assistant: FakeHomeAssistant, config: LabConfig) -> None:
    """The dev app gets the ref as its server and starts, keeping its other options."""
    info = await haos.run_ref(config, 1, "pr/2817")
    assert info["state"] == "started"
    assert home_assistant.options == {**DEFAULTS, "server_repo": "pr-2817"}
    assert home_assistant.calls[-2] == ("post", f"/addons/{haos.APP}/start")

    await haos.run_ref(config, 1, "dev")
    assert home_assistant.options["server_repo"] == "dev"
    assert home_assistant.calls[-2] == ("post", f"/addons/{haos.APP}/restart")


async def test_refused_token(home_assistant: FakeHomeAssistant, config: LabConfig) -> None:
    """A token Home Assistant refuses fails the call before anything changes."""
    (config.root / "secrets" / "haos-token").write_text("old-token\n")
    with pytest.raises(haos.HaosError, match="refused the token"):
        await haos.run_ref(config, 1, "dev")
    assert home_assistant.calls == []


def test_no_such_haos(config: LabConfig) -> None:
    """A slot the session does not hold has no address."""
    with pytest.raises(haos.HaosError, match="no haos:2"):
        haos.address(2)


async def test_waits_for_a_booting_haos(monkeypatch: pytest.MonkeyPatch, config: LabConfig) -> None:
    """With a boot timeout, Home Assistant that does not answer yet is tried again."""
    monkeypatch.setattr(haos, "BOOT_POLL_S", 0.05)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(haos, "PORT", port)
    fake = FakeHomeAssistant()
    app = web.Application()
    app.router.add_get("/api/websocket", fake.handle)

    async def boot_late() -> TestServer:
        await asyncio.sleep(0.3)
        server = TestServer(app, port=port)
        await server.start_server()
        return server

    booting = asyncio.create_task(boot_late())
    async with haos.HomeAssistant("127.0.0.1", TOKEN, boot_timeout=10) as home:
        await haos.start(home, "dev", None)
    await (await booting).close()
    assert fake.state == "started"


async def test_unreachable_haos(monkeypatch: pytest.MonkeyPatch) -> None:
    """Home Assistant that does not answer within the boot timeout fails the call."""
    monkeypatch.setattr(haos, "BOOT_POLL_S", 0.05)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        monkeypatch.setattr(haos, "PORT", probe.getsockname()[1])
    with pytest.raises(haos.HaosError, match="cannot reach haos:1"):
        async with haos.HomeAssistant("127.0.0.1", TOKEN, boot_timeout=0.2):
            pass


async def test_a_login_that_stalls(monkeypatch: pytest.MonkeyPatch) -> None:
    """Home Assistant that takes the socket but never asks for the token fails the login."""
    monkeypatch.setattr(haos, "LOGIN_TIMEOUT_S", 0.2)

    async def silent(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await asyncio.sleep(5)
        return ws

    app = web.Application()
    app.router.add_get("/api/websocket", silent)
    async with TestServer(app) as server:
        monkeypatch.setattr(haos, "PORT", server.port)
        with pytest.raises(haos.HaosError, match="cannot reach haos:1: TimeoutError"):
            async with haos.HomeAssistant("127.0.0.1", TOKEN):
                pass


async def test_wait_running_logs_in_again(
    home_assistant: FakeHomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Home Assistant that closes the socket while Supervisor starts up gets a new login."""
    monkeypatch.setattr(haos, "BOOT_POLL_S", 0.01)
    home_assistant.drop_infos = 1
    async with haos.HomeAssistant("127.0.0.1", TOKEN) as home:
        await haos.wait_running(home, timeout=5)
        assert not home.closed
    assert home_assistant.calls == [("get", "/info")] * 2


async def test_wait_running(
    home_assistant: FakeHomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Supervisor still starting up is asked again until it runs, or until the timeout."""
    monkeypatch.setattr(haos, "BOOT_POLL_S", 0.01)
    home_assistant.startup_infos = 2
    async with haos.HomeAssistant("127.0.0.1", TOKEN) as home:
        await haos.wait_running(home, timeout=5)
    assert home_assistant.calls == [("get", "/info")] * 3

    home_assistant.startup_infos = 1000
    async with haos.HomeAssistant("127.0.0.1", TOKEN) as home:
        with pytest.raises(haos.HaosError, match="did not finish starting up .*: startup"):
            await haos.wait_running(home, timeout=0.1)


async def test_start_with_a_frontend(home_assistant: FakeHomeAssistant, config: LabConfig) -> None:
    """A frontend ref goes into the app's frontend option; None keeps an option, "" clears it."""
    async with haos.HomeAssistant("127.0.0.1", TOKEN) as home:
        await haos.start(home, None, "pr/412")
        assert home_assistant.options == {**DEFAULTS, "frontend_repo": "pr-412"}
        await haos.start(home, "dev", None)
        assert home_assistant.options == {
            **DEFAULTS,
            "server_repo": "dev",
            "frontend_repo": "pr-412",
        }
        await haos.start(home, "dev", "")
    assert home_assistant.options == {**DEFAULTS, "server_repo": "dev"}


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """Return a data dir for the app."""
    data = tmp_path / "data"
    (data / "spotify").mkdir(parents=True)
    (data / "settings.json").write_text('{"onboard_done": true}')
    (data / "spotify" / "credentials").write_text("librespot")
    return data


@pytest.fixture
def tones(tmp_path: Path) -> Path:
    """Return a tone library."""
    library = tmp_path / "tones" / "Lab Artist"
    library.mkdir(parents=True)
    (library / "01 - Tone.flac").write_bytes(b"flac")
    return tmp_path / "tones"


def test_repack(tmp_path: Path, data_dir: Path, tones: Path) -> None:
    """A repacked backup has our data dir and tones under a new slug, and no image."""
    base = tmp_path / "base.tar"
    base.write_bytes(backup("base0", {"settings.json": b"old", "old.db": b"x"}, {"a.jpg": b"j"}))
    out = tmp_path / "out.tar"

    slug = haos.repack(base, out, data_dir, tones)

    outer = _untar(out.read_bytes())
    assert json.loads(outer["./backup.json"] or b"")["slug"] == slug != "base0"
    app = _untar(outer[f"{haos.APP}.tar.gz"] or b"")
    assert "./image.tar" not in app
    assert app["./addon.json"] == b"{}"
    assert app["data/settings.json"] == b'{"onboard_done": true}'
    assert app["data/spotify/credentials"] == b"librespot"
    assert "data/old.db" not in app
    media = _untar(outer["media.tar.gz"] or b"")
    assert media[f"./{haos.MEDIA_FOLDER}/Lab Artist/01 - Tone.flac"] == b"flac"
    assert "./a.jpg" not in media
    with (
        tarfile.open(out) as tar,
        tarfile.open(fileobj=tar.extractfile(f"{haos.APP}.tar.gz"), mode="r:gz") as inner,
    ):
        assert inner.getmember("data/settings.json").uid == 0


def test_repack_keeps_media(tmp_path: Path, data_dir: Path) -> None:
    """Without a tone library the backup keeps the media it had."""
    base = tmp_path / "base.tar"
    base.write_bytes(backup("base0", {}, {"a.jpg": b"j"}))
    out = tmp_path / "out.tar"
    haos.repack(base, out, data_dir, None)
    assert _untar(_untar(out.read_bytes())["media.tar.gz"] or b"")["./a.jpg"] == b"j"


async def test_seed(
    home_assistant: FakeHomeAssistant, tmp_path: Path, data_dir: Path, tones: Path
) -> None:
    """Seeding restores our data dir and tones into the stopped app and removes the backups."""
    home_assistant.state = "started"
    work = tmp_path / "work"
    work.mkdir()
    async with haos.HomeAssistant("127.0.0.1", TOKEN) as home:
        await haos.seed(home, work, data_dir, tones)

    assert home_assistant.calls[1] == ("post", f"/addons/{haos.APP}/stop")
    assert home_assistant.app_data == {
        "settings.json": b'{"onboard_done": true}',
        "spotify/credentials": b"librespot",
    }
    assert home_assistant.media == {f"{haos.MEDIA_FOLDER}/Lab Artist/01 - Tone.flac": b"flac"}
    ((slug, restore),) = home_assistant.restored
    assert restore == {"addons": [haos.APP], "folders": ["media"], "homeassistant": False}
    assert home_assistant.backups == {}
    assert list(work.iterdir()) == []


async def test_settings(home_assistant: FakeHomeAssistant, tmp_path: Path) -> None:
    """The app's settings read back from a backup, once the app has stopped."""
    home_assistant.state = "started"
    home_assistant.app_data = {"settings.json": b'{"encryption_key": "k"}'}
    async with haos.HomeAssistant("127.0.0.1", TOKEN) as home:
        assert await haos.settings(home, tmp_path) == {"encryption_key": "k"}
    assert home_assistant.state == "stopped"
    assert home_assistant.backups == {}
