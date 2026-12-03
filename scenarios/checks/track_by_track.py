"""Track by track checks: the queue starts each next track, a stop or pause at the end holds."""

from __future__ import annotations

import asyncio
import itertools
import shutil
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
from music_assistant_models.enums import EventType, QueueOption

from scenarios.checks.context import check
from scenarios.checks.queue import (
    ADVANCE_MARGIN_S,
    CAPTURE_SETTLE_S,
    COMMAND_TIMEOUT_S,
    POLL_S,
    START_TIMEOUT_S,
    TAIL_TONE_S,
    TONE_EDGE_LOSS_S,
    describe,
    queue_in,
    queue_left_playing,
    stop,
    tone_runs,
)
from scenarios.checks.streams import set_flow_mode
from scenarios.helpers import queue_playing, until

if TYPE_CHECKING:
    from music_assistant_models.media_items import Track

    from labctl.analyze import Manifest, Segment
    from scenarios.checks.context import CheckContext

TRACK_BY_TRACK_ISSUES = ("server#8462",)
TRACK_BY_TRACK = "track_by_track"

# the run's writable music folder, at /music/extra in the server
EXTRA_DIR = Path("/run/music-extra")
RATES_ARTIST = "Lab Artist Rates"
RATES_ALBUM = "Rates Album"
# the tones of album three, each written at its own sample rate
RATE_TONES = (("a3t1", 44100), ("a3t2", 96000), ("a3t3", 48000))
FILESYSTEM_DOMAIN = "filesystem_local"
SCAN_TIMEOUT_S = 30.0
# the queue waits 1 s at the end of a track, then the player opens the next stream: 1.6-1.7 s on
# MPD; a player whose end is only seen by its 5 s poll gives up to 5 s
MAX_TRACK_GAP_S = 3.0
# commands land this long before the end of the track, inside the server's 5 s end margin
COMMAND_BEFORE_END_S = 2.5
# well past the 1 s the queue waits before it starts the next track
HOLD_S = 8.0


@check
async def track_by_track_plays_through(ctx: CheckContext, role: str) -> None:
    """Check tracks of three sample rates play in order, each started by the queue, to the end."""
    queue_id = ctx.player_id(role)
    tones = tuple(tone_id for tone_id, _ in RATE_TONES)
    with ctx.step("method_set", TRACK_BY_TRACK_ISSUES):
        restore = await _set_track_by_track(ctx, role)
    try:
        media = await _rate_tracks(ctx)
        started = await _play(ctx, queue_id, media)
        with ctx.step("plays_track_by_track", TRACK_BY_TRACK_ISSUES):
            queue = await ctx.client.send_command("player_queues/get", queue_id=queue_id)
            assert queue is not None, f"queue {queue_id} unknown"
            assert not queue["flow_mode"], "the queue plays as one continuous stream"

        with ctx.step("advances", TRACK_BY_TRACK_ISSUES):
            for index in range(1, len(tones)):
                await ctx.events.wait_for(
                    EventType.QUEUE_UPDATED,
                    queue_playing(queue_id, index),
                    _duration(ctx, tones[index - 1]) + ADVANCE_MARGIN_S,
                    since=started,
                )
            last_started = time.time()

        with ctx.step("ends", TRACK_BY_TRACK_ISSUES):
            await ctx.events.wait_for(
                EventType.QUEUE_UPDATED,
                queue_left_playing(queue_id),
                _duration(ctx, tones[-1]) + ADVANCE_MARGIN_S,
                since=last_started,
            )
            ended = time.time()
        ctx.record_property("queue_s", round(ended - started, 1))

        await asyncio.sleep(CAPTURE_SETTLE_S)
        timeline = [seg for seg in ctx.capture(role).timeline() if seg.t1 > started]
        runs = tone_runs(timeline, tones)
        heard = describe(runs, started)
        with ctx.step("tones_in_order", TRACK_BY_TRACK_ISSUES):
            assert [run.kind for run in runs] == list(tones), f"heard {heard}"
            short = [
                run.kind
                for run in runs
                if run.duration < _duration(ctx, run.kind) - TONE_EDGE_LOSS_S
            ]
            assert not short, f"over {TONE_EDGE_LOSS_S} s shorter than the track: {short}"
            gaps = [b.t0 - a.t1 for a, b in itertools.pairwise(runs)]
            ctx.record_property("gaps_s", ", ".join(f"{gap:.2f}" for gap in gaps))
            assert all(gap <= MAX_TRACK_GAP_S for gap in gaps), (
                f"gaps over {MAX_TRACK_GAP_S} s; heard {heard}"
            )

        with ctx.step("stays_ended", TRACK_BY_TRACK_ISSUES):
            await _holds(ctx, queue_id, ended)
            tail = _tones_after(ctx, role, runs[-1].t1)
            assert not tail, f"tones after the queue ended: {describe(tail, started)}"
    finally:
        await stop(ctx, queue_id)
        if restore is not None:
            await set_flow_mode(ctx, role, restore)
        await _remove_rate_tracks(ctx)


