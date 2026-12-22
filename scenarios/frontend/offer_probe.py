"""A probe of the move or join offer that only reports: how long it shows, in the DOM and painted.

While the selection passes from a leader that leaves its group to the member that plays on, the
offer "<player> is playing ... Join | Move here" may flash on the player bar: for a moment the
selected player is idle while another one plays. An init script watches the offer by its test id.
A MutationObserver times when the offer is inserted into the DOM and removed, on the page's own
clock, and a requestAnimationFrame loop counts the frames at whose callback it is in the DOM with a
layout box, the frames it was painted in. The intervals between those callbacks tell whether the
browser drew at its frame rate: with a median over 25 ms a flash of a frame can go unpainted, and
the reading is inconclusive.

The probe records JUnit properties and a `probe` line, which `lab summary` prints, and never fails
a test: what goes wrong is reported as its outcome. It needs a frontend with the lab's test ids, in
frontend main since frontend#3740. A frontend without them is not measurable; the probe tells by
the player bar's player button, which always shows and got its test id with the offer's.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from itertools import pairwise
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from playwright.async_api import Page

# what `lab summary` calls the probe
NAME = "move_or_join_offer"
OFFER_TEST_ID = "move-or-join-offer"
# always on the player bar; a frontend that has its test id has the offer's too
PLAYER_BUTTON_TEST_ID = "player-select-button"
# 40 frames a second or more; slower, and a flash of a frame or two may go unpainted
MAX_RAF_MEDIAN_MS = 25.0
RAF_PERCENTILE = 0.95
MEASURED = "measured"
INCONCLUSIVE = "inconclusive"
NOT_MEASURABLE = "not measurable"
FAILED = "failed"
# the page's handle on the probe
GLOBAL = "__labOfferProbe"

# runs before the frontend's own scripts, in the top frame only
INIT_SCRIPT = f"""(() => {{
  if (window !== window.top || "{GLOBAL}" in window) return;
  const OFFER = '[data-testid="{OFFER_TEST_ID}"]';
  const PLAYER_BUTTON = '[data-testid="{PLAYER_BUTTON_TEST_ID}"]';
  let running = false;
  let reading = null;
  let shownAt = null;
  const holdsOffer = (node) =>
    node.nodeType === Node.ELEMENT_NODE &&
    (node.matches(OFFER) || node.querySelector(OFFER) !== null);
  // the observer gets the mutations of a task at its end, so an offer inserted and removed in
  // one task counts as shown for 0 ms
  new MutationObserver((records) => {{
    if (!running) return;
    const now = performance.now();
    const inserted = records.some((record) => [...record.addedNodes].some(holdsOffer));
    const present = document.querySelector(OFFER) !== null;
    if (present && shownAt === null) {{
      shownAt = now;
      reading.shows += 1;
    }} else if (!present && shownAt !== null) {{
      reading.spans.push([shownAt, now]);
      shownAt = null;
    }} else if (!present && inserted) {{
      reading.spans.push([now, now]);
      reading.shows += 1;
    }}
  }}).observe(document, {{ childList: true, subtree: true }});
  // a frame paints the offer when it is in the DOM with a layout box at the frame's callback;
  // each start has a loop of its own, which ends with the next start or a stop
  let loop = 0;
  const sample = (own) => {{
    const frame = (time) => {{
      if (!running || own !== loop) return;
      reading.frames.push(time);
      const offer = document.querySelector(OFFER);
      if (offer !== null) {{
        const box = offer.getBoundingClientRect();
        if (box.width > 0 && box.height > 0) reading.painted += 1;
      }}
      requestAnimationFrame(frame);
    }};
    requestAnimationFrame(frame);
  }};
  window.{GLOBAL} = {{
    start() {{
      const now = performance.now();
      const shown = document.querySelector(OFFER) !== null;
      reading = {{
        testids: document.querySelector(PLAYER_BUTTON) !== null,
        shows: shown ? 1 : 0,
        spans: [],
        painted: 0,
        frames: [],
      }};
      shownAt = shown ? now : null;
      running = true;
      loop += 1;
      sample(loop);
    }},
    stop() {{
      running = false;
      if (shownAt !== null) reading.spans.push([shownAt, performance.now()]);
      shownAt = null;
      return reading;
    }},
  }};
}})();
"""


@dataclass(frozen=True)
class Reading:
    """What the probe saw of the offer between its start and stop."""

    # whether the frontend has the lab's test ids
    measurable: bool
    # how often the offer was inserted, and for how long it stayed, in ms on the page's clock
    shows: int = 0
    in_dom_ms: float = 0.0
    painted_frames: int = 0
    # the times of the animation frames, in ms on the page's clock
    frames: tuple[float, ...] = ()

    @classmethod
    def from_page(cls, raw: Mapping[str, Any]) -> Reading:
        """Return the reading of what the init script's `stop()` returned."""
        if not raw["testids"]:
            return cls(measurable=False)
        return cls(
            measurable=True,
            shows=int(raw["shows"]),
            in_dom_ms=sum((end - start for start, end in raw["spans"]), 0.0),
            painted_frames=int(raw["painted"]),
            frames=tuple(float(time) for time in raw["frames"]),
        )

    @property
    def intervals(self) -> list[float]:
        """Return the ms between one animation frame and the next."""
        return [later - earlier for earlier, later in pairwise(self.frames)]

    def outcome(self) -> str:
        """Return measured, inconclusive or not measurable."""
        if not self.measurable:
            return NOT_MEASURABLE
        intervals = self.intervals
        if not intervals or statistics.median(intervals) > MAX_RAF_MEDIAN_MS:
            return INCONCLUSIVE
        return MEASURED

    def properties(self) -> dict[str, object]:
        """Return the JUnit properties of the reading, the `probe` line last."""
        outcome = self.outcome()
        if not self.measurable:
            return {
                "offer_probe": outcome,
                "probe": f"{NAME} {outcome}: the frontend has no test id {PLAYER_BUTTON_TEST_ID}",
            }
        intervals = self.intervals
        median = round(statistics.median(intervals), 1) if intervals else None
        p95 = round(percentile(intervals, RAF_PERCENTILE), 1) if intervals else None
        in_dom = round(self.in_dom_ms, 1)
        frames = f"{median} ms median, {p95} ms p95" if intervals else "none"
        return {
            "offer_probe": outcome,
            "offer_shown": self.shows,
            "offer_in_dom_ms": in_dom,
            "offer_painted_frames": self.painted_frames,
            "raf_frames": len(self.frames),
            "raf_median_ms": median if median is not None else "-",
            "raf_p95_ms": p95 if p95 is not None else "-",
            "probe": (
                f"{NAME} {outcome}: shown {self.shows}x, {in_dom} ms in the DOM, painted in "
                f"{self.painted_frames} frames; frame interval {frames} over {len(self.frames)}"
                " frames"
            ),
        }


