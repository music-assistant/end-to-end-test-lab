"""Finding players and protocols in the player state of both player models."""

from typing import Any

import pytest

from labctl.protocols import (
    keeps_group_on,
    linked_domains,
    output_option,
    output_pending,
    player_of_protocol,
    protocol_id,
    protocol_ids,
    protocol_key,
)

# before the player split: the MPD player is the protocol, AirPlay sits behind a universal player
UNIVERSAL = {
    "player_id": "up8f3a",
    "protocols": [],
    "output_protocols": [
        {"output_protocol_id": "ap1a2b3c4d5e6f", "protocol_domain": "airplay"},
    ],
}
MPD = {"player_id": "mpd_mpd-1_6600", "output_protocols": []}
# with the split: one player per device that lists its protocols
SPLIT_AIRPLAY = {
    "player_id": "pl3c0ffee12345",
    "protocols": [{"protocol_id": "ap1a2b3c4d5e6f", "domain": "airplay"}],
    "output_protocols": [{"output_protocol_id": "native", "protocol_domain": "airplay"}],
}
SPLIT_MPD = {
    "player_id": "pld900f2f1aeeb",
    "protocols": [{"protocol_id": "mpd_mpd-1_6600", "domain": "mpd"}],
    "output_protocols": [],
}


@pytest.mark.parametrize(
    ("player", "expected"),
    [(MPD, ["mpd_mpd-1_6600"]), (UNIVERSAL, ["up8f3a"]), (SPLIT_MPD, ["mpd_mpd-1_6600"])],
)
def test_protocol_ids(player: dict[str, Any], expected: list[str]) -> None:
    """A player stands for its listed protocols, else for the protocol under its own id."""
    assert protocol_ids(player) == expected


@pytest.mark.parametrize("players", [[UNIVERSAL, MPD], [SPLIT_AIRPLAY, SPLIT_MPD]])
def test_player_of_protocol(players: list[dict[str, Any]]) -> None:
    """The MPD protocol resolves to its player on both models; an unknown id to none."""
    assert player_of_protocol(players, "mpd_mpd-1_6600") is players[1]
    assert player_of_protocol(players, "mpd_mpd-2_6600") is None


@pytest.mark.parametrize("player", [UNIVERSAL, SPLIT_AIRPLAY])
def test_protocol_id(player: dict[str, Any]) -> None:
    """The AirPlay protocol is found behind the universal player and in the split player."""
    assert protocol_id(player, "airplay") == "ap1a2b3c4d5e6f"


def test_protocol_key() -> None:
    """A protocol setting is keyed by the protocol id in its player's config."""
    assert protocol_key("ap1a2b3c4d5e6f", "streaming_mode") == (
        "ap1a2b3c4d5e6f||protocol||streaming_mode"
    )


def output(output_id: str, domain: str, **extra: Any) -> dict[str, Any]:
    """Return an output protocol entry as a server publishes it."""
    return {
        "output_protocol_id": output_id,
        "protocol_domain": domain,
        "is_native": output_id == "native",
        "available": True,
        "derived_from": None,
    } | extra


# a LinkPlay speaker with the split: control over wiim, audio over AirPlay and DLNA, one gone
LINKPLAY = {
    "player_id": "pl0e1d2c3b4a59",
    "provider": "wiim--x1y2",
    "protocols": [
        {"protocol_id": "lp1", "domain": "wiim", "role": "control", "available": True},
        {"protocol_id": "ap1", "domain": "airplay", "role": "audio", "available": True},
        {"protocol_id": "dl1", "domain": "dlna", "role": "audio", "available": False},
    ],
    "output_protocols": [output("ap1", "airplay"), output("dl1", "dlna", available=False)],
}
# a speaker with a native protocol, before the split, with a derived output riding on AirPlay
NATIVE = {
    "player_id": "wiim_abc",
    "provider": "wiim--x1y2",
    "output_protocols": [
        output("native", "wiim"),
        output("ap2", "airplay"),
        output("ss1", "airplay", derived_from="ap2"),
    ],
}
# a speaker with the split that has no protocol of its own, only AirPlay and Cast
AUDIO_ONLY = {
    "player_id": "pl7f6e5d4c3b2a",
    "provider": "airplay--x1y2",
    "protocols": [
        {"protocol_id": "ap3", "domain": "airplay", "role": "audio", "available": True},
        {"protocol_id": "cc3", "domain": "chromecast", "role": "audio", "available": True},
    ],
    "output_protocols": [output("ap3", "airplay"), output("cc3", "chromecast")],
}


def test_linked_domains() -> None:
    """A player is made up of its own provider and its available protocols and outputs."""
    assert linked_domains(LINKPLAY) == {"wiim", "airplay"}
    assert linked_domains(NATIVE) == {"wiim", "airplay"}


@pytest.mark.parametrize(
    ("player", "domain", "expected"),
    [
        (NATIVE, "wiim", "native"),
        (NATIVE, "airplay", "ap2"),
        (LINKPLAY, "airplay", "ap1"),
        (LINKPLAY, "wiim", None),
        (NATIVE, "chromecast", None),
    ],
)
def test_output_option(player: dict[str, Any], domain: str, expected: str | None) -> None:
    """A protocol's own output is the value to pin, `native` for the native one; control none."""
    assert output_option(player, domain) == expected


@pytest.mark.parametrize(
    ("outputs", "expected"),
    [
        ([output("native", "wiim")], False),
        ([output("native", "wiim", available=False)], True),
        ([output("dl1", "dlna", available=False)], False),
        ([output("ss1", "wiim", derived_from="ap2", available=False)], False),
    ],
    ids=["available", "unavailable", "no_output", "derived"],
)
def test_output_pending(outputs: list[dict[str, Any]], expected: bool) -> None:
    """Only a protocol's own output that is not available yet is pending."""
    assert output_pending({"output_protocols": outputs}, "wiim") is expected


@pytest.mark.parametrize(
    ("player", "domain", "expected"),
    [
        (NATIVE, "wiim", True),
        (NATIVE, "airplay", False),
        (LINKPLAY, "airplay", False),
        (AUDIO_ONLY, "airplay", True),
        (AUDIO_ONLY, "chromecast", False),
        (AUDIO_ONLY, "dlna", False),
        # before the split the speaker is a universal player that lists no protocols
        (AUDIO_ONLY | {"protocols": []}, "airplay", False),
    ],
)
def test_keeps_group_on(player: dict[str, Any], domain: str, expected: bool) -> None:
    """A leader keeps its group on its own protocol, or without one on a protocol that groups."""
    assert keeps_group_on(player, domain) is expected
