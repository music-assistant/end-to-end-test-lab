"""The players the UI lists: every player role the run planned but the audio source."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from labctl.areas import SOURCE_ROLE
from scenarios.conftest import LabRun, wait_players

if TYPE_CHECKING:
    from music_assistant_client import MusicAssistantClient


def listed_roles(roles: Iterable[str]) -> tuple[str, ...]:
    """Return the roles of `roles` whose players the UI lists."""
    # Music Assistant has the audio source as a player, which the frontend leaves out of its
    # lists of players
    return tuple(role for role in roles if role != SOURCE_ROLE)


async def wait_listed(run: LabRun, client: MusicAssistantClient) -> dict[str, str]:
    """Map every role the UI lists to its player id, once each one is available.

    A role whose player never shows up fails the test with its name, rather than leaving the UI
    checks without it.
    """
    roles = listed_roles(run.roles)
    found: dict[str, str] = {}
    for role in roles:
        found |= await wait_players(run, client, role)
    return {role: found[role] for role in roles}
