"""Bootstrap against a fake server: source approval, role volume and the held device volume."""

import asyncio
from collections.abc import Iterator, Mapping
from itertools import repeat
from typing import Any, cast

import pytest

from labctl import bootstrap
from labctl.devices import DEVICE_VOLUME, Device
from labctl.media_server import Jellyfin, Plex

ROLE_ID = "slim1"
HOMEPOD_ID = "pl5c611c209561"
WIIM_ID = "pl31b4baef487d"
ROLE: dict[str, Any] = {"player_id": ROLE_ID, "supported_features": ["volume_set"]}
HOMEPOD: dict[str, Any] = {"player_id": HOMEPOD_ID, "supported_features": ["volume_set"]}
WIIM: dict[str, Any] = {"player_id": WIIM_ID, "supported_features": ["volume_set"]}
SOURCE_ID = "src1"
SLIM: dict[str, Any] = {"player_id": ROLE_ID, "name": "lab-slim-1", "needs_setup": False}
SOURCE: dict[str, Any] = {"player_id": SOURCE_ID, "name": "lab-source-1", "needs_setup": True}
APPROVE = {"type": "form", "flow_id": "f1", "step_id": "approve_device_source", "errors": {}}
AUTOSTART = {"type": "form", "flow_id": "f1", "step_id": "source_autostart", "errors": {}}
FINISH = {"type": "finish", "flow_id": "f1", "step_id": "finish_silent", "errors": {}}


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


class FlowServer:
    """A server that lists `lab-source-1` from its `listed_at`-th player read and runs its setup."""

    def __init__(self, steps: list[dict[str, Any]], listed_at: int = 1) -> None:
        """Take the steps the flow answers with: to the setup first, then to each submit."""
        self.commands: list[tuple[str, dict[str, Any]]] = []
        self._steps = iter(steps)
        self._listed_at = listed_at
        self._reads = 0

    async def send_command(self, command: str, **kwargs: Any) -> Any:
        """Record the command and answer it."""
        self.commands.append((command, kwargs))
        if command == "players/all":
            self._reads += 1
            return [SLIM, SOURCE] if self._reads >= self._listed_at else [SLIM]
        if command == "config/flows/abort":
            return None
        return next(self._steps)


class PlayersServer:
    """A server that lists a device's player and links one more protocol into it per read."""

    def __init__(self, protocols: list[str]) -> None:
        """Take the device's protocols in the order the server links them."""
        self.saved: list[tuple[str, dict[str, Any]]] = []
        self._protocols = protocols
        self._reads = 0

    async def send_command(self, command: str, **kwargs: Any) -> Any:
        """Answer a player read, record a config save."""
        if command == "config/players/save":
            self.saved.append((kwargs["player_id"], kwargs["values"]))
            return None
        assert command == "players/all", command
        self._reads += 1
        linked = self._protocols[: self._reads]
        outputs = [
            {
                "output_protocol_id": f"{d}1",
                "protocol_domain": d,
                "is_native": False,
                "available": True,
            }
            for d in linked
        ]
        return [FRAME_PLAYER | {"output_protocols": outputs}]


FRAME = Device(("airplay", "chromecast"), "Frame")
FRAME_PLAYER: dict[str, Any] = {
    "player_id": "pl1",
    "name": "Frame",
    "provider": "airplay--x1",
    "available": True,
}


@pytest.fixture(autouse=True)
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """Poll often, settle quickly and give up soon, so a test takes a fraction of a second."""
    monkeypatch.setattr(bootstrap, "POLL_S", 0.001)
    monkeypatch.setattr(bootstrap, "VOLUME_SETTLE_S", 0.1)
    monkeypatch.setattr(bootstrap, "VOLUME_TIMEOUT_S", 0.5)
    monkeypatch.setattr(bootstrap, "PLAYERS_TIMEOUT_S", 0.5)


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