@check
async def track_by_track_holds_at_the_end(ctx: CheckContext, role: str) -> None:
    """Check a stop and a pause just before the end of a track do not start the next track."""
    queue_id = ctx.player_id(role)
    first, second = (tone_id for tone_id, _ in RATE_TONES[:2])
    with ctx.step("method_set", TRACK_BY_TRACK_ISSUES):
        restore = await _set_track_by_track(ctx, role)
    try:
        media = (await _rate_tracks(ctx))[:2]
        for command in ("stop", "pause"):
            started = await _play(ctx, queue_id, media)
            await _until_elapsed(ctx, queue_id, _duration(ctx, first) - COMMAND_BEFORE_END_S)
            commanded = time.time()
            with ctx.step(f"{command}_holds", TRACK_BY_TRACK_ISSUES):
                await getattr(ctx.client.player_queues, command)(queue_id)
                await ctx.events.wait_for(
                    EventType.QUEUE_UPDATED,
                    queue_left_playing(queue_id),
                    COMMAND_TIMEOUT_S,
                    since=commanded,
                )
                # held from here: updates of the playing queue still arrive as the command lands
                await _holds(ctx, queue_id, time.time())
                queue = ctx.client.player_queues.get(queue_id)
                assert queue is not None, f"queue {queue_id} unknown"
                assert queue.current_index == 0, f"queue moved to index {queue.current_index}"
                await asyncio.sleep(CAPTURE_SETTLE_S)
                later = [seg for seg in _tones_after(ctx, role, started) if seg.kind == second]
                assert not later, f"{second} heard after the {command}: {describe(later, started)}"
            await stop(ctx, queue_id)
    finally:
        await stop(ctx, queue_id)
        if restore is not None:
            await set_flow_mode(ctx, role, restore)
        await _remove_rate_tracks(ctx)


async def _set_track_by_track(ctx: CheckContext, role: str) -> dict[str, str | bool] | None:
    """Set the role's player to track by track; return what to put back."""
    config = await ctx.client.send_command("config/players/get", player_id=ctx.player_id(role))
    keys = [key for key in config["values"] if key.split("||")[-1] == "playback_method"]
    assert keys, "the player has no playback method setting"
    offered = [
        key
        for key in keys
        if any(
            option["value"] == TRACK_BY_TRACK and not option.get("disabled")
            for option in config["values"][key]["options"]
        )
    ]
    assert offered, f"this server does not offer track by track on {role}: {', '.join(keys)}"
    return await set_flow_mode(ctx, role, dict.fromkeys(offered, TRACK_BY_TRACK))


async def _rate_tracks(ctx: CheckContext) -> list[Track]:
    """Write the tones at their sample rates to the music folder; return their library tracks."""
    await asyncio.to_thread(_write_rate_tracks, ctx.tones)
    await _sync(ctx)
    found: list[Track] = []

    async def all_found() -> bool:
        found[:] = [
            track
            for tone_id, rate in RATE_TONES
            for track in await ctx.client.music.get_library_tracks(
                search=_rate_title(tone_id, rate), limit=1
            )
        ]
        return len(found) == len(RATE_TONES)

    deadline = time.monotonic() + SCAN_TIMEOUT_S
    while not await all_found():
        assert time.monotonic() < deadline, f"{len(found)} of the rate tracks in the library"
        await asyncio.sleep(POLL_S)
    return found


