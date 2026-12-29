"""Receiver checks: Music Assistant's own AirPlay receiver plays, its go-librespot daemon starts."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Mapping
from typing import TYPE_CHECKING, Any

import aiohttp
from music_assistant_models.enums import PlaybackState

from labctl.bootstrap import add_provider
from scenarios.checks.containers import run_in
from scenarios.checks.context import check
from scenarios.checks.queue import POLL_S, describe, hear
from scenarios.helpers import until

if TYPE_CHECKING:
    from zeroconf.asyncio import AsyncServiceInfo

    from labctl.analyze import Segment
    from scenarios.checks.context import CheckContext

RECEIVER_ISSUES = ("server#9542",)

SERVER = "ma"
# the setup flow's setting for the players a plugin offers itself on
CONNECTED_PLAYERS = "connected_players"
RAOP_SERVICE = "_raop._tcp.local."
CONNECT_SERVICE = "_spotify-connect._tcp.local."
ANNOUNCED_TIMEOUT_S = 20.0
RESOLVE_TIMEOUT_MS = 2000

# long enough to still play when the sender is stopped
SENT_TONE = "a1t4"
SENDER_PIPE = "/tmp/lab-airplay-sender"
# the server's own AirPlay sender plays a file to a receiver: <file> <host> <port> [options]
SENDER = f"""
file=$1 host=$2 port=$3
shift 3
rm -f {SENDER_PIPE}
mkfifo {SENDER_PIPE}
exec 3<>{SENDER_PIPE}
printf 'START_UNIX_MS=0\\nACTION=START\\n' >&3
ffmpeg -v error -i "$file" -f s16le -ar 44100 -ac 2 - |
    /src/music_assistant/providers/airplay/bin/cliairplay-linux-$(uname -m) \\
        --cmdpipe {SENDER_PIPE} --port "$port" --volume 100 "$@" "$host"
"""

# measured from the sender's start 0.6 to 2.6 s on sendspin and 1.6 to 1.8 s on slim (2026-12-29)
HEARD_TIMEOUT_S = 15.0
HEARD_MIN_S = 5.0
# what the player still holds when the sender stops, measured 0.1 s on sendspin and 1.0 s on slim
MAX_SOUND_AFTER_STOP_S = 3.0
# the receiver ends a session 10 s after its client left, and only then stops the player
SESSION_END_TIMEOUT_S = 20.0

GET_INFO_TIMEOUT_S = 10.0
GET_INFO_OK = 101
# the server starts a daemon that exits again 2 s later, on another port
DAEMON_STAYS_UP_S = 10.0


@check
async def airplay_receiver_plays(ctx: CheckContext, role: str) -> None:
    """Check what an AirPlay sender plays to the role's receiver is heard, and stops with it."""
    player_id = ctx.player_id(role)
    async with _plugin(ctx, "airplay_receiver", {"players": {CONNECTED_PLAYERS: [player_id]}}):
        with ctx.step("announced", RECEIVER_ISSUES):
            receiver = await announced(RAOP_SERVICE, f"lab-{role}")
        tone = next(tone for tone in ctx.tones.tracks if tone.id == SENT_TONE)
        started = time.time()
        async with _sender(f"/music/tones/{tone.path}", receiver):
            with ctx.step("heard", RECEIVER_ISSUES):
                heard = await hear(ctx, role, SENT_TONE, started, HEARD_MIN_S, HEARD_TIMEOUT_S)
                ctx.record_property("receiver_heard_s", round(heard.t0 - started, 2))
            stopped = time.time()
        # not earlier, so a binary that does not run fails the check at what no longer works
        version = await run_in(SERVER, ["shairport-sync", "-V"])
        ctx.record_property("shairport_sync", version.strip())
        with ctx.step("ends", RECEIVER_ISSUES):

            def player_stopped() -> bool:
                player = ctx.client.players.get(player_id)
                return player is not None and player.playback_state != PlaybackState.PLAYING

            await until(player_stopped, SESSION_END_TIMEOUT_S, POLL_S)
            ctx.record_property("receiver_ended_s", round(time.time() - stopped, 2))
        with ctx.step("silent", RECEIVER_ISSUES):
            timeline = ctx.capture(role, stopped).timeline()
            last = max((seg.t1 for seg in timeline if seg.kind != "silence"), default=stopped)
            ctx.record_property("receiver_silent_s", round(last - stopped, 2))
            sound = sound_after(timeline, stopped)
            assert not sound, f"sound after the sender stopped: {describe(sound, stopped)}"


