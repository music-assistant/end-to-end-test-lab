"""App images, pinned stock firmware, and flashing and restoring against a fake ESPHome device."""

import asyncio
from pathlib import Path

import pytest
from fake_esphome import (
    HOST,
    NEW_BUILD,
    STOCK_BUILD,
    FakeDevice,
    flasher,
    make_image,
    make_pin,
    seal,
    sha,
)

from labctl import firmware, usb
from labctl.firmware import Build, Firmware, load_pins, parse_image, write_pin


def test_parse_image() -> None:
    """An app image gives its chip, flash size, project, ESPHome version and build time."""
    image = parse_image(make_image())
    assert image == firmware.Image("ESP32-S3", 8, "ha-voice-8mb", "2026.11.0b4", STOCK_BUILD)
    assert str(image) == (
        f"ha-voice-8mb for ESP32-S3 with 8 MB flash, ESPHome 2026.11.0b4, built {STOCK_BUILD}"
    )


def test_parse_image_without_one_build_time() -> None:
    """An image without a build time, or with two, has none to check a device against."""
    assert parse_image(make_image(build="")).build == ""
    two = bytearray(make_image())
    two[2000 : 2000 + len(NEW_BUILD)] = NEW_BUILD.encode()
    assert parse_image(seal(two)).build == ""


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\x00" + make_image()[1:],
        # a factory image starts with the bootloader, which has no app description
        make_image()[:32] + b"\x00" * 4 + make_image()[36:],
    ],
)
def test_parse_image_refuses_anything_else(data: bytes) -> None:
    """Data that is no ESP32 app image is refused."""
    with pytest.raises(ValueError, match="not an ESP32 app image"):
        parse_image(data)


def flipped(offset: int) -> bytes:
    """Return the stock image with one bit flipped in the byte at `offset`."""
    data = bytearray(make_image())
    data[offset] ^= 1
    return bytes(data)


@pytest.mark.parametrize(
    ("data", "damage"),
    [
        (make_image()[:3000], "it ends in segment 1 of 2"),
        (make_image()[:4100], "it ends in segment 2 of 2"),
        (make_image()[:4111], "it ends before its checksum"),
        (make_image()[:-1], "it ends before its SHA-256"),
        (flipped(4050), r"its checksum is 0x\w\w, its segments give 0x\w\w"),
        # the header is only in the SHA-256
        (flipped(2), "its SHA-256 does not match"),
    ],
)
def test_parse_image_refuses_a_damaged_image(data: bytes, damage: str) -> None:
    """An image that is cut short, or whose checksum or SHA-256 does not match, is refused."""
    with pytest.raises(ValueError, match=f"^the image is damaged: {damage}$"):
        parse_image(data)


def test_parse_image_without_sha256() -> None:
    """An image whose header appends no SHA-256 needs none, and data after an image is no damage."""
    data = bytearray(make_image()[:-32])
    data[23] = 0
    assert parse_image(bytes(data)) == parse_image(make_image())
    assert parse_image(make_image() + bytes(4096)) == parse_image(make_image())


def test_pin_round_trip(tmp_path: Path) -> None:
    """A pin is written as JSON and image, and loads back as it was."""
    data = make_image()
    pin = write_pin("vpe-1", "https://example.com/stock.ota.bin", sha(data).upper(), data, tmp_path)
    assert pin.sha256 == sha(data)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["vpe-1.bin", "vpe-1.json"]
    assert load_pins(tmp_path) == {"vpe-1": pin}
    assert load_pins(tmp_path / "missing") == {}


@pytest.mark.parametrize(
    ("data", "sha256", "error"),
    [
        (make_image(), "0" * 64, "does not have sha256"),
        (make_image(build=""), sha(make_image(build="")), "no ESPHome build time"),
    ],
)
def test_pin_refused(tmp_path: Path, data: bytes, sha256: str, error: str) -> None:
    """An image with another sha256 or no build time is not pinned."""
    with pytest.raises(ValueError, match=error):
        write_pin("vpe-1", "https://example.com/x.ota.bin", sha256, data, tmp_path)
    assert not list(tmp_path.iterdir())


def test_damaged_pin(tmp_path: Path) -> None:
    """A pin whose image changed after it was written does not load."""
    data = make_image()
    write_pin("vpe-1", "https://example.com/stock.ota.bin", sha(data), data, tmp_path)
    (tmp_path / "vpe-1.bin").write_bytes(make_image(NEW_BUILD))
    with pytest.raises(ValueError, match="vpe-1.json is damaged"):
        load_pins(tmp_path)


async def test_flash() -> None:
    """A flash uploads the image and returns once the device answers on the new build."""
    device = FakeDevice()
    before, after = await flasher(device).flash("vpe-1", make_image(NEW_BUILD))
    assert before is not None and before.time == STOCK_BUILD
    assert after.time == NEW_BUILD
    assert device.uploads == 1


async def test_flash_of_the_running_build() -> None:
    """An image of the build the device runs is not uploaded again."""
    device = FakeDevice()
    before, after = await flasher(device).flash("vpe-1", make_image())
    assert before == after
    assert device.uploads == 0


