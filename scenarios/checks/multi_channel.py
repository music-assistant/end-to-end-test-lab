"""Multi-channel checks: Sendspin speakers combined into one player, and one with a 5.1 card."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import numpy as np
from music_assistant_models.enums import PlayerType

from labctl.analyze import SILENCE_DB
from labctl.protocols import PROTOCOL_KEY_SPLITTER
from scenarios.checks.context import check
from scenarios.checks.players import GROUP_SETTLE_S, GROUP_TIMEOUT_S
from scenarios.checks.queue import HEARD_TIMEOUT_S, POLL_S, describe, play, stop
from scenarios.checks.streams import flow_settings, save_core_settings
from scenarios.helpers import until

if TYPE_CHECKING:
    from labctl.analyze import Capture
    from scenarios.checks.context import CheckContext

SET_ISSUES = ("backlog#566",)
LEVEL_ISSUES = ("server#9529",)

PROVIDER = "sendspin"
SET_NAME = "Lab set"
LAYOUT = "5.1"
# the channels of each speaker by the output it plays them on, left first; the server sends a
# speaker its channels in the order they are listed when the set is made
SPEAKERS = {
    "sendspin-1": ("front_left", "front_right"),
    "sendspin-2": ("front_center", "lfe"),
    "sendspin-3": ("side_left", "side_right"),
}
FRONT = "sendspin-1"
# the speaker of the surround pair, which every set in LEVEL_SETS has
SURROUND = "sendspin-3"
# a speaker outside the set, which plays stereo in a group with it
STEREO = "sendspin-4"
# the sets that are compared with the stereo speaker. A smaller set mixes the channels it has no
# speaker for into the others, which turns those down by itself, so its level is a case of its own
LEVEL_SETS = {
    LAYOUT: SPEAKERS,
    "4.0": {role: SPEAKERS[role] for role in ("sendspin-1", "sendspin-3")},
}
# a tone of its own per channel. The subwoofer also gets the bass of the other speakers below its
# crossover (80 Hz), so only the LFE has a tone below that and the others lie far above it
SURROUND_TONE = "a6t1"
STEREO_TONE = "a1t1"
# per speaker the tone it plays alone once the set is taken apart
ALONE_TONES = {"sendspin-1": "a1t2", "sendspin-2": "a1t3", "sendspin-3": "a2t1"}
# the library's tones are at -12 dBFS
TONE_DB = -12.0
TONE_TOLERANCE_DB = 1.0
# the server plays the LFE of surround music this much louder on the subwoofer of a set
# (SUBWOOFER_LFE_GAIN, 1.58)
LFE_GAIN_DB = 4.0
# every window of a tone measures the same to 0.01 dB (2026-12-28), and the server's own tests hold
# 0.1 dB too; a set that is not turned down is 3.01 dB (4.0) or 7.66 dB (5.1) louder
LEVEL_TOLERANCE_DB = 0.1
STREAMS_DOMAIN = "streams"
# the server's default for tracks, which the lab's seed turns off
NORMALIZATION_ON = {"volume_normalization_tracks": "fallback_dynamic"}
# the mode the server reports for a track it plays by its measured loudness
MEASURED = "measurement_only"
# while on, as by default, a Sendspin group plays its queue as one stream, which is stereo for all
# as soon as one member is; without it a set gets the channels of the file in any group
LEGACY_CLIENTS = "allow_legacy_clients"
PLAYER_TIMEOUT_S = 15.0
# a reload of the provider starts 1 s after its settings are saved, and the lab's clients dial the
# server every 2 s
RELOAD_TIMEOUT_S = 30.0
# past the chirp at the start of a track, which holds every frequency from 500 Hz up
CHIRP_S = 0.5
LISTEN_S = 3.0
CAPTURE_SETTLE_S = 0.5

# the channel each output of a 5.1 sound card plays, in the order of its recording; the surround
# pair of 5.1 is the card's rear pair
CARD_CHANNELS = ("front_left", "front_right", "front_center", "lfe", "side_left", "side_right")
# a player that is getting in sync repeats or skips samples. That moves a tone off the analyzer's
# frequency, which reads up to 1.4 dB less between two of its frequencies, and puts the other
# channels' frequencies around it, up to -37.2 dBFS. Of the channels that the server mixes into
# others the loudest is at -23.7 dBFS or more, and one that it turns down for that loses 4.65 dB
# or more
CARD_HEARD_ABOVE_DB = -30.0
CARD_TONE_TOLERANCE_DB = 2.0
# the setting of a player's protocol for the channels it is sent, and its default
OUTPUT_CHANNELS = "output_channels"
STEREO_OUTPUT = "stereo"


@check
async def multi_channel_set_plays(ctx: CheckContext) -> None:
    """Check three speakers make a 5.1 player, play their own channels and come apart again."""
    set_id = await _combine(ctx, LAYOUT, SPEAKERS, SET_ISSUES)
    try:
        with ctx.step("set_replaces_speakers", SET_ISSUES):
            await _until_players(ctx, {SET_NAME})
            player = ctx.client.players.get(set_id)
            assert player is not None and player.type == PlayerType.MULTI_CHANNEL, f"{player}"

        started = await play(ctx, set_id, (SURROUND_TONE,), SET_ISSUES)
        with ctx.step("channels_on_their_speakers", SET_ISSUES):
            t0, t1 = await _listen(ctx, FRONT, started)
            tones = next(t for t in ctx.tones.tracks if t.id == SURROUND_TONE).channel_freqs_hz
            assert tones is not None, f"{SURROUND_TONE} is no surround track"
            levels = {
                f"{role} {side}": {
                    channel: tone_levels(ctx.capture(role, t0, output), freq_hz, t0, t1)
                    for channel, freq_hz in tones.items()
                }
                for role in SPEAKERS
                for output, side in enumerate(("left", "right"))
            }
            for name, heard in levels.items():
                ctx.record_property(f"levels_db {name}", _describe(heard))
            expected = {
                f"{role} {side}": channel
                for role, channels in SPEAKERS.items()
                for side, channel in zip(("left", "right"), channels, strict=True)
            }
            wrong = misplaced(levels, expected)
            assert not wrong, "; ".join(wrong)
        await stop(ctx, set_id)

        started = await play(ctx, set_id, (STEREO_TONE,), SET_ISSUES)
        with ctx.step("stereo_on_front_pair", SET_ISSUES):
            t0, t1 = await _listen(ctx, FRONT, started)
            for output in range(2):
                _assert_tone(ctx, FRONT, output, STEREO_TONE, t0, t1)
                for role in SPEAKERS.keys() - {FRONT}:
                    sound = off_silence(ctx.capture(role, t0, output), t0, t1)
                    assert sound is None, (
                        f"{role} should be silent on output {output} in stereo music, heard {sound}"
                    )
    finally:
        await stop(ctx, set_id)
        await ctx.client.send_command("players/remove", player_id=set_id)

    with ctx.step("comes_apart", SET_ISSUES):
        await _until_players(ctx, {f"lab-{role}" for role in SPEAKERS})
        assert ctx.client.players.get(set_id) is None, f"{SET_NAME} is still a player"
    alone = _player_ids(ctx)
    try:
        for role, tone_id in ALONE_TONES.items():
            started = await play(ctx, alone[role], (tone_id,), SET_ISSUES)
        with ctx.step("speakers_play_alone", SET_ISSUES):
            # the last one started
            t0, t1 = await _listen(ctx, role, started)
            for role, tone_id in ALONE_TONES.items():
                for output in range(2):
                    _assert_tone(ctx, role, output, tone_id, t0, t1)
    finally:
        await asyncio.gather(*(stop(ctx, alone[role]) for role in ALONE_TONES))


@check
async def multi_channel_set_as_loud(ctx: CheckContext) -> None:
    """Check a surround track is as loud on a set as on a stereo speaker grouped with it.

    Volume normalization is on. The fronts of the set and the speaker play the same two tones.
    """
    wrong: list[str] = []
    async with _normalized_by_item(ctx):
        for layout, speakers in LEVEL_SETS.items():
            async with _grouped_set(ctx, layout, speakers) as set_id:
                started = await play(ctx, set_id, (SURROUND_TONE,), LEVEL_ISSUES)
                with ctx.step("both_play", LEVEL_ISSUES):
                    t0, t1 = await _listen(ctx, FRONT, started)
                    on_set = _front_levels(ctx, FRONT, t0, t1)
                    on_stereo = _front_levels(ctx, STEREO, t0, t1)
                with ctx.step("normalized_by_item", LEVEL_ISSUES):
                    await _normalization(ctx, set_id, as_one_stream=False)
                wrong += _apart(ctx, layout, on_set, on_stereo)
    # judged last, so a failure names every set and channel that is off
    with ctx.step("as_loud_as_stereo", LEVEL_ISSUES):
        assert not wrong, f"over {LEVEL_TOLERANCE_DB} dB apart: {'; '.join(wrong)}"


@check
async def multi_channel_set_as_loud_alone(ctx: CheckContext) -> None:
    """Check a surround track is as loud on a set by itself as on a stereo speaker by itself.

    Volume normalization is on, and the players play one continuous stream, as they do by default.
    """
    stereo_id = ctx.player_id(STEREO)
    wrong: list[str] = []
    async with _normalized(ctx):
        # the first play of a track is on an estimate of its loudness, which the plays after it
        # are not, so it can not be compared with them
        for _ in range(2):
            on_stereo, mode = await _play_alone(ctx, stereo_id, STEREO)
            if mode == MEASURED:
                break
        with ctx.step("loudness_measured", LEVEL_ISSUES):
            assert mode == MEASURED, f"the second play of the track is normalized by {mode}"
        for layout, speakers in LEVEL_SETS.items():
            async with _combined_set(ctx, layout, speakers) as set_id:
                on_set, mode = await _play_alone(ctx, set_id, FRONT, surround=True)
                with ctx.step("loudness_measured", LEVEL_ISSUES):
                    assert mode == MEASURED, f"the {layout} set is normalized by {mode}"
                wrong += _apart(ctx, layout, on_set, on_stereo)
    with ctx.step("as_loud_as_stereo", LEVEL_ISSUES):
        assert not wrong, f"over {LEVEL_TOLERANCE_DB} dB apart: {'; '.join(wrong)}"


@check
async def surround_card_plays(ctx: CheckContext, role: str) -> None:
    """Check a player set to 5.1 plays every channel of a file on its own output of its card.

    Stereo music plays on the front left and right only.
    """
    player_id = ctx.player_id(role)
    with ctx.step("offers_5_1"):
        key, setting = await _output_channels(ctx, player_id)
        offered = [option["value"] for option in setting["options"]]
        ctx.record_property("output_channels_offered", ", ".join(offered))
        assert LAYOUT in offered, f"output channels offered: {offered}"
    try:
        with ctx.step("set_to_5_1"):
            await _save_output_channels(ctx, player_id, key, LAYOUT)

        started = await play(ctx, player_id, (SURROUND_TONE,), ())
        with ctx.step("channels_on_their_outputs"):
            t0, t1 = await _listen(ctx, role, started)
            levels = {
                f"{role} output {output}": {
                    channel: tone_levels(ctx.capture(role, t0, output), freq_hz, t0, t1)
                    for channel, freq_hz in _surround_tones(ctx).items()
                }
                for output in range(len(CARD_CHANNELS))
            }
            for name, heard in levels.items():
                ctx.record_property(f"levels_db {name}", _describe(heard))
            expected = dict(zip(levels, CARD_CHANNELS, strict=True))
            wrong = misplaced(
                levels,
                expected,
                lfe_gain_db=0.0,
                heard_above_db=CARD_HEARD_ABOVE_DB,
                tolerance_db=CARD_TONE_TOLERANCE_DB,
            )
            assert not wrong, "; ".join(wrong)
        await stop(ctx, player_id)

        started = await play(ctx, player_id, (STEREO_TONE,), ())
        with ctx.step("stereo_on_front_pair"):
            t0, t1 = await _listen(ctx, role, started)
            for output, channel in enumerate(CARD_CHANNELS):
                if channel in SPEAKERS[FRONT]:
                    _assert_tone(ctx, role, output, STEREO_TONE, t0, t1)
                    continue
                sound = off_silence(ctx.capture(role, t0, output), t0, t1)
                assert sound is None, f"{channel} should be silent in stereo music, heard {sound}"
    finally:
        await stop(ctx, player_id)
        await _save_output_channels(ctx, player_id, key, STEREO_OUTPUT)


def as_loud(on_set: Sequence[float], on_stereo: Sequence[float]) -> bool:
    """Whether a tone is heard throughout on both players, at the same level.

    Both take the levels in dBFS of the tone, a window each.
    """
    if min(*on_set, *on_stereo) <= SILENCE_DB:
        return False
    return bool(abs(np.median(on_set) - np.median(on_stereo)) <= LEVEL_TOLERANCE_DB)


def describe_levels(on_set: Sequence[float], on_stereo: Sequence[float]) -> str:
    """Describe a tone's median level and range on both players, and how much louder the set is."""
    heard = [
        f"{player} {np.median(dbs):.2f} ({min(dbs):.2f} to {max(dbs):.2f})"
        for player, dbs in (("set", on_set), ("stereo", on_stereo))
    ]
    return f"{', '.join(heard)}, difference {np.median(on_set) - np.median(on_stereo):+.2f}"