@check
async def go_librespot_starts(ctx: CheckContext, role: str) -> None:
    """Check the Spotify Connect plugin's go-librespot daemon is found, answers and stays up."""
    answers: dict[str, dict[str, Any]] = {
        "soloist_terms": {"backend": "go_librespot"},
        "players": {CONNECTED_PLAYERS: [ctx.player_id(role)]},
    }
    async with _plugin(ctx, "spotify_connect", answers):
        with ctx.step("announced", RECEIVER_ISSUES):
            device = await announced(CONNECT_SERVICE, f"lab-{role}")
        with ctx.step("answers", RECEIVER_ISSUES):
            info = await _get_info(device)
            ctx.record_property("go_librespot", str(info.get("libraryVersion")))
            assert info["status"] == GET_INFO_OK, f"getInfo answered {info}"
        with ctx.step("stays_up", RECEIVER_ISSUES):
            await asyncio.sleep(DAEMON_STAYS_UP_S)
            info = await _get_info(device)
            assert info["status"] == GET_INFO_OK, f"getInfo answered {info}"


async def announced(service_type: str, name: str) -> AsyncServiceInfo:
    """Return the mDNS service of `service_type` with `name` in its name once it resolves."""
    from zeroconf import IPVersion
    from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

    names: set[str] = set()

    def found(**change: Any) -> None:
        names.add(change["name"])

    zeroconf = AsyncZeroconf(ip_version=IPVersion.V4Only)
    browser = AsyncServiceBrowser(zeroconf.zeroconf, service_type, handlers=[found])
    deadline = time.monotonic() + ANNOUNCED_TIMEOUT_S
    try:
        while True:
            for service in [service for service in names if name in service]:
                info = AsyncServiceInfo(service_type, service)
                if await info.async_request(zeroconf.zeroconf, RESOLVE_TIMEOUT_MS):
                    return info
            assert time.monotonic() < deadline, (
                f"no {service_type} service of {name} within {ANNOUNCED_TIMEOUT_S:.0f} s,"
                f" found {sorted(names) or 'none'}"
            )
            await asyncio.sleep(POLL_S)
    finally:
        await browser.async_cancel()
        await zeroconf.async_close()


def raop_options(properties: Mapping[str, str | None]) -> list[str]:
    """Return the sender's options for what a classic AirPlay receiver says of itself in mDNS."""
    fields = ("et", "am", "pk", "pw", "cn", "md")
    return [arg for key in fields if (value := properties.get(key)) for arg in (f"--{key}", value)]


def sound_after(timeline: list[Segment], stopped: float) -> list[Segment]:
    """Return the segments with sound past what a player may still hold at `stopped`."""
    return [
        seg
        for seg in timeline
        if seg.kind != "silence" and seg.t1 > stopped + MAX_SOUND_AFTER_STOP_S
    ]


@contextlib.asynccontextmanager
async def _plugin(
    ctx: CheckContext, domain: str, answers: Mapping[str, Mapping[str, Any]]
) -> AsyncIterator[None]:
    """Add the plugin with `answers` to its setup flow, by step id; remove it afterwards."""
    with ctx.step("added", RECEIVER_ISSUES):
        instance_id = await add_provider(ctx.client, domain, answers)
    try:
        yield
    finally:
        await ctx.client.send_command("config/providers/remove", instance_id=instance_id)


@contextlib.asynccontextmanager
async def _sender(file: str, receiver: AsyncServiceInfo) -> AsyncIterator[None]:
    """Play a file of the server's container to the receiver from there; stop it afterwards."""
    [host, *_], port = receiver.parsed_addresses(), str(receiver.port)
    options = ["--protocol", "raop", *raop_options(receiver.decoded_properties)]
    command = ["bash", "-c", SENDER, "sender", file, host, port, *options]
    sending = asyncio.create_task(run_in(SERVER, command))
    try:
        yield
    except BaseException as exc:
        # what the sender said tells a refused connection from a receiver that plays nothing
        if sending.done() and not sending.cancelled():
            exc.add_note(f"AirPlay sender ended: {sending.exception() or sending.result()}")
        raise
    finally:
        if not sending.done():
            await run_in(SERVER, ["bash", "-c", f"echo ACTION=STOP > {SENDER_PIPE}"])
            await sending


async def _get_info(device: AsyncServiceInfo) -> dict[str, Any]:
    """Return the answer of a Spotify Connect device to the request an app starts with."""
    [host, *_], path = device.parsed_addresses(), device.decoded_properties.get("CPath") or "/"
    timeout = aiohttp.ClientTimeout(total=GET_INFO_TIMEOUT_S)
    async with (
        aiohttp.ClientSession(timeout=timeout) as session,
        session.get(f"http://{host}:{device.port}{path}?action=getInfo") as response,
    ):
        # go-librespot sends its JSON without a content type
        info: dict[str, Any] = await response.json(content_type=None)
    return info
