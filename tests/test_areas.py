"""Gate areas, provider parsing and run purposes."""

import pytest

from labctl import areas
from labctl.devices import Device

SETS = ("spotify-a", "apple-a", "tidal-a", "tidal-b")
DEVICES = {"sonos-1": Device(("sonos",), "Office"), "wiim-1": Device(("wiim", "airplay"), "Desk")}
EVERY_PASS = (("sonos-1", "sonos"), ("wiim-1", "airplay"), ("wiim-1", "wiim"))


@pytest.mark.parametrize(
    ("account_set", "area"),
    [("spotify-a", "music_spotify"), ("apple-a", "music_apple_music"), ("ytm-b", "music_ytmusic")],
)
def test_account_set_area(account_set: str, area: str) -> None:
    """The set name prefix maps to the provider's music area."""
    assert areas.account_set_area(account_set) == area


def test_gate_expression() -> None:
    """Core always runs; provider journeys join the areas."""
    assert areas.gate_expression(("queue",)) == "gate and (area_core or area_queue)"
    assert areas.gate_expression((), ("airplay", "squeezelite")) == (
        "gate and (area_core or provider_airplay or provider_squeezelite)"
    )


def test_opt_in_areas() -> None:
    """An opt-in area runs when --areas names it, but a run over everything leaves it out."""
    assert areas.FRONTEND_AREA in areas.AREA_ROLES
    assert areas.FRONTEND_AREA not in areas.all_areas()
    assert areas.all_areas() == ("core", "queue", "streams", "players", "bridge", "library", "tags")
    assert areas.all_expression() == (
        "gate and not (area_frontend or area_multi_channel or area_receivers)"
    )
    assert areas.gate_roles(("frontend",)) == ("slim-1", "sendspin-1", "sendspin-2", "sendspin-3")
    assert areas.gate_roles(("multi_channel",)) == (
        *areas.gate_roles(("frontend",)),
        "sendspin-4",
        "surround-1",
    )


def test_all_roles() -> None:
    """A run over everything boots every area's roles and one of each player kind."""
    assert areas.all_roles() == (
        "slim-1",
        "airplay-1",
        "dlna-1",
        "snap-1",
        "sendspin-1",
        "cast-1",
        "slim-2",
        "source-1",
        "mpd-1",
    )


def test_gate_roles_source() -> None:
    """Only an area that plays the audio source boots it, after the players."""
    assert areas.gate_roles(("streams",)) == ("slim-1", "sendspin-1", "cast-1", "source-1")
    assert areas.SOURCE_ROLE not in areas.gate_roles(("queue", "players", "bridge", "library"))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("squeezelite,slim,snapcast", areas.Providers(kinds=("slim", "slim", "snap"))),
        ("spotify,apple-a,spotify", areas.Providers(account_sets=("spotify-a", "apple-a"))),
        ("tidal-b,airplay", areas.Providers(kinds=("airplay",), account_sets=("tidal-b",))),
        ("chromecast", areas.Providers(kinds=("cast",))),
        ("wiim-1,sonos-1,sendspin", areas.Providers(kinds=("sendspin",), passes=EVERY_PASS)),
        ("devices", areas.Providers(passes=EVERY_PASS)),
        ("wiim-1:airplay", areas.Providers(passes=(("wiim-1", "airplay"),))),
        ("devices:airplay,wiim-1:airplay", areas.Providers(passes=(("wiim-1", "airplay"),))),
        ("devices:sonos,wiim-1", areas.Providers(passes=EVERY_PASS)),
    ],
)
def test_parse_providers(value: str, expected: areas.Providers) -> None:
    """Domains and kind names give players, music domains and set names sets, devices passes.

    A device runs a pass over every protocol it speaks, or over the one named after it.
    """
    assert areas.parse_providers(value, SETS, DEVICES) == expected


@pytest.mark.parametrize(
    ("value", "error"),
    [
        # a protocol only devices speak
        ("sonos", "unknown provider 'sonos'"),
        ("qobuz", "qobuz needs exactly one frozen account set, found none"),
        ("tidal", "found tidal-a, tidal-b"),
        ("devices:dlna", "no device speaks 'dlna'"),
        ("sonos-1:airplay", "sonos-1 speaks sonos, not 'airplay'"),
    ],
)
def test_parse_providers_errors(value: str, error: str) -> None:
    """Unknown names fail, and a music domain must resolve to exactly one set."""
    with pytest.raises(ValueError, match=error):
        areas.parse_providers(value, SETS, DEVICES)


def test_devices_of_passes() -> None:
    """The selected devices are the devices of the passes, each once."""
    assert areas.Providers(passes=EVERY_PASS).devices == ("sonos-1", "wiim-1")


def test_devices_leave_out_sets() -> None:
    """`devices` runs the members of a home theater set on their own; its id runs the set."""
    registry = {
        **DEVICES,
        "hometheater-1": Device(("airplay",), "Home Cinema", members=("wiim-1", "sonos-1")),
    }
    assert areas.parse_providers("devices", SETS, registry).devices == ("sonos-1", "wiim-1")
    assert areas.parse_providers("devices:airplay", SETS, registry).devices == ("wiim-1",)
    assert areas.parse_providers("hometheater-1", SETS, registry) == areas.Providers(
        passes=(("hometheater-1", "airplay"),)
    )


def test_empty_registry() -> None:
    """`devices` needs a registry."""
    with pytest.raises(ValueError, match="registry is empty"):
        areas.parse_providers("devices", SETS, {})


def test_purpose() -> None:
    """Empty parts drop out and a kept run says so."""
    assert areas.purpose("gate", "pr/7244", "queue", "") == "gate pr/7244 queue"
    assert areas.purpose("all", "dev", keep=True) == "all dev keep"


def test_media_servers() -> None:
    """A media server is selected by its provider domain, once, next to the players it plays on."""
    selected = areas.parse_providers("slim,jellyfin,jellyfin", SETS, DEVICES)
    assert selected == areas.Providers(kinds=("slim",), media_servers=("jellyfin",))
    with pytest.raises(ValueError, match="known: .*jellyfin"):
        areas.parse_providers("emby", SETS, DEVICES)
