"""Session scheduler over a real WebSocket and a real labd socket."""

import asyncio
import subprocess
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any

import pytest
from aiohttp import ClientWebSocketResponse
from aiohttp.test_utils import TestClient, TestServer

from labctl import scheduler as scheduler_module
from labctl.broker import Broker
from labctl.broker_client import BrokerClient
from labctl.config import BrokerConfig
from labctl.scheduler import ACCESS_USER_HEADER, CLOUDFLARE_HEADER, Scheduler
from labctl.sessions import SessionHost, SessionHostError

NAMES = ["device:sonos-1", "account:spotify-a", "mic:1", "line:2", "audio"]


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
    ws = await client.ws_connect("/session")
    await ws.receive_json()
    await ws.send_json({"type": "book", "names": ["audio"], "minutes": 241})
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


async def test_audio_interface_goes_to_one_session(
    client: TestClient[Any, Any], broker: BrokerClient
) -> None:
    """A session with a microphone holds the whole audio interface; its runs lease the inputs."""
    ws = await _book(client, "marcel", ["mic:1"])
    [lease] = (await broker.status())["leases"]
    assert sorted(lease["names"]) == ["audio", "mic:1"]
    run = await broker.call(
        "acquire", owner="marcel", ref="dev", names=["mic:1"], parent=lease["id"]
    )
    assert run["position"] == 0

    other = await client.ws_connect("/session")
    await other.receive_json()
    await other.send_json({"type": "book", "names": ["line:2"], "owner": "marvin"})
    assert (await other.receive_json()) == {"type": "queued", "position": 1}

    await ws.send_json({"type": "end"})
    await _next(other, "ready")
    [lease] = (await broker.status())["leases"]
    assert sorted(lease["names"]) == ["audio", "line:2"]


async def test_access_user_is_the_owner(client: TestClient[Any, Any], broker: BrokerClient) -> None:
    """Behind Cloudflare Access, the logged in user owns the session, whatever `owner` says."""
    ws = await client.ws_connect("/session", headers={ACCESS_USER_HEADER: "marcel@example.com"})
    await ws.receive_json()
    await ws.send_json({"type": "book", "owner": "someone-else"})
    await _next(ws, "ready")
    [lease] = (await broker.status())["leases"]
    assert lease["owner"] == "marcel@example.com"


class FakeHost(SessionHost):
    """Session containers that exist only in memory."""

    def __init__(
        self,
        leftovers: list[int] | None = None,
        fail: bool = False,
        gate: asyncio.Event | None = None,
    ) -> None:
        """Start with containers `leftovers`; creating fails with `fail`, or waits for `gate`."""
        super().__init__("root@host", Path("key"))
        self.containers = set(leftovers or [])
        self.fail = fail
        self.gate = gate
        self.destroy_fails = False
        # the resource names each container got its hardware for
        self.names: dict[int, list[str]] = {}

    async def create(self, number: int, lease: str, names: Iterable[str] = ()) -> tuple[str, str]:
        """Record the container and return its address and host key."""
        if self.gate is not None:
            await self.gate.wait()
        if self.fail:
            msg = "lab-session create failed: no session template"
            raise SessionHostError(msg)
        self.containers.add(number)
        self.names[number] = list(names)
        return f"10.50.0.{100 + number}", "ssh-ed25519 AAAAhostkey"

    async def destroy(self, number: int) -> None:
        """Forget the container, unless destroying fails."""
        if self.destroy_fails:
            msg = f"lab-session destroy {number} failed: CT is locked"
            raise SessionHostError(msg)
        self.containers.discard(number)

    async def numbers(self) -> list[int]:
        """Return the containers that exist."""
        return sorted(self.containers)


@pytest.fixture
def keys(tmp_path: Path) -> tuple[Path, str]:
    """Return a session CA and a maintainer's public key."""
    for name in ("ca", "user"):
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(tmp_path / name)], check=True
        )
    return tmp_path / "ca", (tmp_path / "user.pub").read_text()


