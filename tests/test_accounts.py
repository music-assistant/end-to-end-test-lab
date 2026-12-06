"""Tests for an account set's login instance: its stage player and what freezing keeps."""

from typing import Any

from labctl import runs
from labctl.accounts import _reset_login_settings, _stage_player


def _settings(webserver: dict[str, Any], streams: dict[str, Any]) -> dict[str, Any]:
    return {"core": {"webserver": {"values": webserver}, "streams": {"values": streams}}}


def test_host_network_login_ports_are_dropped() -> None:
    """A host-network login on a second port must not pin that port into the golden."""
    settings = _settings(
        {"base_url": "http://10.50.0.10:8096", "bind_port": 8096, "log_level": "info"},
        {"bind_port": 8097},
    )
    _reset_login_settings(settings)
    assert settings == _settings({"log_level": "info"}, {})


def test_bridge_login_keeps_default_ports() -> None:
    """A bridge login only pinned the base URL; the ports were never set."""
    settings = _settings({"base_url": "http://10.50.0.10:8095"}, {})
    _reset_login_settings(settings)
    assert settings == _settings({}, {})


def test_stage_player_is_the_music_runs_player() -> None:
    """The stage player joins the host-network server as the player music runs of the set use."""
    player = _stage_player("spotify-a")
    assert player["network_mode"] == "host"
    assert player["command"] == runs.sendspin_command("sendspin-1", "127.0.0.1", "spotify-a")
    assert player["command"][-1] == "spotify-a-sendspin-1"
    assert all(volume.startswith("/dev/null:") for volume in player["volumes"])
