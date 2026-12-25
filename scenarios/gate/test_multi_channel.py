"""Gate area multi_channel: Sendspin speakers combined into one 5.1 player."""

from __future__ import annotations

import pytest

from scenarios.checks.context import CheckContext
from scenarios.checks.multi_channel import multi_channel_set_plays

pytestmark = [pytest.mark.gate, pytest.mark.area_multi_channel, pytest.mark.timeout(300)]


@pytest.mark.roles("sendspin-1")
async def test_multi_channel_set(role: str, ctx: CheckContext) -> None:
    """Every speaker of a 5.1 set plays its own channels, and alone again once it is apart."""
    await multi_channel_set_plays(ctx)
