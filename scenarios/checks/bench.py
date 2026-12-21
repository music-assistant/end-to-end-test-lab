"""Bench checks for real devices: queue and player state and timing, and what the bench hears."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import statistics
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING

import pytest
from music_assistant_models.enums import (
    ChannelLayout,
    EventType,
    PlaybackState,
    PlayerFeature,
    PlayerType,
    QueueOption,
)
from music_assistant_models.errors import PlayerUnavailableError

from labctl.analyze import WINDOW
from labctl.devices import DEVICE_VOLUME, Device, matches
from labctl.protocols import linked_domains, output_option, protocol_ids
from scenarios.checks.containers import restart_role
from scenarios.checks.context import check
from scenarios.checks.library import RESTART_TIMEOUT_S, SERVER_SERVICE
from scenarios.checks.queue import (
    POLL_S,
    duration,
    play_media,
    queue_in,
    queue_left_playing,
    stop,
    title,
    tracks,
)
from scenarios.checks.streams import ICY_PATH, radio_url
from scenarios.helpers import queue_field, queue_playing, until

if TYPE_CHECKING:
    from music_assistant_models.player import Player

    from labctl.analyze import Capture, Narrowband
    from scenarios.checks.context import CheckContext

ALBUM_ISSUES = ("#6666", "#6562", "#6860")
PAUSE_ISSUES = ("#6614", "#5276")
SEEK_ISSUES = ("#6798", "#6181")
END_POSITION_ISSUES = ("#6839",)
NEXT_ISSUES = ("server#7147",)
GROUP_SKIP_ISSUES = ("server#6611",)
VOLUME_ISSUES = ("#5018", "#6664", "#5870")
MUTE_ISSUES = ("#5098", "#6664")
VOLUME_KEPT_ISSUES = ("#6633", "#5018")
LONG_PAUSE_ISSUES = ("#6672", "#6614", "#5276")
STOP_PLAY_ISSUES = ("#6839", "#6614")
RADIO_ISSUES = ("#6504", "#5103")
GROUP_STATE_ISSUES = ("#6779", "server#6611")
PAIR_ISSUES = ("server#7937",)
SET_ISSUES = ("server#7936",)
STANDBY_ISSUES = ("server#8998",)
HOMEPODS_ONLY_ISSUES = ("server#7936",)
POWER_LOSS_ISSUES = ("server#7936", "server#7937", "server#8784")

ALBUM = ("a3t1", "a3t2", "a3t3")
LONG_TONE = "a1t4"
# real devices buffer and start slower than the virtual players
START_TIMEOUT_S = 20.0
ADVANCE_MARGIN_S = 20.0
COMMAND_TIMEOUT_S = 10.0

PLAYED_BEFORE_PAUSE_S = 5.0
HOLD_S = 15.0
RESUME_READ_S = 2.0
MAX_RESUME_REWIND_S = 1.0
MAX_RESUME_ADVANCE_S = 6.0

PLAYED_BEFORE_SEEK_S = 5.0
SEEK_TARGET_S = 40
MIN_SEEK_REPORTED_S = 39.0
MAX_SEEK_REPORTED_S = 48.0
SEEK_REPORTED_TIMEOUT_S = 8.0
# a1t4 is 60 s, so the track ends 20 s after a seek to 40 s
MIN_SEEK_END_S = 12.0
MAX_SEEK_END_S = 35.0

# late time updates after the end are what #6839 looked like
POSITION_SETTLE_S = 3.0
# reports are whole seconds and the server interpolates between them; #6839 overshot by tens of s
END_POSITION_TOLERANCE_S = 1.0
# a player that needs complete files can get a track of whole seconds as a file one second
# longer, filled with silence (the server's `declared_frames`); the album tones are 10.000 s
FILE_PADDING_S = 1.0
FRESH_READ_S = 2.0
MAX_FRESH_ELAPSED_S = 5.0

PLAYED_BEFORE_NEXT_S = 3.0
NO_SECOND_SKIP_S = 5.0
GROUP_TIMEOUT_S = 10.0

# devices bootstrap at DEVICE_VOLUME (2); the volume checks stay about as quiet
DEVICE_TEST_VOLUME = 3
VOLUME_SAMPLE_AFTER_S = 1.0
VOLUME_COMMAND_GAP_S = 2.0
LONG_HOLD_S = 60.0
# player_queues controller `_watch_pause` stops a queue paused for 30 s
AUTO_STOP_S = 30.0
PLAYED_BEFORE_STOP_S = 5.0
STOP_IDLE_TIMEOUT_S = 10.0
RADIO_KEEPS_PLAYING_S = 10.0
GROUP_PLAY_TIMEOUT_S = 15.0
REDISCOVER_TIMEOUT_S = 90.0

# a HomePod can have a player of its own until the server knows it is a speaker of a pair or a
# set, which then removes that player
ONE_PLAYER_TIMEOUT_S = 30.0
# tvOS ignores a power command for a few seconds after the last change: a wake 2 s after a power off
# and a power off 5 s after a wake were ignored, 6 s worked both ways (Apple TV 4K, 2026-12-15)
POWER_SETTLE_S = 10.0
# the player option "Play on HomePods only" of a home theater set
HOMEPODS_ONLY = "homepods_only"
KEEPS_PLAYING_S = 10.0
PLAYED_BEFORE_CUT_S = 5.0
# a speaker that stops taking audio stops its pair or set, says the AirPlay provider's README
LOSS_STOP_TIMEOUT_S = 60.0
# from the end of the boot time; a HomePod is available once its `_airplay._tcp` record is current
BACK_TIMEOUT_S = 180.0

# clear of the harmonics of the mains hum the room microphone picks up
HEARD_TONE = "a2t4"
# twice, so the queue still plays through a check that listens after a stop or a switch
LISTEN_TONES = (HEARD_TONE, HEARD_TONE)
# at DEVICE_VOLUME the temporary USB room microphone heard a device as little as 1 dB above
# HEARD_DB, at 5 over 6 dB; see docs/players.md
HEARD_VOLUME = 5
# a tone this far above the noise around its frequency for HEARD_ROW windows in a row is heard
HEARD_DB = 15.0
# 0.51 s at 48 kHz; on the room microphone, sounds of the room stood HEARD_DB out at the tone's
# frequency for at most 4 windows in a row (24 runs, 2026-12-15 to 21), a device's tone for seconds
HEARD_ROW = 6
# listened to after the tone was first heard, for its level
HEARD_HOLD_S = 3.0
# a stopped device falls silent within SILENT_WITHIN_S and stays so for SILENT_MIN_S after
SILENT_WITHIN_S = 5.0
SILENT_MIN_S = 2.0
# a recorder that wrote nothing for this long has stalled, as on a sound card that hangs
RECORDING_LAG_S = 2.0


@check
async def bench_album(ctx: CheckContext, device: str) -> None:
    """Check the 10 s album advances through all three tracks and ends without overrunning."""
    queue_id = ctx.player_id(device)
    reported_names: list[str | None] = []
    try:
        started = await _play(ctx, queue_id, ALBUM, ALBUM_ISSUES)
        with ctx.step("advances", ALBUM_ISSUES):
            for index in range(1, len(ALBUM)):
                timeout = duration(ctx, ALBUM[index - 1]) + ADVANCE_MARGIN_S
                await _wait_playing(ctx, queue_id, index, timeout, since=started)
                if index == 1:
                    reported_names.append(_current_name(ctx, queue_id))
            last_started = time.time()

        with ctx.step("ends", ALBUM_ISSUES):
            last_s = duration(ctx, ALBUM[-1])
            event = await ctx.events.wait_for(
                EventType.QUEUE_UPDATED,
                queue_left_playing(queue_id),
                last_s + ADVANCE_MARGIN_S,
                since=last_started,
            )
            ctx.record_property("album_end_state", queue_field(event, "state"))
            elapsed = float(queue_field(event, "elapsed_time"))
            ctx.record_property("album_end_elapsed_s", round(elapsed, 1))
            assert elapsed <= last_s + FILE_PADDING_S + END_POSITION_TOLERANCE_S, (
                f"elapsed {elapsed:.1f} s at the end of a {last_s} s track"
            )

        with ctx.step("now_playing_matches", ALBUM_ISSUES):
            expected = title(ctx, ALBUM[1])
            assert reported_names == [expected], (
                f"now playing at index 1 was {reported_names}, expected {expected!r}"
            )
    finally:
        await _stop(ctx, queue_id)


@check
async def bench_pause_resume(ctx: CheckContext, device: str) -> None:
    """Check a pause holds its state for 15 s and resume plays on from the paused position."""
    queue_id = ctx.player_id(device)
    try:
        await _play(ctx, queue_id, (LONG_TONE,), PAUSE_ISSUES)
        await asyncio.sleep(PLAYED_BEFORE_PAUSE_S)

        paused = time.time()
        await ctx.client.player_queues.pause(queue_id)
        with ctx.step("pauses", PAUSE_ISSUES):
            await ctx.events.wait_for(
                EventType.QUEUE_UPDATED,
                queue_left_playing(queue_id),
                COMMAND_TIMEOUT_S,
                since=paused,
            )
            paused_at = _elapsed(ctx, queue_id)
            ctx.record_property("paused_elapsed_s", round(paused_at, 1))

        with ctx.step("holds", PAUSE_ISSUES):
            await _sleep_until(paused + HOLD_S)
            state = _state(ctx, queue_id)
            assert state != "playing", f"queue {state} {HOLD_S} s after pause"

        resumed = time.time()
        await ctx.client.player_queues.resume(queue_id)
        with ctx.step("resumes_in_place", PAUSE_ISSUES):
            await ctx.events.wait_for(
                EventType.QUEUE_UPDATED,
                queue_playing(queue_id, 0),
                COMMAND_TIMEOUT_S,
                since=resumed,
            )
            await _sleep_until(resumed + RESUME_READ_S)
            elapsed = _elapsed(ctx, queue_id)
            ctx.record_property("resumed_elapsed_s", round(elapsed, 1))
            low, high = paused_at - MAX_RESUME_REWIND_S, paused_at + MAX_RESUME_ADVANCE_S
            assert low <= elapsed <= high, (
                f"elapsed {elapsed:.1f} s {RESUME_READ_S} s after resume, expected {low:.1f}"
                f" to {high:.1f} s"
            )
    finally:
        await _stop(ctx, queue_id)


@check
async def bench_long_pause(ctx: CheckContext, device: str) -> None:
    """Check the server stops a pause after 30 s and resume plays on from the paused position."""
    queue_id = ctx.player_id(device)
    try:
        await _play(ctx, queue_id, (LONG_TONE,), LONG_PAUSE_ISSUES)
        await asyncio.sleep(PLAYED_BEFORE_PAUSE_S)

        paused = time.time()
        await ctx.client.player_queues.pause(queue_id)
        with ctx.step("pauses", LONG_PAUSE_ISSUES):
            await ctx.events.wait_for(
                EventType.QUEUE_UPDATED,
                queue_left_playing(queue_id),
                COMMAND_TIMEOUT_S,
                since=paused,
            )
            paused_at = _elapsed(ctx, queue_id)
            ctx.record_property("paused_elapsed_s", round(paused_at, 1))

        # a stop-style pause is idle at once, a held pause is stopped by the server at 30 s
        with ctx.step("auto_stops", LONG_PAUSE_ISSUES):
            await ctx.events.wait_for(
                EventType.QUEUE_UPDATED,
                queue_in(queue_id, "idle"),
                AUTO_STOP_S + COMMAND_TIMEOUT_S,
                since=paused,
            )
            ctx.record_property("idle_after_s", round(time.time() - paused, 1))

        with ctx.step("holds", LONG_PAUSE_ISSUES):
            await _sleep_until(paused + LONG_HOLD_S)
            state = _state(ctx, queue_id)
            assert state == "idle", f"queue {state} {LONG_HOLD_S} s after pause"

        resumed = time.time()
        await ctx.client.player_queues.resume(queue_id)
        with ctx.step("resumes_in_place", LONG_PAUSE_ISSUES):
            await ctx.events.wait_for(
                EventType.QUEUE_UPDATED,
                queue_playing(queue_id, 0),
                COMMAND_TIMEOUT_S,
                since=resumed,
            )
            await _sleep_until(resumed + RESUME_READ_S)
            elapsed = _elapsed(ctx, queue_id)
            ctx.record_property("resumed_elapsed_s", round(elapsed, 1))
            low, high = paused_at - MAX_RESUME_REWIND_S, paused_at + MAX_RESUME_ADVANCE_S
            assert low <= elapsed <= high, (
                f"elapsed {elapsed:.1f} s {RESUME_READ_S} s after resume, expected {low:.1f}"
                f" to {high:.1f} s"
            )
    finally:
        await _stop(ctx, queue_id)


@check
async def bench_seek(ctx: CheckContext, device: str) -> None:
    """Check a seek to 40 s reports the new position and the track then plays to its end."""
    queue_id = ctx.player_id(device)
    try:
        await _play(ctx, queue_id, (LONG_TONE,), SEEK_ISSUES)
        await asyncio.sleep(PLAYED_BEFORE_SEEK_S)
        seeked = time.time()
        await ctx.client.player_queues.seek(queue_id, SEEK_TARGET_S)

        with ctx.step("position_reported", SEEK_ISSUES):
            reported: list[float] = []

            def at_target() -> bool:
                reported[:] = [_elapsed(ctx, queue_id)]
                return MIN_SEEK_REPORTED_S <= reported[0] <= MAX_SEEK_REPORTED_S

            try:
                await until(at_target, SEEK_REPORTED_TIMEOUT_S, POLL_S)
            finally:
                if reported:
                    ctx.record_property("seek_reported_s", round(reported[0], 1))

        with ctx.step("no_restart", SEEK_ISSUES):
            # from here on, so a stop and start inside the seek itself does not count as the end
            listening = time.time()
            await ctx.events.wait_for(
                EventType.QUEUE_UPDATED,
                queue_left_playing(queue_id),
                seeked + MAX_SEEK_END_S - listening,
                since=listening,
            )
            seek_end = time.time() - seeked
            ctx.record_property("seek_end_s", round(seek_end, 1))
            assert seek_end >= MIN_SEEK_END_S, f"track ended {seek_end:.1f} s after the seek"
    finally:
        await _stop(ctx, queue_id)


@check
async def bench_stop_position(ctx: CheckContext, device: str) -> None:
    """Check a track that played to its end never reports a position past it and replays from 0."""
    queue_id = ctx.player_id(device)
    tone = ALBUM[0]
    track_s = duration(ctx, tone)
    try:
        started = await _play(ctx, queue_id, (tone,), END_POSITION_ISSUES)
        playing = time.time()
        with ctx.step("position_not_past_end", END_POSITION_ISSUES):
            await ctx.events.wait_for(
                EventType.QUEUE_UPDATED,
                queue_left_playing(queue_id),
                track_s + ADVANCE_MARGIN_S,
                since=playing,
            )
            await asyncio.sleep(POSITION_SETTLE_S)
            elapsed, resume_pos = _reported_positions(ctx, queue_id, started, title(ctx, tone))
            ctx.record_property("max_elapsed_s", round(elapsed, 1))
            ctx.record_property("max_resume_pos_s", resume_pos)
            end = track_s + END_POSITION_TOLERANCE_S
            assert elapsed <= end, f"elapsed reached {elapsed:.1f} s of a {track_s} s track"
            assert 0 <= resume_pos <= end, f"resume position {resume_pos} s"

        await _play(ctx, queue_id, (tone,), END_POSITION_ISSUES)
        replaying = time.time()
        with ctx.step("next_play_starts_at_zero", END_POSITION_ISSUES):
            await _sleep_until(replaying + FRESH_READ_S)
            elapsed = _elapsed(ctx, queue_id)
            ctx.record_property("replay_elapsed_s", round(elapsed, 1))
            assert elapsed < MAX_FRESH_ELAPSED_S, f"replay reports {elapsed:.1f} s elapsed"
    finally:
        await _stop(ctx, queue_id)


@check
async def bench_next_skips_one(ctx: CheckContext, device: str) -> None:
    """Check next moves exactly one track ahead."""
    queue_id = ctx.player_id(device)
    try:
        await _play(ctx, queue_id, ALBUM, NEXT_ISSUES)
        await asyncio.sleep(PLAYED_BEFORE_NEXT_S)

        skipped = time.time()
        await ctx.client.player_queues.next(queue_id)
        with ctx.step("skips_one", NEXT_ISSUES):
            await _wait_playing(ctx, queue_id, 1, COMMAND_TIMEOUT_S, since=skipped)
            await asyncio.sleep(NO_SECOND_SKIP_S)
            third = queue_playing(queue_id, 2)
            skipped_twice = [
                recorded.time - skipped
                for recorded in ctx.events.events
                if recorded.time >= skipped
                and recorded.event.event == EventType.QUEUE_UPDATED
                and third(recorded.event)
            ]
            assert not skipped_twice, f"queue reached index 2 {skipped_twice[0]:.1f} s after next"
    finally:
        await _stop(ctx, queue_id)


@check
async def bench_group_skip(
    ctx: CheckContext, device: str, second: str, protocol: str | None = None
) -> None:
    """Check next on a group of two devices skips one track on both and keeps them grouped.

    In a run pinned to `protocol`, the member also has to play over its output of that protocol.
    """
    leader, member = ctx.player_id(device), ctx.player_id(second)
    try:
        with ctx.step("groups", GROUP_SKIP_ISSUES):
            await ctx.client.players.group(member, leader)
            await _until_synced(ctx, member, leader, GROUP_TIMEOUT_S)

        await _play(ctx, leader, ALBUM, GROUP_SKIP_ISSUES)
        await asyncio.sleep(PLAYED_BEFORE_NEXT_S)

        skipped = time.time()
        await ctx.client.player_queues.next(leader)
        with ctx.step("both_skip", GROUP_SKIP_ISSUES):
            await _wait_playing(ctx, leader, 1, COMMAND_TIMEOUT_S, since=skipped)
            await until(_all_playing(ctx, leader, member), COMMAND_TIMEOUT_S, POLL_S)

        with ctx.step("group_intact", GROUP_SKIP_ISSUES):
            follower = ctx.client.players.get(member)
            synced_to = follower.synced_to if follower is not None else None
            assert synced_to == leader, f"member synced to {synced_to}"

        if protocol is not None:
            _member_output(ctx, second, protocol)
    finally:
        await _stop(ctx, leader)
        await ctx.client.players.ungroup(member)


@check
async def bench_volume_reported(ctx: CheckContext, device: str) -> None:
    """Check the device reports a volume set while it plays, up to 3 and back to 2."""
    queue_id = ctx.player_id(device)
    _require(ctx, device, PlayerFeature.VOLUME_SET)
    try:
        await _play(ctx, queue_id, (LONG_TONE,), VOLUME_ISSUES)
        with ctx.step("reports_test_volume", VOLUME_ISSUES):
            await _set_volume(ctx, queue_id, DEVICE_TEST_VOLUME)
        with ctx.step("reports_device_volume", VOLUME_ISSUES):
            await _set_volume(ctx, queue_id, DEVICE_VOLUME)
    finally:
        await _stop(ctx, queue_id)
        await _restore_volume(ctx, queue_id)


@check
async def bench_mute(ctx: CheckContext, device: str) -> None:
    """Check mute and unmute are reported while the device plays and unmute keeps the level."""
    queue_id = ctx.player_id(device)
    _require(ctx, device, PlayerFeature.VOLUME_SET, PlayerFeature.VOLUME_MUTE)
    try:
        await _play(ctx, queue_id, (LONG_TONE,), MUTE_ISSUES)
        with ctx.step("mutes", MUTE_ISSUES):
            await _set_volume(ctx, queue_id, DEVICE_TEST_VOLUME)
            await ctx.client.players.volume_mute(queue_id, True)
            await _until_player(
                ctx, queue_id, "muted", lambda p: p.volume_muted is True, COMMAND_TIMEOUT_S
            )

        with ctx.step("unmute_keeps_level", MUTE_ISSUES):
            await ctx.client.players.volume_mute(queue_id, False)
            await _until_player(
                ctx,
                queue_id,
                f"unmuted at volume {DEVICE_TEST_VOLUME}",
                lambda p: p.volume_muted is False and p.volume_level == DEVICE_TEST_VOLUME,
                COMMAND_TIMEOUT_S,
            )
    finally:
        await _stop(ctx, queue_id)
        await _restore_volume(ctx, queue_id)


@check
async def bench_volume_kept(ctx: CheckContext, device: str) -> None:
    """Check the device keeps volume 3 through play, pause, resume and next."""
    queue_id = ctx.player_id(device)
    _require(ctx, device, PlayerFeature.VOLUME_SET)
    try:
        with ctx.step("sets_volume", VOLUME_KEPT_ISSUES):
            await _set_volume(ctx, queue_id, DEVICE_TEST_VOLUME)
        await _play(ctx, queue_id, ALBUM, VOLUME_KEPT_ISSUES)
        with ctx.step("volume_kept", VOLUME_KEPT_ISSUES):
            await _volume_kept(ctx, queue_id, "play", time.time())
            for command, action in (
                ("pause", ctx.client.player_queues.pause),
                ("resume", ctx.client.player_queues.resume),
                ("next", ctx.client.player_queues.next),
            ):
                await asyncio.sleep(VOLUME_COMMAND_GAP_S)
                issued = time.time()
                await action(queue_id)
                await _volume_kept(ctx, queue_id, command, issued)
    finally:
        await _stop(ctx, queue_id)
        await _restore_volume(ctx, queue_id)


@check
async def bench_stop_then_play(ctx: CheckContext, device: str) -> None:
    """Check stop mid-track goes idle within 10 s and the next play starts from the beginning."""
    queue_id = ctx.player_id(device)
    try:
        await _play(ctx, queue_id, (LONG_TONE,), STOP_PLAY_ISSUES)
        await asyncio.sleep(PLAYED_BEFORE_STOP_S)

        stopped = time.time()
        await ctx.client.player_queues.stop(queue_id)
        with ctx.step("stops", STOP_PLAY_ISSUES):
            await ctx.events.wait_for(
                EventType.QUEUE_UPDATED,
                queue_in(queue_id, "idle"),
                STOP_IDLE_TIMEOUT_S,
                since=stopped,
            )
            ctx.record_property("stopped_s", round(time.time() - stopped, 2))

        await _play(ctx, queue_id, (LONG_TONE,), STOP_PLAY_ISSUES)
        replaying = time.time()
        with ctx.step("replays_from_start", STOP_PLAY_ISSUES):
            await _sleep_until(replaying + FRESH_READ_S)
            elapsed = _elapsed(ctx, queue_id)
            ctx.record_property("replay_elapsed_s", round(elapsed, 1))
            assert elapsed < MAX_FRESH_ELAPSED_S, f"replay reports {elapsed:.1f} s elapsed"
    finally:
        await _stop(ctx, queue_id)


@check
async def bench_radio_starts(ctx: CheckContext, device: str) -> None:
    """Check the lab radio's ICY stream starts playing within 15 s and keeps playing 10 s."""
    queue_id = ctx.player_id(device)
    try:
        started = await play_media(ctx, queue_id, radio_url(ICY_PATH), RADIO_ISSUES)
        playing = time.time()
        ctx.record_property("radio_playing_s", round(playing - started, 2))
        with ctx.step("keeps_playing", RADIO_ISSUES):
            await _sleep_until(playing + RADIO_KEEPS_PLAYING_S)
            state = _state(ctx, queue_id)
            assert state == "playing", f"queue {state} {RADIO_KEEPS_PLAYING_S} s after it started"
    finally:
        await _stop(ctx, queue_id)