def tone_levels(capture: Capture, freq_hz: float, t0: float, t1: float) -> list[float]:
    """Return the level in dBFS of a frequency in each window of [t0, t1], also of one not played.

    Fails when the capture ends in the span.
    """
    assert capture.end >= t1, f"{capture.role} is captured for {capture.end - t0:.1f} s only"
    return [window.level for window in capture.narrowband(freq_hz) if t0 <= window.t0 < t1]


def misplaced(
    levels: Mapping[str, Mapping[str, Sequence[float]]],
    expected: Mapping[str, str],
    lfe_gain_db: float = LFE_GAIN_DB,
    heard_above_db: float = SILENCE_DB,
    tolerance_db: float = TONE_TOLERANCE_DB,
) -> list[str]:
    """Return what is wrong per output: its own channel's tone not at its level, or another's heard.

    One window is enough for either. `levels` holds the levels in dBFS of every channel's tone, a
    window each, by output, `expected` the channel an output plays. The LFE should be `lfe_gain_db`
    louder than the other channels. An output's own tone may be `tolerance_db` off its level, and
    another channel's tone counts as heard above `heard_above_db` dBFS.
    """
    wrong: list[str] = []
    for output, channel in expected.items():
        others = [
            c for c, dbs in levels[output].items() if c != channel and max(dbs) > heard_above_db
        ]
        level = TONE_DB + (lfe_gain_db if channel == "lfe" else 0.0)
        steady = all(abs(db - level) <= tolerance_db for db in levels[output][channel])
        if not steady or others:
            heard = _describe(levels[output])
            wrong.append(f"{output} should play only {channel} at {level:.1f}: {heard}")
    return wrong


