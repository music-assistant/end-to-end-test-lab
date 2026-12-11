"""Flow mode on every leased device: a queue plays each item once and ends on its last."""

from __future__ import annotations

import time

import pytest

from scenarios.checks.context import CheckContext
from scenarios.checks.streams import flow_album_ends_once, flow_rate_switch_ends_once

pytestmark = [pytest.mark.bench, pytest.mark.timeout(300)]


async def test_flow_album_ends_once(device: str, ctx: CheckContext) -> None:
    """In flow mode the album makes each track current once and ends on the last for good."""
    ctx.record_property("device", device)
    started = time.time()
    await flow_album_ends_once(ctx, device)
    ctx.record_property("check_s", round(time.time() - started, 1))


async def test_flow_rate_switch_ends_once(device: str, ctx: CheckContext) -> None:
    """In flow mode a 44.1 to 48 kHz queue plays each track once and ends on the last for good."""
    ctx.record_property("device", device)
    started = time.time()
    await flow_rate_switch_ends_once(ctx, device)
    ctx.record_property("check_s", round(time.time() - started, 1))
