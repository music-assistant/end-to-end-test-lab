"""The Spotify Web API as the account of a music run's server: its Connect devices and playback.

The server's Spotify provider holds the account's access token in memory only. `access_token`
borrows it by running a few lines inside the server process with Python's `sys.remote_exec`;
they hand the token over an abstract unix socket, whose namespace music scenarios share with the
server. The token then stays in the test's memory: never logged, recorded or written to disk.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import aiohttp

from scenarios.checks.containers import run_in

API_URL = "https://api.spotify.com/v1"
MA_PYTHON = "/app/venv/bin/python"
# the server is the first process of its container
MA_PID = 1
TOKEN_TIMEOUT_S = 15.0
HTTP_TIMEOUT_S = 15.0

# Runs in the server container: writes the script below to a file and has the server run it.
_LAUNCHER = """
import os, sys, tempfile
socket_name, instance_id, script = sys.argv[1:4]
fd, path = tempfile.mkstemp(prefix="lab-", suffix=".py")
names = f"_LAB_SOCKET = {socket_name!r}\\n_LAB_INSTANCE = {instance_id!r}\\n_LAB_PATH = {path!r}\\n"
os.write(fd, (names + script).encode())
os.close(fd)
sys.remote_exec(int(sys.argv[4]), path)
"""
# Runs inside the server process, on its main thread: sends the provider's current access
# token, refreshed first if it is about to expire, or the error that prevented that.
_SCRIPT = """
import asyncio, json, os, sys, threading
os.unlink(_LAB_PATH)


async def _lab_send_token(mass):
    try:
        provider = mass.get_provider(_LAB_INSTANCE)
        payload = {"token": (await provider.login())["access_token"]}
    except Exception as err:
        payload = {"error": f"{type(err).__name__}: {err}"}
    _, writer = await asyncio.open_unix_connection("\\0" + _LAB_SOCKET)
    writer.write(json.dumps(payload).encode() + b"\\n")
    await writer.drain()
    writer.close()


def _lab_find_mass():
    # the server's main() holds it as a local; gc.get_objects() misses it once gc.freeze() ran
    frame = sys._current_frames()[threading.main_thread().ident]
    while frame is not None:
        for value in frame.f_locals.values():
            if type(value).__name__ == "MusicAssistant":
                return value
        frame = frame.f_back
    raise LookupError("no MusicAssistant instance on the main thread's stack")


_lab_mass = _lab_find_mass()
_lab_mass.loop.call_soon_threadsafe(
    lambda mass=_lab_mass: mass.loop.create_task(_lab_send_token(mass))
)
"""


async def access_token(instance_id: str) -> str:
    """Return the access token the server's Spotify provider `instance_id` holds now."""
    socket_name = f"lab-spotify-{uuid.uuid4().hex}"
    received: asyncio.Future[dict[str, str]] = asyncio.get_running_loop().create_future()

    async def receive(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        line = await reader.readline()
        writer.close()
        if not received.done():
            received.set_result(json.loads(line))

    server = await asyncio.start_unix_server(receive, path=f"\0{socket_name}")
    try:
        command = [MA_PYTHON, "-c", _LAUNCHER, socket_name, instance_id, _SCRIPT, str(MA_PID)]
        await run_in("ma", command)
        async with asyncio.timeout(TOKEN_TIMEOUT_S):
            payload = await received
    finally:
        server.close()
    if "error" in payload:
        raise AssertionError(
            f"the server could not hand over its Spotify token: {payload['error']}"
        )
    return payload["token"]


async def devices(token: str) -> list[dict[str, Any]]:
    """Return the account's Spotify Connect devices: `id`, `name`, `is_active` and more."""
    body = await _request(token, "GET", "me/player/devices")
    result: list[dict[str, Any]] = body["devices"]
    return result


async def play(token: str, device_id: str, uri: str) -> None:
    """Play a track on a device, as picking a song in the app with that device selected does."""
    await _request(token, "PUT", f"me/player/play?device_id={device_id}", {"uris": [uri]})


async def _request(
    token: str, method: str, path: str, body: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Call the Web API and return its JSON answer, empty for none; fail on an error status."""
    headers = {"Authorization": f"Bearer {token}"}
    timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_S)
    async with (
        aiohttp.ClientSession(timeout=timeout) as session,
        session.request(method, f"{API_URL}/{path}", headers=headers, json=body) as response,
    ):
        text = await response.text()
        if response.status >= 400:
            raise AssertionError(f"Spotify {method} {path}: {response.status} {text[:300]}")
        answer: dict[str, Any] = json.loads(text) if text else {}
        return answer
