"""Bench play and stop: every leased device plays a tone over the run's protocol and goes idle.

Where the bench records a device, by its own capture or the bench input that hears it, such as a
microphone in its room, the recording has to hear it play and stop. A home theater set's TV
capture hears nothing of it meanwhile, as the set plays on its speakers.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from scenarios.checks.bench import bench_heard, bench_output_protocol
from scenarios.checks.context import CheckContext
from scenarios.checks.smoke import play_stop_reported

if TYPE_CHECKING:
    from scenarios.conftest import LabRun

pytestmark = [pytest.mark.bench, pytest.mark.timeout(300)]


async def test_play_stop(device: str, ctx: CheckContext) -> None:
    """The device reports playing after play and idle after stop; records both latencies."""
    await play_stop_reported(ctx, device)


async def test_output_protocol(device: str, ctx: CheckContext, run: LabRun) -> None:
    """The device plays over the protocol the run pinned it to."""
    if run.protocol is None:
        pytest.skip("the run pins no protocol")
    ctx.record_property("device", device)
    await bench_output_protocol(ctx, device, run.protocol)


async def test_heard(device: str, ctx: CheckContext, run: LabRun) -> None:
    """The device's recording hears its tone once it plays, and nothing of it after stop."""
    recording = run.heard_on(device)
    if recording is None:
        heard_by = run.devices[device].input
        pytest.skip(f"the run records no {heard_by}" if heard_by else f"no input hears {device}")
    ctx.record_property("device", device)
    await bench_heard(ctx, device, recording, run.member_captures(device))
