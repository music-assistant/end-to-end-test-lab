"""The HAOS VMs of a session, and the Music Assistant dev app on them.

A session's container has the address of each of its HAOS VMs as `LAB_HAOS_<slot>`. The owner of
the bench's HAOS template has a long-lived access token in `secrets/haos-token` under the lab
root. The dev app runs the server its `server_repo` option names, through the Supervisor API that
Home Assistant's WebSocket API passes on.
"""

from __future__ import annotations

import os
from typing import Any

import aiohttp

from labctl.config import LabConfig

# the MA dev app, from https://github.com/music-assistant/home-assistant-addon
APP = "d5369777_music_assistant_dev"
# Home Assistant's port under Supervisor
PORT = 80


class HaosError(RuntimeError):
    """A HAOS VM cannot be reached or refused a call."""


def address(slot: int) -> str:
    """Return the address of this session's HAOS VM `slot`."""
    if not (value := os.environ.get(f"LAB_HAOS_{slot}")):
        msg = f"this session has no haos:{slot}"
        raise HaosError(msg)
    return value


def server_repo(ref: str) -> str:
    """Return the dev app's `server_repo` for a lab ref, where `pr/<n>` is `pr-<n>`."""
    return f"pr-{ref.removeprefix('pr/')}" if ref.startswith("pr/") else ref


async def run_ref(config: LabConfig, slot: int, ref: str) -> dict[str, Any]:
    """Start or restart the dev app on HAOS VM `slot` with the server at `ref`; return its info."""
    token = (config.root / "secrets" / "haos-token").read_text().strip()
    url = f"http://{address(slot)}:{PORT}/api/websocket"
    try:
        async with aiohttp.ClientSession() as http, http.ws_connect(url) as ws:
            await ws.receive_json()
            await ws.send_json({"type": "auth", "access_token": token})
            if (await ws.receive_json())["type"] != "auth_ok":
                msg = f"haos:{slot} refused the token"
                raise HaosError(msg)
            info = await _supervisor(ws, 1, "get", f"/addons/{APP}/info")
            options = {**info["options"], "server_repo": server_repo(ref)}
            await _supervisor(ws, 2, "post", f"/addons/{APP}/options", {"options": options})
            action = "restart" if info["state"] == "started" else "start"
            await _supervisor(ws, 3, "post", f"/addons/{APP}/{action}", timeout=300)
            result: dict[str, Any] = await _supervisor(ws, 4, "get", f"/addons/{APP}/info")
            return result
    except aiohttp.ClientError as err:
        msg = f"cannot reach haos:{slot}: {err}"
        raise HaosError(msg) from err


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
