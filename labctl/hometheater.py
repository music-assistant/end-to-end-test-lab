"""Home theater sets of the bench: an Apple TV with AirPlay speakers as its audio output.

A set is a `[devices]` entry with `members`, the TV first. The lab couples and uncouples it the way
a person does, in the TV's Settings app, with remote keys over the TV's `remote` pairing, and reads
its state from the `_airplay._tcp` TXT records the members announce under their `deviceids`, which
needs no credentials.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import pyatv
from pyatv.const import Protocol
from pyatv.interface import AppleTV, BaseConfig

from labctl.config import LabConfig


class State(StrEnum):
    """What the TXT records of a set's devices show."""

    COUPLED = "coupled"
    UNCOUPLED = "uncoupled"
    # anything else, such as a set half undone by hand on the TV
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Keys:
    """Remote keys pressed in order, each `count` times with `gap_s` after every press."""

    presses: tuple[tuple[str, int], ...]
    gap_s: float
    # after the last press
    wait_s: float = 0.0


@dataclass(frozen=True)
class Launch:
    """An app the TV opens."""

    app: str
    wait_s: float


@dataclass(frozen=True)
class HomeTheater:
    """A set as the lab drives it: its devices by AirPlay device id, the TV's remote and capture."""

    id: str
    tv: str
    speakers: tuple[str, ...]
    # the lab's own Companion and AirPlay pairing with the TV, pyatv credentials in JSON
    remote: Path
    # the ALSA device the TV's HDMI goes into, empty for none
    capture: str


# the key path of TOGGLE was recorded on this tvOS version
TVOS_VERSION = "27.2.1"
SETTINGS_APP = "com.apple.TVSettings"
# how long the TV takes to wake from standby
WAKE_S = 8.0
# from wherever the TV woke up to the set's row in Settings > Video and Audio > Audio Output, which
# toggles between the TV's speakers and the set's; tvOS ignores keys while no HDMI sink is present
TOGGLE: tuple[Keys | Launch, ...] = (
    # picks the leftmost profile on the profile picker the TV shows after a longer standby; on the
    # Home screen it opens an Apple TV app splash, which Settings covers. `menu` or `home` would
    # start the picker's screensaver instead, which nothing dismisses
    Keys((("left", 5), ("select", 1)), gap_s=0.4, wait_s=3),
    Launch(SETTINGS_APP, wait_s=3),
    # back to the root of Settings, wherever it was left
    Keys((("menu", 5),), gap_s=0.8, wait_s=1.5),
    Launch(SETTINGS_APP, wait_s=3),
    # Video and Audio
    Keys((("up", 12), ("down", 2), ("select", 1)), gap_s=0.4, wait_s=2),
    # Audio Output
    Keys((("up", 10), ("down", 7), ("select", 1)), gap_s=0.4, wait_s=2.5),
    # row 1, the set's speakers under HOME CINEMA; row 0 is TV Speakers. No dialog follows
    Keys((("up", 6), ("down", 1), ("select", 1)), gap_s=0.4, wait_s=2),
    # out of Settings; `home` instead lands on the profile picker's screensaver
    Keys((("menu", 4),), gap_s=0.8),
)
# the TXT records showed a toggle within 11 s
VERIFY_TIMEOUT_S = 60.0
# one toggle takes a half undone set to uncoupled, a second one to coupled
MAX_TOGGLES = 2
SCAN_S = 3
CONNECT_SCAN_S = 5
# the capture runs this long before the TV wakes, so the TV sees an HDMI sink
CAPTURE_LEAD_S = 3.0
# the format the capture card records in
CAPTURE_FORMAT = ("-f", "S16_LE", "-c", "2", "-r", "48000")
# the TXT keys that tell a set's state; none is secret
SET_KEYS = ("gpn", "tsid", "gid", "psgid", "psgtp", "pgmid")
REMOTE_KEYS = ("companion", "airplay")


def of(config: LabConfig, set_id: str) -> HomeTheater:
    """Return the registry set `set_id`."""
    tv_id, *speaker_ids = config.devices[set_id].members
    tv = config.devices[tv_id]
    speakers = tuple(d.upper() for member in speaker_ids for d in config.devices[member].deviceids)
    return HomeTheater(set_id, tv.deviceids[0].upper(), speakers, config.remotes[tv_id], tv.capture)


def state(records: Mapping[str, Mapping[str, str]], tv: str, speakers: Sequence[str]) -> State:
    """Return the state that TXT records by AirPlay device id show for a set's TV and speakers.

    Coupled needs the records of all of them. A device without a record, such as one whose power
    socket is off, does not count against uncoupled while another one has a record.
    """
    tv_record = records.get(tv, {})
    found = [records[speaker] for speaker in speakers if speaker in records]
    group = tv_record.get("psgid")
    if (
        group
        and tv_record.get("psgtp") == "1"
        and tv_record.get("pgmid") == "0"
        and len(found) == len(speakers)
        and all(
            r.get("psgid") == group and r.get("psgtp") == "1" and r.get("pgmid", "0") != "0"
            for r in found
        )
    ):
        return State.COUPLED
    present = [record for record in (tv_record, *found) if record]
    # a stereo pair keeps its own group, named after its tsid, while it is no TV's output
    if (
        present
        and all("psgid" not in r and "psgtp" not in r for r in present)
        and all(r.get("tsid") and r.get("gid", "").startswith(r["tsid"]) for r in found)
    ):
        return State.UNCOUPLED
    return State.UNKNOWN


async def read(config: LabConfig, set_id: str) -> State:
    """Return the state of a set from one scan of its devices' TXT records."""
    home = of(config, set_id)
    return state(await _records(home), home.tv, home.speakers)


