"""Home theater sets: their state from TXT records, the toggle and how ensure gets there."""

import json
import os
import stat
from dataclasses import replace
from pathlib import Path
from typing import Any

import pyatv
import pytest

from labctl import hometheater
from labctl.config import REPO_ROOT, LabConfig, load_config
from labctl.hometheater import HomeTheater, Keys, Launch, State

TV, HP1, HP2 = "02:00:00:00:00:01", "02:00:00:00:00:02", "02:00:00:00:00:03"
PAIR = "2FCEDC2C-4D66-5B82-95BF-0ED741A6C6CE"
GROUP = "846EE2CC-A10C-587B-949D-0537167D3CD9"
# as the bench's Apple TV and HomePod pair announced them
UNCOUPLED = {
    TV: {"deviceid": TV, "gid": "6340CF75-C8CE-4DB9-B417-FC10563C9A57"},
    HP1: {"deviceid": HP1, "gpn": "HomePods", "tsid": PAIR, "gid": f"{PAIR}+0"},
    HP2: {"deviceid": HP2, "gpn": "HomePods", "tsid": PAIR, "gid": f"{PAIR}+0+D37B86F3"},
}
COUPLED = {
    TV: {
        "deviceid": TV,
        "gpn": "Home Cinema",
        "gid": GROUP,
        "psgid": GROUP,
        "psgtp": "1",
        "pgmid": "0",
    },
    HP1: {"deviceid": HP1, "tsid": PAIR, "gid": GROUP, "psgid": GROUP, "psgtp": "1", "pgmid": "2"},
    HP2: {"deviceid": HP2, "tsid": PAIR, "gid": GROUP, "psgid": GROUP, "psgtp": "1", "pgmid": "1"},
}
# TV Speakers picked by hand on a coupled set
MIXED = {
    TV: {"deviceid": TV, "gid": GROUP},
    HP1: {"deviceid": HP1, "tsid": PAIR, "gid": GROUP},
    HP2: {"deviceid": HP2, "tsid": PAIR, "gid": GROUP},
}
HOME = HomeTheater("hometheater-1", TV, (HP1, HP2), Path("/remote.json"), "")


@pytest.fixture
def config() -> LabConfig:
    """Return the example config, whose registry has a home theater set."""
    return load_config(REPO_ROOT / "config" / "lab.example.toml")


@pytest.mark.parametrize(
    ("records", "expected"),
    [
        (COUPLED, State.COUPLED),
        (UNCOUPLED, State.UNCOUPLED),
        (MIXED, State.UNKNOWN),
        ({}, State.UNKNOWN),
        # a HomePod whose socket is off
        ({TV: UNCOUPLED[TV], HP2: UNCOUPLED[HP2]}, State.UNCOUPLED),
        ({TV: COUPLED[TV], HP2: COUPLED[HP2]}, State.UNKNOWN),
        # a TV whose socket is off
        ({HP1: UNCOUPLED[HP1], HP2: UNCOUPLED[HP2]}, State.UNCOUPLED),
        ({HP1: COUPLED[HP1], HP2: COUPLED[HP2]}, State.UNKNOWN),
        ({**COUPLED, HP2: UNCOUPLED[HP2]}, State.UNKNOWN),
        ({**UNCOUPLED, HP1: {**UNCOUPLED[HP1], "tsid": ""}}, State.UNKNOWN),
    ],
)
def test_state(records: dict[str, dict[str, str]], expected: State) -> None:
    """Coupled needs every record in one group; uncoupled judges the records found, one at least."""
    assert hometheater.state(records, TV, (HP1, HP2)) is expected


def test_of(config: LabConfig) -> None:
    """A set has its TV's and speakers' device ids, the TV's remote pairing and capture."""
    assert hometheater.of(config, "hometheater-1") == HomeTheater(
        "hometheater-1",
        TV,
        (HP1, HP2),
        Path("/srv/lab/secrets/appletv-1-remote.json"),
        "hw:CARD=Capture,DEV=0",
    )


