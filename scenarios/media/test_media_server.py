"""Each media server check on its own, against the media server the run started."""

from __future__ import annotations

import pytest

from labctl.media_server import MEDIA_SERVERS
from scenarios.checks.context import CheckContext
from scenarios.checks.media_server import (
    audiobook_syncs,
    browses,
    ids_match,
    library_syncs,
    track_plays,
)
from scenarios.conftest import LabRun

pytestmark = [pytest.mark.media, pytest.mark.timeout(180)]


@pytest.fixture
def server(run: LabRun) -> str:
    """Return the provider domain of the run's media server."""
    assert run.media_server is not None, "the run has no media server"
    return run.media_server


async def test_library_syncs(server: str, ctx: CheckContext) -> None:
    """The library holds the server's artists, albums and tracks, with their discs and artists."""
    await library_syncs(ctx, server)


async def test_ids_match(server: str, ctx: CheckContext) -> None:
    """MusicBrainz ids of the server are stored as the type they are."""
    await ids_match(ctx, server)


async def test_browses(server: str, ctx: CheckContext) -> None:
    """The server's folders, an artist's albums and an album's tracks open."""
    await browses(ctx, server)


async def test_track_plays(role: str, ctx: CheckContext) -> None:
    """A track of the server is heard on the run's player."""
    await track_plays(ctx, role)


async def test_audiobook_syncs(server: str, ctx: CheckContext) -> None:
    """The library holds the server's audiobook with its chapters."""
    if "audiobooks" not in MEDIA_SERVERS[server].listings:
        pytest.skip(f"{server} has no audiobook library")
    await audiobook_syncs(ctx, server)
