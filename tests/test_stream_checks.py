"""The flow mode settings the stream checks read and set."""

from typing import Any

from scenarios.checks.streams import flow_settings, flow_value


def _entry(value: Any, default_value: Any) -> dict[str, Any]:
    """Return a config entry as the server sends it, reduced to what the checks read."""
    return {"value": value, "default_value": default_value}


def test_the_playback_method_decides_flow_mode() -> None:
    """The playback method of the player and of its protocol outputs is found, with its default."""
    config_values = {
        "playback_method": _entry(None, "player_queue"),
        "up1234||protocol||playback_method": _entry("continuous", "player_queue"),
        "flow_mode_sample_rate": _entry(None, "smart"),
        "playback_quality": _entry(None, "lossless_compressed"),
    }
    assert flow_settings(config_values) == {
        "playback_method": "player_queue",
        "up1234||protocol||playback_method": "continuous",
    }


def test_the_flow_mode_switch_decides_on_a_server_without_the_playback_method() -> None:
    """A server from before the playback method is read by its flow mode switch."""
    config_values = {
        "flow_mode": _entry(None, False),
        "up1234||protocol||flow_mode": _entry(True, False),
        "flow_mode_sample_rate": _entry(None, "smart"),
    }
    assert flow_settings(config_values) == {
        "flow_mode": False,
        "up1234||protocol||flow_mode": True,
    }


def test_a_player_without_a_setting_for_flow_mode_has_none() -> None:
    """A player that shows neither setting has nothing to set."""
    assert flow_settings({"flow_mode_sample_rate": _entry(None, "smart")}) == {}


def test_each_setting_is_switched_on_with_its_own_value() -> None:
    """The playback method goes to the continuous stream, the switch goes on."""
    assert flow_value("playback_method") == "continuous"
    assert flow_value("up1234||protocol||playback_method") == "continuous"
    assert flow_value("flow_mode") is True
    assert flow_value("up1234||protocol||flow_mode") is True
