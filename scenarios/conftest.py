"""Fixtures for scenarios running in the tests container against one lab run."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import os
import time
from collections.abc import AsyncIterator, Callable, Generator, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from music_assistant_client import MusicAssistantClient

from labctl.analyze import Capture, Manifest
from labctl.areas import SOURCE_ROLE, account_set_area
from labctl.broker_client import BrokerClient
from labctl.devices import Device, from_env, matches
from labctl.protocols import linked_domains, output_option
from scenarios.checks import known_red
from scenarios.checks.context import CaptureLoader, CheckContext
from scenarios.checks.known_red import KnownRed

if TYPE_CHECKING:
    from music_assistant_models.enums import EventType
    from music_assistant_models.event import MassEvent
    from music_assistant_models.player import Player

CONNECT_TIMEOUT_S = 30.0
PLAYERS_TIMEOUT_S = 60.0
FAILURE_EVENTS = 20
# fields of a player or queue update that show what it changed to
EVENT_FIELDS = ("state", "playback_state", "current_index", "elapsed_time", "volume_level")
EVENT_DATA_CHARS = 80
# the browser tests import Playwright, which only the tests image of a run with the frontend area
# has; in the players image pytest leaves their directory out instead of failing to collect it
collect_ignore = [] if importlib.util.find_spec("playwright") else ["frontend"]


@dataclass(frozen=True)
class LabRun:
    """The run this test session belongs to, as set up by the run lifecycle."""

    run_id: str
    ma_url: str
    token: str
    roles: tuple[str, ...]
    captures_dir: Path
    tones_manifest: Path
    # leased real devices by registry id
    devices: dict[str, Device]
    # registry entries of the members of the run's home theater sets, by id
    members: dict[str, Device] = field(default_factory=dict)
    # provider domain the run pinned the devices' output to
    protocol: str | None = None
    # labd's socket and the lease an on-demand run power-cycles its devices under
    broker_socket: Path | None = None
    broker_lease: str | None = None
    # the captures of what the run records of the bench: a device's `capture` under its id, a
    # microphone or line input under its lease name with `-` for `:`
    recordings: tuple[str, ...] = ()
    # provider domain of the run's media server
    media_server: str | None = None

    def heard_on(self, device: str) -> str | None:
        """Return the recording that hears a leased device: its own capture, else its `input`'s.

        None when the run records neither.
        """
        if device in self.recordings:
            return device
        heard = self.devices[device].input.replace(":", "-")
        return heard if heard in self.recordings else None

    def member_captures(self, device: str) -> tuple[str, ...]:
        """Return the recorded captures of a home theater set's members, such as its TV's HDMI.

        A set plays on its speakers, so those stay silent while it plays; none for a device.
        """
        return tuple(m for m in self.devices[device].members if m in self.recordings)

    def plays_over_protocol(self, player: Player) -> bool:
        """Return whether a player has audio over the run's protocol; true in an unpinned run."""
        return self.protocol is None or output_option(player.to_dict(), self.protocol) is not None

    async def power_cycle(self, device: str, sockets: tuple[str, ...]) -> float:
        """Switch `sockets` of a leased device off and on again; return the seconds it then boots.

        Only an on-demand run reaches labd.
        """
        assert self.broker_socket and self.broker_lease, "only an on-demand run reaches labd"
        # it holds no lease of its own, so it heartbeats and polls nothing
        labd = BrokerClient(self.broker_socket, heartbeat_s=0)
        return await labd.power_cycle(self.broker_lease, device, sockets)


@dataclass(frozen=True)
class RecordedEvent:
    """A server event with the wall-clock time it arrived."""

    time: float
    event: MassEvent


