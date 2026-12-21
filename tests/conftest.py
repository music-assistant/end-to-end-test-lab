"""Shared test setup."""

import os
from pathlib import Path

import pytest

from labctl import power


@pytest.fixture(autouse=True)
def outside_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop the addresses and video devices a session container's environment gives labctl."""
    for key in list(os.environ):
        if key == "LAB_HOST" or key.startswith(("LAB_HW_", "LAB_HAOS_", "LAB_VIDEO_")):
            monkeypatch.delenv(key)


@pytest.fixture
def power_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make labd's power command one that only appends its arguments as a line to `calls`."""
    (tmp_path / "calls").touch()
    command = tmp_path / "power"
    command.write_text(f'#!/bin/sh\necho "$@" >> {tmp_path / "calls"}\n')
    command.chmod(0o755)
    monkeypatch.setattr(power, "COMMAND", command)
    return command
