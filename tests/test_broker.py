"""Broker round trip over a real Unix socket."""

import asyncio
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from labctl import power as power_module
from labctl.broker import Broker, lease_names
from labctl.broker_client import BrokerClient, BrokerError
from labctl.config import REPO_ROOT, BrokerConfig, PowerConfig
from labctl.devices import Device


@pytest.fixture
def config() -> Iterator[BrokerConfig]:
    """Broker config in a short temp dir; macOS caps Unix socket paths at 104 bytes."""
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        yield BrokerConfig(
            socket=Path(tmp) / "labd.sock",
            state_file=Path(tmp) / "state.json",
            capacity=1,
            lease_ttl_s=120,
            heartbeat_s=30,
        )


async def test_queue_release_and_restart(config: BrokerConfig) -> None:
    """The second acquire queues, gets granted on release, and survives a restart."""
    broker = Broker(config, lambda: ())
    await broker.start()
    client = BrokerClient(config.socket, config.heartbeat_s)

    first = await client.call("acquire", owner="agent-1", ref="dev", names=[])
    second = await client.call("acquire", owner="agent-2", ref="dev", names=[])
    assert first["position"] == 0
    assert second["position"] == 1

    waiting = asyncio.create_task(client.call("wait", id=second["id"], timeout=5))
    await asyncio.sleep(0.1)
    await client.release(first["id"])
    assert (await asyncio.wait_for(waiting, 1))["position"] == 0

    await broker.stop()
    restarted = Broker(config, lambda: ())
    await restarted.start()
    status = await client.status()
    await restarted.stop()
    assert [lease["id"] for lease in status["leases"]] == [second["id"]]


