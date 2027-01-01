"""Bring a booted run server to the state scenarios expect: music library and players."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from typing import Any

import aiohttp
from music_assistant_client import MusicAssistantClient

from labctl.devices import DEVICE_VOLUME, Device, matches
from labctl.media_server import MediaServer
from labctl.protocols import (
    linked_domains,
    output_option,
    output_pending,
    player_of_protocol,
    protocol_id,
    protocol_key,
)
from labctl.runs import MPD_PORT, role_kind

READY_TIMEOUT_S = 180.0
PLAYERS_TIMEOUT_S = 60.0
SYNC_TIMEOUT_S = 60.0
POLL_S = 0.5
MUSIC_PATH = "/music"
# unity gain, so captures carry the tone level; several providers start players lower
PLAYER_VOLUME = 100
# the server takes a device's own level when it connects to it, on a HomePod 0.14 s after the set
VOLUME_SETTLE_S = 5.0
VOLUME_TIMEOUT_S = 30.0
# native AirPlay 2 (PTP) stays silent with shairport-sync's nqptp; see docs/players.md
AIRPLAY_STREAMING_MODE = "ap2_compat"
# player setting that picks the protocol a player plays over
PREFERRED_OUTPUT_KEY = "preferred_output_protocol"
# player setting for the most a player plays at, in percent
MAX_VOLUME_KEY = "max_volume"
# providers whose players are no bench hardware: sync groups and the browser's own player
LOCAL_PLAYER_PROVIDERS = ("sync_group", "builtin_player")
# MA provider domain per player kind; sendspin is builtin
PROVIDER_DOMAINS = {
    "airplay": "airplay",
    "dlna": "dlna",
    "cling": "dlna",
    "slim": "squeezelite",
    "snap": "snapcast",
    "mpd": "mpd",
    "cast": "chromecast",
}
# answers to the setup flow of an unpaired Sendspin source, by step: allow its input, no autostart
SOURCE_SETUP_VALUES: dict[str, dict[str, Any]] = {
    "approve_device_source": {"connect_method": "unpaired_with_input"},
    "source_autostart": {"source_autostart_target": "off"},
}


async def wait_running(url: str, timeout: float = READY_TIMEOUT_S) -> None:
    """Wait until `/info` answers and reports the core as running (builtin providers loaded)."""
    try:
        async with aiohttp.ClientSession() as session, asyncio.timeout(timeout):
            while True:
                try:
                    async with session.get(f"{url}/info") as response:
                        if response.ok and (await response.json())["status"] == "running":
                            return
                except aiohttp.ClientError:
                    pass
                await asyncio.sleep(POLL_S)
    except TimeoutError:
        msg = f"server not running after {timeout:.0f} s"
        raise RuntimeError(msg) from None


async def bootstrap(
    url: str,
    token: str,
    roles: tuple[str, ...],
    track_count: int | None,
    devices: dict[str, Device],
    protocol: str | None = None,
    media_server: MediaServer | None = None,
) -> None:
    """Add player providers, wait for every role and device; `track_count` also adds the tones.

    `protocol` pins the output of every device that plays over that provider domain to it. With
    `media_server`, the library's `track_count` tracks come from that server instead of the tones.
    """
    await wait_running(url)
    async with MusicAssistantClient(url, None, token=token) as client:
        # providers first, so discovery runs while the library syncs
        await _add_player_providers(client, roles, devices)
        if track_count is not None:
            if media_server is None:
                instance_ids = [await add_music_folder(client, MUSIC_PATH)]
            else:
                instance_ids = await _add_media_server(client, media_server)
            await client.send_command("music/sync", providers=instance_ids)
            await _wait_track_count(client, track_count)
        await _name_mpd_players(client, roles)
        await _approve_sources(client, roles)
        players = await _wait_players(client, roles, devices, protocol)
        if protocol is not None:
            await _pin_outputs(client, [players[device] for device in devices], protocol)
        await _prepare_players(client, players, roles)


async def add_devices(
    client: MusicAssistantClient, devices: dict[str, Device], max_volume: int
) -> dict[str, dict[str, Any]]:
    """Add the devices' providers and wait for their players; return the players by device id.

    Each player starts at DEVICE_VOLUME and then gets `max_volume` as the most it plays at.
    """
    await _add_player_providers(client, (), devices)
    players = await _wait_players(client, (), devices)
    # before the cap: the server scales a capped player's volume onto the device's range, so a
    # device that rounds its level, as a Chromecast does, never reports DEVICE_VOLUME under it.
    # A cap the data dir came with goes first, for the same reason.
    for player in players.values():
        conf = await client.send_command("config/players/get", player_id=player["player_id"])
        entry = (conf.get("values") or {}).get(MAX_VOLUME_KEY)
        cap = entry.get("value") if isinstance(entry, dict) else entry
        if cap not in (None, 100):
            await client.send_command(
                "config/players/save",
                player_id=player["player_id"],
                values={MAX_VOLUME_KEY: 100},
            )
    await _hold_device_volumes(
        client,
        {
            device: player["player_id"]
            for device, player in players.items()
            if "volume_set" in player["supported_features"]
        },
    )
    for player in players.values():
        await client.send_command(
            "config/players/save",
            player_id=player["player_id"],
            values={MAX_VOLUME_KEY: max_volume},
        )
    return players


async def disable_other_players(
    client: MusicAssistantClient, devices: dict[str, Device], players: dict[str, dict[str, Any]]
) -> list[str]:
    """Disable every player the server found besides the devices; return their names.

    The bench network has more speakers than a session leases, and the app should not play on
    one another session has. A player that matches a device is one of its own protocols; sync
    groups and the browser's own player are no bench hardware.
    """
    keep = {player["player_id"] for player in players.values()}
    disabled: list[str] = []
    for player in await client.send_command("players/all"):
        protocols = [o["protocol_domain"] for o in player.get("output_protocols") or ()]
        if (
            player["player_id"] in keep
            or player["provider"].split("--", 1)[0] in LOCAL_PLAYER_PROVIDERS
            or any(
                matches(device, player.get("name") or "", player["provider"], protocols)
                for device in devices.values()
            )
        ):
            continue
        await client.send_command(
            "config/players/save", player_id=player["player_id"], values={"enabled": False}
        )
        disabled.append(player.get("name") or player["player_id"])
    return sorted(disabled)


async def add_music_folder(client: MusicAssistantClient, path: str) -> str:
    """Set up filesystem_local on the music folder `path` through its setup flow.

    Returns the instance id of the new provider.
    """
    step = await client.send_command("config/providers/setup", provider_domain="filesystem_local")
    step = await client.send_command(
        "config/flows/submit",
        flow_id=step["flow_id"],
        values={"content_type": "music", "path": path},
    )
    if step["type"] != "finish":
        msg = f"filesystem_local setup did not finish: {step}"
        raise RuntimeError(msg)
    instance_id: str = step["result"]["instance_id"]
    return instance_id


async def add_provider(
    client: MusicAssistantClient, domain: str, values: Mapping[str, Mapping[str, Any]]
) -> str:
    """Add a provider with `values` for its setup flow, by step id; return its instance id."""
    step = await client.send_command("config/providers/setup", provider_domain=domain)
    step = await _answer_flow(client, step, values, domain)
    instance_id: str = step["result"]["instance_id"]
    return instance_id


async def _add_player_providers(
    client: MusicAssistantClient, roles: tuple[str, ...], devices: dict[str, Device]
) -> None:
    """Set up the provider of every role kind and device in the run; MPD gets its hosts listed."""
    domains = {PROVIDER_DOMAINS[kind] for kind in map(role_kind, roles) if kind in PROVIDER_DOMAINS}
    domains |= {domain for device in devices.values() for domain in device.providers}
    # an account set's golden keeps the providers earlier runs added
    existing = {
        conf["domain"]: conf["instance_id"]
        for conf in await client.send_command("config/providers")
    }
    for domain in sorted(domains):
        instance_id = existing.get(domain) or await _setup_provider(client, domain)
        if domain == PROVIDER_DOMAINS["mpd"]:
            # MPD has no discovery: one manual entry per role, by compose service name
            hosts = [f"{role}:{MPD_PORT}" for role in roles if role_kind(role) == "mpd"]
            await client.send_command(
                "config/providers/save",
                provider_domain=domain,
                values={"manual_discovery_ip_addresses": hosts},
                instance_id=instance_id,
            )


async def _setup_provider(client: MusicAssistantClient, domain: str) -> str:
    """Add a provider that needs no setup values and return its instance id."""
    step = await client.send_command("config/providers/setup", provider_domain=domain)
    if step["type"] != "finish":
        msg = f"{domain} setup did not finish: {step}"
        raise RuntimeError(msg)
    instance_id: str = step["result"]["instance_id"]
    return instance_id


async def _name_mpd_players(client: MusicAssistantClient, roles: tuple[str, ...]) -> None:
    """Rename MPD players to `lab-<role>`; the provider names them after the host."""
    wanted = {f"mpd_{role}_{MPD_PORT}": f"lab-{role}" for role in roles if role_kind(role) == "mpd"}
    try:
        async with asyncio.timeout(PLAYERS_TIMEOUT_S):
            while wanted:
                players: list[dict[str, Any]] = await client.send_command("players/all")
                for mpd_id in list(wanted):
                    if player := player_of_protocol(players, mpd_id):
                        await client.send_command(
                            "config/players/save",
                            player_id=player["player_id"],
                            values={"name": wanted.pop(mpd_id)},
                        )
                await asyncio.sleep(POLL_S)
    except TimeoutError:
        msg = f"MPD players not registered after {PLAYERS_TIMEOUT_S:.0f} s: {sorted(wanted)}"
        raise RuntimeError(msg) from None


async def _approve_sources(client: MusicAssistantClient, roles: tuple[str, ...]) -> None:
    """Approve every source role (`lab-<role>`) with its audio input once the server lists it."""
    pending = {f"lab-{role}" for role in roles if role_kind(role) == "source"}
    try:
        async with asyncio.timeout(PLAYERS_TIMEOUT_S):
            while pending:
                players: list[dict[str, Any]] = await client.send_command("players/all")
                for player in players:
                    if player["name"] in pending and player["needs_setup"]:
                        await _run_source_setup(client, player["player_id"])
                        pending.discard(player["name"])
                await asyncio.sleep(POLL_S)
    except TimeoutError:
        msg = f"sources not listed after {PLAYERS_TIMEOUT_S:.0f} s: {sorted(pending)}"
        raise RuntimeError(msg) from None


async def _run_source_setup(client: MusicAssistantClient, player_id: str) -> None:
    """Answer a source's setup flow with SOURCE_SETUP_VALUES; abort and raise on anything else."""
    step = await client.send_command("config/players/setup", player_id=player_id)
    await _answer_flow(client, step, SOURCE_SETUP_VALUES, f"source {player_id}")


