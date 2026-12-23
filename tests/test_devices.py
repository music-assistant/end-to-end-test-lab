"""Device registry entries, how players resolve to them, and their probes."""

import socket
from collections.abc import Iterator

import pytest

from labctl import devices as devices_module
from labctl.devices import Device, answers, from_env, leased, matches, to_env, wait_answer

WIIM = Device(("wiim",), "WiiM Ultra")


@pytest.fixture
def listening() -> Iterator[str]:
    """Return a local probe address that accepts connections."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        yield f"127.0.0.1:{server.getsockname()[1]}"


@pytest.fixture
def closed() -> str:
    """Return a local probe address that refuses connections."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        return f"127.0.0.1:{server.getsockname()[1]}"


@pytest.mark.parametrize(
    ("name", "provider", "protocols", "expected"),
    [
        ("WiiM Ultra", "wiim", [], True),
        ("WiiM Ultra", "wiim--x1y2", [], True),
        ("WiiM Ultra", "universal_player--x1y2", ["airplay", "wiim"], True),
        ("Kantoor", "wiim--x1y2", ["wiim"], False),
    ],
)
def test_matches(name: str, provider: str, protocols: list[str], expected: bool) -> None:
    """Name must equal; provider matches as domain, instance id or output protocol domain."""
    assert matches(WIIM, name, provider, protocols) is expected


@pytest.mark.parametrize(
    ("provider", "protocols", "expected"),
    [
        ("airplay--x1y2", [], True),
        ("universal_player--x1y2", ["chromecast"], True),
        ("sonos--x1y2", ["sonos"], False),
    ],
)
def test_matches_any_provider(provider: str, protocols: list[str], expected: bool) -> None:
    """A device with several providers matches a player of any one of them."""
    frame = Device(("airplay", "chromecast"), "Frame")
    assert matches(frame, "Frame", provider, protocols) is expected


def test_env_round_trip() -> None:
    """LAB_DEVICES gives back the devices it was made of, with all their registry fields."""
    devices = {
        "wiim-1": Device(("wiim",), "WiiM Pro", ("4", "5")),
        "sonos-1": Device(("sonos",), "Office", ("3",), "192.0.2.10:1400"),
        "frame-1": Device(("airplay", "chromecast"), "Frame", input="mic:1"),
        "vpe-1": Device(("sendspin",), "Voice", esphome="10.50.0.86"),
        "tv-1": Device(("airplay",), "TV", deviceids=("02:00:00:00:00:01",), capture="hw:X"),
        "hometheater-1": Device(("airplay",), "Home Cinema", members=("tv-1", "frame-1")),
    }
    assert from_env(to_env(devices)) == devices


def test_leased() -> None:
    """A run leases a home theater set's members instead of the set, and every device once."""
    devices = {
        "tv-1": Device(("airplay",), "TV"),
        "homepods-1": Device(("airplay",), "HomePods"),
        "sonos-1": Device(("sonos",), "Office"),
        "hometheater-1": Device(("airplay",), "Home Cinema", members=("tv-1", "homepods-1")),
    }
    assert leased(devices, ["sonos-1", "hometheater-1"]) == ("homepods-1", "sonos-1", "tv-1")
    assert leased(devices, ["tv-1"]) == ("tv-1",)


async def test_answers(listening: str, closed: str) -> None:
    """A probe address answers while it accepts TCP connections."""
    assert await answers(listening) is True
    assert await answers(closed) is False


async def test_wait_answer(listening: str, closed: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Waiting for an answer, or for none, returns whether the address gave it in time."""
    monkeypatch.setattr(devices_module, "PROBE_INTERVAL_S", 0.01)
    assert await wait_answer(listening, answering=True, timeout_s=1) is True
    assert await wait_answer(closed, answering=False, timeout_s=1) is True
    assert await wait_answer(closed, answering=True, timeout_s=0.1) is False

    tries: list[str] = []

    async def goes_dark(address: str) -> bool:
        tries.append(address)
        return len(tries) < 3

    address = "192.0.2.10:1400"
    assert await wait_answer(address, answering=False, timeout_s=1, probe=goes_dark) is True
    assert tries == [address] * 3