async def test_poll_rides_out_a_restart(
    config: BrokerConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A poll that labd cuts off after more than RETRY_S, as a restart does, is sent again."""
    monkeypatch.setattr("labctl.broker_client.RETRY_S", 0.2)
    monkeypatch.setattr("labctl.broker_client.RETRY_INTERVAL_S", 0.01)
    connections = 0

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        await reader.readline()
        if connections == 1:
            # the old labd goes away while the poll is open
            await asyncio.sleep(0.4)
        else:
            writer.write(b'{"ok": true, "id": "x", "position": 1}\n')
            await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(handle, path=config.socket)
    try:
        client = BrokerClient(config.socket, config.heartbeat_s)
        reply = await client.call("wait", id="x", timeout=30)
    finally:
        server.close()
        await server.wait_closed()
    assert reply == {"id": "x", "position": 1}
    assert connections == 2


@pytest.fixture
def broker_thread(config: BrokerConfig) -> Iterator[None]:
    """Run labd on its own loop in a thread, for the synchronous lease API."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    broker = Broker(config, lambda: ())
    asyncio.run_coroutine_threadsafe(broker.start(), loop).result()
    yield
    asyncio.run_coroutine_threadsafe(broker.stop(), loop).result()
    loop.call_soon_threadsafe(loop.stop)
    thread.join()
    loop.close()


def test_lease_lost_during_run(config: BrokerConfig, broker_thread: None) -> None:
    """A lease labd dropped mid-run fails the block once it finishes."""
    client = BrokerClient(config.socket, heartbeat_s=0.05)
    finished = False
    with pytest.raises(BrokerError, match="was lost during the run"):
        with client.lease_sync("agent", "dev") as lease:
            asyncio.run(client.release(lease.id))
            time.sleep(0.2)
            finished = True
    assert finished


def test_kept_lease_becomes_hold(config: BrokerConfig, broker_thread: None) -> None:
    """A kept lease stays granted with the keep ttl after the block until released."""
    client = BrokerClient(config.socket, config.heartbeat_s)
    with client.lease_sync("agent", "dev") as lease:
        lease.keep_ttl = 3600
    [held] = asyncio.run(client.status())["leases"]
    assert held["id"] == lease.id
    assert held["expires"] - time.time() > 3000
    asyncio.run(client.release(lease.id))
    assert asyncio.run(client.status())["leases"] == []


async def test_reload_rereads_names(config: BrokerConfig) -> None:
    """A name added to the config becomes leasable after a reload, without a restart."""
    names = ["account:a"]
    broker = Broker(config, lambda: names)
    await broker.start()
    client = BrokerClient(config.socket, config.heartbeat_s)
    try:
        with pytest.raises(BrokerError, match="unknown resources: account:b"):
            await client.call("acquire", owner="agent", ref="dev", names=["account:b"])
        names.append("account:b")
        await client.reload()
        granted = await client.call("acquire", owner="agent", ref="dev", names=["account:b"])
        assert granted["position"] == 0
    finally:
        await broker.stop()


async def test_client_in_a_session_leases_from_it(config: BrokerConfig) -> None:
    """A client created for a session acquires runs inside that session lease."""
    broker = Broker(config, lambda: ["device:sonos-1"])
    await broker.start()
    try:
        owner = BrokerClient(config.socket, config.heartbeat_s)
        session = await owner.call(
            "hold", owner="marcel", ref="session", names=["device:sonos-1"], ttl=3600, slot=False
        )
        client = BrokerClient(config.socket, config.heartbeat_s, session=session["id"])
        run_id = await client.acquire("marcel", "dev", ["device:sonos-1"])
        leases = {lease["id"]: lease for lease in (await client.status())["leases"]}
        assert leases[run_id]["parent"] == session["id"]
        assert leases[session["id"]]["slot"] is False
        stale = BrokerClient(config.socket, config.heartbeat_s, session="gone")
        with pytest.raises(BrokerError, match="unknown lease gone"):
            await stale.acquire("marcel", "dev")
    finally:
        await broker.stop()


async def test_device_lease_waits_for_its_boot(config: BrokerConfig, power_command: Path) -> None:
    """A lease on a cold device is granted at once but ready after boot_s; a warm one is ready."""
    power = PowerConfig(boot_s=0.3)
    devices = {
        "wiim-1": Device(("wiim",), "WiiM Pro", ("4",)),
        "sonos-1": Device(("sonos",), "Office Sonos"),
    }
    broker = Broker(
        config, lambda: ["device:wiim-1", "device:sonos-1"], power=lambda: (power, devices)
    )
    await broker.start()
    client = BrokerClient(config.socket, heartbeat_s=5)
    try:
        reply = await client.call("acquire", owner="agent", ref="dev", names=["device:wiim-1"])
        assert reply["position"] == 0
        assert 0 < reply["booting_s"] <= 0.3
        await client.release(reply["id"])

        booting: list[float] = []
        started = time.monotonic()
        lease = await client.acquire("agent", "dev", ["device:wiim-1"], on_booting=booting.append)
        assert len(booting) == 1
        assert time.monotonic() - started >= booting[0]
        await client.release(lease)
        started = time.monotonic()
        await client.acquire("agent", "dev", ["device:wiim-1", "device:sonos-1"])
        assert time.monotonic() - started < 0.2
    finally:
        await broker.stop()
    assert _calls(power_command) == ["on 4"]


async def test_restart_switches_granted_devices_on_again(
    config: BrokerConfig, power_command: Path
) -> None:
    """After a restart, the sockets of leases granted before it go on again, and devices boot."""
    power = PowerConfig(boot_s=60)
    devices = {"wiim-1": Device(("wiim",), "WiiM Pro", ("4",))}
    broker = Broker(config, lambda: ["device:wiim-1"], power=lambda: (power, devices))
    await broker.start()
    client = BrokerClient(config.socket, config.heartbeat_s)
    session = await client.call(
        "hold", owner="marcel", ref="session", names=["device:wiim-1"], ttl=600, slot=False
    )
    assert session["booting_s"] > 0
    await broker.stop()

    restarted = Broker(config, lambda: ["device:wiim-1"], power=lambda: (power, devices))
    await restarted.start()
    try:
        run = await client.call(
            "acquire", owner="marcel", ref="dev", names=["device:wiim-1"], parent=session["id"]
        )
        assert run["position"] == 0
        assert 0 < run["booting_s"] <= 60
    finally:
        await restarted.stop()
    assert _calls(power_command) == ["on 4", "on 4"]


async def test_power_cycle_only_for_what_the_lease_holds(
    config: BrokerConfig, power_command: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lease power-cycles only a device it holds with a socket, also one its runs share."""
    monkeypatch.setattr(power_module, "CYCLE_PAUSE_S", 0)
    power = PowerConfig(boot_s=0.3)
    devices = {
        "wiim-1": Device(("wiim",), "WiiM Pro", ("4",)),
        "voicepe-1": Device(("esphome",), "Voice A", ("5",)),
        "voicepe-2": Device(("esphome",), "Voice B", ("5",)),
        "sonos-1": Device(("sonos",), "Office Sonos"),
    }
    names = [f"device:{device_id}" for device_id in devices]
    broker = Broker(config, lambda: names, power=lambda: (power, devices))
    await broker.start()
    client = BrokerClient(config.socket, config.heartbeat_s)
    try:
        session = await client.call(
            "hold", owner="marcel", ref="session", names=names, ttl=60, slot=False
        )
        other = await client.call("acquire", owner="marvin", ref="dev", names=[])
        with pytest.raises(BrokerError, match=f"lease {other['id']} does not hold device:wiim-1"):
            await client.power_cycle(other["id"], "wiim-1")
        await client.release(other["id"])
        with pytest.raises(BrokerError, match="device:sonos-1 is not on a power socket"):
            await client.power_cycle(session["id"], "sonos-1")
        assert 0 < await client.power_cycle(session["id"], "wiim-1") <= 0.3
        assert _calls(power_command)[-2:] == ["off 4", "on 4"]
        await client.call(
            "acquire", owner="marcel", ref="dev", names=["device:voicepe-2"], parent=session["id"]
        )
        assert await client.power_cycle(session["id"], "voicepe-1") > 0
        assert _calls(power_command)[-2:] == ["off 5", "on 5"]
    finally:
        await broker.stop()


async def test_shared_socket_of_another_lease_refuses_a_power_cycle(
    config: BrokerConfig, power_command: Path
) -> None:
    """A device whose socket also feeds a device another lease holds is not power-cycled."""
    power = PowerConfig()
    devices = {
        "voicepe-1": Device(("esphome",), "Voice A", ("5",)),
        "voicepe-2": Device(("esphome",), "Voice B", ("5",)),
    }
    broker = Broker(
        config, lambda: ["device:voicepe-1", "device:voicepe-2"], power=lambda: (power, devices)
    )
    await broker.start()
    client = BrokerClient(config.socket, config.heartbeat_s)
    try:
        mine = await client.call(
            "acquire", owner="marcel", ref="session", names=["device:voicepe-1"], slot=False
        )
        await client.call(
            "acquire", owner="marvin", ref="session", names=["device:voicepe-2"], slot=False
        )
        with pytest.raises(BrokerError, match="shares a power socket with device:voicepe-2"):
            await client.power_cycle(mine["id"], "voicepe-1")
    finally:
        await broker.stop()


async def test_power_cycle_of_one_socket_minds_only_that_socket(
    config: BrokerConfig, power_command: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cycle of one socket is refused only for a device on it that another lease holds."""
    monkeypatch.setattr(power_module, "CYCLE_PAUSE_S", 0)
    power = PowerConfig(boot_s=0.3)
    devices = {
        "homepods-1": Device(("airplay",), "HomePods", ("1", "4")),
        "appletv-1": Device(("airplay",), "Office TV", ("4",)),
    }
    names = [f"device:{device_id}" for device_id in devices]
    broker = Broker(config, lambda: names, power=lambda: (power, devices))
    await broker.start()
    client = BrokerClient(config.socket, config.heartbeat_s)
    try:
        mine = await client.call(
            "acquire", owner="marcel", ref="session", names=["device:homepods-1"], slot=False
        )
        await client.call(
            "acquire", owner="marvin", ref="session", names=["device:appletv-1"], slot=False
        )
        with pytest.raises(BrokerError, match="shares a power socket with device:appletv-1"):
            await client.power_cycle(mine["id"], "homepods-1")
        with pytest.raises(BrokerError, match="device:homepods-1 is not on socket 2"):
            await client.power_cycle(mine["id"], "homepods-1", ["2"])
        assert 0 < await client.power_cycle(mine["id"], "homepods-1", ["1"]) <= 0.3
        assert _calls(power_command)[-2:] == ["off 1", "on 1"]
    finally:
        await broker.stop()


async def test_run_power_cycle_minds_only_its_sibling_runs(
    config: BrokerConfig, power_command: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run cuts a socket its session's devices share, but not one a sibling run's device is on."""
    monkeypatch.setattr(power_module, "CYCLE_PAUSE_S", 0)
    power = PowerConfig(boot_s=0.3)
    devices = {
        "homepods-1": Device(("airplay",), "HomePods", ("1", "4")),
        "appletv-1": Device(("airplay",), "Office TV", ("4",)),
    }
    names = [f"device:{device_id}" for device_id in devices]
    broker = Broker(config, lambda: names, power=lambda: (power, devices))
    await broker.start()
    client = BrokerClient(config.socket, config.heartbeat_s)
    try:
        session = await client.call(
            "hold", owner="marcel", ref="session", names=names, ttl=60, slot=False
        )
        run = await client.call(
            "acquire", owner="marcel", ref="dev", names=["device:homepods-1"], parent=session["id"]
        )
        assert 0 < await client.power_cycle(run["id"], "homepods-1") <= 0.3
        assert sorted(_calls(power_command)[-4:]) == ["off 1", "off 4", "on 1", "on 4"]
        await client.call(
            "acquire",
            owner="marcel",
            ref="dev",
            names=["device:appletv-1"],
            parent=session["id"],
            slot=False,
        )
        with pytest.raises(BrokerError, match="shares a power socket with device:appletv-1"):
            await client.power_cycle(run["id"], "homepods-1")
        assert 0 < await client.power_cycle(run["id"], "homepods-1", ["1"]) <= 0.3
    finally:
        await broker.stop()


async def test_reload_rereads_power(config: BrokerConfig, power_command: Path) -> None:
    """Sockets added to the config are switched for leases granted after a reload."""
    power = PowerConfig(boot_s=0)
    devices = {"wiim-1": Device(("wiim",), "WiiM Pro")}
    broker = Broker(config, lambda: ["device:wiim-1"], power=lambda: (power, devices))
    await broker.start()
    client = BrokerClient(config.socket, config.heartbeat_s)
    try:
        await client.release(await client.acquire("agent", "dev", ["device:wiim-1"]))
        devices["wiim-1"] = Device(("wiim",), "WiiM Pro", ("4",))
        await client.reload()
        await client.acquire("agent", "dev", ["device:wiim-1"])
    finally:
        await broker.stop()
    assert _calls(power_command) == ["on 4"]


def _calls(command: Path) -> list[str]:
    """Return the calls the power command got, oldest first."""
    return command.with_name("calls").read_text().splitlines()


def test_home_theater_set_has_no_lease_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """A run leases a home theater set's members, so the set itself is no lease name."""
    monkeypatch.setenv("LAB_CONFIG", str(REPO_ROOT / "config" / "lab.example.toml"))
    names = lease_names()
    assert {"device:appletv-1", "device:homepods-1"} <= names
    assert "device:hometheater-1" not in names
