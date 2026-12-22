"""The players the UI lists: every planned role but the audio source, waited for one by one."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

import scenarios.conftest
from scenarios.conftest import LabRun
from scenarios.frontend import listed

if TYPE_CHECKING:
    from music_assistant_client import MusicAssistantClient


@dataclass
class Player:
    """The fields of a Music Assistant player that finding a role's player reads."""

    name: str
    player_id: str
    available: bool = True


@dataclass
class Players:
    """A client's players, each shown once the client was asked for them `after` times."""

    shown: list[tuple[int, Player]]
    asked: int = 0

    def __iter__(self) -> Iterator[Player]:
        """Iterate over the players shown by now."""
        self.asked += 1
        return iter([player for after, player in self.shown if after < self.asked])

    def get(self, player_id: str) -> Player | None:
        """Return a player by its id."""
        return next((p for _, p in self.shown if p.player_id == player_id), None)


@dataclass
class Client:
    """A client with nothing but players."""

    players: Players = field(default_factory=lambda: Players([]))


def run(*roles: str) -> LabRun:
    """Return a run of `roles`, without devices."""
    return LabRun("r1", "http://ma", "tok", roles, Path("/c"), Path("/m"), {})


def client(*shown: tuple[int, Player]) -> "MusicAssistantClient":
    """Return a client whose players show up as `shown` says."""
    return cast("MusicAssistantClient", Client(Players(list(shown))))


def test_listed_roles_leave_the_source_out() -> None:
    """The audio source is a player in Music Assistant the UI does not list."""
    roles = ("sendspin-1", "slim-1", "source-1", "slim-2")
    assert listed.listed_roles(roles) == ("sendspin-1", "slim-1", "slim-2")


async def test_waits_for_every_listed_role() -> None:
    """A role whose player shows up late is waited for; the source, never there, is not."""
    # the second role's player is missing the first time the wait for it asks
    players = client((0, Player("lab-slim-1", "p-slim")), (2, Player("lab-sendspin-1", "p-ss")))

    found = await listed.wait_listed(run("slim-1", "sendspin-1", "source-1"), players)

    assert found == {"slim-1": "p-slim", "sendspin-1": "p-ss"}
    assert cast(Client, players).players.asked == 3


async def test_fails_on_a_role_that_never_shows_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """A planned role without a player fails the test by its name, even with two others there."""
    monkeypatch.setattr(scenarios.conftest, "PLAYERS_TIMEOUT_S", 0.0)
    players = client((0, Player("lab-slim-1", "p-slim")), (0, Player("lab-airplay-1", "p-ap")))

    with pytest.raises(pytest.fail.Exception, match="player not available after 0 s: sendspin-1"):
        await listed.wait_listed(run("slim-1", "sendspin-1", "airplay-1"), players)
