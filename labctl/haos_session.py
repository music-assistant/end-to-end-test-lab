"""A session's HAOS VM as a place to try Music Assistant by hand, seeded the way a run is.

`up` gives the MA dev app a data dir like a run's (`haos_data`) and the tone library, starts it
on a server and frontend ref and adds the session's bench devices, capped in volume. `down`
returns the credentials the account sets' providers end with to the sets' goldens; until it ran,
music runs may find a set logged out.

`up` keeps what `down` needs in a state dir in the session's /tmp, which goes with the session.
"""

from __future__ import annotations

import shutil
from collections.abc import Sequence
from dataclasses import dataclass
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


@dataclass(frozen=True)
class Started:
    """Where the app answers once `up` is done, and the players of the session's devices."""

    home_assistant: str
    music_assistant: str
    # player ids by device id
    players: dict[str, str]


def state_dir(slot: int) -> Path:
    """Return the dir `up` keeps its state in for HAOS VM `slot`."""
    return Path("/tmp") / f"lab-haos-{slot}"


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
) -> Started:
    """Seed, start and set up the dev app on HAOS VM `slot`; see the module docstring."""
    state = state or state_dir(slot)
    shutil.rmtree(state, ignore_errors=True)
    data_dir = state / "data"
    data_dir.mkdir(parents=True)
    seeded = haos_data.build(config, data_dir, account_sets, paired)
    host = haos.address(slot)
    token = haos.token(config)
    async with haos.HomeAssistant(host, token, slot, haos.BOOT_TIMEOUT_S) as home:
        await haos.wait_running(home)
        await haos.seed(home, state, data_dir, tones)
        # from here on the app holds the sets' credentials, so `down` writes them back
        (state / SEEDED_FILE).write_text(seeded.to_json())
        shutil.rmtree(data_dir)
        await haos.start(home, server, frontend)
    url = f"http://{host}:{haos.MA_PORT}"
    await bootstrap.wait_running(url, INSTALL_TIMEOUT_S)
    async with MusicAssistantClient(url, None, token=seeded.token) as client:
        if tones is not None:
            await _add_tones(client)
        players = await bootstrap.add_devices(client, devices, max_volume)
    return Started(
        f"http://{host}:{haos.PORT}",
        url,
        {device: player["player_id"] for device, player in players.items()},
    )


async def down(config: LabConfig, slot: int, state: Path | None = None) -> list[str]:
    """Put the account sets' credentials back into their goldens; return what was written.

    It stops the app, so the app has saved its settings. Without account sets it does nothing.
    """
    path = (state or state_dir(slot)) / SEEDED_FILE
    if not path.exists():
        return []
    seeded = haos_data.Seeded.from_json(path.read_text())
    if not seeded.account_sets:
        return []
    async with haos.HomeAssistant(haos.address(slot), haos.token(config), slot) as home:
        app_settings = await haos.settings(home, path.parent)
    written = haos_data.write_back(config, seeded, app_settings)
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
