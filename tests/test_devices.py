"""Device registry entries and how players resolve to them."""

import pytest

from labctl.devices import Device, from_env, matches, to_env

WIIM = Device("wiim", "WiiM Ultra")


@pytest.mark.parametrize(
    ("name", "provider", "protocols", "expected"),
    [
        ("WiiM Ultra", "wiim", [], True),
        ("WiiM Ultra", "wiim--x1y2", [], True),
        ("WiiM Ultra", "universal_player--x1y2", ["airplay", "wiim"], True),
        ("Kantoor", "wiim--x1y2", ["wiim"], False),
    ],
)
def test_matches(name: str, provider: str, protocols: list[str], expected: bool) -> None:
    """Name must equal; provider matches as domain, instance id or output protocol domain."""
    assert matches(WIIM, name, provider, protocols) is expected


def test_env_round_trip() -> None:
    """LAB_DEVICES gives back the devices it was made of, power sockets included."""
    devices = {
        "wiim-1": Device("wiim", "WiiM Pro", ("4", "5")),
        "sonos-1": Device("sonos", "Office"),
    }
    assert from_env(to_env(devices)) == devices
