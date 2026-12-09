"""The MA dev app on a session's HAOS VMs, against a fake Home Assistant WebSocket API."""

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


class FakeHomeAssistant:
    """Home Assistant's WebSocket API with the dev app installed, stopped."""

    def __init__(self) -> None:
        """Start with the app's default options."""
        self.options: dict[str, Any] = dict(DEFAULTS)
        self.state = "stopped"
        # the Supervisor calls it got, as (method, endpoint)
        self.calls: list[tuple[str, str]] = []

    async def handle(self, request: web.Request) -> web.WebSocketResponse:
        """Log the client in with TOKEN, then answer each Supervisor call with the app's info."""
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
            if call["endpoint"] == f"/addons/{haos.APP}/options":
                self.options = call["data"]["options"]
            elif call["method"] == "post":
                self.state = "started"
            info = {"name": "Music Assistant DEV SERVER", "version": "2.11.0"}
            result = {**info, "state": self.state, "options": self.options}
            await ws.send_json(
                {"id": call["id"], "type": "result", "success": True, "result": result}
            )
        return ws


@pytest.fixture
async def home_assistant(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[FakeHomeAssistant]:
    """Serve a fake Home Assistant as this session's haos:1."""
    fake = FakeHomeAssistant()
    app = web.Application()
    app.router.add_get("/api/websocket", fake.handle)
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
