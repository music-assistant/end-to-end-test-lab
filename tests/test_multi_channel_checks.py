"""What the multi-channel check makes of the levels it measured per speaker output."""

import pytest

from scenarios.checks.multi_channel import misplaced

EXPECTED = {"sendspin-2 left": "front_center", "sendspin-2 right": "lfe"}


@pytest.mark.parametrize(
    ("left", "right", "wrong"),
    [
        ((-12.0, -140.0), (-90.0, -8.4), []),
        # swapped
        ((-140.0, -8.0), (-12.0, -140.0), ["sendspin-2 left", "sendspin-2 right"]),
        # the right output also plays the center, or nothing at all
        ((-12.0, -140.0), (-40.0, -8.0), ["sendspin-2 right"]),
        ((-12.0, -140.0), (-200.0, -200.0), ["sendspin-2 right"]),
        # a channel at the wrong level
        ((-18.0, -140.0), (-90.0, -8.0), ["sendspin-2 left"]),
        # the LFE without the gain of a subwoofer
        ((-12.0, -140.0), (-90.0, -12.0), ["sendspin-2 right"]),
    ],
)
def test_misplaced(left: tuple[float, float], right: tuple[float, float], wrong: list[str]) -> None:
    """An output is wrong without its own tone at its level, and with another channel's tone."""
    levels = {
        name: dict(zip(("front_center", "lfe"), heard, strict=True))
        for name, heard in (("sendspin-2 left", left), ("sendspin-2 right", right))
    }
    assert [line.split(" should")[0] for line in misplaced(levels, EXPECTED)] == wrong