@check
async def bench_group_state(ctx: CheckContext, device: str, second: str) -> None:
    """Check a group of two devices plays on both, survives next and ungroup leaves the leader."""
    leader = ctx.player_id(device)
    with ctx.step("second_available", GROUP_STATE_ISSUES):
        assert second in ctx.players, f"{second} was not available when the run resolved players"
    member = ctx.player_id(second)
    try:
        with ctx.step("groups", GROUP_STATE_ISSUES):
            await ctx.client.players.group(member, leader)
            await _until_synced(ctx, member, leader, GROUP_TIMEOUT_S)

        # the 60 s tone first, so the queue cannot advance by itself before next
        await _play(ctx, leader, (LONG_TONE, ALBUM[0]), GROUP_STATE_ISSUES)
        with ctx.step("both_play", GROUP_STATE_ISSUES):
            await until(_all_playing(ctx, leader, member), GROUP_PLAY_TIMEOUT_S, POLL_S)

        skipped = time.time()
        await ctx.client.player_queues.next(leader)
        with ctx.step("skip_keeps_group", GROUP_STATE_ISSUES):
            await _wait_playing(ctx, leader, 1, COMMAND_TIMEOUT_S, since=skipped)
            await until(_all_playing(ctx, leader, member), COMMAND_TIMEOUT_S, POLL_S)
            synced_to = _player(ctx, member).synced_to
            assert synced_to == leader, f"member synced to {synced_to}"

        await ctx.client.players.ungroup(member)
        with ctx.step("ungroup_leaves_leader", GROUP_STATE_ISSUES):
            await _until_player(
                ctx,
                member,
                "ungrouped and idle",
                lambda p: p.synced_to is None and p.playback_state == PlaybackState.IDLE,
                COMMAND_TIMEOUT_S,
            )
            state = _player(ctx, leader).playback_state
            assert state == PlaybackState.PLAYING, f"leader {state} once the member left"
    finally:
        await _stop(ctx, leader)
        await ctx.client.players.ungroup(member)


