"""Session scheduler over a real WebSocket and a real labd socket."""

import asyncio
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from aiohttp import ClientWebSocketResponse
from aiohttp.test_utils import TestClient, TestServer

from labctl import scheduler as scheduler_module
from labctl.broker import Broker
from labctl.broker_client import BrokerClient
from labctl.config import BrokerConfig
from labctl.scheduler import ACCESS_USER_HEADER, Scheduler

NAMES = ["device:sonos-1", "account:spotify-a"]


@pytest.fixture
async def broker() -> AsyncIterator[BrokerClient]:
    """Run labd on a short temp socket; macOS caps Unix socket paths at 104 bytes."""
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        config = BrokerConfig(
            socket=Path(tmp) / "labd.sock",
            state_file=Path(tmp) / "state.json",
            capacity=1,
            lease_ttl_s=120,
            heartbeat_s=0.2,
        )
        labd = Broker(config, lambda: NAMES)
        await labd.start()
        yield BrokerClient(config.socket, config.heartbeat_s)
        await labd.stop()


@pytest.fixture
async def client(
    broker: BrokerClient, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[TestClient[Any, Any]]:
    """Serve a scheduler with a fast keeper, a short grace period and a long warning time."""
    monkeypatch.setattr(scheduler_module, "TICK_S", 0.05)
    scheduler = Scheduler(broker, lambda: NAMES, heartbeat_s=0.2, grace_s=0.3, warn_s=0.3)
    async with TestClient(TestServer(scheduler.app())) as test_client:
        yield test_client


async def test_book_and_end(client: TestClient[Any, Any], broker: BrokerClient) -> None:
    """A booked session is a session lease in labd until its holder ends it."""
    ws = await client.ws_connect("/session")
    assert (await ws.receive_json()) == {"type": "hello", "names": sorted(NAMES)}
    await ws.send_json({"type": "book", "names": ["device:sonos-1"], "owner": "marcel"})
    ready = await ws.receive_json()
    assert ready["type"] == "ready"

    [lease] = (await broker.status())["leases"]
    assert (lease["id"], lease["owner"], lease["slot"]) == (ready["session"], "marcel", False)

    await ws.send_json({"type": "end"})
    assert (await _next(ws, "ended"))["reason"] == "ended by its holder"
    assert (await broker.status())["leases"] == []


async def test_queue_and_cancel(client: TestClient[Any, Any], broker: BrokerClient) -> None:
    """A second booking of a busy device queues; leaving the queue frees its place."""
    first = await _book(client, "marcel", ["device:sonos-1"])
    second = await client.ws_connect("/session")
    await second.receive_json()
    await second.send_json({"type": "book", "names": ["device:sonos-1"], "owner": "marvin"})
    assert (await second.receive_json()) == {"type": "queued", "position": 1}

    await first.send_json({"type": "end"})
    assert (await _next(second, "ready"))["type"] == "ready"

    third = await client.ws_connect("/session")
    await third.receive_json()
    await third.send_json({"type": "book", "names": ["device:sonos-1"], "owner": "paulus"})
    assert (await third.receive_json())["type"] == "queued"
    await third.close()
    await _until(lambda: _queue_empty(broker))


async def test_resume_within_grace(client: TestClient[Any, Any], broker: BrokerClient) -> None:
    """A dropped connection may resume its session; one that stays gone ends it."""
    ws = await _book(client, "marcel", ["device:sonos-1"])
    session = (await broker.status())["leases"][0]["id"]
    await ws.close()

    again = await client.ws_connect("/session")
    await again.receive_json()
    await again.send_json({"type": "resume", "session": session, "owner": "marvin"})
    assert "no session" in (await again.receive_json())["error"]

    again = await client.ws_connect("/session")
    await again.receive_json()
    await again.send_json({"type": "resume", "session": session, "owner": "marcel"})
    assert (await again.receive_json())["session"] == session
    await again.close()

    await _until(lambda: _no_leases(broker))


async def test_time_limits(client: TestClient[Any, Any], broker: BrokerClient) -> None:
    """A session warns before its end and ends on time; hardware sessions are capped at 4 h."""
    ws = await client.ws_connect("/session")
    await ws.receive_json()
    await ws.send_json({"type": "book", "names": ["device:sonos-1"], "minutes": 241})
    assert "at most 240" in (await ws.receive_json())["error"]

    ws = await _book(client, "marcel", ["account:spotify-a"], minutes=0.01)
    assert (await _next(ws, "ending"))["in_s"] <= 1
    assert (await _next(ws, "ended"))["reason"] == "its time is up"
    assert (await broker.status())["leases"] == []


async def test_extend_only_while_nobody_waits(client: TestClient[Any, Any]) -> None:
    """Extending works until another booking waits for the session's device."""
    ws = await _book(client, "marcel", ["device:sonos-1"])
    await ws.send_json({"type": "extend", "minutes": 30})
    assert (await ws.receive_json())["type"] == "extended"

    waiting = await client.ws_connect("/session")
    await waiting.receive_json()
    await waiting.send_json({"type": "book", "names": ["device:sonos-1"], "owner": "marvin"})
    await waiting.receive_json()
    await ws.send_json({"type": "extend", "minutes": 30})
    assert (await ws.receive_json())["error"] == "cannot extend: device:sonos-1 wanted"


async def test_access_user_is_the_owner(client: TestClient[Any, Any], broker: BrokerClient) -> None:
    """Behind Cloudflare Access, the logged in user owns the session, whatever `owner` says."""
    ws = await client.ws_connect("/session", headers={ACCESS_USER_HEADER: "marcel@example.com"})
    await ws.receive_json()
    await ws.send_json({"type": "book", "owner": "someone-else"})
    await _next(ws, "ready")
    [lease] = (await broker.status())["leases"]
    assert lease["owner"] == "marcel@example.com"


async def _book(
    client: TestClient[Any, Any], owner: str, names: list[str], minutes: float = 60
) -> ClientWebSocketResponse:
    """Book a session and return its connection once it is ready."""
    ws = await client.ws_connect("/session")
    await ws.receive_json()
    await ws.send_json({"type": "book", "names": names, "owner": owner, "minutes": minutes})
    await _next(ws, "ready")
    return ws


async def _next(ws: ClientWebSocketResponse, kind: str) -> dict[str, Any]:
    """Return the next message of this type, skipping others."""
    while True:
        message: dict[str, Any] = await asyncio.wait_for(ws.receive_json(), 5)
        if message["type"] == kind:
            return message


async def _until(check: Callable[[], Awaitable[bool]]) -> None:
    """Wait up to 5 s for an async check to hold."""
    async with asyncio.timeout(5):
        while not await check():
            await asyncio.sleep(0.05)


async def _queue_empty(broker: BrokerClient) -> bool:
    """Return whether labd has no queued requests."""
    return not (await broker.status())["queue"]


async def _no_leases(broker: BrokerClient) -> bool:
    """Return whether labd has no granted leases."""
    return not (await broker.status())["leases"]
