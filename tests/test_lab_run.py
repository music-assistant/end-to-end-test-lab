"""What the scenarios know about their run."""

from pathlib import Path

import pytest

from labctl.devices import Device
from scenarios.conftest import LabRun

DEVICES = {
    "tv-1": Device(("airplay",), "TV", capture="hw:1", input="mic:1"),
    "sonos-1": Device(("sonos",), "Office", input="mic:1"),
    "wiim-1": Device(("wiim",), "WiiM"),
}


@pytest.mark.parametrize(
    ("recordings", "device", "heard_on"),
    [
        (("tv-1", "mic-1"), "tv-1", "tv-1"),
        (("mic-1",), "tv-1", "mic-1"),
        (("tv-1", "mic-1"), "sonos-1", "mic-1"),
        (("tv-1", "line-1"), "sonos-1", None),
        (("mic-1",), "wiim-1", None),
    ],
)
def test_heard_on(recordings: tuple[str, ...], device: str, heard_on: str | None) -> None:
    """A device is heard on its own capture, else on its input's recording."""
    run = LabRun(
        "r1", "http://ma", "tok", (), Path("/c"), Path("/m"), DEVICES, recordings=recordings
    )
    assert run.heard_on(device) == heard_on


@pytest.mark.parametrize(
    ("recordings", "device", "captures"),
    [
        (("tv-1", "mic-1"), "theater-1", ("tv-1",)),
        (("mic-1",), "theater-1", ()),
        (("tv-1", "mic-1"), "tv-1", ()),
    ],
)
def test_member_captures(
    recordings: tuple[str, ...], device: str, captures: tuple[str, ...]
) -> None:
    """A set's members' recorded captures stay silent while it plays; a device has none."""
    devices = DEVICES | {
        "theater-1": Device(("airplay",), "Theater", members=("tv-1", "pair-1"), input="mic:1")
    }
    run = LabRun(
        "r1", "http://ma", "tok", (), Path("/c"), Path("/m"), devices, recordings=recordings
    )
    assert run.member_captures(device) == captures