@check
async def bench_restart_rediscovers(
    ctx: CheckContext, device: str, devices: dict[str, Device]
) -> None:
    """Check every one of `devices` is available again after a server restart and `device` plays."""
    with ctx.step("all_available"):
        missing = sorted(device_id for device_id in devices if device_id not in ctx.players)
        assert not missing, f"not available before the restart: {' '.join(missing)}"
    before = {device_id: ctx.player_id(device_id) for device_id in devices}
    async with contextlib.AsyncExitStack() as stack:
        with ctx.step("restarts"):
            restarted = time.time()
            await restart_role(SERVER_SERVICE)
            client = await stack.enter_async_context(ctx.reconnect(RESTART_TIMEOUT_S))
            ctx.record_property("restart_s", round(time.time() - restarted, 1))

        with ctx.step("rediscovered"):
            players = await _until_rediscovered(
                dataclasses.replace(ctx, client=client), devices, restarted
            )
            changed = sorted(d for d, player_id in players.items() if before[d] != player_id)
            ctx.record_property("player_ids_changed", " ".join(changed))

        restarted_ctx = dataclasses.replace(ctx, client=client, players=players)
        queue_id = players[device]
        try:
            await _play(restarted_ctx, queue_id, (LONG_TONE,), (), step="plays_after_restart")
        finally:
            await _stop(restarted_ctx, queue_id)


