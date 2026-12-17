"""A session's HAOS VM as a place to try Music Assistant by hand, seeded the way a run is.

`up` gives the MA dev app a data dir like a run's (`haos_data`) and the tone library, starts it
on a server and frontend ref and adds the session's bench devices, capped in volume. `down`
returns the credentials the account sets' providers end with to the sets' goldens; until it ran,
music runs may find a set logged out.

`up` keeps what `down` needs in a private state dir in the session's /tmp, which goes with the
session: what it seeded and the hold that keeps the slot, the devices and the sets from the
session's own runs until `down` has stopped the app and released it. The data dir gets no
player provider of a set's install but those every server loads, and the other players the app
finds on the bench network are disabled, as other sessions may use them. A slot that is up takes
no second `up` before its `down`, as that would seed the goldens over credentials the app
renewed, and a lock next to the state dir keeps `up` and `down` of a slot from running at once.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import shutil
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from music_assistant_client import MusicAssistantClient

from labctl import bootstrap, haos, haos_data
from labctl.config import LabConfig
from labctl.devices import Device
from labctl.pairing import Pairing

# the app installs the refs before the server answers: server dev and frontend main took 216 s
INSTALL_TIMEOUT_S = 1800.0
# the most a device plays at in percent, unless asked otherwise; the bench is in a room
MAX_VOLUME = 30
SEEDED_FILE = "seeded.json"
HOLD_FILE = "hold"
# `down` waits this long for an `up` that is stopping, as after a Ctrl-C
LOCK_WAIT_S = 60.0
LOCK_POLL_S = 0.5


@dataclass(frozen=True)
class Started:
    """Where the app answers once `up` is done, and the players of the session's devices."""

    home_assistant: str
    music_assistant: str
    # player ids by device id
    players: dict[str, str]
    # the names of the other players the server found, which `up` disabled
    disabled: list[str] = field(default_factory=list)


def state_dir(slot: int) -> Path:
    """Return the dir `up` keeps its state in for HAOS VM `slot`."""
    return Path("/tmp") / f"lab-haos-{slot}"


@contextlib.contextmanager
def slot_lock(slot: int, wait: float = 0.0, state: Path | None = None) -> Iterator[None]:
    """Keep another `up` or `down` of HAOS VM `slot` out for the block; wait at most `wait` s.

    Otherwise a `down` while `up` still seeds would release the hold under it.
    """
    state = state or state_dir(slot)
    fd = os.open(state.with_name(f"{state.name}.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    msg = f"haos:{slot} is busy: another `lab haos up` or `down` of it still runs"
                    raise haos.HaosError(msg) from None
                time.sleep(LOCK_POLL_S)
        yield
    finally:
        os.close(fd)


def check_down(slot: int, state: Path | None = None) -> None:
    """Refuse while an earlier `up` on HAOS VM `slot` waits for its `down`."""
    state = state or state_dir(slot)
    if (state / HOLD_FILE).exists() or (state / SEEDED_FILE).exists():
        msg = f"haos:{slot} is still up: run `lab haos down {slot}` first"
        raise haos.HaosError(msg)


def hold_of(slot: int, state: Path | None = None) -> str | None:
    """Return the hold `up` ran under, if any."""
    hold_file = (state or state_dir(slot)) / HOLD_FILE
    return hold_file.read_text().strip() if hold_file.exists() else None


def clear(slot: int, state: Path | None = None) -> None:
    """Forget an `up` once `down` ran and its hold is released."""
    shutil.rmtree(state or state_dir(slot), ignore_errors=True)


async def up(
    config: LabConfig,
    slot: int,
    server: str | None,
    frontend: str | None,
    devices: dict[str, Device],
    account_sets: Sequence[str] = (),
    paired: Pairing | None = None,
    tones: Path | None = None,
    max_volume: int = MAX_VOLUME,
    state: Path | None = None,
    hold: str | None = None,
) -> Started:
    """Seed, start and set up the dev app on HAOS VM `slot`; see the module docstring.

    `hold` is the lease `up` runs under, which `down` releases. Without a frontend the app runs
    the frontend the server pins.
    """
    state = state or state_dir(slot)
    check_down(slot, state)
    shutil.rmtree(state, ignore_errors=True)
    # it gets the sets' keys and credentials and the devices' pairings
    state.mkdir(mode=0o700, parents=True)
    state.chmod(0o700)
    if hold is not None:
        (state / HOLD_FILE).write_text(hold)
    data_dir = state / "data"
    data_dir.mkdir()
    seeded = haos_data.build(config, data_dir, account_sets, paired)
    host = haos.address(slot)
    token = haos.token(config)
    async with haos.HomeAssistant(host, token, slot, haos.BOOT_TIMEOUT_S) as home:
        await haos.wait_running(home)
        await haos.seed(home, state, data_dir, tones)
        # from here on the app holds the sets' credentials, so `down` writes them back
        (state / SEEDED_FILE).write_text(seeded.to_json())
        shutil.rmtree(data_dir)
        await haos.start(home, server, frontend or "")
    url = f"http://{host}:{haos.MA_PORT}"
    await bootstrap.wait_running(url, INSTALL_TIMEOUT_S)
    async with MusicAssistantClient(url, None, token=seeded.token) as client:
        if tones is not None:
            await _add_tones(client)
        players = await bootstrap.add_devices(client, devices, max_volume)
        disabled = await bootstrap.disable_other_players(client, devices, players)
    return Started(
        f"http://{host}:{haos.PORT}",
        url,
        {device: player["player_id"] for device, player in players.items()},
        disabled,
    )


async def down(config: LabConfig, slot: int, state: Path | None = None) -> list[str] | None:
    """Stop the app and put the account sets' credentials back into their goldens.

    Returns what was written, or None when the app got no account set. The app stops either
    way, so it leaves the session's devices alone once their hold is released.
    """
    path = (state or state_dir(slot)) / SEEDED_FILE
    if not path.exists():
        return None
    seeded = haos_data.Seeded.from_json(path.read_text())
    written = None
    async with haos.HomeAssistant(haos.address(slot), haos.token(config), slot) as home:
        if seeded.account_sets:
            # it stops the app, which saves its settings first
            app_settings = await haos.settings(home, path.parent)
            written = haos_data.write_back(config, seeded, app_settings)
        else:
            await haos.stop(home)
    path.unlink()
    return written


async def _add_tones(client: MusicAssistantClient) -> None:
    """Add the tone library as a music folder unless the data dir has it, and sync it."""
    folder = f"/media/{haos.MEDIA_FOLDER}"
    providers: list[dict[str, Any]] = await client.send_command("config/providers")
    if any(
        conf["domain"] == "filesystem_local" and (conf.get("values") or {}).get("path") == folder
        for conf in providers
    ):
        return
    instance_id = await bootstrap.add_music_folder(client, folder)
    await client.send_command("music/sync", providers=[instance_id])
