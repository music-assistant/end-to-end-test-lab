"""Which runs a `lab run` starts for its flags and providers."""

import pytest

from labctl.areas import Providers
from labctl.devices import Device
from labctl.plan import RunSpec, plan

SETS = ("spotify-a", "tidal-a")
ALL_KINDS = ("sendspin-1", "airplay-1", "dlna-1", "slim-1", "snap-1", "mpd-1", "cast-1")
NOTHING = Providers()
SONOS = (("sonos-1", "sonos"),)
REGISTRY = {
    "tv-1": Device(("airplay",), "Office TV"),
    "homepods-1": Device(("airplay",), "HomePods"),
    "hometheater-1": Device(("airplay",), "Home Cinema", members=("tv-1", "homepods-1")),
}
HOME_THEATER = (("hometheater-1", "airplay"),)


def specs(
    selected: Providers = NOTHING,
    gate_areas: tuple[str, ...] = (),
    all_areas: bool = False,
    deep: bool = False,
    keep: bool = False,
    test_expr: str | None = None,
    on_demand: bool = False,
) -> tuple[RunSpec, ...]:
    """Plan a run of `dev` against the two frozen sets and a registry with a home theater set."""
    return plan(
        "dev", selected, gate_areas, all_areas, deep, keep, test_expr, SETS, REGISTRY, on_demand
    )


def test_areas() -> None:
    """A gate over the areas on their roles, rerun once."""
    assert specs(gate_areas=("queue",)) == (
        RunSpec(
            "gate",
            "gate dev queue",
            ("slim-1", "airplay-1", "dlna-1", "snap-1", "sendspin-1"),
            "gate and (area_core or area_queue)",
            ("queue",),
            rerun=True,
        ),
    )


def test_areas_with_players() -> None:
    """Listed players narrow the gate, and core keeps its own role."""
    [spec] = specs(Providers(kinds=("airplay",)), gate_areas=("queue",))
    assert (spec.purpose, spec.roles) == ("gate dev queue airplay", ("slim-1", "airplay-1"))


def test_areas_with_players_run_their_journeys() -> None:
    """A gate narrowed by player providers runs their journeys, so the listed players see a test."""
    [spec] = specs(Providers(kinds=("airplay",)), gate_areas=("library",))
    assert spec.marker == "gate and (area_core or area_library or provider_airplay)"


def test_streams_with_players() -> None:
    """Listed players narrow a streams gate, which keeps the audio source it plays on them."""
    [spec] = specs(Providers(kinds=("sendspin",)), gate_areas=("streams",))
    assert spec.roles == ("slim-1", "sendspin-1", "source-1")


def test_journeys_with_players() -> None:
    """Listed players narrow a gate, but a journey on core's role keeps the partners it needs."""
    [spec] = specs(Providers(kinds=("sendspin",)), gate_areas=("streams", "players"))
    assert spec.roles == ("slim-1", "slim-2", "sendspin-1", "source-1")


def test_players_alone() -> None:
    """Player providers alone run core plus their journeys, also with -k."""
    assert specs(Providers(kinds=("airplay",)), test_expr="next") == (
        RunSpec(
            "gate",
            "gate dev airplay",
            ("slim-1", "airplay-1"),
            "gate and (area_core or provider_airplay)",
            rerun=True,
        ),
    )


def test_dlna_journey_on_two_renderers() -> None:
    """The DLNA journey also gets the renderer on Cling, which no other gate boots."""
    [alone] = specs(Providers(kinds=("dlna",)))
    assert alone.roles == ("slim-1", "dlna-1", "cling-1")
    assert (alone.purpose, alone.marker) == (
        "gate dev dlna",
        "gate and (area_core or provider_dlna)",
    )
    [narrowed] = specs(Providers(kinds=("dlna",)), gate_areas=("queue",))
    assert narrowed.roles == ("slim-1", "dlna-1", "cling-1")
    [everything] = specs(all_areas=True)
    assert "cling-1" not in everything.roles
    assert "cling-1" in specs(deep=True)[0].roles
    listed = specs(Providers(kinds=("dlna",)), deep=True)[0]
    assert listed.roles == ("dlna-1", "cling-1", "source-1")