async def test_session_container_and_certificate(
    broker: BrokerClient, keys: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session gets a container and a certificate for it; leftovers and ended ones go."""
    monkeypatch.setattr(scheduler_module, "TICK_S", 0.05)
    ca, public_key = keys
    host = FakeHost(leftovers=[1])
    scheduler = Scheduler(broker, lambda: NAMES, heartbeat_s=0.2, host=host, ca=ca)
    async with TestClient(TestServer(scheduler.app())) as client:
        assert host.containers == set()
        ws = await client.ws_connect("/session")
        await ws.receive_json()
        await ws.send_json({"type": "book", "owner": "marcel", "ssh_key": public_key})
        ready = await _next(ws, "ready")
        assert (ready["host"], ready["user"], ready["jump_user"]) == ("10.50.0.101", "lab", "jump")
        assert ready["host_key"] == "ssh-ed25519 AAAAhostkey"
        assert host.containers == {1}

        cert = ca.parent / "user-cert.pub"
        cert.write_text(ready["cert"])
        listing = subprocess.run(
            ["ssh-keygen", "-L", "-f", str(cert)], check=True, capture_output=True, text=True
        ).stdout
        assert "jump" in listing
        assert f"session-{ready['session']}" in listing

        await ws.send_json({"type": "end"})
        await _next(ws, "ended")
        assert host.containers == set()


async def test_session_container_gets_its_hardware(
    broker: BrokerClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host gets the names that may carry hardware: the audio interface and devices."""
    monkeypatch.setattr(scheduler_module, "TICK_S", 0.05)
    host = FakeHost()
    scheduler = Scheduler(broker, lambda: NAMES, heartbeat_s=0.2, host=host)
    async with TestClient(TestServer(scheduler.app())) as client:
        await _book(client, "marcel", ["mic:1"])
        await _book(client, "marvin", ["device:sonos-1", "account:spotify-a"])
        await _book(client, "paulus", [])
        assert host.names == {1: ["audio"], 2: ["device:sonos-1"], 3: []}


async def test_container_failure_ends_the_session(
    broker: BrokerClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session whose container cannot start ends right away and frees its lease."""
    monkeypatch.setattr(scheduler_module, "TICK_S", 0.05)
    scheduler = Scheduler(broker, lambda: NAMES, heartbeat_s=0.2, host=FakeHost(fail=True))
    async with TestClient(TestServer(scheduler.app())) as client:
        ws = await client.ws_connect("/session")
        await ws.receive_json()
        await ws.send_json({"type": "book", "owner": "marcel"})
        ended = await _next(ws, "ended")
        assert "no session template" in ended["reason"]
        assert (await broker.status())["leases"] == []


async def test_session_that_ends_while_its_container_is_made(
    broker: BrokerClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A container finished after its session ended goes right away."""
    monkeypatch.setattr(scheduler_module, "TICK_S", 0.05)
    gate = asyncio.Event()
    host = FakeHost(gate=gate)
    scheduler = Scheduler(broker, lambda: NAMES, heartbeat_s=0.2, host=host)
    async with TestClient(TestServer(scheduler.app())) as client:
        ws = await client.ws_connect("/session")
        await ws.receive_json()
        await ws.send_json({"type": "book", "owner": "marcel", "minutes": 0.005})
        assert (await _next(ws, "ended"))["reason"] == "its time is up"
        gate.set()
        await _until(lambda: _async(not host.containers and not scheduler.sessions))
        assert (await broker.status())["leases"] == []


async def test_connection_lost_while_its_container_is_made(
    broker: BrokerClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client gone during the container's creation leaves a session that ends after the grace."""
    monkeypatch.setattr(scheduler_module, "TICK_S", 0.05)
    gate = asyncio.Event()
    host = FakeHost(gate=gate)
    scheduler = Scheduler(broker, lambda: NAMES, heartbeat_s=0.2, grace_s=0.3, host=host)
    async with TestClient(TestServer(scheduler.app())) as client:
        ws = await client.ws_connect("/session")
        await ws.receive_json()
        await ws.send_json({"type": "book", "owner": "marcel"})
        await _until(lambda: _async(bool(scheduler.sessions)))
        await ws.close()
        gate.set()
        await _until(lambda: _async(host.containers == {1}))
        await _until(lambda: _async(not host.containers and not scheduler.sessions))
        assert (await broker.status())["leases"] == []


async def test_container_that_stays_keeps_the_lease(
    broker: BrokerClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ended session whose container cannot be destroyed keeps its lease until a retry works."""
    monkeypatch.setattr(scheduler_module, "TICK_S", 0.05)
    host = FakeHost()
    scheduler = Scheduler(broker, lambda: NAMES, heartbeat_s=0.2, host=host)
    async with TestClient(TestServer(scheduler.app())) as client:
        ws = await _book(client, "marcel", ["device:sonos-1"])
        host.destroy_fails = True
        await ws.send_json({"type": "end"})
        await _next(ws, "ended")
        [lease] = (await broker.status())["leases"]

        waiting = await client.ws_connect("/session")
        await waiting.receive_json()
        await waiting.send_json({"type": "book", "names": ["device:sonos-1"], "owner": "marvin"})
        assert (await waiting.receive_json()) == {"type": "queued", "position": 1}
        await _until(lambda: _heartbeated(broker, lease))

        host.destroy_fails = False
        await _next(waiting, "ready")
        [lease] = (await broker.status())["leases"]
        assert lease["owner"] == "marvin"


async def test_bad_minutes(client: TestClient[Any, Any]) -> None:
    """A length that is not a finite number above 0 is refused."""
    for minutes in (float("nan"), float("inf"), -1, "soon"):
        ws = await client.ws_connect("/session")
        await ws.receive_json()
        await ws.send_json({"type": "book", "minutes": minutes})
        assert "minutes must be above 0" in (await ws.receive_json())["error"]


async def test_own_runs_do_not_block_extending(
    client: TestClient[Any, Any], broker: BrokerClient
) -> None:
    """The session's own runs waiting for a slot do not count as waiting for its resources."""
    ws = await _book(client, "marcel", ["device:sonos-1"])
    session = (await broker.status())["leases"][0]["id"]
    for _ in range(2):
        await broker.call(
            "acquire", owner="marcel", ref="dev", names=["device:sonos-1"], parent=session
        )
    assert len((await broker.status())["queue"]) == 1
    await ws.send_json({"type": "extend", "minutes": 30})
    assert (await ws.receive_json())["type"] == "extended"


async def test_tunnel_without_access_is_refused(client: TestClient[Any, Any]) -> None:
    """A request that came through Cloudflare without an Access user gets no session."""
    ws = await client.ws_connect("/session", headers={CLOUDFLARE_HEADER: "203.0.113.7"})
    await ws.receive_json()
    assert "not behind Cloudflare Access" in (await ws.receive_json())["error"]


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


async def _heartbeated(broker: BrokerClient, lease: dict[str, Any]) -> bool:
    """Return whether labd's lease expires later than in this earlier status of it."""
    now = {held["id"]: held for held in (await broker.status())["leases"]}
    return lease["id"] in now and now[lease["id"]]["expires"] > lease["expires"]


async def _async(value: bool) -> bool:
    """Return `value` from a coroutine, for `_until` checks that need no await."""
    return value
