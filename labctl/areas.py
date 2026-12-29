"""Gate areas, and what `--providers` names: players, account sets, media servers, bench devices."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from labctl.devices import Device
from labctl.media_server import MEDIA_SERVERS

# the gate always runs this area, whatever --areas names
CORE_AREA = "core"
# a Sendspin player for desktops on a virtual 5.1 sound card, in an image of its own; no player
# kind, so only the runs that test 5.1 on it boot it
SURROUND_ROLE = "surround-1"
# a DLNA renderer on Cling, another UPnP library than the one behind the `dlna` kind, in an image of
# its own; no player kind, so only a gate over the DLNA provider and the deep run boot it
CLING_ROLE = "cling-1"
# roles that come with a listed player provider, next to those of its kind
COMPANION_ROLES = {"dlna": (CLING_ROLE,)}
# gate roles per area; a run started with --areas boots the union of the selected areas' roles
AREA_ROLES: dict[str, tuple[str, ...]] = {
    CORE_AREA: ("slim-1",),
    "queue": ("airplay-1", "dlna-1", "slim-1", "snap-1", "sendspin-1"),
    "streams": ("slim-1", "sendspin-1", "cast-1"),
    "players": ("slim-1", "slim-2"),
    "bridge": ("slim-1", "slim-2", "sendspin-1"),
    # the speakers of a 5.1 set (the front pair, the center with the subwoofer, the surround pair),
    # a stereo speaker to group it with and one player for 5.1 by itself
    "multi_channel": ("sendspin-1", "sendspin-2", "sendspin-3", "sendspin-4", SURROUND_ROLE),
    "library": ("slim-1",),
    # no player: the tag test set only reads files
    "tags": (),
    # a player that plays a live source at its play times and one that plays it as it arrives
    "receivers": ("slim-1", "sendspin-1"),
    # players for the browser to switch between, and a Sendspin leader with two members to group
    "frontend": ("slim-1", "sendspin-1", "sendspin-2", "sendspin-3"),
}
# browser tests of the frontend the run's server serves, in the browser image
FRONTEND_AREA = "frontend"
# areas a gate runs only when --areas names them, never with --all: new areas stay out of the
# gates everyone starts until they have proven steady
OPT_IN_AREAS = (FRONTEND_AREA, "multi_channel", "receivers")
# areas whose tests need every role of the area: the players and bridge journeys run on core's role
# with the area's other roles as partners, a multi-channel player is made of all its speakers, and
# the browser selects one player after the other and groups the Sendspin ones; a gate narrowed by
# --providers boots these areas whole
JOURNEY_AREAS = ("players", "bridge", "multi_channel", FRONTEND_AREA)
# MA provider domain per virtual player kind; --providers takes the domain or the kind
PLAYER_DOMAINS = {
    "sendspin": "sendspin",
    "airplay": "airplay",
    "dlna": "dlna",
    "slim": "squeezelite",
    "snap": "snapcast",
    "mpd": "mpd",
    "cast": "chromecast",
}
# provider domain per account set name prefix: set `apple-a` holds an `apple_music` provider
ACCOUNT_SET_PROVIDERS = {
    "spotify": "spotify",
    "apple": "apple_music",
    "tidal": "tidal",
    "ytm": "ytmusic",
    "qobuz": "qobuz",
    "deezer": "deezer",
}
# music areas, one per frozen account provider; selected by --providers, never by --areas
MUSIC_AREAS = tuple(ACCOUNT_SET_PROVIDERS.values())
# the Sendspin audio source; no player, so these areas boot it next to the roles they test on
SOURCE_ROLE = "source-1"
SOURCE_AREAS = ("streams",)
# device runs over these protocols boot it too: their speakers take a live source in FLAC only
# as a live HLS stream
SOURCE_PROTOCOLS = ("chromecast", "sonos")
# every role a deep run boots: the deep matrices want two of slim, snap and sendspin, the
# multi-channel player a third sendspin and a fourth to group it with, 5.1 on one player the
# player on a 5.1 sound card, `source_released` wants cast-1, and the queue checks also run on the
# second DLNA renderer
DEEP_ROLES = (
    "sendspin-1",
    "sendspin-2",
    "sendspin-3",
    "sendspin-4",
    "airplay-1",
    "dlna-1",
    "slim-1",
    "slim-2",
    "snap-1",
    "snap-2",
    "mpd-1",
    "cast-1",
    SURROUND_ROLE,
    CLING_ROLE,
    SOURCE_ROLE,
)
# --providers word for every registered bench device
ALL_DEVICES = "devices"
# joins a device id or `devices` to one of its protocols: `wiim-1:airplay`, `devices:airplay`
PROTOCOL_SEPARATOR = ":"


@dataclass(frozen=True)
class Providers:
    """What a --providers value selects."""

    # virtual player kinds in the given order, repeated for more players of a kind
    kinds: tuple[str, ...] = ()
    account_sets: tuple[str, ...] = ()
    # provider domains of the media servers to run as a container
    media_servers: tuple[str, ...] = ()
    # bench devices as (device id, protocol) pairs: one pass of a device over one of its protocols
    passes: tuple[tuple[str, str], ...] = ()

    @property
    def devices(self) -> tuple[str, ...]:
        """Return the ids of the selected devices, each once."""
        return tuple(sorted({device_id for device_id, _ in self.passes}))


def parse_providers(
    value: str, account_sets: Iterable[str], devices: Mapping[str, Device]
) -> Providers:
    """Resolve player domains or kinds, music domains or set names, media servers and devices.

    A device id or `devices` selects every protocol of the devices, `<id>:<domain>` one protocol
    of a device and `devices:<domain>` every device that speaks a protocol. Raises ValueError for
    a name that is none of these, or a music domain without exactly one set.
    """
    sets_known = sorted(account_sets)
    # the lab's own kind names are accepted too, `slim` for `squeezelite`
    kind_by_name = {**{d: k for k, d in PLAYER_DOMAINS.items()}, **{k: k for k in PLAYER_DOMAINS}}
    kinds: list[str] = []
    sets: list[str] = []
    media_servers: list[str] = []
    passes: set[tuple[str, str]] = set()
    for name in (part.strip() for part in value.split(",")):
        target, _, protocol = name.partition(PROTOCOL_SEPARATOR)
        if name in kind_by_name:
            kinds.append(kind_by_name[name])
        elif target == ALL_DEVICES or target in devices:
            passes.update(_passes(target, protocol, devices))
        elif name in sets_known:
            sets.append(name)
        elif name in MUSIC_AREAS:
            sets.append(_account_set(name, sets_known))
        elif name in MEDIA_SERVERS:
            media_servers.append(name)
        else:
            known = [*PLAYER_DOMAINS.values(), *MUSIC_AREAS, *MEDIA_SERVERS]
            known += [*sorted(devices), ALL_DEVICES]
            msg = f"unknown provider {name!r}, known: {', '.join(known)}"
            raise ValueError(msg)
    return Providers(
        tuple(kinds),
        tuple(dict.fromkeys(sets)),
        tuple(dict.fromkeys(media_servers)),
        tuple(sorted(passes)),
    )


def account_set_provider(account_set: str) -> str:
    """Return the music provider domain of an account set, `apple_music` for `apple-a`."""
    return ACCOUNT_SET_PROVIDERS[account_set.rsplit("-", 1)[0]]


def account_set_area(account_set: str) -> str:
    """Return the music area of an account set, `music_apple_music` for `apple-a`."""
    return f"music_{account_set_provider(account_set)}"


def purpose(mode: str, ref: str, *parts: str, keep: bool = False) -> str:
    """Return what a run is for, as `lab status` and `lab runs` show it: `gate pr/7244 queue`."""
    words = [mode, ref, *(part for part in parts if part)]
    return " ".join([*words, "keep"] if keep else words)


def area_marker(area: str) -> str:
    """Return the pytest marker of an area, `area_queue` for `queue`."""
    return f"area_{area}"


def provider_marker(domain: str) -> str:
    """Return the pytest marker of a player provider's journey, `provider_airplay`."""
    return f"provider_{domain}"