@check
async def bench_output_protocol(ctx: CheckContext, device: str, protocol: str) -> None:
    """Check the device plays over the output of `protocol`, the one the run pinned."""
    player_id = ctx.player_id(device)
    expected = output_option(_player(ctx, player_id).to_dict(), protocol)
    try:
        await _play(ctx, player_id, (LONG_TONE,), ())
        with ctx.step("plays_over_protocol"):
            await _until_player(
                ctx,
                player_id,
                f"plays over {expected}",
                lambda p: p.active_output_protocol == expected,
                COMMAND_TIMEOUT_S,
            )
    finally:
        # what it played over, also when the step failed
        player = ctx.client.players.get(player_id)
        active = player.active_output_protocol if player is not None else None
        ctx.record_property("active_output_protocol", str(active))
        await _stop(ctx, player_id)


@check
async def bench_heard(
    ctx: CheckContext, device: str, recording: str, silent_on: tuple[str, ...] = ()
) -> None:
    """Check `recording` hears the device's tone once it plays, and nothing of it after stop.

    The `silent_on` recordings hear nothing of it while it plays, as the TV's capture of a home
    theater set, which plays on its speakers. Fails without a recording, or when one stopped, as
    when its sound card went away.
    """
    queue_id = ctx.player_id(device)
    freq_hz = _heard_freq(ctx)
    _check_recordings(ctx, recording, *silent_on)
    stopped: float | None = None
    try:
        await _listen_volume(ctx, queue_id)
        started = await _play(ctx, queue_id, LISTEN_TONES, ())
        heard = await _hears(ctx, recording, started, silent_on)
        stopped = time.time()
        await _stop(ctx, queue_id)
        # still at the listening volume, so a device that ignored the stop stays audible
        with ctx.step("silent_after_stop"):
            end = stopped + SILENT_WITHIN_S + SILENT_MIN_S
            # from when it was first heard, so the row the tone played in up to the stop is whole
            windows = await _heard_within(ctx, recording, freq_hz, heard, end)
            last = last_heard(windows)
            last = stopped if last is None else last
            ctx.record_property("silent_s", round(max(last - stopped, 0.0), 2))
            assert last < stopped + SILENT_WITHIN_S, (
                f"{recording} still heard the tone {last - stopped:.1f} s after stop"
            )
    finally:
        if stopped is None:
            await _stop(ctx, queue_id)
        await _restore_volume(ctx, queue_id)