async def test_source_approved_with_its_input() -> None:
    """Once the server lists the source, its setup allows the input and starts it nowhere."""
    server = FlowServer([APPROVE, AUTOSTART, FINISH], listed_at=2)
    await bootstrap._approve_sources(cast(Any, server), ("slim-1", "source-1"))
    assert server.commands == [
        ("players/all", {}),
        ("players/all", {}),
        ("config/players/setup", {"player_id": SOURCE_ID}),
        (
            "config/flows/submit",
            {"flow_id": "f1", "values": {"connect_method": "unpaired_with_input"}},
        ),
        ("config/flows/submit", {"flow_id": "f1", "values": {"source_autostart_target": "off"}}),
    ]


async def test_no_source_no_reads() -> None:
    """A run without a source role reads no players for it."""
    server = FlowServer([])
    await bootstrap._approve_sources(cast(Any, server), ("slim-1",))
    assert server.commands == []


@pytest.mark.parametrize(
    ("steps", "aborted"),
    [
        ([{**APPROVE, "step_id": "pair_pin"}], True),
        ([APPROVE, {**APPROVE, "errors": {"connect_method": "invalid_value"}}], True),
        ([APPROVE, {**FINISH, "type": "abort"}], False),
    ],
    ids=["unknown_step", "rejected_values", "flow_aborted"],
)
async def test_source_setup_fails(steps: list[dict[str, Any]], aborted: bool) -> None:
    """A step without an answer or with rejected values aborts the flow; any other end fails."""
    server = FlowServer(steps)
    with pytest.raises(RuntimeError, match="unexpected step" if aborted else "did not finish"):
        await bootstrap._approve_sources(cast(Any, server), ("source-1",))
    assert (server.commands[-1] == ("config/flows/abort", {"flow_id": "f1"})) is aborted


async def test_source_never_listed() -> None:
    """A source the server does not list in time fails bootstrap, naming it."""
    server = FlowServer([], listed_at=10**9)
    with pytest.raises(RuntimeError, match=r"sources not listed after .*: \['lab-source-1'\]$"):
        await bootstrap._approve_sources(cast(Any, server), ("slim-1", "source-1"))


async def test_device_waits_for_every_protocol() -> None:
    """A device counts once the server has linked all its providers into its player."""
    server = PlayersServer(["airplay", "chromecast"])
    players = await bootstrap._wait_players(cast(Any, server), (), {"frame-1": FRAME})
    assert [o["protocol_domain"] for o in players["frame-1"]["output_protocols"]] == [
        "airplay",
        "chromecast",
    ]


async def test_device_missing_a_protocol() -> None:
    """A device whose player never links a provider fails bootstrap, naming the provider."""
    server = PlayersServer(["airplay"])
    with pytest.raises(RuntimeError, match=r"\['frame-1 without chromecast'\]$"):
        await bootstrap._wait_players(cast(Any, server), (), {"frame-1": FRAME})


class NativeServer:
    """A server that lists a WiiM's native output as available from a given player read on."""

    def __init__(self, available_at: int) -> None:
        """Take the player read at which the native output becomes available."""
        self._available_at = available_at
        self._reads = 0

    async def send_command(self, command: str, **kwargs: Any) -> Any:
        """Answer a player read."""
        assert command == "players/all", command
        self._reads += 1
        output = {
            "output_protocol_id": "native",
            "protocol_domain": "wiim",
            "is_native": True,
            "available": self._reads >= self._available_at,
        }
        return [
            {
                "player_id": WIIM_ID,
                "name": "WiiM",
                "provider": "wiim--x1",
                "available": True,
                "output_protocols": [output],
            }
        ]


async def test_device_waits_for_the_output_to_pin() -> None:
    """In a run over one protocol a device counts once its output of it is available."""
    server = NativeServer(available_at=3)
    devices = {"wiim-1": Device(("wiim",), "WiiM")}
    players = await bootstrap._wait_players(cast(Any, server), (), devices, "wiim")
    assert players["wiim-1"]["output_protocols"][0]["available"]


async def test_device_output_to_pin_never_available() -> None:
    """A device whose output to pin stays unavailable fails bootstrap, naming the protocol."""
    server = NativeServer(available_at=10**9)
    devices = {"wiim-1": Device(("wiim",), "WiiM")}
    with pytest.raises(RuntimeError, match=r"\['wiim-1 without wiim'\]$"):
        await bootstrap._wait_players(cast(Any, server), (), devices, "wiim")