class FakeSet:
    """A set whose records follow its toggles: coupled from uncoupled, else uncoupled."""

    def __init__(self, records: dict[str, dict[str, str]], toggles_work: bool = True) -> None:
        """Start with `records`; with `toggles_work` false a toggle changes nothing."""
        self.records = records
        self.toggles = 0
        self._toggles_work = toggles_work

    async def scan(self, home: HomeTheater) -> dict[str, dict[str, str]]:
        """Return the current records."""
        return self.records

    async def toggle(self, home: HomeTheater) -> None:
        """Select the set's row."""
        self.toggles += 1
        if self._toggles_work:
            self.records = COUPLED if self.records is UNCOUPLED else UNCOUPLED


@pytest.fixture
def fake_set(monkeypatch: pytest.MonkeyPatch) -> FakeSet:
    """Return a fake set that `hometheater` scans and toggles, uncoupled at first."""
    fake = FakeSet(UNCOUPLED)
    monkeypatch.setattr(hometheater, "_records", fake.scan)
    monkeypatch.setattr(hometheater, "_toggle", fake.toggle)
    monkeypatch.setattr(hometheater, "VERIFY_TIMEOUT_S", 0)
    return fake


@pytest.mark.parametrize(
    ("start", "coupled", "toggles"),
    [
        (UNCOUPLED, False, 0),
        (COUPLED, True, 0),
        (UNCOUPLED, True, 1),
        (COUPLED, False, 1),
        (MIXED, False, 1),
        (MIXED, True, 2),
    ],
)
async def test_ensure(
    config: LabConfig,
    fake_set: FakeSet,
    start: dict[str, dict[str, str]],
    coupled: bool,
    toggles: int,
) -> None:
    """Ensure toggles only as often as it takes to get from the state it reads to the wanted one."""
    fake_set.records = start
    assert await hometheater.ensure(config, "hometheater-1", coupled) == toggles
    assert fake_set.toggles == toggles
    assert hometheater.state(fake_set.records, TV, (HP1, HP2)) is State(
        "coupled" if coupled else "uncoupled"
    )