async def _add_media_server(client: MusicAssistantClient, server: MediaServer) -> list[str]:
    """Set up a media server's provider instances through their flow; return the instance ids."""
    return [await add_provider(client, server.domain, values) for values in server.setups()]


async def _answer_flow(
    client: MusicAssistantClient,
    step: dict[str, Any],
    values: Mapping[str, Mapping[str, Any]],
    subject: str,
) -> dict[str, Any]:
    """Answer a setup flow from `step` on with `values` by step id; return its finish step.

    Waits while the server shows a progress step, which has its own deadline there. Aborts the flow
    and raises on a step without values or with rejected ones.
    """
    while step["type"] in ("form", "progress"):
        if step["type"] == "progress":
            await asyncio.sleep(POLL_S)
            step = await client.send_command("config/flows/get", flow_id=step["flow_id"])
            continue
        answer = values.get(step["step_id"])
        if answer is None or step.get("errors"):
            await client.send_command("config/flows/abort", flow_id=step["flow_id"])
            # without the step's entries, which repeat the submitted values, passwords included
            msg = f"{subject} setup stopped at an unexpected step: {_describe_step(step)}"
            raise RuntimeError(msg)
        step = await client.send_command(
            "config/flows/submit", flow_id=step["flow_id"], values=answer
        )
    if step["type"] != "finish":
        msg = f"{subject} setup did not finish: {_describe_step(step)}"
        raise RuntimeError(msg)
    return step