async def test_pin_outputs() -> None:
    """Each device player is pinned to its output of the protocol; one without it is left alone."""
    server = PlayersServer([])

    def player(player_id: str, output_id: str) -> dict[str, Any]:
        native = output_id == "native"
        output = {
            "output_protocol_id": output_id,
            "protocol_domain": "chromecast",
            "is_native": native,
        }
        return {"player_id": player_id, "output_protocols": [output]}

    control = {"player_id": "pl3", "output_protocols": []}
    players = [player("pl1", "cc1"), player("pl2", "native"), control]
    await bootstrap._pin_outputs(cast(Any, server), players, "chromecast")
    assert server.saved == [
        ("pl1", {"preferred_output_protocol": "cc1"}),
        ("pl2", {"preferred_output_protocol": "native"}),
    ]


class DevicesServer(PlayersServer):
    """A server with the Frame's protocols linked, its providers set up as asked."""

    def __init__(self) -> None:
        """Start without providers; the Frame reports its own level until set."""
        super().__init__(["airplay", "chromecast"])
        self.providers: list[str] = []
        # the device's own level, in whole percent as a Chromecast rounds it
        self.levels: dict[str, int] = {"pl1": 80}

    def _max_volume(self) -> int:
        """Return the Frame's volume cap; the server scales its volume onto 0 to the cap."""
        caps = [values["max_volume"] for player_id, values in self.saved if player_id == "pl1"]
        return caps[-1] if caps else 100

    async def send_command(self, command: str, **kwargs: Any) -> Any:
        """Set up providers, take volume sets and answer player reads with the level."""
        if command == "config/providers":
            return [{"domain": d, "instance_id": d} for d in self.providers]
        if command == "config/providers/setup":
            self.providers.append(kwargs["provider_domain"])
            return {"type": "finish", "result": {"instance_id": kwargs["provider_domain"]}}
        if command == "players/cmd/volume_set":
            level = kwargs["volume_level"] * self._max_volume() / 100
            self.levels[kwargs["player_id"]] = round(level)
            return None
        if command == "players/get":
            level = self.levels["pl1"] * 100 / self._max_volume()
            return {"player_id": kwargs["player_id"], "volume_level": level}
        if command == "config/players/get":
            cap = {"value": self._max_volume(), "default_value": 100}
            return {"player_id": kwargs["player_id"], "values": {"max_volume": cap}}
        players = await super().send_command(command, **kwargs)
        if command == "players/all":
            self._reads = len(self._protocols)
            for player in players:
                player["supported_features"] = ["volume_set"]
        return players


async def test_add_devices() -> None:
    """Devices get their providers, DEVICE_VOLUME and then a volume cap; their players come back.

    The device's level holds before the cap, as under it the server scales the level.
    """
    server = DevicesServer()
    players = await bootstrap.add_devices(cast(Any, server), {"frame-1": FRAME}, 30)
    assert players["frame-1"]["player_id"] == "pl1"
    assert sorted(server.providers) == ["airplay", "chromecast"]
    assert server.saved == [("pl1", {"max_volume": 30})]
    assert server.levels["pl1"] == DEVICE_VOLUME


async def test_add_devices_with_a_cap_already() -> None:
    """A cap the data dir came with goes before the level is held, then the asked cap applies."""
    server = DevicesServer()
    server.saved.append(("pl1", {"max_volume": 30}))
    await bootstrap.add_devices(cast(Any, server), {"frame-1": FRAME}, 50)
    assert server.saved[1:] == [("pl1", {"max_volume": 100}), ("pl1", {"max_volume": 50})]
    assert server.levels["pl1"] == DEVICE_VOLUME