class EventRecorder:
    """Stores every server event of a test and lets the test wait for one."""

    def __init__(self) -> None:
        """Start with an empty history."""
        self.events: list[RecordedEvent] = []
        self._changed = asyncio.Event()

    def record(self, event: MassEvent) -> None:
        """Client subscription callback."""
        self.events.append(RecordedEvent(time.time(), event))
        self._changed.set()

    def tail(self, count: int) -> list[RecordedEvent]:
        """Return the last `count` recorded events, oldest first."""
        return self.events[-count:]

    async def wait_for(
        self,
        event_type: EventType,
        predicate: Callable[[MassEvent], bool] | None = None,
        timeout: float = 10.0,
        since: float | None = None,
    ) -> MassEvent:
        """Return the first matching event recorded at or after `since` (default: now).

        Pass a `time.time()` taken before the triggering command as `since`: events that
        arrive before the command returns are otherwise missed. Raises AssertionError when no
        matching event arrives within `timeout` seconds.
        """
        since = time.time() if since is None else since
        checked = 0
        try:
            async with asyncio.timeout(timeout):
                while True:
                    for recorded in self.events[checked:]:
                        if (
                            recorded.time >= since
                            and recorded.event.event == event_type
                            and (predicate is None or predicate(recorded.event))
                        ):
                            return recorded.event
                    checked = len(self.events)
                    self._changed.clear()
                    await self._changed.wait()
        except TimeoutError:
            matching = getattr(predicate, "__name__", "any")
            raise AssertionError(
                f"no {event_type.value} event matching {matching} within {timeout:.0f} s"
            ) from None


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item,
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Report a passed test that hit a known red as xfail; append the last events to a failure."""
    report = yield
    if report.when == "call" and report.passed:
        if reason := known_red.xfail_reason(item.user_properties):
            report.outcome = "skipped"
            report.wasxfail = reason
        return report
    longrepr = report.longrepr
    events = item.funcargs.get("events") if isinstance(item, pytest.Function) else None
    # a section of the exception repr lands in the junit failure text, not only the terminal
    if report.when == "call" and report.failed and isinstance(events, EventRecorder):
        # longrepr is typed as a union; only the exception repr of a failure has sections
        if not hasattr(longrepr, "addsection"):
            return report
        lines = (_describe_event(recorded) for recorded in events.tail(FAILURE_EVENTS))
        longrepr.addsection("events", "\n".join(lines))
    return report


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """Parametrize `role` by the `roles` marker and `device` by the `devices` marker."""
    if "device" in metafunc.fixturenames:
        _parametrize_device(metafunc)
    if "role" not in metafunc.fixturenames:
        return
    marker = metafunc.definition.get_closest_marker("roles")
    if marker is None:
        # the audio source plays on players, it is no player a test runs on
        metafunc.parametrize("role", [role for role in _roles() if role != SOURCE_ROLE])
        return
    run_roles = _roles()
    # roles the run did not boot still show up in the report, as skipped
    metafunc.parametrize(
        "role",
        [
            role
            if role in run_roles
            else pytest.param(role, marks=pytest.mark.skip(reason=f"role {role} not in this run"))
            for role in marker.args
        ],
    )


@pytest.fixture(scope="session")
def run() -> LabRun:
    """Return the lab run described by the LAB_* environment."""
    return lab_run()


@pytest.fixture(scope="session")
def tones(run: LabRun) -> Manifest:
    """Load the tone library manifest."""
    return Manifest.load(run.tones_manifest)


@pytest.fixture(scope="session")
def known_reds() -> list[KnownRed]:
    """Load the known red list."""
    return known_red.load(known_red.FILE)


@pytest.fixture
def events() -> EventRecorder:
    """Record every server event of this test once the `client` fixture subscribes it."""
    return EventRecorder()


@pytest.fixture
async def client(run: LabRun, events: EventRecorder) -> AsyncIterator[MusicAssistantClient]:
    """Yield a connected, listening client with the initial server state loaded."""
    async with connect(run, events) as ma:
        yield ma


@pytest.fixture
async def players(
    run: LabRun, client: MusicAssistantClient, request: pytest.FixtureRequest
) -> dict[str, str]:
    """Map run roles and devices to player ids once the test's own role or device is available.

    Other roles and devices, and all of them for a test without its own, are included only if
    their player is available at that moment. A device's player counts once it links every
    provider of the device.
    """
    return await wait_players(run, client, _subject(request))


@pytest.fixture
def source(run: LabRun) -> str:
    """Return the run's audio source role; skip the test when the run did not boot it."""
    if SOURCE_ROLE not in run.roles:
        pytest.skip(f"role {SOURCE_ROLE} not in this run")
    return SOURCE_ROLE