def test_all() -> None:
    """Everything marked gate but the opt-in areas, on every area's roles plus one of each kind."""
    [spec] = specs(all_areas=True, keep=True)
    assert (spec.purpose, spec.rerun) == ("all dev keep", True)
    assert spec.marker == ("gate and not (area_frontend or area_multi_channel or area_receivers)")
    assert spec.areas == ("core", "queue", "streams", "players", "bridge", "library", "tags")
    assert set(spec.roles) >= set(ALL_KINDS)


def test_frontend_area() -> None:
    """The opt-in frontend area runs when --areas names it, with core, on its four players."""
    assert specs(gate_areas=("frontend",)) == (
        RunSpec(
            "gate",
            "gate dev frontend",
            ("slim-1", "sendspin-1", "sendspin-2", "sendspin-3"),
            "gate and (area_core or area_frontend)",
            ("frontend",),
            rerun=True,
        ),
    )


def test_frontend_area_with_players() -> None:
    """Listed players narrow a frontend gate, which keeps the players it switches and groups."""
    [spec] = specs(Providers(kinds=("airplay",)), gate_areas=("frontend",))
    assert spec.roles == ("slim-1", "sendspin-1", "sendspin-2", "sendspin-3", "airplay-1")
    assert spec.marker == "gate and (area_core or area_frontend or provider_airplay)"


def test_music_alone() -> None:
    """One music run per set on sendspin-1, no rerun."""
    assert specs(Providers(account_sets=SETS)) == (
        RunSpec("music", "music dev spotify-a", ("sendspin-1",), "music", account_set="spotify-a"),
        RunSpec("music", "music dev tidal-a", ("sendspin-1",), "music", account_set="tidal-a"),
    )


def test_music_on_player_stage() -> None:
    """A listed player is the music run's stage, not a gate of its own."""
    [spec] = specs(Providers(kinds=("airplay",), account_sets=("spotify-a",)))
    assert (spec.mode, spec.roles) == ("music", ("airplay-1",))


def test_devices() -> None:
    """Devices alone run only the bench scenarios, pinned to their protocol, with the source."""
    assert specs(Providers(passes=SONOS)) == (
        RunSpec(
            "bench",
            "bench dev sonos-1 sonos",
            ("source-1",),
            "(bench) and not on_demand",
            devices=("sonos-1",),
            protocol="sonos",
        ),
    )


def test_on_demand() -> None:
    """--on-demand adds the on-demand scenarios to the bench run, also next to Sendspin players."""
    [spec] = specs(Providers(passes=SONOS), on_demand=True)
    assert (spec.marker, spec.on_demand) == ("bench", True)
    [spec] = specs(Providers(kinds=("sendspin",), passes=SONOS), on_demand=True)
    assert spec.marker == "smoke or bench"


def test_device_protocols() -> None:
    """One run per protocol, each with every selected device that speaks it."""
    passes = (("frame-1", "airplay"), ("wiim-1", "airplay"), ("wiim-1", "wiim"))
    airplay, wiim = specs(Providers(passes=passes))
    assert (airplay.purpose, airplay.devices, airplay.protocol, airplay.roles) == (
        "bench dev frame-1,wiim-1 airplay",
        ("frame-1", "wiim-1"),
        "airplay",
        (),
    )
    assert (wiim.purpose, wiim.devices, wiim.protocol) == (
        "bench dev wiim-1 wiim",
        ("wiim-1",),
        "wiim",
    )


def test_home_theater() -> None:
    """A home theater set runs like a device, over its own protocol."""
    [spec] = specs(Providers(passes=HOME_THEATER))
    assert (spec.purpose, spec.devices, spec.protocol) == (
        "bench dev hometheater-1 airplay",
        ("hometheater-1",),
        "airplay",
    )


def test_devices_with_sendspin() -> None:
    """Sendspin players join the device run, which then runs the smoke test too."""
    [spec] = specs(Providers(kinds=("sendspin",), passes=SONOS))
    assert (spec.roles, spec.marker) == (
        ("sendspin-1", "source-1"),
        "(smoke or bench) and not on_demand",
    )