def gate_expression(areas: tuple[str, ...], domains: tuple[str, ...] = ()) -> str:
    """Return the pytest -m expression of a gate over `areas` and the journeys of `domains`.

    Core is always included.
    """
    selected = (CORE_AREA, *(area for area in areas if area != CORE_AREA))
    markers = [*map(area_marker, selected), *map(provider_marker, domains)]
    return f"gate and ({' or '.join(markers)})"


def all_areas() -> tuple[str, ...]:
    """Return the areas of a run over everything: every area but the opt-in ones."""
    return tuple(area for area in AREA_ROLES if area not in OPT_IN_AREAS)


def all_expression() -> str:
    """Return the pytest -m expression of a run over everything: every gate test but opt-in ones."""
    return f"gate and not ({' or '.join(map(area_marker, OPT_IN_AREAS))})"


def gate_roles(areas: tuple[str, ...]) -> tuple[str, ...]:
    """Return the roles a gate run over `areas` boots, in a stable order."""
    roles: list[str] = []
    for area in (CORE_AREA, *areas):
        roles += [role for role in AREA_ROLES[area] if role not in roles]
    return with_source(tuple(roles), areas)


def with_source(roles: tuple[str, ...], areas: Iterable[str]) -> tuple[str, ...]:
    """Return `roles` with the audio source added when one of `areas` plays it."""
    if SOURCE_ROLE in roles or not any(area in SOURCE_AREAS for area in areas):
        return roles
    return (*roles, SOURCE_ROLE)


