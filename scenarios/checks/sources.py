"""Source checks: the run's Sendspin audio source plays on a player, stops and is released."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from music_assistant_models.enums import PlaybackState

from labctl.analyze import SOURCE_TONE
from labctl.protocols import output_option, protocol_key
from scenarios.checks import bench
from scenarios.checks.containers import role_log
from scenarios.checks.context import check
from scenarios.checks.queue import (
    CAPTURE_SETTLE_S,
    COMMAND_TIMEOUT_S,
    HEARD_MIN_S,
    HEARD_TIMEOUT_S,
    PAUSE_SILENT_WITHIN_S,
    POLL_S,
    describe,
    hear,
)
from scenarios.helpers import until

if TYPE_CHECKING:
    from scenarios.checks.context import CheckContext

SOURCE_RELEASE_ISSUES = ("server#8677",)

# the source dials the server every 5 s while unconnected
LISTED_TIMEOUT_S = 15.0
# measured 1.0 s on sendspin and 1.3 to 1.4 s on slim over four starts (2026-12-10)
MAX_SOURCE_START_S = 4.0
# a speaker that takes FLAC only as HLS, as Cast and Sonos do, gets a live source in it as live HLS
LIVE_SOURCE_QUALITY_KEY = "live_source_playback_quality"
LIVE_HLS_QUALITY = "lossless_compressed"
# lab-source logs these when the server opens and closes its input stream
SOURCE_STARTED_LOGGED = "streaming started"
SOURCE_STOPPED_LOGGED = "streaming stopped"
# measured 0.06 to 0.25 s on Cast devices and 2.0 s on Sonos speakers (2026-12-12 and 13); a
# stream left to end by itself releases the source only after its idle timeout of 30 s
MAX_SOURCE_RELEASE_S = 5.0
RESELECT_AFTER_S = 10.0
SOURCE_KEEPS_PLAYING_S = 5.0


@check
async def source_plays(ctx: CheckContext, role: str, source: str) -> None:
    """Check the audio source role `source` is heard on `role` within a few seconds and stops."""
    player_id = ctx.player_id(role)
    with ctx.step("listed"):
        uri = await live_source_uri(ctx, f"lab-{source}")
    try:
        selected = time.time()
        await ctx.client.players.select_source(player_id, uri)
        with ctx.step("heard"):
            heard = await hear(ctx, role, SOURCE_TONE, selected, HEARD_MIN_S, HEARD_TIMEOUT_S)
            start_s = heard.t0 - selected
            ctx.record_property("source_start_s", round(start_s, 2))
            assert start_s <= MAX_SOURCE_START_S, f"source heard {start_s:.1f} s after select"

        stopped = time.time()
        await ctx.client.players.stop(player_id)
        with ctx.step("stops"):
            await until(_playing(ctx, player_id, playing=False), COMMAND_TIMEOUT_S, POLL_S)
            await asyncio.sleep(CAPTURE_SETTLE_S)
            sound = [
                seg
                for seg in ctx.capture(role, stopped).timeline()
                if seg.kind != "silence" and seg.t1 > stopped + PAUSE_SILENT_WITHIN_S
            ]
            assert not sound, f"sound after stop: {describe(sound, stopped)}"
    finally:
        # the test's teardown stops the queue, which leaves a selected source playing
        await ctx.client.players.stop(player_id)


@check
async def source_released(ctx: CheckContext, subject: str, source: str, protocol: str) -> None:
    """Check a stop releases a source played as live HLS within 5 s, and it replays 10 s later.

    `subject` is a role or device that plays the source over `protocol`.
    """
    player_id = ctx.player_id(subject)
    key = _live_source_quality_key(ctx, player_id, protocol)
    with ctx.step("listed"):
        uri = await live_source_uri(ctx, f"lab-{source}")
    with ctx.step("hls_quality"):
        previous = await _player_setting(ctx, player_id, key)
        await _save_player_setting(ctx, player_id, key, LIVE_HLS_QUALITY)
    try:
        await _select_source(ctx, player_id, source, uri, "plays")
        stopped = time.time()
        await ctx.client.players.stop(player_id)
        with ctx.step("stops", SOURCE_RELEASE_ISSUES):
            await until(_playing(ctx, player_id, playing=False), bench.COMMAND_TIMEOUT_S, POLL_S)
        with ctx.step("released", SOURCE_RELEASE_ISSUES):
            released = await _until_logged(
                source, SOURCE_STOPPED_LOGGED, stopped, stopped + MAX_SOURCE_RELEASE_S
            )
            ctx.record_property("source_released_s", round(released - stopped, 2))

        await asyncio.sleep(stopped + RESELECT_AFTER_S - time.time())
        streaming = await _select_source(ctx, player_id, source, uri, "plays_again")
        with ctx.step("keeps_playing", SOURCE_RELEASE_ISSUES):
            await asyncio.sleep(SOURCE_KEEPS_PLAYING_S)
            player = ctx.client.players.get(player_id)
            state = player.playback_state if player is not None else None
            assert state == PlaybackState.PLAYING, f"player {state} {SOURCE_KEEPS_PLAYING_S} s on"
            lines = await role_log(source, streaming)
            cut = [stamp for stamp, line in lines if SOURCE_STOPPED_LOGGED in line]
            assert not cut, f"{source} stopped streaming {cut[0] - streaming:.1f} s after its start"
    finally:
        # the test's teardown stops the queue, which leaves a selected source playing
        await ctx.client.players.stop(player_id)
        await _save_player_setting(ctx, player_id, key, previous)


async def live_source_uri(ctx: CheckContext, name: str) -> str:
    """Return the uri of the live source called `name` once the server lists it."""
    deadline = time.monotonic() + LISTED_TIMEOUT_S
    while True:
        sources = await ctx.client.music.get_live_sources()
        if uri := next((source.id for source in sources if source.name == name), None):
            return uri
        assert time.monotonic() < deadline, f"no live source {name} within {LISTED_TIMEOUT_S:.0f} s"
        await asyncio.sleep(POLL_S)


async def _select_source(
    ctx: CheckContext, player_id: str, source: str, uri: str, step: str
) -> float:
    """Select the source in step `step` until the player plays it; return when it streamed."""
    selected = time.time()
    with ctx.step(step, SOURCE_RELEASE_ISSUES):
        await ctx.client.players.select_source(player_id, uri)
        await until(_playing(ctx, player_id), bench.START_TIMEOUT_S, POLL_S)
        # the server opens the source once the player asks for the stream
        streaming = await _until_logged(
            source, SOURCE_STARTED_LOGGED, selected, selected + bench.START_TIMEOUT_S
        )
        ctx.record_property(f"source_{step}_s", round(time.time() - selected, 2))
    return streaming


async def _until_logged(role: str, text: str, since: float, until: float) -> float:
    """Poll the role's log for a line with `text` from `since` to `until`; return its time."""
    while True:
        lines = await role_log(role, since)
        if logged := [stamp for stamp, line in lines if text in line and stamp <= until]:
            return logged[0]
        assert time.time() <= until, f"{role} logged no {text!r} within {until - since:.1f} s"
        await asyncio.sleep(POLL_S)


