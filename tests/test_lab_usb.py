"""The host's lab-usb helper: its arguments, a device's serial link, and the esptool it runs."""

import subprocess
from pathlib import Path

import pytest

from labctl.config import REPO_ROOT

HELPER = REPO_ROOT / "deploy" / "v2" / "lab-usb"
LINK = "/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_A0:B1:C2:D3:E4:F5-if00"
DEVICES = f"""\
audio /dev/snd/by-id/usb-BEHRINGER_UMC1820_AA76BBE1-00
device:vpe-1 {LINK}
# device:aux-1 /dev/serial/by-id/usb-1a86_USB_Single_Serial_5A7B0123456-if00
device:appletv-1 /dev/snd/by-id/usb-MACROSILICON_UGREEN_25854-02
"""
IMAGE = b"\xe9" + bytes(4095)
TABLE = bytes(range(256)) * 12
# esptool's own arguments before its command
ESPTOOL = "--port /dev/ttyACM0 --baud 460800 --before default-reset --after hard-reset"


def lab_usb(
    tmp_path: Path, script: str, devices: str = DEVICES, stdin: bytes = b""
) -> subprocess.CompletedProcess[bytes]:
    """Run `script` with the helper's functions, DEVICES `devices` and fakes of what it runs.

    The fake esptool appends its arguments to `esptool`, writes `table` where `read-flash` reads
    to, and keeps what `write-flash` gets as `otadata` and `image`; with a file `esptool-fails` it
    prints that and fails instead. Only LINK leads to a port.
    """
    (tmp_path / "devices").write_text(devices)
    (tmp_path / "table").write_bytes(TABLE)
    (tmp_path / "esptool").touch()
    fakes = f"""
DEVICES="{tmp_path}/devices"; LOCKS="{tmp_path}"; ESPTOOL=esptool
flock() {{ :; }}
sleep() {{ :; }}
device_node() {{ [ "$1" = "{LINK}" ] && echo /dev/ttyACM0; }}
esptool() {{
  echo "$*" >> "{tmp_path}/esptool"
  if [ -f "{tmp_path}/esptool-fails" ]; then cat "{tmp_path}/esptool-fails"; return 2; fi
  shift 8
  case "$1" in
    read-flash) cp "{tmp_path}/table" "$4" ;;
    write-flash) cp "$3" "{tmp_path}/otadata"; cp "$5" "{tmp_path}/image" ;;
  esac
}}
"""
    return subprocess.run(
        ["bash", "-c", f'source "$1"; {fakes}{script}', "bash", HELPER],
        input=stdin,
        capture_output=True,
        check=False,
    )


def esptool_calls(tmp_path: Path) -> list[str]:
    """Return the calls the fake esptool got, oldest first."""
    return (tmp_path / "esptool").read_text().splitlines()


def test_serial_link(tmp_path: Path) -> None:
    """A device's port is the serial link of its line."""
    assert lab_usb(tmp_path, "serial_link vpe-1").stdout.decode() == f"{LINK}\n"


@pytest.mark.parametrize(
    ("device", "devices"),
    [("appletv-1", DEVICES), ("aux-1", DEVICES), ("sonos-1", DEVICES), ("vpe-1", "")],
)
def test_no_serial_link(tmp_path: Path, device: str, devices: str) -> None:
    """A device with no line, or only other hardware or a commented one, has no serial link."""
    result = lab_usb(tmp_path, f"serial_link {device}", devices)
    assert (result.returncode, result.stdout) == (3, b"")
    assert f"device:{device} has no serial link in" in result.stderr.decode()


def test_no_serial_link_without_devices_file(tmp_path: Path) -> None:
    """A host without the devices file has no serial link at all."""
    result = lab_usb(tmp_path, f'DEVICES="{tmp_path}/missing"; serial_link vpe-1')
    assert result.returncode == 3


@pytest.mark.parametrize(
    ("devices", "error"),
    [
        (
            f"{DEVICES}device:vpe-1 /dev/serial/by-id/usb-other-if00\n",
            "device:vpe-1 has more than one serial link",
        ),
        ("device:vpe-1 /dev/serial/by-id/../../ttyS0\n", "bad device path"),
    ],
)
def test_bad_serial_link(tmp_path: Path, devices: str, error: str) -> None:
    """Two serial links of a device, or a link outside /dev/serial/by-id, are refused."""
    result = lab_usb(tmp_path, "serial_link vpe-1", devices)
    assert result.returncode == 1
    assert error in result.stderr.decode()


def test_partitions(tmp_path: Path) -> None:
    """`partitions` prints the table esptool reads, and only that."""
    result = lab_usb(tmp_path, "main partitions vpe-1")
    assert result.returncode == 0, result.stderr
    assert result.stdout == TABLE
    [call] = esptool_calls(tmp_path)
    assert call.startswith(f"{ESPTOOL} read-flash 0x8000 0xc00 ")


