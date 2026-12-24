"""Shared test setup."""

import os
from pathlib import Path

import pytest

from labctl import firmware, power, usb


@pytest.fixture(autouse=True)
def outside_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop the addresses and video devices a session container's environment gives labctl."""
    for key in list(os.environ):
        if key == "LAB_HOST" or key.startswith(("LAB_HW_", "LAB_HAOS_", "LAB_VIDEO_")):
            monkeypatch.delenv(key)


@pytest.fixture(autouse=True)
def no_usb(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give labd no USB command, so that no test reaches the devices of the host it runs on."""
    monkeypatch.setattr(usb, "COMMAND", tmp_path / "no-usb")


@pytest.fixture(autouse=True)
def no_confirm_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check a restored device's build again right after its flash, not a minute later."""
    monkeypatch.setattr(firmware, "CONFIRM_S", 0)


@pytest.fixture
def power_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make labd's power command one that only appends its arguments as a line to `calls`."""
    (tmp_path / "calls").touch()
    command = tmp_path / "power"
    command.write_text(f'#!/bin/sh\necho "$@" >> {tmp_path / "calls"}\n')
    command.chmod(0o755)
    monkeypatch.setattr(power, "COMMAND", command)
    return command


@pytest.fixture
def usb_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make labd's USB command a fake of the host's helper that appends its arguments to `calls`.

    `partitions` prints the file `table` and `flash` keeps its stdin as `image`. A file `fail` with
    an exit code and a message fails every call with them.
    """
    (tmp_path / "calls").touch()
    command = tmp_path / "usb"
    command.write_text(
        f"""#!/bin/sh
cd "{tmp_path}"
echo "$@" >> calls
if [ -f fail ]; then read -r code why < fail; echo "$why" >&2; exit "$code"; fi
case "$1" in
  partitions) cat table ;;
  flash) cat > image ;;
esac
"""
    )
    command.chmod(0o755)
    monkeypatch.setattr(usb, "COMMAND", command)
    return command
