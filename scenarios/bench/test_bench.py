"""Bench journey: the same checks on every leased real device, state and position only."""

from __future__ import annotations

import functools
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

import pytest
from music_assistant_models.enums import PlayerFeature

from labctl.protocols import keeps_group_on
from scenarios.checks.bench import (
    bench_album,
    bench_group_skip,
    bench_next_skips_one,
    bench_pause_resume,
    bench_seek,
    bench_stop_position,
)
from scenarios.checks.context import CheckContext

if TYPE_CHECKING:
    from scenarios.conftest import LabRun

pytestmark = [pytest.mark.bench, pytest.mark.timeout(300)]

Check = Callable[[CheckContext, str], Awaitable[None]]

JOURNEY: tuple[Check, ...] = (
    bench_album,
    bench_pause_resume,
    bench_seek,
    bench_stop_position,
    bench_next_skips_one,
)


async def test_bench(device: str, ctx: CheckContext, run: LabRun) -> None:
    """The device plays the album, pauses, seeks, stops at its end and skips; pairs group skip."""
    checks = list(JOURNEY)
    if (pair := _group_pair(ctx, run)) is not None and pair[0] == device:
        checks.append(functools.partial(bench_group_skip, second=pair[1], protocol=run.protocol))
        ctx.record_property("group_pair", " ".join(pair))
    ctx.record_property("device", device)
    started = time.time()
    for check in checks:
        await check(ctx, device)
    ctx.record_property("journey_s", round(time.time() - started, 1))


def _group_pair(ctx: CheckContext, run: LabRun) -> tuple[str, str] | None:
    """Return a leader that keeps its group on the run's protocol and a member for it, if any."""
    players = [
        (device, player)
        for device in sorted(run.devices)
        if device in ctx.players and (player := ctx.client.players.get(ctx.players[device]))
    ]
    for leader, player in players:
        if PlayerFeature.SET_MEMBERS not in player.supported_features:
            continue
        # speakers with their own multiroom (LinkPlay) group on it whatever output the run
        # pinned, so a pinned run needs a leader that keeps the group on the run's protocol
        if run.protocol and not keeps_group_on(player.to_dict(), run.protocol):
            continue
        for member, other in players:
            if member != leader and other.player_id in player.can_group_with:
                return leader, member
    return None