@check
async def pair_is_one_player(ctx: CheckContext, device: str, deviceids: tuple[str, ...]) -> None:
    """Check a stereo pair is one multi-channel player with a stereo layout.

    `deviceids` are the AirPlay device ids of its HomePods: the device's player, found by its
    registry name, has to be the only player with one of them.
    """
    player_id = ctx.player_id(device)
    with ctx.step("one_player", PAIR_ISSUES):
        await _only_player(ctx, player_id, deviceids, carriers=deviceids)
    with ctx.step("stereo", PAIR_ISSUES):
        _assert_stereo(_player(ctx, player_id))


@check
async def set_is_one_player(ctx: CheckContext, device: str, deviceids: tuple[str, ...]) -> None:
    """Check a home theater set is the TV's player, multi-channel with a stereo layout on a pair.

    `deviceids` are the AirPlay device ids of the set, the TV first: the device's player, found by
    its registry name, has to be the only player with one of them, and have the TV's.
    """
    player_id = ctx.player_id(device)
    with ctx.step("one_player", SET_ISSUES):
        await _only_player(ctx, player_id, deviceids, carriers=deviceids[:1])
    # a set with one HomePod has no stereo layout
    if len(deviceids) > 2:
        with ctx.step("stereo", SET_ISSUES):
            _assert_stereo(_player(ctx, player_id))


@check
async def standby_wake(
    ctx: CheckContext,
    device: str,
    recording: str | None = None,
    silent_on: tuple[str, ...] = (),
) -> None:
    """Check an Apple TV powers off on command and playing to it wakes it; restores its power.

    With a `recording` that hears the device, the wake has to be heard there, and on none of the
    `silent_on` recordings, as `bench_heard` listens.
    """
    player_id = ctx.player_id(device)
    with ctx.step("advertises_power", STANDBY_ISSUES):
        features = _player(ctx, player_id).supported_features
        assert PlayerFeature.POWER in features, f"{device} has no POWER"
    if recording:
        _check_recordings(ctx, recording, *silent_on)
    found = _player(ctx, player_id).powered
    ctx.record_property("powered_before", str(found))
    try:
        # from on, so the power off has something to do
        if found is not True:
            with ctx.step("powers_on", STANDBY_ISSUES):
                await _set_power(ctx, player_id, True)
        if recording:
            # while it is on: the server sends the level as the stream starts
            await _listen_volume(ctx, player_id)

        with ctx.step("powers_off", STANDBY_ISSUES):
            ctx.record_property("power_off_s", await _set_power(ctx, player_id, False))

        started = await _play(ctx, player_id, LISTEN_TONES, STANDBY_ISSUES, "wakes")
        ctx.record_property("wake_start_s", round(time.time() - started, 1))
        with ctx.step("powered_on", STANDBY_ISSUES):
            await _until_player(
                ctx,
                player_id,
                "powered and playing",
                lambda p: p.powered is True and p.playback_state == PlaybackState.PLAYING,
                COMMAND_TIMEOUT_S,
            )
        if recording:
            await _hears(ctx, recording, started, silent_on, "heard_after_wake", STANDBY_ISSUES)
    finally:
        await _stop(ctx, player_id)
        if recording:
            await _restore_volume(ctx, player_id)
        if found is not None and _player(ctx, player_id).powered != found:
            await ctx.client.players.power(player_id, found)
            # so the next test's play wakes it
            await asyncio.sleep(POWER_SETTLE_S)


@check
async def homepods_only(
    ctx: CheckContext,
    device: str,
    recording: str | None = None,
    silent_on: tuple[str, ...] = (),
) -> None:
    """Check "Play on HomePods only" leaves a set without POWER and it plays.

    Switched off while the set plays, the set plays on and has POWER again. With a `recording`
    that hears the set's HomePods, they have to be heard on the option, and nothing on the
    `silent_on` recordings, such as the TV's capture, as `bench_heard` listens.
    """
    player_id = ctx.player_id(device)
    if recording:
        _check_recordings(ctx, recording, *silent_on)
    try:
        with ctx.step("option_drops_power", HOMEPODS_ONLY_ISSUES):
            await ctx.client.players.set_option(player_id, HOMEPODS_ONLY, True)
            await _until_player(
                ctx,
                player_id,
                "without POWER",
                lambda p: PlayerFeature.POWER not in p.supported_features,
                COMMAND_TIMEOUT_S,
            )

        if recording:
            await _listen_volume(ctx, player_id)
        started = await _play(ctx, player_id, LISTEN_TONES, HOMEPODS_ONLY_ISSUES)
        if recording:
            await _hears(
                ctx, recording, started, silent_on, "heard_on_homepods", HOMEPODS_ONLY_ISSUES
            )

        switched = time.time()
        with ctx.step("option_off_restores_power", HOMEPODS_ONLY_ISSUES):
            await ctx.client.players.set_option(player_id, HOMEPODS_ONLY, False)
            await _until_player(
                ctx,
                player_id,
                "with POWER",
                lambda p: PlayerFeature.POWER in p.supported_features,
                COMMAND_TIMEOUT_S,
            )

        with ctx.step("keeps_playing", HOMEPODS_ONLY_ISSUES):
            await _sleep_until(switched + KEEPS_PLAYING_S)
            left_playing = queue_left_playing(player_id)
            stopped = [
                recorded.time - switched
                for recorded in ctx.events.events
                if recorded.time >= switched
                and recorded.event.event == EventType.QUEUE_UPDATED
                and left_playing(recorded.event)
            ]
            assert not stopped, f"queue left playing {stopped[0]:.1f} s after the option went off"
    finally:
        await _stop(ctx, player_id)
        await ctx.client.players.set_option(player_id, HOMEPODS_ONLY, False)
        if recording:
            await _restore_volume(ctx, player_id)


