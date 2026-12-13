"""Settings the lab stores in a run's data dir."""

import json
from pathlib import Path
from typing import Any

import pytest

from labctl import seed
from labctl.pairing import Pairing


@pytest.mark.parametrize(
    "core",
    [
        {"streams": {"domain": "streams", "values": {"bind_port": 8097}}},
        {"player_queues": {"domain": "player_queues", "values": {"autoplay_enabled": True}}},
    ],
)
def test_store_autoplay_off(tmp_path: Path, core: dict[str, Any]) -> None:
    """Autoplay is stored off whether or not the settings hold a queue value yet."""
    path = tmp_path / seed.SETTINGS_FILE
    path.write_text(json.dumps({"core": core}))

    seed.store_autoplay_off(tmp_path)

    queues = json.loads(path.read_text())["core"]["player_queues"]
    assert queues == {"domain": "player_queues", "values": {"autoplay_enabled": False}}


def test_store_autoplay_off_keeps_other_values(tmp_path: Path) -> None:
    """The other stored queue values stay as they are."""
    path = tmp_path / seed.SETTINGS_FILE
    values = {"autoplay_mode": "auto", "crossfade_enabled": True}
    path.write_text(json.dumps({"core": {"player_queues": {"values": values}}}))

    seed.store_autoplay_off(tmp_path)

    queues = json.loads(path.read_text())["core"]["player_queues"]
    assert queues["values"] == {**values, "autoplay_enabled": False}


def test_store_pairing(tmp_path: Path) -> None:
    """A pairing replaces the server id and adds a protocol record per protocol id."""
    path = tmp_path / seed.SETTINGS_FILE
    other = {"sendspin-1": {"protocol_id": "sendspin-1", "values": {}}}
    settings = {"server_id": "f" * 32, "onboard_done": True, "player_protocols": other}
    path.write_text(json.dumps(settings))
    setup_data = {"airplay_credentials": "c", "companion_credentials": "d"}

    seed.store_pairing(tmp_path, Pairing("0" * 32, {"ap0123456789ab": setup_data}))

    assert json.loads(path.read_text()) == {
        "server_id": "0" * 32,
        "onboard_done": True,
        "player_protocols": {
            **other,
            "ap0123456789ab": {
                "protocol_id": "ap0123456789ab",
                "values": {},
                "setup_data": setup_data,
            },
        },
    }
