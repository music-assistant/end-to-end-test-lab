"""Pairing files of bench devices."""

import json
from pathlib import Path
from typing import Any

import pytest

from labctl import pairing

SERVER_ID = "0123456789abcdef0123456789abcdef"
# stands for a credential, which no error and no printed pairing may show
SECRET = "5ec2e7" * 32
SETUP_DATA = {"ap0123456789ab": {"airplay_credentials": SECRET}}


def test_load(tmp_path: Path) -> None:
    """A pairing file loads its server id and setup data; a printed pairing shows no credential."""
    path = _write(tmp_path / "tv-1.json", {"server_id": SERVER_ID, "setup_data": SETUP_DATA})

    loaded = pairing.load(path)

    assert loaded == pairing.Pairing(SERVER_ID, SETUP_DATA)
    assert SECRET not in repr(loaded)


@pytest.mark.parametrize(
    ("content", "error"),
    [
        (f'{{"server_id": "{SECRET}"', "is no valid JSON: line 1"),
        ([SECRET], "must hold a JSON object"),
        ({"server_id": SERVER_ID}, r"has the keys \['server_id'\]"),
        ({"server_id": SERVER_ID, "setup_data": SETUP_DATA, "companion": SECRET}, "has the keys"),
        ({"server_id": SECRET, "setup_data": SETUP_DATA}, "server_id in .* must be 32 lowercase"),
        ({"server_id": SERVER_ID.upper(), "setup_data": SETUP_DATA}, "must be 32 lowercase"),
        ({"server_id": SERVER_ID, "setup_data": {}}, "setup_data in .* must map protocol ids"),
        ({"server_id": SERVER_ID, "setup_data": {"ap0123456789ab": SECRET}}, "non-empty objects"),
        ({"server_id": SERVER_ID, "setup_data": {"ap0123456789ab": {}}}, "non-empty objects"),
    ],
)
def test_load_refused(tmp_path: Path, content: Any, error: str) -> None:
    """A malformed pairing file fails to load, naming the file but none of its values."""
    path = tmp_path / "tv-1.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content))

    with pytest.raises(ValueError, match=error) as raised:
        pairing.load(path)

    assert str(path) in str(raised.value)
    assert SECRET not in str(raised.value)


def test_of_devices(tmp_path: Path) -> None:
    """The pairings of a run's devices merge into one; a device without one adds nothing."""
    files = {
        "tv-1": _write(tmp_path / "tv-1.json", {"server_id": SERVER_ID, "setup_data": SETUP_DATA}),
        "tv-2": _write(
            tmp_path / "tv-2.json",
            {"server_id": SERVER_ID, "setup_data": {"apba9876543210": {"raop_credentials": "r"}}},
        ),
    }

    paired = pairing.of_devices(files, ["tv-1", "sonos-1", "tv-2"])

    assert paired == pairing.Pairing(
        SERVER_ID, {**SETUP_DATA, "apba9876543210": {"raop_credentials": "r"}}
    )


def test_of_devices_without_pairing(tmp_path: Path) -> None:
    """A run of devices without a pairing gets none, and reads no other device's pairing file."""
    files = {"tv-1": tmp_path / "missing.json"}

    assert pairing.of_devices(files, ["sonos-1"]) is None


def test_of_devices_refuses_different_server_ids(tmp_path: Path) -> None:
    """Devices paired under different server ids cannot share a run; the error shows no id."""
    other_id = "fedcba9876543210fedcba9876543210"
    files = {
        "tv-1": _write(tmp_path / "tv-1.json", {"server_id": SERVER_ID, "setup_data": SETUP_DATA}),
        "tv-2": _write(tmp_path / "tv-2.json", {"server_id": other_id, "setup_data": SETUP_DATA}),
    }

    with pytest.raises(ValueError, match="tv-1, tv-2 were paired under different") as raised:
        pairing.of_devices(files, ["tv-2", "tv-1"])

    assert SERVER_ID not in str(raised.value)
    assert other_id not in str(raised.value)


def _write(path: Path, content: dict[str, Any]) -> Path:
    """Write `content` as JSON to `path` and return the path."""
    path.write_text(json.dumps(content))
    return path