@check
async def speaker_power_loss(
    ctx: CheckContext,
    device: str,
    entry: Device,
    cut: Callable[[], Awaitable[float]],
    recording: str | None = None,
) -> None:
    """Check a stereo pair, or the set it plays in, stops when one of its HomePods loses power.

    `cut` switches that HomePod off and on again and returns the seconds it then needs to boot.
    Once it booted, the player of the device, found by its registry `entry`, is available again
    and plays; with a `recording` that hears the device, audibly, as `bench_heard` listens.
    """
    player_id = ctx.player_id(device)
    if recording:
        # before the cut, so a missing recording costs no power cycle
        _check_recordings(ctx, recording)
    booted = 0.0
    listening = False
    try:
        # two, so the queue still plays when the stop is due
        await _play(ctx, player_id, (LONG_TONE, LONG_TONE), POWER_LOSS_ISSUES)
        await asyncio.sleep(PLAYED_BEFORE_CUT_S)
        cut_at = time.time()
        with ctx.step("cuts_power"):
            booting = await cut()
        back_on = time.time()
        booted = back_on + booting
        ctx.record_property("power_off_s", round(back_on - cut_at, 1))

        with ctx.step("stops", POWER_LOSS_ISSUES):
            event = await ctx.events.wait_for(
                EventType.QUEUE_UPDATED,
                queue_left_playing(player_id),
                max(cut_at + LOSS_STOP_TIMEOUT_S - time.time(), 0.0),
                since=cut_at,
            )
            stopped = next(r.time for r in ctx.events.events if r.event is event)
            ctx.record_property("stopped_s", round(stopped - cut_at, 1))
            # a slow cut leaves no time to wait, and the stop may already be recorded
            assert stopped - cut_at <= LOSS_STOP_TIMEOUT_S, "the queue stopped too late"

        await _sleep_until(booted)
        with ctx.step("available_again", POWER_LOSS_ISSUES):
            found = await _until_device_player(ctx, entry, BACK_TIMEOUT_S)
            ctx.record_property("available_s", round(time.time() - back_on, 1))
            ctx.record_property("player_id_changed", str(found != player_id))
            player_id = found

        if recording:
            listening = True
            await _listen_volume(ctx, player_id)
        started = await _play(ctx, player_id, LISTEN_TONES, POWER_LOSS_ISSUES, "plays_again")
        ctx.record_property("replay_start_s", round(time.time() - started, 1))
        if recording:
            await _hears(ctx, recording, started, (), "heard_again", POWER_LOSS_ISSUES)
    finally:
        # a player that has not returned rejects the stop, which would mask the failed step
        with contextlib.suppress(PlayerUnavailableError):
            await _stop(ctx, player_id)
            if listening:
                await _restore_volume(ctx, player_id)
        # so the next test finds the HomePod booted
        await _sleep_until(booted)


def _heard_freq(ctx: CheckContext) -> float:
    """Return the frequency of HEARD_TONE."""
    return next(tone.freq_hz for tone in ctx.tones.tracks if tone.id == HEARD_TONE)


def _check_recordings(ctx: CheckContext, *recordings: str) -> None:
    """In step `recording`, fail unless each recording is there and current."""
    with ctx.step("recording"):
        for recording in recordings:
            _recorded(ctx, recording, time.time())


async def _listen_volume(ctx: CheckContext, player_id: str) -> None:
    """Unmute the player and set it to HEARD_VOLUME, as far as it has the controls."""
    features = _player(ctx, player_id).supported_features
    if PlayerFeature.VOLUME_MUTE in features:
        await ctx.client.players.volume_mute(player_id, False)
    if PlayerFeature.VOLUME_SET in features:
        await _set_volume(ctx, player_id, HEARD_VOLUME)


async def _hears(
    ctx: CheckContext,
    recording: str,
    started: float,
    silent_on: tuple[str, ...] = (),
    step: str = "heard",
    issues: tuple[str, ...] = (),
) -> float:
    """Check in step `step` that `recording` hears HEARD_TONE, played from `started`.

    Once heard, the tone stands HEARD_DB out over HEARD_HOLD_S; meanwhile, from `started` on,
    the `silent_on` recordings never hear it. Returns when `recording` first heard it.
    """
    freq_hz = _heard_freq(ctx)
    with ctx.step(step, issues):
        heard = await _until_heard(ctx, recording, freq_hz, started)
        ctx.record_property("heard_s", round(heard - started, 2))
        windows = await _heard_within(ctx, recording, freq_hz, heard, heard + HEARD_HOLD_S)
        prominence = statistics.median(w.prominence for w in windows)
        ctx.record_property("heard_db", round(statistics.median(w.level for w in windows), 1))
        ctx.record_property("prominence_db", round(prominence, 1))
        assert prominence >= HEARD_DB, (
            f"the tone stood {prominence:.1f} dB above the noise around it once heard,"
            f" under {HEARD_DB:.0f} dB"
        )
        for other in silent_on:
            windows = await _heard_within(ctx, other, freq_hz, started, heard + HEARD_HOLD_S)
            loudest = max((w.prominence for w in windows), default=0.0)
            ctx.record_property(f"prominence_db_{other}", round(loudest, 1))
            assert loudest < HEARD_DB, (
                f"{other} heard the tone {loudest:.1f} dB above the noise around it while"
                f" {recording} heard it"
            )
    return heard


def held(windows: Sequence[Narrowband]) -> list[float]:
    """Return how far the tone stood out of the noise over HEARD_ROW windows from each window on.

    In dB, the least of those windows; the tone is heard where that is HEARD_DB or more. The last
    HEARD_ROW - 1 windows, which have too few after them, get none.
    """
    return [
        min(w.prominence for w in windows[i : i + HEARD_ROW])
        for i in range(len(windows) - HEARD_ROW + 1)
    ]


