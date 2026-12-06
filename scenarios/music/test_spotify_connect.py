"""A track a Spotify app starts on the Spotify Connect plugin's device reaches its player."""

from __future__ import annotations

import pytest

from scenarios.checks.context import CheckContext
from scenarios.checks.music import spotify_connect_plays

pytestmark = [pytest.mark.music, pytest.mark.timeout(120)]


async def test_spotify_connect_plays(role: str, ctx: CheckContext) -> None:
    """A track started on the plugin's device through the Web API is heard."""
    await spotify_connect_plays(ctx, role)
