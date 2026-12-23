"""lab-esphome: keep the bench's ESPHome devices connected, and give them their encryption key.

An ESPHome device reboots once no API client has been connected for 15 minutes (its api
`reboot_timeout`). The devices the HAOS template adds have their key in
`secrets/esphome-<host>.key` under the lab root: `keep` holds a connection to each of them, next to
the Home Assistant of a session's HAOS, and `provision` gives a device its key. labd reads the
firmware build of a device with `build`.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import secrets
from functools import partial
from pathlib import Path

import click
from aioesphomeapi.client import APIClient
from aioesphomeapi.core import ZERO_NOISE_PSK, APIConnectionError
from aioesphomeapi.reconnect_logic import ReconnectLogic

from labctl.config import load_config
from labctl.firmware import Build

PORT = 6053
CLIENT_INFO = "lab-esphome"
# a device stores a new key and restarts its API in a few seconds
KEY_TIMEOUT_S = 30.0
# a device that takes longer to connect and answer does not answer
BUILD_TIMEOUT_S = 10.0
LOGGER = logging.getLogger(__name__)


def key_file(secrets_dir: Path, host: str) -> Path:
    """Return the file that holds the key of the device at `host`."""
    return secrets_dir / f"esphome-{host}.key"


def devices(secrets_dir: Path) -> dict[str, str]:
    """Return the devices that have a key in `secrets_dir`: the key of each host."""
    return {
        path.name.removeprefix("esphome-").removesuffix(".key"): path.read_text().strip()
        for path in sorted(secrets_dir.glob("esphome-*.key"))
    }


async def keep(secrets_dir: Path) -> None:
    """Hold a connection to each device with a key, reconnecting after a drop; never returns."""
    keys = devices(secrets_dir)
    if not keys:
        LOGGER.info("no ESPHome device has a key in %s", secrets_dir)
    for host, key in keys.items():
        client = APIClient(host, PORT, None, noise_psk=key, client_info=CLIENT_INFO)
        logic = ReconnectLogic(
            client=client,
            on_connect=partial(_connected, host),
            on_disconnect=partial(_dropped, host),
        )
        await logic.start()
    await asyncio.Event().wait()


async def provision(secrets_dir: Path, host: str) -> bool:
    """Make sure the device at `host` has the key in `secrets_dir`; return whether it got it now.

    A device without a key gets the saved one, or a new one; the key file is written before the
    device gets it, so the key is never lost. A device with another key is refused.
    """
    path = key_file(secrets_dir, host)
    key = path.read_text().strip() if path.exists() else None
    if key is not None and await _connects(host, key):
        return False
    plain = APIClient(host, PORT, None, client_info=CLIENT_INFO)
    try:
        await plain.connect(login=True)
        info = await plain.device_info()
    except APIConnectionError as err:
        msg = f"{host} has a key that is not in {path}, or cannot be reached: {err}"
        raise click.ClickException(msg) from err
    finally:
        await plain.disconnect()
    if not info.api_encryption_supported:
        msg = f"{host} does not support API encryption"
        raise click.ClickException(msg)
    if key is None:
        key = base64.b64encode(secrets.token_bytes(32)).decode()
        path.touch(mode=0o600, exist_ok=False)
        path.write_text(f"{key}\n")
    # a device that can, takes its first key over a Noise connection with the all-zero key, so the
    # key is not sent in plaintext
    noise_psk = ZERO_NOISE_PSK if info.api_encryption_provisionable else None
    client = APIClient(host, PORT, None, noise_psk=noise_psk, client_info=CLIENT_INFO)
    try:
        await client.connect(login=True)
        accepted = await client.noise_encryption_set_key(key.encode())
    finally:
        await client.disconnect()
    if not accepted:
        msg = f"{host} refused its key"
        raise click.ClickException(msg)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + KEY_TIMEOUT_S
    while not await _connects(host, key):
        if loop.time() > deadline:
            msg = f"{host} does not take a connection with its new key"
            raise click.ClickException(msg)
        await asyncio.sleep(2)
    return True


async def build(secrets_dir: Path, host: str) -> Build | None:
    """Return the firmware build the device at `host` reports, or None when it does not answer.

    It connects with the key in `secrets_dir`, so a device with another key does not answer either.
    Raises OSError when that has no key for it.
    """
    key = key_file(secrets_dir, host).read_text().strip()
    client = APIClient(host, PORT, None, noise_psk=key, client_info=CLIENT_INFO)
    try:
        async with asyncio.timeout(BUILD_TIMEOUT_S):
            await client.connect(login=True)
            info = await client.device_info()
    except (APIConnectionError, OSError, TimeoutError):
        return None
    finally:
        await client.disconnect()
    return Build(info.compilation_time, info.esphome_version, info.project_version)


@click.group()
def main() -> None:
    """Keep the bench's ESPHome devices connected, and give them their encryption key."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    # its own connection logs would repeat ours
    logging.getLogger("aioesphomeapi").setLevel(logging.ERROR)


@main.command("keep")
def keep_command() -> None:
    """Hold an API connection to each device with a key on the shared volume."""
    asyncio.run(keep(load_config().root / "secrets"))


@main.command("provision")
@click.argument("host")
def provision_command(host: str) -> None:
    """Give the device at HOST its key, made and saved on the shared volume when it has none."""
    got = asyncio.run(provision(load_config().root / "secrets", host))
    click.echo(f"{host} {'got its key' if got else 'has its key'}")


async def _connects(host: str, key: str) -> bool:
    """Return whether the device at `host` takes a connection with `key`."""
    client = APIClient(host, PORT, None, noise_psk=key, client_info=CLIENT_INFO)
    try:
        await client.connect(login=True)
    except APIConnectionError:
        return False
    finally:
        await client.disconnect()
    return True


async def _connected(host: str) -> None:
    """Log a connection."""
    LOGGER.info("connected to %s", host)


async def _dropped(host: str, expected: bool) -> None:
    """Log a lost connection."""
    LOGGER.warning("lost %s%s", host, " (expected)" if expected else "")
