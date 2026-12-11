"""Bench play and stop: every leased device plays a tone over the run's protocol and goes idle."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from scenarios.checks.bench import bench_output_protocol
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