async def test_disable_other_players() -> None:
    """Every player besides the devices is disabled, but sync groups."""

    def player(player_id: str, name: str, provider: str) -> dict[str, Any]:
        return {"player_id": player_id, "name": name, "provider": provider, "output_protocols": []}

    edifier = Device(("dlna",), "Edifier")
    edifier_player = player("dl1", "Edifier", "dlna--w1")
    listed = [
        FRAME_PLAYER | {"output_protocols": []},
        edifier_player,
        # the Frame's own Cast protocol, published as a player of its own
        player("cc1", "Frame", "chromecast--y1"),
        # a speaker another session may hold
        player("ap2", "Kitchen", "airplay--x1"),
        # named as the Frame, but over a provider the Frame does not have
        player("dl2", "Frame", "dlna--w1"),
        # a provider the devices do not have, as one a set's install brought along
        player("so1", "Living room", "sonos--z1"),
        # a sync group is no bench hardware
        player("sg1", "Everywhere", "sync_group--s1"),
    ]
    saved: list[tuple[str, dict[str, Any]]] = []

    class Server:
        async def send_command(self, command: str, **kwargs: Any) -> Any:
            if command == "players/all":
                return listed
            assert command == "config/players/save", command
            saved.append((kwargs["player_id"], kwargs["values"]))
            return None

    disabled = await bootstrap.disable_other_players(
        cast(Any, Server()),
        {"frame-1": FRAME, "edifier-1": edifier},
        {"frame-1": FRAME_PLAYER, "edifier-1": edifier_player},
    )
    assert disabled == ["Frame", "Kitchen", "Living room"]
    assert saved == [
        ("ap2", {"enabled": False}),
        ("dl2", {"enabled": False}),
        ("so1", {"enabled": False}),
    ]


[MEDIA_VALUES] = Jellyfin("http://127.0.0.1:1", "secret-password").setups()
AUTH_METHOD = {"type": "form", "flow_id": "f1", "step_id": "auth_method", "errors": {}}
USER = {"type": "form", "flow_id": "f1", "step_id": "user", "errors": {}}


async def test_media_server_added_through_its_flow() -> None:
    """The provider's own setup flow gets the server's address and login."""
    server = FlowServer([AUTH_METHOD, USER, {**FINISH, "result": {"instance_id": "jellyfin--1"}}])
    media = Jellyfin("http://127.0.0.1:1", "secret-password")
    assert await bootstrap._add_media_server(cast(Any, server), media) == ["jellyfin--1"]
    assert server.commands == [
        ("config/providers/setup", {"provider_domain": "jellyfin"}),
        ("config/flows/submit", {"flow_id": "f1", "values": MEDIA_VALUES["auth_method"]}),
        ("config/flows/submit", {"flow_id": "f1", "values": MEDIA_VALUES["user"]}),
    ]


async def test_media_server_with_two_libraries() -> None:
    """Plex gets a provider instance per library; the flow's progress steps are waited out."""

    def step(name: str, kind: str = "form") -> dict[str, Any]:
        return {"type": kind, "flow_id": "f1", "step_id": name, "errors": {}}

    flow = [
        step("discovering", "progress"),
        step("server"),
        step("auth_method"),
        step("loading_libraries", "progress"),
        step("loading_libraries", "progress"),
        step("library"),
    ]
    ends = [{**FINISH, "result": {"instance_id": f"plex--{n}"}} for n in (1, 2)]
    server = FlowServer([*flow, ends[0], *flow, ends[1]])
    media = Plex("http://127.0.0.1:1")
    assert await bootstrap._add_media_server(cast(Any, server), media) == ["plex--1", "plex--2"]
    submitted = [kwargs["values"] for name, kwargs in server.commands if name.endswith("submit")]
    assert submitted[0]["local_server_ip"] == "plex"
    assert submitted[1] == {"auth_method": "local"}
    assert [submitted[2], submitted[5]] == [
        {"library_id": "plex / Music", "library_type": "music"},
        {"library_id": "plex / Audiobooks", "library_type": "audiobooks"},
    ]
    assert [name for name, _ in server.commands].count("config/flows/get") == 6


async def test_refused_login_does_not_name_the_password() -> None:
    """A login the provider refuses fails with its error, without the values the step repeats."""
    entries = [{"key": "password", "value": "secret-password"}]
    refused = {**USER, "errors": {"base": "login_failed"}, "entries": entries}
    server = FlowServer([AUTH_METHOD, USER, refused])
    media = Jellyfin("http://127.0.0.1:1", "secret-password")
    with pytest.raises(RuntimeError, match="login_failed") as failure:
        await bootstrap._add_media_server(cast(Any, server), media)
    assert "secret-password" not in str(failure.value)
    assert server.commands[-1] == ("config/flows/abort", {"flow_id": "f1"})
