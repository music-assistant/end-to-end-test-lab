"""Deep area receivers: the AirPlay receiver plays, the go-librespot daemon starts."""

from __future__ import annotations

import pytest

from labctl.areas import AREA_ROLES
from scenarios.checks.context import CheckContext
from scenarios.checks.receivers import airplay_receiver_plays, go_librespot_starts

pytestmark = [
    pytest.mark.deep,
    pytest.mark.area_receivers,
    pytest.mark.roles(*AREA_ROLES["receivers"]),
    pytest.mark.timeout(180),
]


async def test_airplay_receiver(role: str, ctx: CheckContext) -> None:
    """What an AirPlay sender plays to the role's receiver is heard on the role."""
    await airplay_receiver_plays(ctx, role)


@pytest.mark.roles("slim-1")
async def test_go_librespot(role: str, ctx: CheckContext) -> None:
    """The go-librespot daemon of Spotify Connect starts, answers and stays up."""
    await go_librespot_starts(ctx, role)