@pytest.fixture
def capture(
    run: LabRun, tones: Manifest, record_property: Callable[[str, object], None]
) -> CaptureLoader:
    """Load a role's capture from the test's start as written so far; reread for a fresh view."""
    # a full read grows with the run (about 2 s at 18 min) and blocks the event loop meanwhile
    started = time.time()
    recorded: set[str] = set()

    def load(role: str, since: float | None = None, channel: int | None = None) -> Capture:
        # lab run keeps the captures of the roles a failed test used
        if role not in recorded:
            recorded.add(role)
            record_property("role", role)
        start = started if since is None else since
        return Capture.load(run.captures_dir, role, tones, since=start, channel=channel)

    return load


@pytest.fixture
async def ctx(
    client: MusicAssistantClient,
    players: dict[str, str],
    tones: Manifest,
    capture: CaptureLoader,
    events: EventRecorder,
    record_property: Callable[[str, object], None],
    known_reds: list[KnownRed],
    request: pytest.FixtureRequest,
) -> AsyncIterator[CheckContext]:
    """Bundle this test's fixtures for the shared checks; stop the test's player at teardown."""
    subject = _subject(request)
    applying = known_red.applying(known_reds, subject, os.environ.get("LAB_ACCOUNT_SET"))
    yield CheckContext(client, players, tones, capture, events, record_property, known_red=applying)
    # a test killed by its time budget runs its own `finally` only after this client has closed
    if subject in players:
        with contextlib.suppress(Exception):
            await client.player_queues.stop(players[subject])


@pytest.fixture(autouse=True)
def record_area(
    request: pytest.FixtureRequest, record_property: Callable[[str, object], None]
) -> None:
    """Record the area of every `area_<name>` and `provider_<domain>` marker.

    A `provider_<domain>` marker records the domain; a music test records its account set area, a
    media test its media server.
    """
    areas = [
        marker.name.removeprefix("area_").removeprefix("provider_")
        for marker in request.node.iter_markers()
        if marker.name.startswith(("area_", "provider_"))
    ]
    if not areas and (account_set := os.environ.get("LAB_ACCOUNT_SET")):
        areas = [account_set_area(account_set)]
    if not areas and (media_server := os.environ.get("LAB_MEDIA_SERVER")):
        areas = [media_server]
    for area in areas:
        record_property("area", area)


@pytest.fixture(autouse=True)
def record_times(record_property: Callable[[str, object], None]) -> Iterator[None]:
    """Record the wall-clock start and end of every test as `started_at` and `ended_at`."""
    record_property("started_at", round(time.time(), 3))
    yield
    record_property("ended_at", round(time.time(), 3))


def lab_run() -> LabRun:
    """Return the lab run described by the LAB_* environment."""
    return LabRun(
        run_id=os.environ["LAB_RUN_ID"],
        ma_url=os.environ["LAB_MA_URL"],
        token=os.environ["LAB_MA_TOKEN"],
        roles=_roles(),
        captures_dir=Path(os.environ["LAB_CAPTURES_DIR"]),
        tones_manifest=Path(os.environ["LAB_TONES_MANIFEST"]),
        devices=from_env(os.environ["LAB_DEVICES"]),
        members=from_env(os.environ["LAB_MEMBERS"]),
        protocol=os.environ.get("LAB_PROTOCOL") or None,
        broker_socket=Path(socket) if (socket := os.environ.get("LAB_BROKER_SOCKET")) else None,
        broker_lease=os.environ.get("LAB_BROKER_LEASE"),
        recordings=tuple(name for name in os.environ.get("LAB_RECORDINGS", "").split(",") if name),
        media_server=os.environ.get("LAB_MEDIA_SERVER") or None,
    )