def off_tone(capture: Capture, tone_id: str, t0: float, t1: float) -> str | None:
    """Return what a capture holds over [t0, t1] when that is not the tone at its level throughout.

    None when every window of the span holds only the tone, at its level.
    """
    freq_hz = next(tone.freq_hz for tone in capture.manifest.tracks if tone.id == tone_id)
    heard = [
        seg._replace(t0=max(seg.t0, t0), t1=min(seg.t1, t1))
        for seg in capture.timeline()
        if seg.t1 > t0 and seg.t0 < t1
    ]
    levels = [window.level for window in capture.narrowband(freq_hz) if t0 <= window.t0 < t1]
    steady = all(abs(level - TONE_DB) <= TONE_TOLERANCE_DB for level in levels)
    if [seg.kind for seg in heard] == [tone_id] and capture.end >= t1 and steady:
        return None
    at = f", {tone_id} at {min(levels):.1f} to {max(levels):.1f} dBFS" if levels else ""
    return f"{describe(heard, t0) or 'nothing'} of {t1 - t0:.1f} s{at}"


def off_silence(capture: Capture, t0: float, t1: float) -> str | None:
    """Return what a capture holds over [t0, t1] when not every window of it is silent."""
    if capture.end < t1:
        return f"a capture of {capture.end - t0:.1f} s only"
    levels = capture.levels(t0, t1)
    loud = sum(level > SILENCE_DB for level in levels)
    if not loud:
        return None
    return f"sound in {loud} of {len(levels)} windows, up to {max(levels):.1f} dBFS"