def test_flash(tmp_path: Path) -> None:
    """`flash` writes the image at the app offset, and erased flash over otadata, in one go."""
    result = lab_usb(tmp_path, "main flash vpe-1 0x110000 0xe000 0x2000", stdin=IMAGE)
    assert result.returncode == 0, result.stderr
    [call] = esptool_calls(tmp_path)
    assert call.startswith(f"{ESPTOOL} write-flash 0xe000 ")
    assert " 0x110000 " in call
    assert (tmp_path / "image").read_bytes() == IMAGE
    assert (tmp_path / "otadata").read_bytes() == b"\xff" * 0x2000


def test_reset(tmp_path: Path) -> None:
    """`reset` resets the chip through esptool, by a command that only reads."""
    assert lab_usb(tmp_path, "main reset vpe-1").returncode == 0
    assert esptool_calls(tmp_path) == [f"{ESPTOOL} read-mac"]


def test_esptool_fails(tmp_path: Path) -> None:
    """A failing esptool fails the helper with exit code 1, its reason on the last line."""
    (tmp_path / "esptool-fails").write_text(
        "esptool v5.7.0\nSerial port /dev/ttyACM0:\nConnecting......\n"
        "ERROR: A fatal error occurred: Failed to connect to ESP32-S3: No serial data received.\n"
        "For troubleshooting steps visit: https://docs.espressif.com/projects/esptool\n"
    )
    result = lab_usb(tmp_path, "main partitions vpe-1")
    assert (result.returncode, result.stdout) == (1, b"")
    assert result.stderr.decode().splitlines()[-1] == (
        "A fatal error occurred: Failed to connect to ESP32-S3: No serial data received."
    )


@pytest.mark.parametrize(
    ("command", "error"),
    [
        ("", "usage"),
        ("erase vpe-1", "usage"),
        ("partitions", "bad device id"),
        ("reset ../vpe-1", "bad device id"),
        ("reset VPE-1", "bad device id"),
        ("partitions vpe-1 0x8000", "usage"),
        ("flash vpe-1 0x10000 0xe000", "usage"),
        # the bootloader and the partition table stay
        ("flash vpe-1 0x0 0xe000 0x2000", "bad app offset"),
        ("flash vpe-1 0x8000 0xe000 0x2000", "bad app offset"),
        ("flash vpe-1 0x10000 0x8000 0x2000", "bad otadata offset"),
        ("flash vpe-1 0x18000 0xe000 0x2000", "bad app offset"),
        ("flash vpe-1 0xe800 0xe000 0x2000", "bad app offset"),
        ("flash vpe-1 0x1000000 0xe000 0x2000", "bad app offset"),
        ("flash vpe-1 65536 0xe000 0x2000", "bad app offset"),
        ("flash vpe-1 0X10000 0xe000 0x2000", "bad app offset"),
        ("flash vpe-1 0x10000 0xe800 0x2000", "bad otadata offset"),
        ("flash vpe-1 0x10000 0xe000 0x3000", "bad otadata size"),
        ("flash vpe-1 0x10000 0xe000 0x0", "bad otadata size"),
    ],
)
def test_bad_arguments(tmp_path: Path, command: str, error: str) -> None:
    """Arguments that are not what the helper expects are refused before esptool runs."""
    result = lab_usb(tmp_path, f"main {command}", stdin=IMAGE)
    assert result.returncode == 2
    assert error in result.stderr.decode()
    assert esptool_calls(tmp_path) == []


@pytest.mark.parametrize(
    ("image", "error"),
    [(b"", "must have 1 to"), (b"\x00" * 4096, "no ESP32 app image")],
)
def test_bad_image(tmp_path: Path, image: bytes, error: str) -> None:
    """An empty image or one that is no app image is not written."""
    result = lab_usb(tmp_path, "main flash vpe-1 0x10000 0xe000 0x2000", stdin=image)
    assert result.returncode == 2
    assert error in result.stderr.decode()
    assert esptool_calls(tmp_path) == []


def test_device_without_serial_link(tmp_path: Path) -> None:
    """A command on a device without a serial link exits with its own code, before esptool."""
    result = lab_usb(tmp_path, "main reset appletv-1")
    assert result.returncode == 3
    assert esptool_calls(tmp_path) == []


def test_link_without_port(tmp_path: Path) -> None:
    """A link that leads to no port fails once the helper waited for it."""
    devices = "device:vpe-1 /dev/serial/by-id/usb-gone-if00\n"
    result = lab_usb(tmp_path, "main reset vpe-1", devices)
    assert result.returncode == 1
    assert "usb-gone-if00 leads to no serial port" in result.stderr.decode()
    assert esptool_calls(tmp_path) == []


@pytest.mark.parametrize("command", ["", "erase vpe-1"])
def test_ssh_command(command: str) -> None:
    """As the forced command, the helper takes its arguments from SSH_ORIGINAL_COMMAND."""
    result = subprocess.run(
        ["bash", HELPER],
        env={"SSH_ORIGINAL_COMMAND": command, "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert result.stderr.startswith("usage: lab-usb")