async def ensure(config: LabConfig, set_id: str, coupled: bool) -> int:
    """Couple or uncouple a set unless it is already; return how many toggles it took.

    Takes about a minute per toggle. Raises RuntimeError when driving the TV fails, or with the TXT
    records seen when the set is not in the wanted state after MAX_TOGGLES toggles.
    """
    home = of(config, set_id)
    wanted = State.COUPLED if coupled else State.UNCOUPLED
    records = await _records(home)
    for toggles in range(MAX_TOGGLES + 1):
        current = state(records, home.tv, home.speakers)
        if current is wanted:
            return toggles
        if toggles == MAX_TOGGLES:
            break
        await _toggle(home)
        # the set's row takes an uncoupled set to coupled, and anything else to uncoupled
        expected = State.COUPLED if current is State.UNCOUPLED else State.UNCOUPLED
        records = await _wait_for(home, expected)
    msg = (
        f"{set_id} is not {wanted} after {MAX_TOGGLES} toggles, TXT records seen:"
        f" {_describe(records, (home.tv, *home.speakers))}"
    )
    raise RuntimeError(msg)


async def _records(home: HomeTheater) -> dict[str, dict[str, str]]:
    """Return the `_airplay._tcp` TXT records of the set's devices found, by AirPlay device id."""
    wanted = {home.tv, *home.speakers}
    found: dict[str, dict[str, str]] = {}
    loop = asyncio.get_running_loop()
    for conf in await pyatv.scan(loop, timeout=SCAN_S, protocol=Protocol.AirPlay):
        service = conf.get_service(Protocol.AirPlay)
        properties = dict(service.properties) if service is not None else {}
        if (deviceid := properties.get("deviceid", "").upper()) in wanted:
            found[deviceid] = properties
    return found


async def _wait_for(home: HomeTheater, expected: State) -> dict[str, dict[str, str]]:
    """Scan until the set is in `expected`, at most VERIFY_TIMEOUT_S; return the last records."""
    deadline = time.monotonic() + VERIFY_TIMEOUT_S
    while True:
        records = await _records(home)
        if state(records, home.tv, home.speakers) is expected or time.monotonic() >= deadline:
            return records


async def _toggle(home: HomeTheater) -> None:
    """Wake the TV and select the set's row of Audio Output, recording its HDMI meanwhile."""
    conf = await _tv_config(home)
    async with _recording(home.capture):
        try:
            atv = await pyatv.connect(conf, asyncio.get_running_loop())
            try:
                await atv.power.turn_on()
                await asyncio.sleep(WAKE_S)
                for step in TOGGLE:
                    await _perform(atv, step)
            finally:
                atv.close()
        except Exception as err:  # pyatv's errors share no base class
            msg = f"driving TV {home.tv} of {home.id} failed: {err!r}"
            raise RuntimeError(msg) from err


async def _perform(atv: AppleTV, step: Keys | Launch) -> None:
    """Press a step's keys or open its app, then wait."""
    if isinstance(step, Launch):
        await atv.apps.launch_app(step.app)
    else:
        for key, count in step.presses:
            for _ in range(count):
                await getattr(atv.remote_control, key)()
                await asyncio.sleep(step.gap_s)
    await asyncio.sleep(step.wait_s)


async def _tv_config(home: HomeTheater) -> BaseConfig:
    """Find the set's TV and return its configuration with the lab's remote pairing."""
    try:
        remote = json.loads(home.remote.read_text())
    except json.JSONDecodeError as err:
        msg = f"remote pairing file {home.remote} is no valid JSON"
        raise RuntimeError(msg) from err
    if not isinstance(remote, dict) or any(key not in remote for key in REMOTE_KEYS):
        msg = f"remote pairing file {home.remote} needs the keys {', '.join(REMOTE_KEYS)}"
        raise RuntimeError(msg)
    loop = asyncio.get_running_loop()
    found = await pyatv.scan(loop, identifier=home.tv, timeout=CONNECT_SCAN_S)
    if not found:
        msg = f"TV {home.tv} of {home.id} does not answer on the network"
        raise RuntimeError(msg)
    found[0].set_credentials(Protocol.Companion, remote["companion"])
    found[0].set_credentials(Protocol.AirPlay, remote["airplay"])
    return found[0]


@contextlib.asynccontextmanager
async def _recording(device: str) -> AsyncIterator[None]:
    """Record the ALSA capture device into nothing around the block; nothing for an empty one."""
    if not device:
        yield
        return
    proc = await asyncio.create_subprocess_exec(
        *("arecord", "-q", "-D", device, *CAPTURE_FORMAT, "-t", "raw"),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        await asyncio.sleep(CAPTURE_LEAD_S)
        if proc.returncode is not None:
            assert proc.stderr is not None
            error = (await proc.stderr.read()).decode(errors="replace").strip()
            msg = f"recording {device} failed: {error or f'exit code {proc.returncode}'}"
            raise RuntimeError(msg)
        yield
    finally:
        if proc.returncode is None:
            proc.terminate()
        await proc.wait()


def _describe(records: Mapping[str, Mapping[str, str]], deviceids: Sequence[str]) -> str:
    """Return the set's TXT keys of each device's record, `<id> no record` without one."""
    described = []
    for deviceid in deviceids:
        record = records.get(deviceid)
        keys = [f"{k}={record[k]}" for k in SET_KEYS if k in record] if record is not None else []
        described.append(f"{deviceid} {' '.join(keys) if record is not None else 'no record'}")
    return "; ".join(described)