@contextlib.asynccontextmanager
async def connect(run: LabRun, events: EventRecorder) -> AsyncIterator[MusicAssistantClient]:
    """Connect a listening client that records into `events`, with the server state loaded."""
    ma = MusicAssistantClient(run.ma_url, None, token=run.token)
    ma.subscribe(events.record)
    ready = asyncio.Event()
    listener = asyncio.create_task(ma.start_listening(ready))
    waiter = asyncio.create_task(ready.wait())
    async with asyncio.timeout(CONNECT_TIMEOUT_S):
        await asyncio.wait([listener, waiter], return_when=asyncio.FIRST_COMPLETED)
    waiter.cancel()
    if listener.done():
        # a failed connect or auth ends the listener; surface its error instead of a timeout
        listener.result()
    try:
        yield ma
    finally:
        await ma.disconnect()
        listener.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await listener


async def wait_players(run: LabRun, client: MusicAssistantClient, subject: str) -> dict[str, str]:
    """Return the `players` of a test on `subject`, a role or device id, `""` for none."""
    deadline = time.monotonic() + PLAYERS_TIMEOUT_S
    while True:
        available = [player for player in client.players if player.available]
        found = {
            role: p.player_id for role in run.roles for p in available if p.name == f"lab-{role}"
        }
        found |= {
            device_id: p.player_id
            for device_id, device in run.devices.items()
            for p in available
            if matches(device, p.name, p.provider, [o.protocol_domain for o in p.output_protocols])
            and set(device.providers) <= linked_domains(p.to_dict())
        }
        if subject in found:
            _skip_without_output(run, client, subject, found[subject])
        if not subject or subject in found:
            return found
        if time.monotonic() > deadline:
            pytest.fail(f"player not available after {PLAYERS_TIMEOUT_S:.0f} s: {subject}")
        await asyncio.sleep(0.5)


def _describe_event(recorded: RecordedEvent) -> str:
    """One line per event: time, type, object id and the fields it changed to."""
    event = recorded.event
    if isinstance(event.data, dict):
        data = " ".join(f"{k}={event.data[k]}" for k in EVENT_FIELDS if k in event.data)
    else:
        data = str(event.data)[:EVENT_DATA_CHARS]
    return f"{recorded.time:.3f} {event.event.value} {event.object_id} {data}"


def _parametrize_device(metafunc: pytest.Metafunc) -> None:
    """Parametrize `device` over the leased devices of the marker's providers, else all leased.

    In a run pinned to a protocol, the marker's providers must include that protocol.
    """
    leased = from_env(os.environ["LAB_DEVICES"])
    protocol = os.environ.get("LAB_PROTOCOL")
    marker = metafunc.definition.get_closest_marker("devices")
    providers = marker.args if marker is not None else None

    def marked(device: Device) -> bool:
        if providers is None:
            return True
        # a device in a run pinned to a protocol takes part over that protocol only
        return protocol in providers if protocol else any(p in providers for p in device.providers)

    devices = sorted(device_id for device_id, device in leased.items() if marked(device))
    if devices:
        metafunc.parametrize("device", devices)
        return
    # nothing leased still shows up in the report, as skipped
    wanted = " or ".join(providers) if providers else "device"
    reason = f"the run plays over {protocol}, not {wanted}" if protocol else f"no {wanted} leased"
    skip = pytest.mark.skip(reason=reason)
    metafunc.parametrize("device", [pytest.param(None, marks=skip)])


def _skip_without_output(
    run: LabRun, client: MusicAssistantClient, subject: str, player_id: str
) -> None:
    """Skip a device's test in a run pinned to a protocol the device plays no audio over."""
    player = client.players.get(player_id)
    if subject in run.devices and player is not None and not run.plays_over_protocol(player):
        pytest.skip(f"{subject} plays no audio over {run.protocol}")


def _subject(request: pytest.FixtureRequest) -> str:
    """Return the role or device id a parametrized test runs on, `""` without one."""
    callspec = getattr(request.node, "callspec", None)
    params = callspec.params if callspec is not None else {}
    return str(params.get("role", params.get("device", "")))


def _roles() -> tuple[str, ...]:
    """Player roles of the run from LAB_ROLES."""
    return tuple(role for role in os.environ["LAB_ROLES"].split(",") if role)
