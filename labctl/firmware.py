"""Firmware of the bench's ESPHome devices: app images, pinned stock firmware, and flashing.

A device with a pin gets its stock firmware back once its last lease ends: labd keeps it from new
leases, asks it for its build, and flashes the pinned image when it runs another one. A flash goes
over OTA, and over USB when the OTA upload fails and the device has USB. The pins sit on labd's own
host, out of reach of the sessions: `<device>.json` with the image's URL and sha256, next to the
image itself as `<device>.bin`.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import operator
import os
import re
import struct
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.request import urlopen

from labctl import ota, usb

PIN_DIR = Path("/etc/lab/firmware")
HTTP_TIMEOUT_S = 60
# the largest image a device gets flashed with; an ESPHome app partition is far smaller
MAX_IMAGE_BYTES = 16 * 1024 * 1024
IMAGE_MAGIC = 0xE9
# an app image: its header, then each segment's load address and size before its data, then a
# checksum of the segments' data and, when the header says so, a SHA-256 of all before it
IMAGE_HEADER_BYTES = 24
SEGMENT_HEADER = struct.Struct("<II")
CHECKSUM_SEED = 0xEF
# esp_app_desc_t, at the start of an app image's first segment
APP_DESC_MAGIC = 0xABCD5432
# esp_chip_id_t in the image header
CHIPS = {
    0: "ESP32",
    2: "ESP32-S2",
    5: "ESP32-C3",
    9: "ESP32-S3",
    12: "ESP32-C2",
    13: "ESP32-C6",
    16: "ESP32-H2",
    18: "ESP32-P4",
}
# ESPHome compiles its build time into the firmware, and the device reports it as its build
BUILD_TIME = re.compile(rb"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d{4}")
# how long a flashed device may take to answer on its API with its new build
BACK_TIMEOUT_S = 120.0
BACK_INTERVAL_S = 2.0
# ESPHome keeps an image from an OTA update only once it ran `boot_is_good_after` (60 s by
# default); a reset before then boots the previous image
CONFIRM_S = 65.0
RESTORE_TRIES = 3
RESTORE_RETRY_S = 60.0
LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class Image:
    """What an ESP32 app image, the kind an OTA update takes, is built for."""

    chip: str
    flash_mb: int
    # the name of the ESPHome config it was built from, without the MAC suffix of a device's name
    project: str
    esphome: str
    # ESPHome's build time; empty when the image has none
    build: str

    @property
    def target(self) -> tuple[str, int, str]:
        """Return the chip, flash size and project the image is built for."""
        return self.chip, self.flash_mb, self.project

    def __str__(self) -> str:
        """Describe the image in one line."""
        built = f", built {self.build}" if self.build else ""
        return (
            f"{self.project} for {self.chip} with {self.flash_mb} MB flash, ESPHome {self.esphome}"
            f"{built}"
        )


@dataclass(frozen=True)
class Build:
    """The firmware a device reports on its API."""

    time: str
    esphome: str
    # the project version, such as 26.11.0; empty for a firmware without a project
    version: str = ""

    def __str__(self) -> str:
        """Describe the build in one line."""
        version = f"{self.version}, " if self.version else ""
        return f"{version}ESPHome {self.esphome}, built {self.time}"


@dataclass(frozen=True)
class Pin:
    """A device's stock firmware: where its image came from, and the image."""

    url: str
    sha256: str
    image: Image
    data: bytes


def parse_image(data: bytes) -> Image:
    """Read what an ESP32 app image is built for.

    Raises ValueError for anything else, and for a damaged image: cut short, or with a checksum or
    SHA-256 that does not match.
    """
    if len(data) < 112 or data[0] != IMAGE_MAGIC or _word(data, 32) != APP_DESC_MAGIC:
        msg = "not an ESP32 app image, such as ESPHome's .ota.bin"
        raise ValueError(msg)
    damage = _damage(data)
    if damage:
        msg = f"the image is damaged: {damage}"
        raise ValueError(msg)
    chip = struct.unpack_from("<H", data, 12)[0]
    builds = set(BUILD_TIME.findall(data))
    return Image(
        chip=CHIPS.get(chip, f"chip {chip}"),
        flash_mb=1 << (data[3] >> 4),
        project=_text(data[80:112]),
        esphome=_text(data[48:80]),
        build=builds.pop().decode() if len(builds) == 1 else "",
    )


def download(url: str) -> bytes:
    """Return the file at `url`."""
    with urlopen(url, timeout=HTTP_TIMEOUT_S) as response:
        data: bytes = response.read()
    return data


def load_pins(directory: Path = PIN_DIR) -> dict[str, Pin]:
    """Return the pinned stock firmware by device id; raises ValueError for a damaged pin."""
    pins = {}
    for path in sorted(directory.glob("*.json")):
        try:
            meta = json.loads(path.read_text())
            data = path.with_suffix(".bin").read_bytes()
            pins[path.stem] = _pin(meta["url"], meta["sha256"], data)
        except (OSError, KeyError, ValueError) as err:
            msg = f"pin {path} is damaged: {err}"
            raise ValueError(msg) from err
    return pins