async def test_flash_needs_a_pin() -> None:
    """A device without stock firmware to go back to is not flashed."""
    device = FakeDevice()
    with pytest.raises(ValueError, match="no pinned stock firmware"):
        await flasher(device, pins={}).flash("vpe-1", make_image(NEW_BUILD))
    assert device.uploads == 0


@pytest.mark.parametrize("force", [False, True])
async def test_flash_needs_a_build_time(force: bool) -> None:
    """An image without ESPHome's build time is not flashed, not even with force."""
    device = FakeDevice()
    with pytest.raises(ValueError, match="no ESPHome build time"):
        await flasher(device).flash("vpe-1", make_image(""), force)
    assert device.uploads == 0


@pytest.mark.parametrize(
    "image",
    [
        make_image(NEW_BUILD, project="home-assistant-voice"),
        make_image(NEW_BUILD, flash_size=4),
        make_image(NEW_BUILD, chip=5),
    ],
)
async def test_flash_of_another_target(image: bytes) -> None:
    """An image for another project, flash size or chip goes only with force."""
    device = FakeDevice()
    flashing = flasher(device)
    with pytest.raises(ValueError, match="--force flashes it anyway"):
        await flashing.flash("vpe-1", image)
    assert device.uploads == 0
    _, after = await flashing.flash("vpe-1", image, force=True)
    assert after.time == NEW_BUILD


async def test_flash_fails_when_the_device_rolls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """A device that comes back on its old build fails the flash."""
    monkeypatch.setattr(firmware, "BACK_TIMEOUT_S", 0.05)
    monkeypatch.setattr(firmware, "BACK_INTERVAL_S", 0.01)
    device = FakeDevice()

    async def rolled_back(host: str, data: bytes) -> None:
        device.uploads += 1

    flashing = Firmware(lambda: ({"vpe-1": make_pin()}, {"vpe-1": HOST}), device.read, rolled_back)
    flashing.reload()
    with pytest.raises(ValueError, match="with the image's build of .*; it runs 26.11.0"):
        await flashing.flash("vpe-1", make_image(NEW_BUILD))


async def test_flash_waits_for_the_image_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """A device that did not answer before the flash is back only once it runs the image."""
    monkeypatch.setattr(firmware, "BACK_INTERVAL_S", 0)
    device = FakeDevice(None)
    # no answer before the upload, then the old firmware once more before it reboots
    answers = iter([None, Build(STOCK_BUILD, "2026.11.0b4", "26.11.0")])

    async def read(host: str) -> Build | None:
        return next(answers, device.build)

    flashing = Firmware(lambda: ({"vpe-1": make_pin()}, {"vpe-1": HOST}), read, device.upload)
    flashing.reload()
    before, after = await flashing.flash("vpe-1", make_image(NEW_BUILD))
    assert before is None
    assert after.time == NEW_BUILD


async def test_flash_over_usb_when_ota_fails() -> None:
    """A device that refuses the OTA upload gets the image over USB."""
    device = FakeDevice(takes_ota=False, has_usb=True)
    _, after = await flasher(device).flash("vpe-1", make_image(NEW_BUILD))
    assert after.time == NEW_BUILD
    assert (device.uploads, device.usb_writes) == (1, 1)


async def test_flash_without_usb_fails_with_the_ota_failure() -> None:
    """A device without USB that refuses the OTA upload fails the flash with the OTA failure."""
    device = FakeDevice(takes_ota=False)
    with pytest.raises(ValueError) as failure:
        await flasher(device).flash("vpe-1", make_image(NEW_BUILD))
    assert str(failure.value) == (
        "uploading to 10.50.0.86 failed: the device refused the update: the device requires OTA"
        " encryption"
    )


async def test_flash_fails_when_usb_fails_too() -> None:
    """A flash that fails over OTA and over USB says why for both."""
    device = FakeDevice(takes_ota=False)

    async def usb_fails(device_id: str, data: bytes) -> None:
        raise usb.UsbError("A fatal error occurred: Failed to connect to ESP32-S3")

    flashing = Firmware(
        lambda: ({"vpe-1": make_pin()}, {"vpe-1": HOST}), device.read, device.upload, usb_fails
    )
    flashing.reload()
    with pytest.raises(
        ValueError,
        match="requires OTA encryption; flashing over USB failed: A fatal error occurred",
    ):
        await flashing.flash("vpe-1", make_image(NEW_BUILD))


async def test_flash_of_the_running_build_skips_usb() -> None:
    """A device that runs the image's build already gets it over neither route."""
    device = FakeDevice(takes_ota=False, has_usb=True)
    await flasher(device).flash("vpe-1", make_image())
    assert (device.uploads, device.usb_writes) == (0, 0)


async def test_restore_of_a_device_on_stock() -> None:
    """A device that runs its stock build only gets checked."""
    device = FakeDevice()
    steps: list[str] = []
    assert await flasher(device).restore("vpe-1", steps.append) is None
    assert device.uploads == 0
    assert steps == ["checking its firmware, try 1 of 3"]