def _write_rate_tracks(tones: Manifest) -> None:
    """Encode each tone at its sample rate, tagged as a track of the rates album."""
    from tones.generate import synthesize

    folder = EXTRA_DIR / RATES_ARTIST / RATES_ALBUM
    folder.mkdir(parents=True, exist_ok=True)
    for number, (tone_id, rate) in enumerate(RATE_TONES, start=1):
        tone = next(t for t in tones.tracks if t.id == tone_id)
        name = _rate_title(tone_id, rate)
        signal = synthesize(tone, tones.chirp, rate)
        pcm = np.repeat(np.round(signal * 32767).astype("<i2"), 2).tobytes()
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
        cmd += ["-f", "s16le", "-ar", str(rate), "-ac", "2", "-i", "pipe:0"]
        tags = {
            "title": name,
            "artist": RATES_ARTIST,
            "album": RATES_ALBUM,
            "album_artist": RATES_ARTIST,
            "track": str(number),
        }
        for key, value in tags.items():
            cmd += ["-metadata", f"{key}={value}"]
        cmd += ["-c:a", "flac", str(folder / f"{number:02d} - {name}.flac")]
        subprocess.run(cmd, input=pcm, check=True)


async def _remove_rate_tracks(ctx: CheckContext) -> None:
    """Remove the rates album from the music folder and the library."""
    shutil.rmtree(EXTRA_DIR / RATES_ARTIST, ignore_errors=True)
    await _sync(ctx)


async def _sync(ctx: CheckContext) -> None:
    """Start a library sync of the music folder provider."""
    [instance_id] = [p.instance_id for p in ctx.client.providers if p.domain == FILESYSTEM_DOMAIN]
    await ctx.client.send_command("music/sync", providers=[instance_id])


async def _play(ctx: CheckContext, queue_id: str, media: list[Track]) -> float:
    """Replace the queue with `media` and wait until it plays; return play time."""
    started = time.time()
    with ctx.step("starts", TRACK_BY_TRACK_ISSUES):
        await ctx.client.player_queues.play_media(queue_id, media, QueueOption.REPLACE)
        await ctx.events.wait_for(
            EventType.QUEUE_UPDATED, queue_playing(queue_id, 0), START_TIMEOUT_S, since=started
        )
    return started


async def _until_elapsed(ctx: CheckContext, queue_id: str, position: float) -> None:
    """Wait until the queue's current item reached `position`."""

    def reached() -> bool:
        queue = ctx.client.player_queues.get(queue_id)
        return queue is not None and queue.corrected_elapsed_time >= position

    await until(reached, position + START_TIMEOUT_S, POLL_S / 5)


async def _holds(ctx: CheckContext, queue_id: str, since: float) -> None:
    """Fail when the queue plays again within `HOLD_S` of `since`."""
    try:
        await ctx.events.wait_for(
            EventType.QUEUE_UPDATED,
            queue_in(queue_id, "playing"),
            max(since + HOLD_S - time.time(), 0.0),
            since=since,
        )
    except AssertionError:
        return
    raise AssertionError(f"queue played again within {HOLD_S} s")


def _tones_after(ctx: CheckContext, role: str, after: float) -> list[Segment]:
    """Tone segments of at least 0.5 s starting at or after `after`."""
    tone_ids = {tone.id for tone in ctx.tones.tracks}
    return [
        seg
        for seg in ctx.capture(role).timeline()
        if seg.kind in tone_ids and seg.t0 >= after and seg.duration >= TAIL_TONE_S
    ]


def _duration(ctx: CheckContext, tone_id: str) -> float:
    """Length in seconds of a tone in the manifest."""
    return next(tone.duration_s for tone in ctx.tones.tracks if tone.id == tone_id)


def _rate_title(tone_id: str, rate: int) -> str:
    """Title of a tone written at `rate`."""
    return f"Rate {tone_id.upper()} {rate}"