def percentile(values: list[float], fraction: float) -> float:
    """Return the nearest-rank percentile of `values`: the least value `fraction` of them reach."""
    ordered = sorted(values)
    return ordered[max(math.ceil(fraction * len(ordered)) - 1, 0)]


async def install(page: Page, record_property: Callable[[str, object], None]) -> bool:
    """Add the probe's init script to the page before it opens the UI; return whether it did.

    A failure is reported instead of raised.
    """
    try:
        await page.add_init_script(INIT_SCRIPT)
    except Exception as err:  # the probe only reports, whatever went wrong
        _failed(record_property, f"install: {err}")
        return False
    return True


async def start(page: Page, record_property: Callable[[str, object], None]) -> bool:
    """Start watching the offer; report a failure instead of raising, and return False then."""
    try:
        await page.evaluate(f"window.{GLOBAL}.start()")
    except Exception as err:  # the probe only reports, whatever went wrong
        _failed(record_property, f"start: {err}")
        return False
    return True


async def finish(page: Page, record_property: Callable[[str, object], None]) -> None:
    """Stop watching the offer and record the reading; report a failure instead of raising."""
    try:
        raw = await page.evaluate(f"window.{GLOBAL}.stop()")
        reading = Reading.from_page(raw)
    except Exception as err:  # the probe only reports, whatever went wrong
        _failed(record_property, f"stop: {err}")
        return
    for name, value in reading.properties().items():
        record_property(name, value)


def _failed(record_property: Callable[[str, object], None], why: str) -> None:
    """Record that the probe failed, with the first line of why."""
    first = next(iter(why.splitlines()), why)
    record_property("offer_probe", FAILED)
    record_property("probe", f"{NAME} {FAILED}: {first}")
