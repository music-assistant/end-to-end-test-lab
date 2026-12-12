"""Settings the lab stores in a run's data dir."""

import json
from pathlib import Path
from typing import Any

import pytest

from labctl import seed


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
