"""A track a Spotify app starts on the Spotify Connect plugin's device reaches its player."""

from __future__ import annotations

import pytest

from scenarios.checks.context import CheckContext
from scenarios.checks.music import spotify_connect_plays

pytestmark = [pytest.mark.music, pytest.mark.timeout(180)]


async def test_spotify_connect_plays(role: str, ctx: CheckContext) -> None:
    """A track started through the Web API is heard, a stop frees the device, a restart plays."""
    await spotify_connect_plays(ctx, role)