def first_heard(windows: Sequence[Narrowband]) -> float | None:
    """Return when `windows` first hear the tone: the start of the first row it is heard in."""
    levels = held(windows)
    return next(
        (w.t0 for w, level in zip(windows, levels, strict=False) if level >= HEARD_DB), None
    )


def last_heard(windows: Sequence[Narrowband]) -> float | None:
    """Return when `windows` last hear the tone: the start of the last window of its last row."""
    rows = [i for i, level in enumerate(held(windows)) if level >= HEARD_DB]
    return windows[rows[-1] + HEARD_ROW - 1].t0 if rows else None


async def _until_heard(ctx: CheckContext, recording: str, freq_hz: float, since: float) -> float:
    """Wait until `recording` hears `freq_hz` after `since`; return the time it was first heard."""
    deadline = since + START_TIMEOUT_S
    while True:
        capture = _recorded(ctx, recording, since)
        window_s = WINDOW / capture.rate
        # a row that starts by the deadline ends up to HEARD_ROW - 1 windows after it
        until = deadline + (HEARD_ROW - 1) * window_s
        windows = [w for w in capture.narrowband(freq_hz) if since <= w.t0 <= until]
        heard = first_heard(windows)
        if heard is not None and heard <= deadline:
            return heard
        # once the recording covers every row that starts by the deadline
        if capture.written > until + window_s:
            loudest = max(
                (
                    level
                    for w, level in zip(windows, held(windows), strict=False)
                    if w.t0 <= deadline
                ),
                default=0.0,
            )
            msg = (
                f"{recording} did not hear the tone within {START_TIMEOUT_S:.0f} s of the play:"
                f" at most {loudest:.1f} dB above the noise around it over {HEARD_ROW} windows"
                f" in a row, under {HEARD_DB:.0f} dB"
            )
            raise AssertionError(msg)
        await asyncio.sleep(POLL_S)


async def _heard_within(
    ctx: CheckContext, recording: str, freq_hz: float, t0: float, t1: float
) -> list[Narrowband]:
    """Return the windows of `recording` at `freq_hz` that lie within [t0, t1], once it has them.

    Fails as `_recorded` does when the recording stops or stalls first.
    """
    await _sleep_until(t1)
    while (capture := _recorded(ctx, recording, t0)).written < t1:
        await asyncio.sleep(POLL_S)
    window_s = WINDOW / capture.rate
    return [w for w in capture.narrowband(freq_hz) if t0 <= w.t0 and w.t0 + window_s <= t1]


def _recorded(ctx: CheckContext, recording: str, since: float) -> Capture:
    """Load a recording from `since`; fail without one, or when it stopped or stalled.

    Those are faults of the bench, such as a sound card that went away.
    """
    try:
        capture = ctx.capture(recording, since)
    except FileNotFoundError:
        msg = f"no recording {recording}: its recorder did not start, see players.log"
        raise AssertionError(msg) from None
    stopped = capture.ended if capture.ended is not None else capture.written
    if capture.ended is not None or time.time() - stopped > RECORDING_LAG_S:
        msg = (
            f"no recording {recording} for the last {time.time() - stopped:.0f} s: its sound"
            " card went away or another process holds it, see players.log"
        )
        raise AssertionError(msg)
    return capture


async def _play(
    ctx: CheckContext,
    queue_id: str,
    tone_ids: tuple[str, ...],
    issues: tuple[str, ...],
    step: str = "starts",
) -> float:
    """Replace the queue with the tones and wait in step `step` until it plays index 0."""
    media = await tracks(ctx, tone_ids)
    started = time.time()
    with ctx.step(step, issues):
        await ctx.client.player_queues.play_media(queue_id, media, QueueOption.REPLACE)
        await _wait_playing(ctx, queue_id, 0, START_TIMEOUT_S, since=started)
    return started


async def _wait_playing(
    ctx: CheckContext, queue_id: str, index: int, timeout: float, since: float | None = None
) -> None:
    """Wait for a QUEUE_UPDATED event of the queue playing `index`."""
    await ctx.events.wait_for(
        EventType.QUEUE_UPDATED, queue_playing(queue_id, index), timeout, since
    )


async def _stop(ctx: CheckContext, queue_id: str) -> None:
    """Stop the queue and let the device and the server settle before the next check."""
    await stop(ctx, queue_id, COMMAND_TIMEOUT_S)


def _require(ctx: CheckContext, device: str, *features: PlayerFeature) -> None:
    """Skip the test unless the device's player supports all of `features`."""
    supported = _player(ctx, ctx.player_id(device)).supported_features
    if missing := [feature.name for feature in features if feature not in supported]:
        pytest.skip(f"{device} has no {' or '.join(missing)}")


async def _set_volume(ctx: CheckContext, player_id: str, level: int) -> None:
    """Set a player's volume and wait until it reports the level."""
    await ctx.client.players.volume_set(player_id, level)
    await _until_player(
        ctx, player_id, f"volume {level}", lambda p: p.volume_level == level, COMMAND_TIMEOUT_S
    )


async def _restore_volume(ctx: CheckContext, player_id: str) -> None:
    """Unmute the device and set it back to the bootstrap volume, as far as it has the controls."""
    player = _player(ctx, player_id)
    if PlayerFeature.VOLUME_MUTE in player.supported_features:
        await ctx.client.players.volume_mute(player_id, False)
    if PlayerFeature.VOLUME_SET in player.supported_features:
        await ctx.client.players.volume_set(player_id, DEVICE_VOLUME)


async def _volume_kept(ctx: CheckContext, player_id: str, command: str, issued: float) -> None:
    """Fail unless the player reports the test volume 1 s after `command`."""
    await _sleep_until(issued + VOLUME_SAMPLE_AFTER_S)
    level = _player(ctx, player_id).volume_level
    ctx.record_property(f"volume_after_{command}", level)
    assert level == DEVICE_TEST_VOLUME, f"volume {level} {VOLUME_SAMPLE_AFTER_S} s after {command}"


async def _until_player(
    ctx: CheckContext,
    player_id: str,
    what: str,
    check: Callable[[Player], bool],
    timeout: float,
) -> None:
    """Poll the client's view of a player until `check` holds."""

    def holds() -> bool:
        player = ctx.client.players.get(player_id)
        return player is not None and check(player)

    holds.__name__ = f"{player_id} {what}"
    await until(holds, timeout, POLL_S)


async def _until_rediscovered(
    ctx: CheckContext, devices: dict[str, Device], since: float
) -> dict[str, str]:
    """Poll until every device has an available player; records when each one showed up."""
    found: dict[str, str] = {}

    def all_found() -> bool:
        for device_id, device in devices.items():
            player_id = _device_player(ctx, device)
            if device_id not in found and player_id is not None:
                found[device_id] = player_id
                ctx.record_property(f"rediscovered_s_{device_id}", round(time.time() - since, 1))
        return len(found) == len(devices)

    all_found.__name__ = "every device available"
    await until(all_found, REDISCOVER_TIMEOUT_S, POLL_S)
    return found


