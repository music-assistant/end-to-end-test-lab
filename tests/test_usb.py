"""Partition tables of ESP32 devices, and flashing and resetting them through labd's USB command."""

import hashlib
from pathlib import Path

import pytest

from labctl import usb
from labctl.usb import APP, DATA, Partition, boot_partitions, parse_partitions

# what the helper reads at 0x8000
TABLE_SIZE = 0xC00
NVS = Partition("nvs", DATA, 0x02, 0x9000, 0x5000)
OTADATA = Partition("otadata", DATA, 0x00, 0xE000, 0x2000)
FACTORY = Partition("factory", APP, 0x00, 0x10000, 0x100000)
APP0 = Partition("app0", APP, 0x10, 0x110000, 0x300000)
APP1 = Partition("app1", APP, 0x11, 0x410000, 0x300000)
IMAGE = b"\xe9" + bytes(4095)


def make_table(*partitions: Partition) -> bytes:
    """Return a partition table as ESP-IDF writes it: its entries, their MD5, then erased flash."""
    entries = b"".join(
        usb.ENTRY.pack(b"\xaa\x50", p.kind, p.subtype, p.offset, p.size, p.label.encode(), 0)
        for p in partitions
    )
    md5 = b"\xeb\xeb" + b"\xff" * 14 + hashlib.md5(entries).digest()
    return (entries + md5).ljust(TABLE_SIZE, b"\xff")


def test_parse_partitions() -> None:
    """A table gives its entries up to its MD5."""
    assert parse_partitions(make_table(NVS, OTADATA, APP0, APP1)) == [NVS, OTADATA, APP0, APP1]


@pytest.mark.parametrize(
    ("table", "error"),
    [
        (b"\xff" * TABLE_SIZE, "the flash holds no partition table"),
        (b"\x00" * TABLE_SIZE, "the partition table has no valid entry at byte 0"),
        (make_table(NVS)[:32] + b"\x00" * 32, "the partition table has no valid entry at byte 32"),
    ],
)
def test_parse_partitions_refuses_anything_else(table: bytes, error: str) -> None:
    """Erased flash or anything else than a partition table is refused."""
    with pytest.raises(usb.UsbError, match=error):
        parse_partitions(table)


@pytest.mark.parametrize(
    ("partitions", "app"),
    [((NVS, OTADATA, APP0, APP1), APP0), ((NVS, OTADATA, FACTORY, APP0, APP1), FACTORY)],
)
def test_boot_partitions(partitions: tuple[Partition, ...], app: Partition) -> None:
    """With blank otadata the bootloader boots the factory app, or ota_0 without one."""
    assert boot_partitions(partitions) == (app, OTADATA)


@pytest.mark.parametrize(
    ("partitions", "error"),
    [
        ((NVS, OTADATA, APP1), "no factory or ota_0 app partition"),
        ((NVS, FACTORY), "no otadata partition"),
    ],
)
def test_boot_partitions_refused(partitions: tuple[Partition, ...], error: str) -> None:
    """A table without the app partition to boot, or without otadata, is refused."""
    with pytest.raises(usb.UsbError, match=error):
        boot_partitions(partitions)


async def test_flash(usb_command: Path) -> None:
    """A flash writes the image to the app partition the device boots, as its table says."""
    usb_command.with_name("table").write_bytes(make_table(NVS, OTADATA, APP0, APP1))
    await usb.flash("vpe-1", IMAGE)
    assert _calls(usb_command) == ["partitions vpe-1", "flash vpe-1 0x110000 0xe000 0x2000"]
    assert usb_command.with_name("image").read_bytes() == IMAGE


async def test_flash_of_an_image_too_large(usb_command: Path) -> None:
    """An image larger than the app partition is not written."""
    small = Partition("app0", APP, 0x10, 0x10000, 0x1000)
    usb_command.with_name("table").write_bytes(make_table(OTADATA, small))
    with pytest.raises(usb.UsbError, match="4097 bytes, more than the 4096 of app partition app0"):
        await usb.flash("vpe-1", IMAGE + b"\0")
    assert _calls(usb_command) == ["partitions vpe-1"]


async def test_reset(usb_command: Path) -> None:
    """A reset asks the helper to reset the device."""
    await usb.reset("vpe-1")
    assert _calls(usb_command) == ["reset vpe-1"]


async def test_device_without_serial_link(usb_command: Path) -> None:
    """The helper's exit code for a device without a serial link means no USB."""
    usb_command.with_name("fail").write_text(
        "3 device:vpe-1 has no serial link in /etc/lab/devices\n"
    )
    with pytest.raises(usb.NoUsbError, match="^device:vpe-1 has no serial link"):
        await usb.reset("vpe-1")


async def test_failed_command(usb_command: Path) -> None:
    """Any other failure is a USB failure, with the last line the helper wrote."""
    usb_command.with_name("fail").write_text(
        "1 A fatal error occurred: Failed to connect to ESP32-S3: No serial data received.\n"
    )
    with pytest.raises(usb.UsbError) as failure:
        await usb.reset("vpe-1")
    assert not isinstance(failure.value, usb.NoUsbError)
    assert str(failure.value).startswith("A fatal error occurred: Failed to connect")


async def test_command_that_hangs(usb_command: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A command that does not finish in time is killed and fails."""
    monkeypatch.setattr(usb, "TIMEOUT_S", 0.2)
    usb_command.write_text("#!/bin/sh\nsleep 30\n")
    with pytest.raises(usb.UsbError, match="lab-usb reset timed out after 0.2 s"):
        await usb.reset("vpe-1")


async def test_without_command() -> None:
    """Without labd's USB command no device has USB."""
    with pytest.raises(usb.NoUsbError, match="labd has no USB command"):
        await usb.reset("vpe-1")


def _calls(command: Path) -> list[str]:
    """Return the calls the USB command got, oldest first."""
    return command.with_name("calls").read_text().splitlines()
