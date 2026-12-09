"""Player preparation of bootstrap against a fake server: role volume and the held device volume."""

import asyncio
from collections.abc import Iterator, Mapping
from itertools import repeat
from typing import Any, cast

import pytest

from labctl import bootstrap
from labctl.devices import DEVICE_VOLUME

ROLE_ID = "slim1"
HOMEPOD_ID = "pl5c611c209561"
WIIM_ID = "pl31b4baef487d"
ROLE: dict[str, Any] = {"player_id": ROLE_ID, "supported_features": ["volume_set"]}
HOMEPOD: dict[str, Any] = {"player_id": HOMEPOD_ID, "supported_features": ["volume_set"]}
WIIM: dict[str, Any] = {"player_id": WIIM_ID, "supported_features": ["volume_set"]}


class FakeServer:
    """The server as bootstrap's client sees it: one command at a time, volume sets land at once."""

    def __init__(self, reports: Mapping[str, Iterator[int | None]]) -> None:
        """Take, by player id, the level the device reports at each next read (None: no report)."""
        self.levels: dict[str, int] = {}
        self.sets: list[tuple[str, int]] = []
        self._reports = reports
        self._busy = False

    async def send_command(self, command: str, **kwargs: Any) -> Any:
        """Store a volume set; a player read first takes the device's next report, if any."""
        # a client that is not listening reads its own reply, so a second command fails
        assert not self._busy, f"{command} sent while another command was in flight"
        self._busy = True
        await asyncio.sleep(0)
        self._busy = False
        player_id: str = kwargs["player_id"]
        if command == "players/cmd/volume_set":
            self.levels[player_id] = kwargs["volume_level"]
            self.sets.append((player_id, kwargs["volume_level"]))
            return None
        assert command == "players/get", command
        if (report := next(self._reports.get(player_id, iter(())), None)) is not None:
            self.levels[player_id] = report
        return {"player_id": player_id, "volume_level": self.levels[player_id]}


@pytest.fixture(autouse=True)
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """Poll often and settle quickly, so a hold takes a fraction of a second."""
    monkeypatch.setattr(bootstrap, "POLL_S", 0.001)
    monkeypatch.setattr(bootstrap, "VOLUME_SETTLE_S", 0.1)
    monkeypatch.setattr(bootstrap, "VOLUME_TIMEOUT_S", 0.5)


@pytest.mark.parametrize(
    "reports",
    [[48], [None, None, None, None, 48]],
    ids=["at_first_read", "while_settling"],
)
async def test_device_own_level_is_set_back(reports: list[int | None]) -> None:
    """A device's own level the server takes after the set is set back; a role is set once."""
    server = FakeServer({HOMEPOD_ID: iter(reports)})
    players = {"slim-1": ROLE, "homepod-1": HOMEPOD, "wiim-1": WIIM}
    await bootstrap._prepare_players(cast(Any, server), players, ("slim-1",))
    assert server.sets == [
        (ROLE_ID, bootstrap.PLAYER_VOLUME),
        (HOMEPOD_ID, DEVICE_VOLUME),
        (WIIM_ID, DEVICE_VOLUME),
        (HOMEPOD_ID, DEVICE_VOLUME),
    ]
    assert server.levels == {
        ROLE_ID: bootstrap.PLAYER_VOLUME,
        HOMEPOD_ID: DEVICE_VOLUME,
        WIIM_ID: DEVICE_VOLUME,
    }


async def test_device_that_keeps_its_own_level_fails() -> None:
    """A device whose own level keeps coming back fails bootstrap, naming each device's level."""
    server = FakeServer({HOMEPOD_ID: repeat(10)})
    players = {"homepod-1": HOMEPOD, "wiim-1": WIIM}
    with pytest.raises(
        RuntimeError, match="volume 2 did not hold .*: homepod-1 at 10, wiim-1 at 2$"
    ):
        await bootstrap._prepare_players(cast(Any, server), players, ())


async def test_no_devices_no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """A run without devices sets its roles and does not wait for a volume to settle."""
    monkeypatch.setattr(bootstrap, "VOLUME_SETTLE_S", 60.0)
    server = FakeServer({})
    async with asyncio.timeout(1):
        await bootstrap._prepare_players(cast(Any, server), {"slim-1": ROLE}, ("slim-1",))
    assert server.sets == [(ROLE_ID, bootstrap.PLAYER_VOLUME)]
