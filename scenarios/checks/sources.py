"""Source checks: the run's Sendspin audio source plays on a player and stops."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from music_assistant_models.enums import PlaybackState

from labctl.analyze import SOURCE_TONE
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

# the source dials the server every 5 s while unconnected
LISTED_TIMEOUT_S = 15.0
# measured 1.0 s on sendspin and 1.3 to 1.4 s on slim over four starts (2026-12-10)
MAX_SOURCE_START_S = 4.0


@check
async def source_plays(ctx: CheckContext, role: str, source: str) -> None:
    """Check the audio source role `source` is heard on `role` within a few seconds and stops."""
    player_id = ctx.player_id(role)

    def player_left_playing() -> bool:
        player = ctx.client.players.get(player_id)
        return player is not None and player.playback_state != PlaybackState.PLAYING

    with ctx.step("listed"):
        uri = await _live_source_uri(ctx, f"lab-{source}")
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
            await until(player_left_playing, COMMAND_TIMEOUT_S, POLL_S)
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


async def _live_source_uri(ctx: CheckContext, name: str) -> str:
    """Return the uri of the live source called `name` once the server lists it."""
    deadline = time.monotonic() + LISTED_TIMEOUT_S
    while True:
        sources = await ctx.client.music.get_live_sources()
        if uri := next((source.id for source in sources if source.name == name), None):
            return uri
        assert time.monotonic() < deadline, f"no live source {name} within {LISTED_TIMEOUT_S:.0f} s"
        await asyncio.sleep(POLL_S)