def test_keep_one_protocol() -> None:
    """A kept device run is one run, so it takes one protocol, of any number of devices."""
    [spec] = specs(Providers(passes=(("frame-1", "airplay"), ("wiim-1", "airplay"))), keep=True)
    assert spec.purpose == "bench dev frame-1,wiim-1 airplay keep"


def test_deep() -> None:
    """The deep run on every deep role, then every frozen set on sendspin-1."""
    deep, spotify, tidal = specs(deep=True)
    assert (deep.purpose, deep.marker, deep.deep, len(deep.roles)) == ("deep dev", "deep", True, 15)
    assert spotify == RunSpec(
        "deep", "deep dev spotify-a", ("sendspin-1",), "music", account_set="spotify-a", deep=True
    )
    assert tidal.account_set == "tidal-a"


def test_deep_with_players() -> None:
    """Listed players replace the deep players, the audio source stays; the sets still follow."""
    deep, *sets = specs(Providers(kinds=("slim", "slim")), deep=True)
    assert (deep.roles, len(sets)) == (("slim-1", "slim-2", "source-1"), 2)


def test_deep_with_k_skips_sets() -> None:
    """A -k expression names deep tests, so no set runs."""
    assert [spec.marker for spec in specs(deep=True, test_expr="rejoin")] == ["deep"]


def test_nothing_listed() -> None:
    """The smoke run on one player of each kind."""
    assert specs() == (RunSpec("smoke", "smoke dev", ALL_KINDS, "smoke"),)


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"gate_areas": ("queue",), "deep": True}, "exclude each other"),
        ({"all_areas": True, "deep": True}, "exclude each other"),
        ({"deep": True, "keep": True}, "--keep keeps one"),
        ({"selected": Providers(account_sets=("spotify-a",)), "deep": True}, "player providers"),
        ({"selected": Providers(kinds=("airplay",)), "all_areas": True}, "drop --providers"),
        ({"selected": Providers(account_sets=SETS), "keep": True}, "one music provider"),
        ({"selected": Providers(passes=SONOS), "gate_areas": ("queue",)}, "bench"),
        ({"selected": Providers(kinds=("airplay",), passes=SONOS)}, "sendspin players"),
        (
            {"selected": Providers(passes=(*SONOS, ("sonos-1", "airplay"))), "keep": True},
            "one protocol",
        ),
        (
            {"selected": Providers(passes=(*HOME_THEATER, ("tv-1", "airplay")))},
            "hometheater-1 couples tv-1, list the set or its members",
        ),
        ({"selected": Providers(kinds=("sendspin",)), "on_demand": True}, "list devices"),
    ],
)
def test_refused(kwargs: dict[str, object], error: str) -> None:
    """Contradicting flags are refused before anything is leased."""
    with pytest.raises(ValueError, match=error):
        specs(**kwargs)  # type: ignore[arg-type]


def test_media_server() -> None:
    """A media server gets a run of its own on one player, rerun once like a gate."""
    selected = Providers(media_servers=("jellyfin",))
    run = RunSpec(
        "media",
        "media dev jellyfin",
        ("sendspin-1",),
        "media",
        media_server="jellyfin",
        rerun=True,
    )
    assert specs(selected) == (run,)
    # listed players are its stage, next to areas it is a second run
    staged = specs(Providers(kinds=("airplay",), media_servers=("jellyfin",)))
    assert [(s.mode, s.roles) for s in staged] == [("media", ("airplay-1",))]
    assert [s.mode for s in specs(selected, gate_areas=("library",))] == ["gate", "media"]


def test_media_server_flags_that_contradict() -> None:
    """A media server is no part of --all and --deep, and --keep keeps one run."""
    selected = Providers(media_servers=("jellyfin",))
    with pytest.raises(ValueError, match="--all"):
        specs(selected, all_areas=True)
    with pytest.raises(ValueError, match="--deep"):
        specs(selected, deep=True)
    with pytest.raises(ValueError, match="--keep"):
        specs(Providers(account_sets=SETS[:1], media_servers=("jellyfin",)), keep=True)
    with pytest.raises(ValueError, match="--keep"):
        specs(Providers(media_servers=("jellyfin",)), gate_areas=("library",), keep=True)
    with pytest.raises(ValueError, match="--keep"):
        specs(Providers(media_servers=("jellyfin",), passes=SONOS[:1]), keep=True)
