"""USB access to the bench's ESP32 devices: flashing an app image and resetting the chip.

labd runs `COMMAND <args>` on its own host, which hands them to the bench host's `lab-usb` helper
(deploy/v2/lab-usb); without the command no device has USB. The helper finds a device's port by the
`/dev/serial/by-id` link of its `device:<id>` line in the host's `/etc/lab/devices`, and a device
without one has no USB.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import struct
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

# on labd's own host, as /etc/lab/power is
COMMAND = Path("/etc/lab/usb")
# the helper's exit code for a device without a serial link
NO_LINK = 3
# connecting to the chip's bootloader takes seconds, a few more when it does not answer at once
TIMEOUT_S = 60.0
# a few MB at 460800 baud, compressed
FLASH_TIMEOUT_S = 300.0
# an entry of an ESP-IDF partition table: magic, type, subtype, offset, size, label, flags
ENTRY = struct.Struct("<2sBBII16sI")
ENTRY_MAGIC = b"\xaa\x50"
# the table ends at an erased entry, or at the entry with its MD5
END_MAGICS = (b"\xff\xff", b"\xeb\xeb")
APP = 0x00
DATA = 0x01
FACTORY = 0x00
OTA_0 = 0x10
OTADATA = 0x00


@dataclass(frozen=True)
class Partition:
    """An entry of an ESP32 partition table."""

    label: str
    kind: int
    subtype: int
    offset: int
    size: int


class UsbError(Exception):
    """A USB command failed."""


class NoUsbError(UsbError):
    """The device has no USB: labd has no USB command, or the device no serial link."""


def parse_partitions(table: bytes) -> list[Partition]:
    """Read an ESP32 partition table; raises UsbError for data that is none."""
    partitions = []
    for start in range(0, len(table) - ENTRY.size + 1, ENTRY.size):
        magic, kind, subtype, offset, size, label, _ = ENTRY.unpack_from(table, start)
        if magic in END_MAGICS:
            break
        if magic != ENTRY_MAGIC:
            msg = f"the partition table has no valid entry at byte {start}"
            raise UsbError(msg)
        name = label.split(b"\0", 1)[0].decode(errors="replace")
        partitions.append(Partition(name, kind, subtype, offset, size))
    if not partitions:
        msg = "the flash holds no partition table"
        raise UsbError(msg)
    return partitions


def boot_partitions(partitions: Iterable[Partition]) -> tuple[Partition, Partition]:
    """Return the app partition the bootloader boots once otadata is blank, and otadata.

    That app partition is the factory app when the table has one, else ota_0. Raises UsbError for a
    table without either, or without otadata.
    """
    apps = {p.subtype: p for p in partitions if p.kind == APP}
    app = apps.get(FACTORY) or apps.get(OTA_0)
    otadata = next((p for p in partitions if p.kind == DATA and p.subtype == OTADATA), None)
    if app is None:
        msg = "the partition table has no factory or ota_0 app partition"
        raise UsbError(msg)
    if otadata is None:
        msg = "the partition table has no otadata partition"
        raise UsbError(msg)
    return app, otadata


async def flash(device_id: str, image: bytes) -> None:
    """Write an app image over USB to the app partition a device boots, and reset it into it.

    The image goes to the partition `boot_partitions` picks from the device's own table, and
    otadata gets blanked. The other partitions stay, such as NVS with the WiFi and the API key.
    Raises NoUsbError for a device without USB, and UsbError for an image larger than that
    partition or a failed write.
    """
    table = await _helper("partitions", device_id, timeout_s=TIMEOUT_S)
    app, otadata = boot_partitions(parse_partitions(table))
    if len(image) > app.size:
        msg = (
            f"the image has {len(image)} bytes, more than the {app.size} of app partition"
            f" {app.label}"
        )
        raise UsbError(msg)
    args = [hex(app.offset), hex(otadata.offset), hex(otadata.size)]
    await _helper("flash", device_id, *args, stdin=image, timeout_s=FLASH_TIMEOUT_S)


async def reset(device_id: str) -> None:
    """Reset a device's chip over USB, as its reset button does.

    Raises NoUsbError for a device without USB, and UsbError when the reset fails.
    """
    await _helper("reset", device_id, timeout_s=TIMEOUT_S)


async def _helper(*args: str, timeout_s: float, stdin: bytes = b"") -> bytes:
    """Run the USB command with these arguments and `stdin`; return its output.

    Raises NoUsbError without the command or for a device without a serial link, and UsbError when
    it fails or runs out of time.
    """
    if not COMMAND.exists():
        msg = f"labd has no USB command {COMMAND}"
        raise NoUsbError(msg)
    try:
        proc = await asyncio.create_subprocess_exec(
            str(COMMAND),
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as err:
        raise UsbError(str(err)) from err
    try:
        out, stderr = await asyncio.wait_for(proc.communicate(stdin), timeout_s)
    except TimeoutError:
        # its whole group: a child that holds stdout open would keep the wait going
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
        msg = f"lab-usb {args[0]} timed out after {timeout_s:g} s"
        raise UsbError(msg) from None
    if proc.returncode == 0:
        return out
    # the last line says why, as esptool's `A fatal error occurred: ...` does
    lines = [line for line in stderr.decode(errors="replace").splitlines() if line.strip()]
    why = lines[-1].strip() if lines else f"exit code {proc.returncode}"
    if proc.returncode == NO_LINK:
        raise NoUsbError(why)
    raise UsbError(why)