def _describe_step(step: dict[str, Any]) -> str:
    """Return the type and id of a setup flow's step, with its errors or reason."""
    problem = step.get("errors") or step.get("reason") or "no error"
    return f"{step['type']} {step.get('step_id')}, {problem}"


async def _wait_track_count(client: MusicAssistantClient, expected: int) -> None:
    """Wait until the library holds exactly the tone manifest's tracks."""
    count = 0
    try:
        async with asyncio.timeout(SYNC_TIMEOUT_S):
            while (count := await client.send_command("music/tracks/count")) != expected:
                await asyncio.sleep(POLL_S)
    except TimeoutError:
        msg = f"library has {count} tracks after {SYNC_TIMEOUT_S:.0f} s, expected {expected}"
        raise RuntimeError(msg) from None


async def _wait_players(
    client: MusicAssistantClient,
    roles: tuple[str, ...],
    devices: dict[str, Device],
    protocol: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Wait until every role (`lab-<role>`) and device is an available player; return them by id.

    A device's player counts once the server has linked every provider of the device into it. With
    `protocol`, its output over that provider domain has to be available too.
    """
    wanted = len(roles) + len(devices)
    found: dict[str, dict[str, Any]] = {}
    # providers not linked yet into the player of a device, as last seen
    unlinked: dict[str, list[str]] = {}
    try:
        async with asyncio.timeout(PLAYERS_TIMEOUT_S):
            while True:
                players: list[dict[str, Any]] = await client.send_command("players/all")
                available = [p for p in players if p["available"]]
                found = {role: p for role in roles for p in available if p["name"] == f"lab-{role}"}
                for device_id, device in devices.items():
                    for player in available:
                        if matches(
                            device,
                            player["name"],
                            player["provider"],
                            [o["protocol_domain"] for o in player["output_protocols"]],
                        ):
                            linked = linked_domains(player)
                            # the server refuses to pin an output that is not available yet
                            if protocol is not None and output_pending(player, protocol):
                                linked.discard(protocol)
                            unlinked[device_id] = [d for d in device.providers if d not in linked]
                            if not unlinked[device_id]:
                                found[device_id] = player
                if len(found) == wanted:
                    return found
                await asyncio.sleep(POLL_S)
    except TimeoutError:
        missing = [
            f"{key} without {','.join(unlinked[key])}" if unlinked.get(key) else key
            for key in sorted({*roles, *devices} - set(found))
        ]
        msg = f"players missing after {PLAYERS_TIMEOUT_S:.0f} s: {missing}"
        raise RuntimeError(msg) from None


async def _pin_outputs(
    client: MusicAssistantClient, players: list[dict[str, Any]], protocol: str
) -> None:
    """Make each player play over `protocol`; one without such an output keeps the server's pick."""
    for player in players:
        if (option := output_option(player, protocol)) is not None:
            await client.send_command(
                "config/players/save",
                player_id=player["player_id"],
                values={PREFERRED_OUTPUT_KEY: option},
            )


async def _prepare_players(
    client: MusicAssistantClient, players: dict[str, dict[str, Any]], roles: tuple[str, ...]
) -> None:
    """Set roles to unity volume and hold devices low; pin the AirPlay roles' streaming mode."""
    for player_key, player in players.items():
        if player_key in roles and "volume_set" in player["supported_features"]:
            await client.send_command(
                "players/cmd/volume_set", player_id=player["player_id"], volume_level=PLAYER_VOLUME
            )
        # a real AirPlay device such as a HomePod keeps native AirPlay 2
        if player_key not in roles or role_kind(player_key) != "airplay":
            continue
        # the setting belongs to the player's AirPlay protocol
        airplay_key = protocol_key(protocol_id(player, "airplay"), "streaming_mode")
        await client.send_command(
            "config/players/save",
            player_id=player["player_id"],
            values={airplay_key: AIRPLAY_STREAMING_MODE},
        )
    # last, so the devices' levels have held right up to the first test
    await _hold_device_volumes(
        client,
        {
            device: player["player_id"]
            for device, player in players.items()
            if device not in roles and "volume_set" in player["supported_features"]
        },
    )


async def _hold_device_volumes(client: MusicAssistantClient, player_ids: dict[str, str]) -> None:
    """Set the devices to DEVICE_VOLUME until the server reports nothing else for VOLUME_SETTLE_S.

    `player_ids` maps each device id to its player id.
    """
    levels: dict[str, int | None] = dict.fromkeys(player_ids)
    set_at = float("-inf")
    try:
        async with asyncio.timeout(VOLUME_TIMEOUT_S):
            # one loop for all devices: a client that is not listening runs one command at a time
            while True:
                off = [device for device, level in levels.items() if level != DEVICE_VOLUME]
                if not off and time.monotonic() - set_at >= VOLUME_SETTLE_S:
                    return
                for device in off:
                    await client.send_command(
                        "players/cmd/volume_set",
                        player_id=player_ids[device],
                        volume_level=DEVICE_VOLUME,
                    )
                    set_at = time.monotonic()
                await asyncio.sleep(POLL_S)
                for device, player_id in player_ids.items():
                    player = await client.send_command("players/get", player_id=player_id)
                    levels[device] = player["volume_level"]
    except TimeoutError:
        reported = ", ".join(f"{device} at {level}" for device, level in levels.items())
        msg = (
            f"volume {DEVICE_VOLUME} did not hold for {VOLUME_SETTLE_S:.0f} s within"
            f" {VOLUME_TIMEOUT_S:.0f} s: {reported}"
        )
        raise RuntimeError(msg) from None