def _describe(levels: Mapping[str, Sequence[float]]) -> str:
    """Median levels as `front_left -12.0, front_right -140.2`, in dBFS.

    A tone that is heard and not steady has its range too: `lfe -8.0 (-200.0 to -8.0)`.
    """
    described: list[str] = []
    for channel, dbs in levels.items():
        low, high = min(dbs), max(dbs)
        moves = high > SILENCE_DB and high - low > TONE_TOLERANCE_DB
        spread = f" ({low:.1f} to {high:.1f})" if moves else ""
        described.append(f"{channel} {np.median(dbs):.1f}{spread}")
    return ", ".join(described)


def _assert_tone(
    ctx: CheckContext, role: str, output: int, tone_id: str, t0: float, t1: float
) -> None:
    """Fail unless an output of a speaker plays the tone at its level over all of [t0, t1]."""
    heard = off_tone(ctx.capture(role, t0, output), tone_id, t0, t1)
    assert heard is None, f"{role} should play {tone_id} on output {output}, heard {heard}"


def _player_ids(ctx: CheckContext) -> dict[str, str]:
    """Return the ids of the lab's players by role, which change when a set comes apart."""
    return {p.name.removeprefix("lab-"): p.player_id for p in ctx.client.players}


async def _combine(
    ctx: CheckContext,
    layout: str,
    speakers: Mapping[str, Sequence[str]],
    issues: tuple[str, ...],
) -> str:
    """Combine speakers into a set in step `combines`; return the id of its player."""
    ids = _player_ids(ctx)
    members = {ids[role]: list(channels) for role, channels in speakers.items()}
    with ctx.step("combines", issues):
        layouts = await ctx.client.send_command("players/multi_channel_layouts", provider=PROVIDER)
        assert layout in layouts, f"layouts offered: {sorted(layouts)}"
        created = await ctx.client.send_command(
            "players/create_multi_channel_player", provider=PROVIDER, name=SET_NAME, members=members
        )
    set_id: str = created["player_id"]
    return set_id