async def test_ensure_gives_up(config: LabConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A set that does not follow its toggles fails after two, naming the TXT keys it saw."""
    stuck = FakeSet(UNCOUPLED, toggles_work=False)
    monkeypatch.setattr(hometheater, "_records", stuck.scan)
    monkeypatch.setattr(hometheater, "_toggle", stuck.toggle)
    monkeypatch.setattr(hometheater, "VERIFY_TIMEOUT_S", 0)
    with pytest.raises(RuntimeError) as failed:
        await hometheater.ensure(config, "hometheater-1", coupled=True)
    assert stuck.toggles == 2
    assert str(failed.value) == (
        f"hometheater-1 is not coupled after 2 toggles, TXT records seen: {TV} gid=6340CF75-"
        f"C8CE-4DB9-B417-FC10563C9A57; {HP1} gpn=HomePods tsid={PAIR} gid={PAIR}+0; {HP2}"
        f" gpn=HomePods tsid={PAIR} gid={PAIR}+0+D37B86F3"
    )


class FakeRemote:
    """What the TV's remote does, as a log of the calls."""

    def __init__(self, calls: list[str]) -> None:
        """Log into `calls`."""
        self.calls = calls

    def __getattr__(self, key: str) -> Any:
        """Return a remote key that logs its press."""

        async def press() -> None:
            self.calls.append(key)

        return press


class FakeAppleTV:
    """An Apple TV that logs power, app and key calls."""

    def __init__(self) -> None:
        """Start with an empty log."""
        self.calls: list[str] = []
        self.remote_control = FakeRemote(self.calls)
        self.power = self
        self.apps = self

    async def turn_on(self) -> None:
        """Wake up."""
        self.calls.append("turn_on")

    async def launch_app(self, app: str) -> None:
        """Open an app."""
        self.calls.append(f"launch {app}")

    def close(self) -> None:
        """Disconnect."""
        self.calls.append("close")


class FakeConfig:
    """A scanned TV configuration that keeps the credentials it gets."""

    def __init__(self) -> None:
        """Start without credentials."""
        self.credentials: dict[str, str] = {}

    def set_credentials(self, protocol: Any, credentials: str) -> bool:
        """Keep the credentials by protocol name."""
        self.credentials[protocol.name] = credentials
        return True


@pytest.fixture
def fake_tv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[FakeAppleTV, HomeTheater]:
    """Return a fake TV that `_toggle` finds and drives, and a set with a remote pairing for it."""
    tv, conf = FakeAppleTV(), FakeConfig()
    scans: list[str] = []

    async def scan(loop: Any, identifier: str, timeout: int) -> list[FakeConfig]:
        scans.append(identifier)
        return [conf] if identifier == TV else []

    async def connect(config: FakeConfig, loop: Any) -> FakeAppleTV:
        assert config.credentials == {"Companion": "c", "AirPlay": "a"}
        return tv

    monkeypatch.setattr(pyatv, "scan", scan)
    monkeypatch.setattr(pyatv, "connect", connect)
    monkeypatch.setattr(hometheater, "WAKE_S", 0)
    monkeypatch.setattr(hometheater, "CAPTURE_LEAD_S", 0.5)
    monkeypatch.setattr(
        hometheater,
        "TOGGLE",
        (Keys((("left", 2), ("select", 1)), gap_s=0), Launch("app", wait_s=0)),
    )
    remote = tmp_path / "remote.json"
    remote.write_text(json.dumps({"companion": "c", "airplay": "a", "identifier": TV}))
    return tv, replace(HOME, remote=remote)


async def test_toggle(fake_tv: tuple[FakeAppleTV, HomeTheater]) -> None:
    """A toggle wakes the TV, plays its steps in order and disconnects."""
    tv, home = fake_tv
    await hometheater._toggle(home)
    assert tv.calls == ["turn_on", "left", "left", "select", "launch app", "close"]


async def test_toggle_records_the_capture(
    fake_tv: tuple[FakeAppleTV, HomeTheater], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The capture device records from before the TV wakes until the keys are done."""
    tv, home = fake_tv
    log = tmp_path / "arecord.log"
    _fake_arecord(monkeypatch, tmp_path, f'echo "$@" > {log}; exec sleep 30')
    await hometheater._toggle(replace(home, capture="hw:CARD=Capture,DEV=0"))
    assert log.read_text().split() == [
        *("-q", "-D", "hw:CARD=Capture,DEV=0", "-f", "S16_LE", "-c", "2", "-r", "48000"),
        *("-t", "raw"),
    ]
    assert tv.calls[-1] == "close"


async def test_toggle_fails_without_the_capture(
    fake_tv: tuple[FakeAppleTV, HomeTheater], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A capture device that does not record fails the toggle before the TV wakes."""
    tv, home = fake_tv
    _fake_arecord(
        monkeypatch, tmp_path, 'echo "audio open error: Device or resource busy" >&2; exit 1'
    )
    with pytest.raises(RuntimeError, match="recording hw:X failed: audio open error: Device or"):
        await hometheater._toggle(replace(home, capture="hw:X"))
    assert tv.calls == []


async def test_toggle_failures(
    fake_tv: tuple[FakeAppleTV, HomeTheater], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A TV that does not answer, a remote file without credentials or a failing key fail it."""
    tv, home = fake_tv
    with pytest.raises(RuntimeError, match="TV 02:00:00:00:00:09 of hometheater-1 does not answer"):
        await hometheater._toggle(replace(home, tv="02:00:00:00:00:09"))
    home.remote.write_text(json.dumps({"companion": "c"}))
    with pytest.raises(RuntimeError, match="needs the keys companion, airplay"):
        await hometheater._toggle(home)
    home.remote.write_text(json.dumps({"companion": "c", "airplay": "a"}))

    async def refused() -> None:
        raise ConnectionError("refused")

    monkeypatch.setattr(tv, "turn_on", refused)
    with pytest.raises(RuntimeError, match=f"driving TV {TV} of hometheater-1 failed: Connection"):
        await hometheater._toggle(home)
    assert tv.calls == ["close"]


def _fake_arecord(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: str) -> None:
    """Put an `arecord` that runs the shell `body` first on PATH."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    arecord = bin_dir / "arecord"
    arecord.write_text(f"#!/bin/sh\n{body}\n")
    arecord.chmod(arecord.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