async def _until_device_player(ctx: CheckContext, device: Device, timeout: float) -> str:
    """Poll until the device has an available player, see `_device_player`; return its id."""
    found: list[str] = []

    def available() -> bool:
        found[:] = [player_id] if (player_id := _device_player(ctx, device)) else []
        return bool(found)

    available.__name__ = f"{device.name} available"
    await until(available, timeout, POLL_S)
    return found[0]


def _device_player(ctx: CheckContext, device: Device) -> str | None:
    """Player id of the device's available player once it links every provider of the device."""
    return next(
        (
            p.player_id
            for p in ctx.client.players
            if p.available
            and matches(device, p.name, p.provider, [o.protocol_domain for o in p.output_protocols])
            and set(device.providers) <= linked_domains(p.to_dict())
        ),
        None,
    )


def _player(ctx: CheckContext, player_id: str) -> Player:
    """Return the client's view of a player."""
    player = ctx.client.players.get(player_id)
    assert player is not None, f"player {player_id} unknown"
    return player


def _all_playing(ctx: CheckContext, *player_ids: str) -> Callable[[], bool]:
    """Condition that every one of the players reports playing, for `until`."""

    def playing() -> bool:
        return all(
            (player := ctx.client.players.get(player_id)) is not None
            and player.playback_state == PlaybackState.PLAYING
            for player_id in player_ids
        )

    playing.__name__ = f"{' and '.join(player_ids)} playing"
    return playing


async def _until_synced(ctx: CheckContext, member: str, leader: str, timeout: float) -> None:
    """Poll until the member reports it is synced to the leader."""

    def synced() -> bool:
        player = ctx.client.players.get(member)
        return player is not None and player.synced_to == leader

    synced.__name__ = f"{member} synced to {leader}"
    await until(synced, timeout, POLL_S)


def _member_output(ctx: CheckContext, device: str, protocol: str) -> None:
    """Fail unless a grouped device plays over its `protocol` output; records its active output.

    A device without an output over `protocol` passes unchecked and records why.
    """
    player = _player(ctx, ctx.player_id(device))
    active = player.active_output_protocol
    ctx.record_property("member_active_output_protocol", str(active))
    expected = output_option(player.to_dict(), protocol)
    if expected is None:
        ctx.record_property("member_output_skipped", f"{device} has no output over {protocol}")
        return
    with ctx.step("member_plays_over_protocol"):
        # a member that follows its leader natively has no active output of its own
        accepted = (expected, None) if expected == "native" else (expected,)
        assert active in accepted, f"{device} plays over {active}, expected {expected}"


async def _set_power(ctx: CheckContext, player_id: str, powered: bool) -> float:
    """Switch a player on or off, wait for its report and let it settle; return the report time."""
    switched = time.time()
    await ctx.client.players.power(player_id, powered)
    await _until_player(
        ctx, player_id, f"powered {powered}", lambda p: p.powered is powered, COMMAND_TIMEOUT_S
    )
    reported = round(time.time() - switched, 1)
    await asyncio.sleep(POWER_SETTLE_S)
    return reported


async def _only_player(
    ctx: CheckContext, player_id: str, deviceids: tuple[str, ...], carriers: tuple[str, ...]
) -> None:
    """Poll until `player_id` is the only player with the AirPlay protocol of one of `deviceids`.

    It must have the protocol of one of `carriers`. Records the players found as `players_found`.
    """
    wanted = {_airplay_protocol_id(deviceid) for deviceid in deviceids}
    carrying = {_airplay_protocol_id(deviceid) for deviceid in carriers}
    found: dict[str, set[str]] = {}

    def only_player() -> bool:
        found.clear()
        for player in ctx.client.players:
            if protocols := wanted.intersection(protocol_ids(player.to_dict())):
                found[player.player_id] = protocols
        return list(found) == [player_id] and not carrying.isdisjoint(found[player_id])

    only_player.__name__ = f"{player_id} the only player of {' '.join(sorted(wanted))}"
    try:
        await until(only_player, ONE_PLAYER_TIMEOUT_S, POLL_S)
    finally:
        players = (f"{p}={','.join(sorted(protocols))}" for p, protocols in found.items())
        ctx.record_property("players_found", " ".join(players))


def _assert_stereo(player: Player) -> None:
    """Fail unless the player is multi-channel with a stereo layout."""
    layout = (player.type, player.channel_layout)
    assert layout == (PlayerType.MULTI_CHANNEL, ChannelLayout.STEREO), (
        f"{player.name} is {player.type} with layout {player.channel_layout}"
    )


def _airplay_protocol_id(deviceid: str) -> str:
    """Return the id the server gives the AirPlay protocol of a device id, as its provider does."""
    return f"ap{deviceid.replace(':', '').lower()}"


def _current_name(ctx: CheckContext, queue_id: str) -> str | None:
    """Name of the media item the queue reports as now playing."""
    queue = ctx.client.player_queues.get(queue_id)
    item = queue.current_item if queue is not None else None
    return item.media_item.name if item is not None and item.media_item is not None else None


def _state(ctx: CheckContext, queue_id: str) -> str | None:
    """State of the queue as the client sees it now."""
    queue = ctx.client.player_queues.get(queue_id)
    return queue.state.value if queue is not None else None


def _elapsed(ctx: CheckContext, queue_id: str) -> float:
    """Elapsed time of the queue's current item as the client sees it now."""
    queue = ctx.client.player_queues.get(queue_id)
    assert queue is not None, f"queue {queue_id} unknown"
    return float(queue.corrected_elapsed_time)


def _reported_positions(
    ctx: CheckContext, queue_id: str, since: float, name: str
) -> tuple[float, int]:
    """Highest elapsed time and resume position the queue reported for item `name` since `since`."""
    elapsed: list[float] = []
    resume: list[int] = []
    # play_media first republishes the previous item at its final position
    ours = False
    for recorded in ctx.events.events:
        event = recorded.event
        if recorded.time < since or event.object_id != queue_id:
            continue
        if event.event == EventType.QUEUE_UPDATED:
            item = queue_field(event, "current_item") or {}
            ours = (item.get("media_item") or {}).get("name") == name
            if ours:
                elapsed.append(float(queue_field(event, "elapsed_time")))
                resume.append(int(queue_field(event, "resume_pos")))
        elif event.event == EventType.QUEUE_TIME_UPDATED and ours:
            elapsed.append(float(event.data))
    queue = ctx.client.player_queues.get(queue_id)
    if queue is not None and _current_name(ctx, queue_id) == name:
        elapsed.append(queue.elapsed_time)
        resume.append(queue.resume_pos)
    return max(elapsed, default=0.0), max(resume, default=0)


async def _sleep_until(moment: float) -> None:
    """Sleep until a wall-clock time; return at once when it has passed."""
    await asyncio.sleep(max(moment - time.time(), 0.0))
