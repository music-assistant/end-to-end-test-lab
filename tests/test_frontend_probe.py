"""The offer probe's reading: in-DOM time, painted frames and the frame rate it was taken at."""

from typing import TYPE_CHECKING, Any, cast

import pytest

from scenarios.frontend import offer_probe
from scenarios.frontend.offer_probe import Reading

if TYPE_CHECKING:
    from playwright.async_api import Page

# animation frames 16.7 ms apart, the frame rate of a display at 60 Hz
SMOOTH = [i * 16.7 for i in range(60)]


def raw(**fields: Any) -> dict[str, Any]:
    """Return what the init script's `stop()` returns, of a frontend with the test ids."""
    return {"testids": True, "shows": 0, "spans": [], "painted": 0, "frames": SMOOTH} | fields


def test_offer_never_shown() -> None:
    """A smooth reading without the offer is measured as shown 0 times, for 0 ms in 0 frames."""
    properties = Reading.from_page(raw()).properties()
    assert properties == {
        "offer_probe": "measured",
        "offer_shown": 0,
        "offer_in_dom_ms": 0.0,
        "offer_painted_frames": 0,
        "raf_frames": 60,
        "raf_median_ms": 16.7,
        "raf_p95_ms": 16.7,
        "probe": (
            "move_or_join_offer measured: shown 0x, 0.0 ms in the DOM, painted in 0 frames; "
            "frame interval 16.7 ms median, 16.7 ms p95 over 60 frames"
        ),
    }


def test_offer_flashes() -> None:
    """The time in the DOM adds up over every show, painted frames as counted."""
    reading = Reading.from_page(raw(shows=2, spans=[[100.0, 133.4], [500.0, 500.0]], painted=2))
    assert (reading.shows, reading.painted_frames) == (2, 2)
    assert reading.in_dom_ms == pytest.approx(33.4)
    properties = reading.properties()
    assert (properties["offer_in_dom_ms"], properties["offer_painted_frames"]) == (33.4, 2)


def test_p95_of_frame_intervals() -> None:
    """The p95 is the nearest-rank one: one slow frame in 20 is the p95, not the median."""
    frames = [0.0]
    for interval in [16.0] * 19 + [50.0]:
        frames.append(frames[-1] + interval)
    properties = Reading.from_page(raw(frames=frames)).properties()
    assert (properties["raf_median_ms"], properties["raf_p95_ms"]) == (16.0, 16.0)
    assert offer_probe.percentile([16.0] * 18 + [50.0, 50.0], 0.95) == 50.0


def test_slow_frames_are_inconclusive() -> None:
    """With a median frame interval over 25 ms a flash can go unpainted: inconclusive."""
    reading = Reading.from_page(raw(frames=[i * 33.4 for i in range(30)]))
    assert reading.outcome() == "inconclusive"
    assert reading.properties()["offer_probe"] == "inconclusive"
    assert Reading.from_page(raw(frames=[i * 25.0 for i in range(30)])).outcome() == "measured"


def test_no_frames_is_inconclusive() -> None:
    """A page that drew no two frames tells nothing of what was painted."""
    reading = Reading.from_page(raw(frames=[12.0]))
    assert reading.outcome() == "inconclusive"
    properties = reading.properties()
    assert (properties["raf_median_ms"], properties["raf_p95_ms"]) == ("-", "-")
    assert str(properties["probe"]).endswith("frame interval none over 1 frames")


def test_without_test_ids_not_measurable() -> None:
    """A frontend without the lab's test ids reports only that it is not measurable."""
    properties = Reading.from_page({"testids": False}).properties()
    assert properties == {
        "offer_probe": "not measurable",
        "probe": "move_or_join_offer not measurable: the frontend has no test id "
        "player-select-button",
    }


class BrokenPage:
    """A page whose every call fails, as a closed one does."""

    async def add_init_script(self, script: str) -> None:
        """Fail."""
        raise RuntimeError("Target page, context or browser has been closed\ncall log")

    async def evaluate(self, expression: str) -> object:
        """Fail."""
        raise RuntimeError("Target page, context or browser has been closed\ncall log")


async def test_failures_only_report() -> None:
    """A probe that fails records why, with the first line of the error, and raises nothing."""
    page = cast("Page", BrokenPage())
    recorded: list[tuple[str, object]] = []

    def record(name: str, value: object) -> None:
        recorded.append((name, value))

    assert not await offer_probe.install(page, record)
    assert not await offer_probe.start(page, record)
    await offer_probe.finish(page, record)
    why = "Target page, context or browser has been closed"
    assert recorded == [
        ("offer_probe", "failed"),
        ("probe", f"move_or_join_offer failed: install: {why}"),
        ("offer_probe", "failed"),
        ("probe", f"move_or_join_offer failed: start: {why}"),
        ("offer_probe", "failed"),
        ("probe", f"move_or_join_offer failed: stop: {why}"),
    ]


def test_init_script_watches_the_test_ids() -> None:
    """The init script looks for the offer and the player button by the frontend's test ids."""
    assert '[data-testid="move-or-join-offer"]' in offer_probe.INIT_SCRIPT
    assert '[data-testid="player-select-button"]' in offer_probe.INIT_SCRIPT
    assert "window.__labOfferProbe = {" in offer_probe.INIT_SCRIPT


@pytest.mark.parametrize("fraction", [0.5, 0.95, 1.0])
def test_percentile_of_one(fraction: float) -> None:
    """One value is every percentile."""
    assert offer_probe.percentile([7.0], fraction) == 7.0
