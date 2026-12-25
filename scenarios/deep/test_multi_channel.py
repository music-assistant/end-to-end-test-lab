"""Deep area multi_channel: Sendspin speakers combined into one 5.1 player."""

from __future__ import annotations

import pytest

from scenarios.checks.context import CheckContext
from scenarios.checks.multi_channel import SPEAKERS, multi_channel_set_plays
from scenarios.conftest import LabRun

pytestmark = [pytest.mark.deep, pytest.mark.area_multi_channel, pytest.mark.timeout(300)]


@pytest.mark.roles("sendspin-1")
async def test_multi_channel_set(role: str, run: LabRun, ctx: CheckContext) -> None:
    """Every speaker of a 5.1 set plays its own channels, and alone again once it is apart."""
    # a deep run narrowed by --providers can boot fewer speakers than the set has
    if missing := [speaker for speaker in SPEAKERS if speaker not in run.roles]:
        pytest.skip(f"role {', '.join(missing)} not in this run")
    await multi_channel_set_plays(ctx)