def write_pin(device_id: str, url: str, sha256: str, data: bytes, directory: Path = PIN_DIR) -> Pin:
    """Pin an image as a device's stock firmware.

    Raises ValueError for an image whose sha256 differs, that is no ESP32 app image or a damaged
    one, or that has no ESPHome build time to check the device's build against.
    """
    pin = _pin(url, sha256, data)
    directory.mkdir(mode=0o700, exist_ok=True)
    _replace(directory / f"{device_id}.bin", data)
    _replace(
        directory / f"{device_id}.json",
        json.dumps({"url": url, "sha256": pin.sha256}, indent=2).encode(),
    )
    return pin


class Firmware:
    """Flash the devices that have a pin, and bring them back to their stock firmware."""

    def __init__(
        self,
        wiring: Callable[[], tuple[Mapping[str, Pin], Mapping[str, str]]],
        build: Callable[[str], Awaitable[Build | None]],
        upload: Callable[[str, bytes], Awaitable[None]] = ota.upload,
        usb_flash: Callable[[str, bytes], Awaitable[None]] = usb.flash,
    ) -> None:
        """Start without pins; `reload` reads them.

        `wiring` returns the pins and the ESPHome host of the devices, by device id. `build` returns
        the build the device at a host reports, or None when it does not answer; it raises OSError
        when the lab cannot ask it, such as without its API key. `upload` sends an image to a host
        over OTA, and `usb_flash` writes one to a device id over USB.
        """
        self._wiring = wiring
        self._build = build
        self._upload = upload
        self._usb_flash = usb_flash
        self._pins: dict[str, Pin] = {}
        self._hosts: dict[str, str] = {}
        # one flash or restore at a time per device
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    @property
    def pinned(self) -> frozenset[str]:
        """Return the ids of the devices with a pin and a host."""
        return frozenset(self._pins)

    def reload(self) -> None:
        """Read the pins and hosts again; raises ValueError for a damaged pin."""
        pins, hosts = self._wiring()
        self._pins = {device_id: pin for device_id, pin in pins.items() if device_id in hosts}
        self._hosts = dict(hosts)

    async def flash(
        self, device_id: str, data: bytes, force: bool = False
    ) -> tuple[Build | None, Build]:
        """Flash an app image onto a device; return the builds it ran and runs.

        The first is None when the device did not answer before the flash. It goes over OTA, and
        over USB when the OTA upload fails and the device has USB. Only a device with a pin gets
        flashed, since only that gets its stock firmware back, and only with an image that carries
        ESPHome's build time. An image for another chip, flash size or project than the pinned one
        is refused unless `force`. A device that runs the image's build already is left as it is.
        Raises ValueError for a refused image and for a failed flash.
        """
        pin = self._pins.get(device_id)
        if pin is None:
            msg = f"device:{device_id} has no pinned stock firmware to go back to, so no flash"
            raise ValueError(msg)
        image = parse_image(data)
        if not image.build:
            msg = (
                "the image has no ESPHome build time, so the lab cannot tell when the device"
                " runs it"
            )
            raise ValueError(msg)
        if not force and image.target != pin.image.target:
            msg = (
                f"the image is {image}, but the stock firmware of device:{device_id} is"
                f" {pin.image}; --force flashes it anyway"
            )
            raise ValueError(msg)
        host = self._hosts[device_id]
        async with self._locks[device_id]:
            before = await self._running(host)
            after = await self._flash(device_id, host, data, image, before)
        LOGGER.info("device:%s ran %s, runs %s", device_id, before, after)
        return before, after

    async def restore(self, device_id: str, report: Callable[[str], None]) -> str | None:
        """Bring a device back to its stock firmware; return why that failed, or None.

        It asks the device for its build and flashes the pinned image when it runs another one, in
        up to `RESTORE_TRIES` tries `RESTORE_RETRY_S` apart. A device without a pin needs nothing.
        `report` gets each step.
        """
        pin = self._pins.get(device_id)
        if pin is None:
            return None
        host = self._hosts[device_id]
        failure = ""
        for attempt in range(1, RESTORE_TRIES + 1):
            tries = f"try {attempt} of {RESTORE_TRIES}"
            async with self._locks[device_id]:
                report(f"checking its firmware, {tries}")
                try:
                    build = await self._running(host)
                    if build is not None and build.time == pin.image.build:
                        LOGGER.info("device:%s runs its stock firmware: %s", device_id, build)
                        return None
                    report(f"restoring its stock firmware, {tries}")
                    LOGGER.info(
                        "device:%s runs %s, restoring its stock firmware",
                        device_id,
                        build or "nothing that answers",
                    )
                    await self._flash(device_id, host, pin.data, pin.image, build)
                    report(f"checking it keeps its stock firmware, {tries}")
                    after = await self._kept(host, pin.image)
                except ValueError as err:
                    failure = str(err)
                    LOGGER.warning("restoring device:%s failed, %s: %s", device_id, tries, failure)
                else:
                    LOGGER.info("device:%s runs its stock firmware again: %s", device_id, after)
                    return None
            if attempt < RESTORE_TRIES:
                report(f"{tries} failed, next in {RESTORE_RETRY_S:g} s: {failure}")
                await asyncio.sleep(RESTORE_RETRY_S)
        return failure

    async def _flash(
        self, device_id: str, host: str, data: bytes, image: Image, before: Build | None
    ) -> Build:
        """Flash an image unless the device runs it already; return the build it comes back on.

        It uploads the image to the device's ESPHome `host` over OTA, and writes it over USB when
        that fails and the device has USB. Raises ValueError when the image does not get onto the
        device, or the device does not come back on the image's build.
        """
        if before is not None and before.time == image.build:
            return before
        try:
            await self._upload(host, data)
        except (ota.OtaError, OSError, TimeoutError) as err:
            failure = f"uploading to {host} failed: {err}"
            try:
                await self._usb_flash(device_id, data)
            except usb.NoUsbError:
                raise ValueError(failure) from err
            except usb.UsbError as usb_err:
                msg = f"{failure}; flashing over USB failed: {usb_err}"
                raise ValueError(msg) from usb_err
            LOGGER.info("device:%s took the image over USB; %s", device_id, failure)
        return await self._back(host, image)

    async def _back(self, host: str, image: Image) -> Build:
        """Wait until the device answers on its API with the image's build."""
        build: Build | None = None
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(BACK_TIMEOUT_S):
                # the old firmware can still answer in the moment before it reboots
                while (build := await self._running(host)) is None or build.time != image.build:
                    await asyncio.sleep(BACK_INTERVAL_S)
                return build
        runs = f"; it runs {build}" if build is not None else ""
        msg = (
            f"{host} did not answer on its API with the image's build of {image.build}"
            f" within {BACK_TIMEOUT_S:g} s{runs}"
        )
        raise ValueError(msg)

    async def _kept(self, host: str, image: Image) -> Build:
        """Return the build a device runs `CONFIRM_S` after a flash.

        Raises ValueError when that is not the image's build, or the device does not answer.
        """
        await asyncio.sleep(CONFIRM_S)
        build = await self._running(host)
        if build is None or build.time != image.build:
            msg = f"{CONFIRM_S:g} s after the flash it runs {build or 'nothing that answers'}"
            raise ValueError(msg)
        return build

    async def _running(self, host: str) -> Build | None:
        """Return the build a device reports, or None; raises ValueError when it cannot be asked."""
        try:
            return await self._build(host)
        except OSError as err:
            msg = f"cannot ask {host} for its build: {err}"
            raise ValueError(msg) from err