@asynccontextmanager
async def _combined_set(
    ctx: CheckContext, layout: str, speakers: Mapping[str, Sequence[str]]
) -> AsyncIterator[str]:
    """Yield the player id of a set, which must have stopped playing when it is taken apart."""
    set_id = await _combine(ctx, layout, speakers, LEVEL_ISSUES)
    others = {f"lab-{role}" for role in SPEAKERS.keys() - speakers.keys()}
    try:
        with ctx.step("set_replaces_speakers", LEVEL_ISSUES):
            await _until_players(ctx, {SET_NAME, *others})
        yield set_id
    finally:
        await ctx.client.send_command("players/remove", player_id=set_id)
        await _until_players(ctx, {f"lab-{role}" for role in SPEAKERS})


@asynccontextmanager
async def _grouped_set(
    ctx: CheckContext, layout: str, speakers: Mapping[str, Sequence[str]]
) -> AsyncIterator[str]:
    """Yield the player id of a set that leads a group with the stereo speaker."""
    stereo_id = ctx.player_id(STEREO)
    async with _combined_set(ctx, layout, speakers) as set_id:

        def grouped() -> bool:
            stereo = ctx.client.players.get(stereo_id)
            return stereo is not None and stereo.synced_to == set_id

        try:
            with ctx.step("groups", LEVEL_ISSUES):
                await ctx.client.players.group(stereo_id, set_id)
                await until(grouped, GROUP_TIMEOUT_S, POLL_S)
            await asyncio.sleep(GROUP_SETTLE_S)
            yield set_id
        finally:
            await stop(ctx, set_id)
            await ctx.client.players.ungroup(stereo_id)


