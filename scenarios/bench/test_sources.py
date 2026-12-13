"""Live source on the devices that take one as live HLS: a stop releases the source at once."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

from labctl.areas import SOURCE_PROTOCOLS
from scenarios.checks.bench import bench_source_released
from scenarios.checks.containers import PROJECT_ENV
from scenarios.checks.context import CheckContext

if TYPE_CHECKING:
    from scenarios.conftest import LabRun

pytestmark = [
    pytest.mark.bench,
    pytest.mark.timeout(300),
    # the check reads the audio source's log
    pytest.mark.skipif(PROJECT_ENV not in os.environ, reason="no docker engine access in this run"),
]


@pytest.mark.devices(*SOURCE_PROTOCOLS)
async def test_source_released(device: str, source: str, ctx: CheckContext, run: LabRun) -> None:
    """A stop releases the audio source within 5 s, and selecting it 10 s later plays on."""
    if run.protocol is None:
        pytest.skip("the run pins no protocol")
    await bench_source_released(ctx, device, source, run.protocol)