def _damage(data: bytes) -> str:
    """Return what is wrong with an app image's segments, checksum or SHA-256; empty if nothing."""
    count = data[1]
    offset = IMAGE_HEADER_BYTES
    checksum = CHECKSUM_SEED
    for segment in range(1, count + 1):
        start = offset + SEGMENT_HEADER.size
        if start > len(data) or (end := start + _word(data, start - 4)) > len(data):
            return f"it ends in segment {segment} of {count}"
        checksum = functools.reduce(operator.xor, data[start:end], checksum)
        offset = end
    # the checksum is the last byte of a 16-byte block
    offset |= 15
    if offset >= len(data):
        return "it ends before its checksum"
    if data[offset] != checksum:
        return f"its checksum is {data[offset]:#04x}, its segments give {checksum:#04x}"
    # hash_appended, the header's last byte
    if data[IMAGE_HEADER_BYTES - 1] == 1:
        digest = data[offset + 1 : offset + 33]
        if len(digest) < 32:
            return "it ends before its SHA-256"
        if hashlib.sha256(data[: offset + 1]).digest() != digest:
            return "its SHA-256 does not match"
    # a secure boot signature block can follow
    return ""


def _pin(url: str, sha256: str, data: bytes) -> Pin:
    """Check an image against its sha256 and read it; raises ValueError as `write_pin` does."""
    if hashlib.sha256(data).hexdigest() != sha256.lower():
        msg = f"the image does not have sha256 {sha256}"
        raise ValueError(msg)
    image = parse_image(data)
    if not image.build:
        msg = "the image has no ESPHome build time to check a device's build against"
        raise ValueError(msg)
    return Pin(url, sha256.lower(), image, data)


def _replace(path: Path, data: bytes) -> None:
    """Write a file in one step, through a temp file."""
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _text(field: bytes) -> str:
    """Return a NUL-padded text field of an image."""
    return field.split(b"\0", 1)[0].decode(errors="replace")


def _word(data: bytes, offset: int) -> int:
    """Return the little-endian 32-bit word at `offset`."""
    word: int = struct.unpack_from("<I", data, offset)[0]
    return word