def _live_source_quality_key(ctx: CheckContext, player_id: str, protocol: str) -> str:
    """Return the key of the live source quality setting of the player's output over `protocol`."""
    player = ctx.client.players.get(player_id)
    option = output_option(player.to_dict(), protocol) if player is not None else None
    assert option is not None, f"{player_id} has no output over {protocol}"
    # the settings of the native protocol are the player's own, another's carry its output id
    if option == "native":
        return LIVE_SOURCE_QUALITY_KEY
    return protocol_key(option, LIVE_SOURCE_QUALITY_KEY)


async def _player_setting(ctx: CheckContext, player_id: str, key: str) -> str:
    """Return a player setting as the server holds it, its default while unset."""
    config = await ctx.client.send_command("config/players/get", player_id=player_id)
    entry = config["values"].get(key)
    assert entry is not None, f"{player_id} has no setting {key}"
    return str(entry["default_value"] if entry["value"] is None else entry["value"])


async def _save_player_setting(ctx: CheckContext, player_id: str, key: str, value: str) -> None:
    """Save a player setting; fail unless the server then holds `value`."""
    await ctx.client.send_command("config/players/save", player_id=player_id, values={key: value})
    stored = await _player_setting(ctx, player_id, key)
    assert stored == value, f"{key} of {player_id} is {stored} after saving {value}"


def _playing(ctx: CheckContext, player_id: str, playing: bool = True) -> Callable[[], bool]:
    """Condition for `until` that the player plays, or with `playing` False, that it does not."""

    def holds() -> bool:
        player = ctx.client.players.get(player_id)
        return player is not None and (player.playback_state == PlaybackState.PLAYING) == playing

    holds.__name__ = f"{player_id} {'playing' if playing else 'left playing'}"
    return holds