async def _play_alone(
    ctx: CheckContext, player_id: str, role: str, *, surround: bool = False
) -> tuple[dict[str, list[float]], str]:
    """Play the surround track on a player by itself, as one stream, and stop it again.

    Return the levels of the front tones on speaker `role` and the normalization mode. With
    `surround`, fail unless the surround speaker plays its own channel.
    """
    try:
        started = await play(ctx, player_id, (SURROUND_TONE,), LEVEL_ISSUES)
        with ctx.step("plays", LEVEL_ISSUES):
            t0, t1 = await _listen(ctx, role, started)
            levels = _front_levels(ctx, role, t0, t1)
        with ctx.step("normalized_as_one_stream", LEVEL_ISSUES):
            mode = await _normalization(ctx, player_id, as_one_stream=True)
        if surround:
            with ctx.step("surround_plays", LEVEL_ISSUES):
                # a stereo stream leaves the surround speakers silent
                channel = SPEAKERS[SURROUND][0]
                freq_hz = _surround_tones(ctx)[channel]
                heard = tone_levels(ctx.capture(SURROUND, t0, 0), freq_hz, t0, t1)
                assert min(heard) > SILENCE_DB, f"{channel} at {min(heard):.1f} dBFS on {SURROUND}"
    finally:
        await stop(ctx, player_id)
    return levels, mode


def _surround_tones(ctx: CheckContext) -> Mapping[str, float]:
    """Return the frequency of each channel's tone in the surround track."""
    tones = next(t for t in ctx.tones.tracks if t.id == SURROUND_TONE).channel_freqs_hz
    assert tones is not None, f"{SURROUND_TONE} is no surround track"
    return tones


def _front_levels(ctx: CheckContext, role: str, t0: float, t1: float) -> dict[str, list[float]]:
    """Return the levels over [t0, t1] of the front tones, each on its own output of a speaker."""
    tones = _surround_tones(ctx)
    return {
        channel: tone_levels(ctx.capture(role, t0, output), tones[channel], t0, t1)
        for output, channel in enumerate(SPEAKERS[FRONT])
    }


def _apart(
    ctx: CheckContext,
    layout: str,
    on_set: Mapping[str, Sequence[float]],
    on_stereo: Mapping[str, Sequence[float]],
) -> list[str]:
    """Record the levels of the front channels; return those the players are not as loud on."""
    wrong: list[str] = []
    for channel in on_set:
        name = f"{layout} {channel}"
        levels = describe_levels(on_set[channel], on_stereo[channel])
        ctx.record_property(f"levels_db {name}", levels)
        if not as_loud(on_set[channel], on_stereo[channel]):
            wrong.append(f"{name}: {levels}")
    return wrong


@asynccontextmanager
async def _normalized(ctx: CheckContext) -> AsyncIterator[None]:
    """Normalize the volume of tracks."""
    previous = await save_core_settings(ctx, STREAMS_DOMAIN, NORMALIZATION_ON)
    try:
        yield
    finally:
        await save_core_settings(ctx, STREAMS_DOMAIN, previous)


@asynccontextmanager
async def _normalized_by_item(ctx: CheckContext) -> AsyncIterator[None]:
    """Normalize the volume of tracks and have Sendspin groups play a queue item by item."""
    async with _normalized(ctx):
        try:
            with ctx.step("settings_apply", LEVEL_ISSUES):
                await _allow_legacy_clients(ctx, False)
            yield
        finally:
            await _allow_legacy_clients(ctx, True)