def with_companion_roles(roles: tuple[str, ...], domains: Iterable[str]) -> tuple[str, ...]:
    """Return `roles` with the roles added that come with the player providers `domains`."""
    return (*roles, *(role for domain in domains for role in COMPANION_ROLES.get(domain, ())))


def all_roles() -> tuple[str, ...]:
    """Return the roles of a run over every area and journey: the areas' plus one of each kind.

    The opt-in areas are not part of it.
    """
    roles = gate_roles(all_areas())
    return roles + tuple(f"{k}-1" for k in PLAYER_DOMAINS if f"{k}-1" not in roles)


def _passes(target: str, protocol: str, devices: Mapping[str, Device]) -> list[tuple[str, str]]:
    """Return the passes `<target>[:<protocol>]` selects; `target` is a device id or `devices`."""
    if not devices:
        raise ValueError("the [devices] registry is empty")
    # a home theater set couples devices that `devices` runs on their own
    every = sorted(device_id for device_id, device in devices.items() if not device.members)
    selected = every if target == ALL_DEVICES else [target]
    passes = [
        (device_id, domain)
        for device_id in selected
        for domain in devices[device_id].providers
        if domain == protocol or not protocol
    ]
    if not passes and target == ALL_DEVICES:
        msg = f"no device speaks {protocol!r}"
        raise ValueError(msg)
    if not passes:
        msg = f"{target} speaks {', '.join(devices[target].providers)}, not {protocol!r}"
        raise ValueError(msg)
    return passes


def _account_set(domain: str, account_sets: list[str]) -> str:
    """Return the one frozen set holding a music provider domain."""
    matching = [s for s in account_sets if ACCOUNT_SET_PROVIDERS.get(s.rsplit("-", 1)[0]) == domain]
    if len(matching) != 1:
        found = ", ".join(matching) if matching else "none"
        msg = f"{domain} needs exactly one frozen account set, found {found}; name the set"
        raise ValueError(msg)
    return matching[0]
