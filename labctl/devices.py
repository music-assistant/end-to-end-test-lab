"""Real devices of the bench: registry entries and how a server player resolves to one."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import asdict, dataclass

# real speakers on the bench have no capture and sit in a room, so keep them quiet; not 1, as a
# HomePod at 1 reports 10 at every session start and resume, which the server can take over
DEVICE_VOLUME = 2
# a probe address that takes longer to accept a connection does not answer
PROBE_TIMEOUT_S = 1.0
# between two tries of a probe address that does not give the awaited answer yet
PROBE_INTERVAL_S = 1.0


@dataclass(frozen=True)
class Device:
    """A registry entry: the MA provider domains that serve the device and its player name."""

    # every protocol the device speaks; the server links them into the one player named `name`
    providers: tuple[str, ...]
    name: str
    # the power sockets it needs, as ids for the `[power]` command; none for one that stays on
    power: tuple[str, ...] = ()
    # `ip:port` that accepts TCP connections while the device has power; empty for none
    probe: str = ""
    # a home theater set's registry devices, the TV first; a run of the set leases them instead
    members: tuple[str, ...] = ()
    # the AirPlay device ids it announces in its `_airplay._tcp` TXT records, one per speaker; a
    # set's are those of its members, the TV first
    deviceids: tuple[str, ...] = ()
    # the ALSA capture device its HDMI goes into; empty for none
    capture: str = ""
    # the bench input that hears it: `mic:<n>` in its room, or the `line:<n>` its output is wired
    # to; empty for none
    input: str = ""
    # the host of its ESPHome API and OTA, whose API key is `secrets/esphome-<host>.key`; empty for
    # a device without ESPHome
    esphome: str = ""


def leased(devices: Mapping[str, Device], device_ids: Iterable[str]) -> tuple[str, ...]:
    """Return the registry devices a run of `device_ids` leases, a set's members for the set."""
    return tuple(sorted({m for d in device_ids for m in devices[d].members or (d,)}))


def matches(device: Device, name: str, provider: str, protocol_domains: Iterable[str]) -> bool:
    """Return whether a player (name, provider instance id, output protocol domains) is `device`."""
    # names alone are ambiguous: a Sonos and a HomePod in one room both advertise the room name
    domains = {provider.split("--", 1)[0], *protocol_domains}
    return name == device.name and not domains.isdisjoint(device.providers)


async def answers(address: str) -> bool:
    """Return whether an `ip:port` probe address accepts a TCP connection."""
    host, _, port = address.rpartition(":")
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_S):
            _, writer = await asyncio.open_connection(host, int(port))
    except (OSError, TimeoutError):
        return False
    writer.close()
    return True


async def wait_answer(
    address: str,
    answering: bool,
    timeout_s: float,
    probe: Callable[[str], Awaitable[bool]] = answers,
) -> bool:
    """Try a probe address about once a second; return whether it was `answering` in time.

    `probe` tries the address once, `answers` by default.
    """
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(timeout_s):
            while await probe(address) is not answering:
                await asyncio.sleep(PROBE_INTERVAL_S)
            return True
    return False


def to_env(devices: dict[str, Device]) -> str:
    """Serialize devices by id for the LAB_DEVICES and LAB_MEMBERS environment variables."""
    return json.dumps(
        {device_id: asdict(device) for device_id, device in devices.items()}, sort_keys=True
    )


def from_env(text: str) -> dict[str, Device]:
    """Parse a LAB_DEVICES or LAB_MEMBERS value back into devices by id."""
    return {
        device_id: Device(
            tuple(entry["providers"]),
            entry["name"],
            tuple(entry["power"]),
            entry["probe"],
            tuple(entry["members"]),
            tuple(entry["deviceids"]),
            entry["capture"],
            entry["input"],
            entry["esphome"],
        )
        for device_id, entry in json.loads(text).items()
    }