@pytest.mark.parametrize("build", [NEW_BUILD, None])
async def test_restore_flashes_stock(build: str | None) -> None:
    """A device on another build, or that does not answer, gets its stock image back."""
    device = FakeDevice(build)
    steps: list[str] = []
    assert await flasher(device).restore("vpe-1", steps.append) is None
    assert device.uploads == 1
    assert device.build is not None and device.build.time == STOCK_BUILD
    assert steps == [
        "checking its firmware, try 1 of 3",
        "restoring its stock firmware, try 1 of 3",
        "checking it keeps its stock firmware, try 1 of 3",
    ]


async def test_restore_asks_for_the_build_again_after_the_flash() -> None:
    """After the flash the device is asked for its build once more, to check it kept stock."""
    device = FakeDevice(NEW_BUILD)
    events: list[str] = []

    async def read(host: str) -> Build | None:
        build = await device.read(host)
        events.append(f"runs {build and build.time}")
        return build

    flashing = Firmware(lambda: ({"vpe-1": make_pin()}, {"vpe-1": HOST}), read, device.upload)
    flashing.reload()
    assert await flashing.restore("vpe-1", events.append) is None
    assert events == [
        "checking its firmware, try 1 of 3",
        f"runs {NEW_BUILD}",
        "restoring its stock firmware, try 1 of 3",
        f"runs {STOCK_BUILD}",
        "checking it keeps its stock firmware, try 1 of 3",
        f"runs {STOCK_BUILD}",
    ]


async def test_restore_tries_again_after_a_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    """A device that boots its old build again while the check waits fails that try."""
    monkeypatch.setattr(firmware, "RESTORE_RETRY_S", 0)
    monkeypatch.setattr(firmware, "CONFIRM_S", 0.05)
    device = FakeDevice(NEW_BUILD)
    before = device.build
    steps: list[str] = []

    def report(step: str) -> None:
        steps.append(step)
        # a reset within the check's wait boots the image the device ran before the flash
        if step == "checking it keeps its stock firmware, try 1 of 3":
            asyncio.get_running_loop().call_later(0.01, setattr, device, "build", before)

    assert await flasher(device).restore("vpe-1", report) is None
    assert device.uploads == 2
    assert device.build is not None and device.build.time == STOCK_BUILD
    assert steps[3] == (
        "try 1 of 3 failed, next in 0 s: 0.05 s after the flash it runs 26.11.0, ESPHome"
        f" 2026.11.0b4, built {NEW_BUILD}"
    )


@pytest.mark.parametrize(
    ("build", "runs"),
    [
        (NEW_BUILD, f"26.11.0, ESPHome 2026.11.0b4, built {NEW_BUILD}"),
        (None, "nothing that answers"),
    ],
)
async def test_restore_gives_up_when_the_device_keeps_rolling_back(
    monkeypatch: pytest.MonkeyPatch, build: str | None, runs: str
) -> None:
    """A device that boots another build, or none, while every check waits fails the restore."""
    monkeypatch.setattr(firmware, "RESTORE_RETRY_S", 0)
    monkeypatch.setattr(firmware, "CONFIRM_S", 0.05)
    device = FakeDevice(build)
    before = device.build

    def report(step: str) -> None:
        if step.startswith("checking it keeps"):
            asyncio.get_running_loop().call_later(0.01, setattr, device, "build", before)

    failure = await flasher(device).restore("vpe-1", report)
    assert failure == f"0.05 s after the flash it runs {runs}"
    assert device.uploads == 3


async def test_restore_tries_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed try is followed by another, up to the third."""
    monkeypatch.setattr(firmware, "RESTORE_RETRY_S", 0)
    device = FakeDevice(NEW_BUILD, failures=2)
    steps: list[str] = []
    assert await flasher(device).restore("vpe-1", steps.append) is None
    assert device.uploads == 3
    assert "try 2 of 3 failed, next in 0 s: uploading to 10.50.0.86 failed" in steps[-4]


async def test_restore_gives_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """After three failed tries the restore returns the last failure."""
    monkeypatch.setattr(firmware, "RESTORE_RETRY_S", 0)
    device = FakeDevice(NEW_BUILD, failures=3)
    failure = await flasher(device).restore("vpe-1", lambda step: None)
    assert failure == "uploading to 10.50.0.86 failed: connection refused"
    assert device.uploads == 3


async def test_restore_over_usb() -> None:
    """A device whose stock firmware takes no OTA upload gets it back over USB."""
    device = FakeDevice(NEW_BUILD, takes_ota=False, has_usb=True)
    assert await flasher(device).restore("vpe-1", lambda step: None) is None
    assert device.usb_writes == 1
    assert device.build is not None and device.build.time == STOCK_BUILD


async def test_restore_of_a_device_without_pin() -> None:
    """A device without a pin has nothing to restore."""
    device = FakeDevice(NEW_BUILD)
    assert await flasher(device, pins={}).restore("vpe-1", lambda step: None) is None
    assert device.uploads == 0
