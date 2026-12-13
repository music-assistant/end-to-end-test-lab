"""Deep area streams: each stream check on its own; the live HLS source release on cast-1."""

from __future__ import annotations

import pytest

from scenarios.checks.context import CheckContext
from scenarios.checks.sources import source_plays, source_released
from scenarios.checks.streams import (
    crossfade_overlap,
    elapsed_tracks_pause,
    flow_continuous,
    flow_crossfade_overlap,
    flow_next_skips_one,
    radio_403_rejected,
    radio_hls_plays,
    radio_icy_plays,
    radio_start_latency,
    seek_resumes,
    short_file_plays,
    stop_after_end_position,
)
from scenarios.checks.track_by_track import (
    track_by_track_holds_at_the_end,
    track_by_track_plays_through,
)

pytestmark = [
    pytest.mark.deep,
    pytest.mark.area_streams,
    # the stream checks; cast-1 is in the streams area for `source_released` only
    pytest.mark.roles("slim-1", "sendspin-1"),
    pytest.mark.timeout(300),
]


async def test_flow_continuous(role: str, ctx: CheckContext) -> None:
    """An album plays as one gapless flow stream and ends for good."""
    await flow_continuous(ctx, role)


async def test_flow_next_skips_one(role: str, ctx: CheckContext) -> None:
    """Next in flow mode moves exactly one track ahead."""
    await flow_next_skips_one(ctx, role)


async def test_crossfade_overlap(role: str, ctx: CheckContext) -> None:
    """Two tracks crossfade with no gap and no skip."""
    await crossfade_overlap(ctx, role)


async def test_flow_crossfade_overlap(role: str, ctx: CheckContext) -> None:
    """Two tracks crossfade inside a flow stream with no gap and no skip."""
    await flow_crossfade_overlap(ctx, role)


async def test_seek_resumes(role: str, ctx: CheckContext) -> None:
    """A seek reports the new position and plays on from there."""
    await seek_resumes(ctx, role)


# pause and stop issues come mostly from real devices; Snapcast is the closest virtual stand-in
@pytest.mark.roles("slim-1", "sendspin-1", "snap-1")
async def test_elapsed_tracks_pause(role: str, ctx: CheckContext) -> None:
    """Elapsed time stops while paused and resets for the next track."""
    await elapsed_tracks_pause(ctx, role)


@pytest.mark.roles("slim-1", "sendspin-1", "snap-1")
async def test_stop_after_end_position(role: str, ctx: CheckContext) -> None:
    """A track played to its end replays from the start."""
    await stop_after_end_position(ctx, role)


async def test_short_file_plays(role: str, ctx: CheckContext) -> None:
    """A 1.5 s track is heard and the queue advances past it."""
    await short_file_plays(ctx, role)


async def test_radio_start_latency(role: str, ctx: CheckContext) -> None:
    """An ICY radio stream is heard within 4 s."""
    await radio_start_latency(ctx, role)


async def test_radio_icy_plays(role: str, ctx: CheckContext) -> None:
    """An ICY stream plays, follows its titles and survives a drop."""
    await radio_icy_plays(ctx, role)


async def test_radio_hls_plays(role: str, ctx: CheckContext) -> None:
    """A live HLS stream plays without stalling."""
    await radio_hls_plays(ctx, role)


async def test_radio_403_rejected(role: str, ctx: CheckContext) -> None:
    """A stream that answers 403 is refused at once and the player stays silent."""
    await radio_403_rejected(ctx, role)


@pytest.mark.roles("mpd-1", "dlna-1", "slim-1")
async def test_track_by_track_plays_through(role: str, ctx: CheckContext) -> None:
    """Tracks of three sample rates play in order, each started by the queue."""
    await track_by_track_plays_through(ctx, role)


@pytest.mark.roles("mpd-1", "dlna-1", "slim-1")
async def test_track_by_track_holds_at_the_end(role: str, ctx: CheckContext) -> None:
    """A stop and a pause just before the end of a track do not start the next one."""
    await track_by_track_holds_at_the_end(ctx, role)


async def test_source_plays(role: str, source: str, ctx: CheckContext) -> None:
    """The run's Sendspin audio source plays on the role and stops."""
    await source_plays(ctx, role, source)


@pytest.mark.roles("cast-1")
async def test_source_released(role: str, source: str, ctx: CheckContext) -> None:
    """A stop releases the audio source Cast plays as live HLS, and it plays on 10 s later."""
    await source_released(ctx, role, source, "chromecast")
