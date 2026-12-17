"""Apple setups: what the server promises for an Apple TV, a HomePod stereo pair and a set.

Where the run records what hears the device, the checks listen too: the wake, the set on its
HomePods only and the play after a power loss have to be heard, and a set's TV capture hears
nothing of the set.
"""

from __future__ import annotations

import functools
from typing import TYPE_CHECKING

import pytest

from scenarios.checks.bench import (
    homepods_only,
    pair_is_one_player,
    set_is_one_player,
    speaker_power_loss,
    standby_wake,
)
from scenarios.checks.context import CheckContext

if TYPE_CHECKING:
    from labctl.devices import Device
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


async def test_standby_wake(device: str, ctx: CheckContext, run: LabRun) -> None:
    """An Apple TV, alone or carrying a set, powers off on command and wakes when played to."""
    if not _is_apple_tv(ctx, device):
        pytest.skip(f"{device} is no Apple TV")
    ctx.record_property("device", device)
    await standby_wake(ctx, device, run.heard_on(device), run.member_captures(device))


async def test_homepods_only(device: str, ctx: CheckContext, run: LabRun) -> None:
    """A set on its HomePods only has no power control and plays; switched back, it plays on."""
    if not run.devices[device].members:
        pytest.skip(f"{device} is no home theater set")
    ctx.record_property("device", device)
    await homepods_only(ctx, device, run.heard_on(device), run.member_captures(device))


@pytest.mark.on_demand
# about 2 min, and up to 6.5 min with every wait at its limit
@pytest.mark.timeout(600)
async def test_speaker_power_loss(device: str, ctx: CheckContext, run: LabRun) -> None:
    """One HomePod of a stereo pair loses power while it plays: the pair, or its set, stops.

    It cuts the pair's first socket, which feeds the HomePod at the pair's probe. Once that HomePod
    booted, the player plays again.
    """
    found = _stereo_pair(run, device)
    if found is None:
        pytest.skip(f"{device} is no stereo pair and has none")
    pair, pair_entry = found
    if not _feeds_one_homepod(run, pair, pair_entry):
        pytest.skip(f"{pair}'s first socket does not feed one of its HomePods alone")
    ctx.record_property("device", device)
    ctx.record_property("socket_cut", f"{pair} {pair_entry.power[0]}")
    cut = functools.partial(run.power_cycle, pair, pair_entry.power[:1])
    await speaker_power_loss(ctx, device, run.devices[device], cut, run.heard_on(device))


def _stereo_pair(run: LabRun, device: str) -> tuple[str, Device] | None:
    """Return the stereo pair the device is, or that is a member of it, with its entry."""
    entry = run.devices[device]
    candidates = {member: run.members[member] for member in entry.members} or {device: entry}
    return next(
        ((d, e) for d, e in candidates.items() if not e.members and len(e.deviceids) >= 2), None
    )


def _feeds_one_homepod(run: LabRun, pair: str, entry: Device) -> bool:
    """Return whether the pair has more sockets and its first feeds no other device of the run."""
    first, *rest = entry.power or ("",)
    elsewhere = {
        socket
        for device, other in (run.devices | run.members).items()
        if device != pair
        for socket in other.power
    }
    return bool(rest) and first not in rest and first not in elsewhere


def _is_apple_tv(ctx: CheckContext, device: str) -> bool:
    """Return whether the device's player is an Apple TV, by the model the server reports."""
    player = ctx.client.players.get(ctx.player_id(device))
    info = player.device_info if player is not None else None
    return (
        info is not None
        and info.manufacturer.lower().startswith("apple")
        and "apple tv" in info.model.lower()
    )
