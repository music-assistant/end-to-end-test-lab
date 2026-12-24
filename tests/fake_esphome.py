"""Fakes of ESPHome devices and their app images, for the firmware and labd tests."""

import asyncio
import hashlib
import struct

from labctl import firmware, ota, usb
from labctl.firmware import Build, Firmware, Pin, parse_image

HOST = "10.50.0.86"
STOCK_BUILD = "2026-11-13 21:34:54 +0000"
NEW_BUILD = "2026-12-18 13:52:28 +0000"


def make_image(
    build: str = STOCK_BUILD, project: str = "ha-voice-8mb", flash_size: int = 3, chip: int = 9
) -> bytes:
    """Return an ESP32 app image as ESPHome builds it, with its build time among the data.

    It has two segments, 4000 bytes at 32 and 64 at 4040, its checksum at 4111 and its SHA-256 at
    4112.
    """
    data = bytearray(4144)
    data[0] = firmware.IMAGE_MAGIC
    data[1] = 2
    data[3] = flash_size << 4
    struct.pack_into("<H", data, 12, chip)
    # a SHA-256 follows the checksum
    data[23] = 1
    struct.pack_into("<II", data, 24, 0x3C000020, 4000)
    struct.pack_into("<I", data, 32, firmware.APP_DESC_MAGIC)
    data[48:59] = b"2026.11.0b4"
    data[80 : 80 + len(project)] = project.encode()
    data[1000 : 1000 + len(build)] = build.encode()
    struct.pack_into("<II", data, 4032, 0x40370000, 64)
    data[4040:4104] = bytes(range(1, 65))
    return seal(data)


def seal(image: bytes | bytearray) -> bytes:
    """Return an app image with the checksum, and the SHA-256 when it has one, of its segments."""
    data = bytearray(image)
    offset, checksum = 24, 0xEF
    for _ in range(data[1]):
        size = struct.unpack_from("<I", data, offset + 4)[0]
        offset += 8
        for byte in data[offset : offset + size]:
            checksum ^= byte
        offset += size
    offset |= 15
    data[offset] = checksum
    if data[23] == 1:
        data[offset + 1 : offset + 33] = hashlib.sha256(data[: offset + 1]).digest()
    return bytes(data)


def sha(data: bytes) -> str:
    """Return the sha256 of `data`."""
    return hashlib.sha256(data).hexdigest()


def make_pin(build: str = STOCK_BUILD) -> Pin:
    """Return the pin of a stock image."""
    data = make_image(build)
    return Pin("https://example.com/stock.ota.bin", sha(data), parse_image(data), data)


class FakeDevice:
    """An ESPHome device that runs whatever image it got last, and can fail uploads."""

    def __init__(
        self,
        build: str | None = STOCK_BUILD,
        failures: int = 0,
        takes_ota: bool = True,
        has_usb: bool = False,
    ) -> None:
        """Run `build`, or answer nothing on the API; fail the first `failures` uploads.

        Without `takes_ota` it refuses every OTA upload; with `has_usb` it takes images over USB.
        """
        self.build = None if build is None else Build(build, "2026.11.0b4", "26.11.0")
        self.failures = failures
        self.takes_ota = takes_ota
        self.has_usb = has_usb
        self.uploads = 0
        self.usb_writes = 0
        # set to hold uploads until it is set
        self.gate: asyncio.Event | None = None

    async def read(self, host: str) -> Build | None:
        """Report the build it runs."""
        assert host == HOST
        return self.build

    async def upload(self, host: str, data: bytes) -> None:
        """Take an image and run it, unless this upload fails."""
        self.uploads += 1
        if self.gate is not None:
            await self.gate.wait()
        if self.failures:
            self.failures -= 1
            raise OSError("connection refused")
        if not self.takes_ota:
            raise ota.OtaError("the device refused the update: the device requires OTA encryption")
        self._run(data)

    async def usb_flash(self, device_id: str, data: bytes) -> None:
        """Take an image over USB and run it; raise NoUsbError without USB."""
        assert device_id == "vpe-1"
        if not self.has_usb:
            raise usb.NoUsbError("device:vpe-1 has no serial link in /etc/lab/devices")
        self.usb_writes += 1
        self._run(data)

    def _run(self, data: bytes) -> None:
        """Run an image."""
        image = parse_image(data)
        self.build = Build(image.build, image.esphome)


def flasher(device: FakeDevice, pins: dict[str, Pin] | None = None) -> Firmware:
    """Return a Firmware on `device` as `vpe-1`, with the stock pin unless `pins` says otherwise."""
    pinned = {"vpe-1": make_pin()} if pins is None else pins
    flashing = Firmware(
        lambda: (pinned, {"vpe-1": HOST}), device.read, device.upload, device.usb_flash
    )
    flashing.reload()
    return flashing
