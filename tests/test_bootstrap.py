"""Player preparation of bootstrap against a fake server: role volume and the held device volume."""

from collections.abc import Iterator, Mapping
from itertools import repeat
from typing import Any, cast

import pytest

from labctl import bootstrap
from labctl.devices import DEVICE_VOLUME

ROLE_ID = "slim1"
DEVICE_ID = "pl5c611c209561"
ROLE: dict[str, Any] = {"player_id": ROLE_ID, "supported_features": ["volume_set"]}
DEVICE: dict[str, Any] = {"player_id": DEVICE_ID, "supported_features": ["volume_set"]}


class FakeServer:
    """The server's player volumes: a set lands at once, and a device can report its own level."""

    def __init__(self, reports: Mapping[str, Iterator[int | None]]) -> None:
        """Take, by player id, the level the device reports at each next read (None: no report)."""
        self.levels: dict[str, int] = {}
        self.sets: list[tuple[str, int]] = []
        self._reports = reports

    async def send_command(self, command: str, **kwargs: Any) -> Any:
        """Store a volume set; a player read first takes the device's next report, if any."""
        player_id: str = kwargs["player_id"]
        if command == "players/cmd/volume_set":
            self.levels[player_id] = kwargs["volume_level"]
            self.sets.append((player_id, kwargs["volume_level"]))
            return None
        assert command == "players/get", command
        if (report := next(self._reports[player_id], None)) is not None:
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
    """The device's own level the server takes after the set is set back; a role is set once."""
    server = FakeServer({DEVICE_ID: iter(reports)})
    players = {"slim-1": ROLE, "homepod-1": DEVICE}
    await bootstrap._prepare_players(cast(Any, server), players, ("slim-1",))
    assert server.sets == [
        (ROLE_ID, bootstrap.PLAYER_VOLUME),
        (DEVICE_ID, DEVICE_VOLUME),
        (DEVICE_ID, DEVICE_VOLUME),
    ]
    assert server.levels[DEVICE_ID] == DEVICE_VOLUME


async def test_device_that_keeps_its_own_level_fails() -> None:
    """A device whose own level keeps coming back fails bootstrap, naming it and the level."""
    server = FakeServer({DEVICE_ID: repeat(10)})
    with pytest.raises(RuntimeError, match="homepod-1 did not hold volume 2 .* last reported 10"):
        await bootstrap._prepare_players(cast(Any, server), {"homepod-1": DEVICE}, ())
