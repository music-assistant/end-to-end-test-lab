"""Apple setups: what the server promises for an Apple TV, a HomePod stereo pair and a set."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from scenarios.checks.bench import (
    homepods_only,
    pair_is_one_player,
    set_is_one_player,
    standby_wake,
)
from scenarios.checks.context import CheckContext

if TYPE_CHECKING:
    from scenarios.conftest import LabRun

pytestmark = [pytest.mark.bench, pytest.mark.timeout(300), pytest.mark.devices("airplay")]


async def test_pair_is_one_player(device: str, ctx: CheckContext, run: LabRun) -> None:
    """A stereo pair is one multi-channel player with a stereo layout; its HomePods have none."""
    entry = run.devices[device]
    if entry.members or len(entry.deviceids) < 2:
        pytest.skip(f"{device} is no stereo pair")
    ctx.record_property("device", device)
    await pair_is_one_player(ctx, device, entry.deviceids)


async def test_set_is_one_player(device: str, ctx: CheckContext, run: LabRun) -> None:
    """A home theater set is the TV's player, multi-channel and stereo; its devices have none."""
    entry = run.devices[device]
    if not entry.members:
        pytest.skip(f"{device} is no home theater set")
    ctx.record_property("device", device)
    await set_is_one_player(ctx, device, entry.deviceids)


async def test_standby_wake(device: str, ctx: CheckContext) -> None:
    """An Apple TV, alone or carrying a set, powers off on command and wakes when played to."""
    if not _is_apple_tv(ctx, device):
        pytest.skip(f"{device} is no Apple TV")
    ctx.record_property("device", device)
    await standby_wake(ctx, device)


async def test_homepods_only(device: str, ctx: CheckContext, run: LabRun) -> None:
    """A set on its HomePods only has no power control and plays; switched back, it plays on."""
    if not run.devices[device].members:
        pytest.skip(f"{device} is no home theater set")
    ctx.record_property("device", device)
    await homepods_only(ctx, device)


def _is_apple_tv(ctx: CheckContext, device: str) -> bool:
    """Return whether the device's player is an Apple TV, by the model the server reports."""
    player = ctx.client.players.get(ctx.player_id(device))
    info = player.device_info if player is not None else None
    return (
        info is not None
        and info.manufacturer.lower().startswith("apple")
        and "apple tv" in info.model.lower()
    )
