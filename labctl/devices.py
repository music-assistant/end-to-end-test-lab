"""Real devices of the bench: registry entries and how a server player resolves to one."""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass

# real speakers on the bench have no capture and sit in a room, so keep them quiet; not 1, as a
# HomePod at 1 reports 10 at every session start and resume, which the server can take over
DEVICE_VOLUME = 2


@dataclass(frozen=True)
class Device:
    """A registry entry: the MA provider domains that serve the device and its player name."""

    # every protocol the device speaks; the server links them into the one player named `name`
    providers: tuple[str, ...]
    name: str
    # the power sockets it needs, as ids for the `[power]` command; none for one that stays on
    power: tuple[str, ...] = ()


def matches(device: Device, name: str, provider: str, protocol_domains: Iterable[str]) -> bool:
    """Return whether a player (name, provider instance id, output protocol domains) is `device`."""
    # names alone are ambiguous: a Sonos and a HomePod in one room both advertise the room name
    domains = {provider.split("--", 1)[0], *protocol_domains}
    return name == device.name and not domains.isdisjoint(device.providers)


def to_env(devices: dict[str, Device]) -> str:
    """Serialize devices by id for the LAB_DEVICES environment variable."""
    return json.dumps(
        {device_id: asdict(device) for device_id, device in devices.items()}, sort_keys=True
    )


def from_env(text: str) -> dict[str, Device]:
    """Parse a LAB_DEVICES value back into devices by id."""
    return {
        device_id: Device(tuple(entry["providers"]), entry["name"], tuple(entry["power"]))
        for device_id, entry in json.loads(text).items()
    }