async def _allow_legacy_clients(ctx: CheckContext, allowed: bool) -> None:
    """Save the Sendspin setting and wait until the speakers are back with what follows from it."""
    [instance_id] = [
        conf["instance_id"]
        for conf in await ctx.client.send_command("config/providers")
        if conf["domain"] == PROVIDER
    ]
    await ctx.client.send_command(
        "config/providers/save",
        provider_domain=PROVIDER,
        values={LEGACY_CLIENTS: allowed},
        instance_id=instance_id,
    )
    deadline = time.monotonic() + RELOAD_TIMEOUT_S
    waiting = {*SPEAKERS, STEREO}
    while waiting:
        ids = _player_ids(ctx)
        for role in sorted(waiting & ids.keys()):
            config = await ctx.client.send_command("config/players/get", player_id=ids[role])
            as_one_stream = "continuous" in flow_settings(config["values"]).values()
            player = ctx.client.players.get(ids[role])
            if as_one_stream == allowed and player is not None and player.available:
                waiting.remove(role)
        assert time.monotonic() < deadline, f"{sorted(waiting)} not back after the reload"
        await asyncio.sleep(POLL_S)


async def _normalization(ctx: CheckContext, queue_id: str, *, as_one_stream: bool) -> str:
    """Return the normalization mode of what a queue plays.

    Fail unless it normalizes the volume and plays its items as one stream, or one by one.
    """
    queue = await ctx.client.send_command("player_queues/get", queue_id=queue_id)
    assert queue["flow_mode"] == as_one_stream, (
        f"the queue plays {'as one stream' if queue['flow_mode'] else 'item by item'}"
    )
    details = queue["current_item"]["streamdetails"]
    mode: str = details["volume_normalization_mode"]
    ctx.record_property("normalization", f"{mode} {details['volume_normalization_gain_correct']}")
    assert mode in ("dynamic", MEASURED), f"volume normalization is {mode}"
    return mode


async def _listen(ctx: CheckContext, role: str, started: float) -> tuple[float, float]:
    """Wait until a speaker's music started at `started` is captured; return the span to measure."""
    first: list[float] = []

    def sounds() -> bool:
        sound = ctx.capture(role, started).first_sound(started)
        first[:] = [] if sound is None else [sound]
        return bool(first)

    sounds.__name__ = f"sound on {role}"
    await until(sounds, HEARD_TIMEOUT_S, POLL_S)
    t0 = first[0] + CHIRP_S
    t1 = t0 + LISTEN_S
    await asyncio.sleep(max(t1 + CAPTURE_SETTLE_S - time.time(), 0.0))
    return t0, t1


async def _output_channels(ctx: CheckContext, player_id: str) -> tuple[str, dict[str, Any]]:
    """Return the key and the config entry of a player's output channels setting."""
    config = await ctx.client.send_command("config/players/get", player_id=player_id)
    [found] = [
        (key, entry)
        for key, entry in config["values"].items()
        if key.rsplit(PROTOCOL_KEY_SPLITTER, 1)[-1] == OUTPUT_CHANNELS
    ]
    return found


async def _save_output_channels(ctx: CheckContext, player_id: str, key: str, value: str) -> None:
    """Save a player's output channels setting and wait until the player is there with it."""
    await ctx.client.send_command("config/players/save", player_id=player_id, values={key: value})
    _, stored = await _output_channels(ctx, player_id)
    assert stored["value"] == value, f"{key} is {stored['value']} after saving {value}"

    def available() -> bool:
        player = ctx.client.players.get(player_id)
        return player is not None and player.available

    await until(available, PLAYER_TIMEOUT_S, POLL_S)


async def _until_players(ctx: CheckContext, names: set[str]) -> None:
    """Wait until, of the set and its speakers, exactly the players `names` are there."""
    every = {SET_NAME, *(f"lab-{role}" for role in SPEAKERS)}

    def players_there() -> bool:
        there = {p.name for p in ctx.client.players if p.available}
        return there & every == names

    players_there.__name__ = f"only {', '.join(sorted(names))} there"
    await until(players_there, PLAYER_TIMEOUT_S, POLL_S)
