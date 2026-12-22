"""The player bar of the UI by role and accessible name: its player button and its group panel."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from playwright.async_api import Locator, Page

# the player button's accessible name is `Select player: <player>`
SELECT_PLAYER = "Select player: "
# the group button's is `Group members: <n> Players`, the group panel's heading `Group members`
GROUP_MEMBERS = "Group members"
# the page's handle on the stopwatch of a selection
STOPWATCH = "__labSelectionStopwatch"
# times, on the page's clock, the next click and the first moment after it that the player button
# shows one of the given players; it only reports, the tests assert on the UI itself
ARM_STOPWATCH = f"""(players) => {{
  const shown = new Set(players.map((player) => `{SELECT_PLAYER}${{player}}`));
  const watch = {{ clicked: null, moved: null }};
  window.{STOPWATCH} = watch;
  const onBar = () =>
    [...document.querySelectorAll('[aria-label^="{SELECT_PLAYER}"]')].some((button) =>
      shown.has(button.getAttribute("aria-label")),
    );
  document.addEventListener(
    "click",
    () => {{
      watch.clicked = performance.now();
      if (onBar()) watch.moved = watch.clicked;
    }},
    {{ capture: true, once: true }},
  );
  const observer = new MutationObserver(() => {{
    if (watch.clicked === null || watch.moved !== null || !onBar()) return;
    watch.moved = performance.now();
    observer.disconnect();
  }});
  observer.observe(document.body, {{
    subtree: true,
    childList: true,
    characterData: true,
    attributes: true,
    attributeFilter: ["aria-label"],
  }});
}}"""


def named(player: str) -> re.Pattern[str]:
    """Match an accessible name or text that holds the player name `player` as a whole word."""
    # lab-slim-1 is no part of lab-slim-10
    return re.compile(rf"(?<![\w-]){re.escape(player)}(?![\w-])")


def bar(page: Page) -> Locator:
    """Return the player bar; Discover's own content is in `main`."""
    return page.get_by_role("contentinfo")


def player_button(page: Page, players: Iterable[str]) -> Locator:
    """Return the player bar's button that opens the player list, showing one of `players`."""
    shown = "|".join(map(re.escape, players))
    return bar(page).get_by_role("button", name=re.compile(rf"^{SELECT_PLAYER}({shown})$"))


async def selected(page: Page) -> str:
    """Return the player the player bar shows as selected."""
    button = bar(page).get_by_role("button", name=re.compile(rf"^{SELECT_PLAYER}"))
    label = await button.get_attribute("aria-label") or ""
    return label.removeprefix(SELECT_PLAYER)


async def shown(page: Page) -> str | None:
    """Return the player the player bar shows now, None without a player button; it never waits."""
    buttons = bar(page).get_by_role("button", name=re.compile(rf"^{SELECT_PLAYER}"))
    labels = await buttons.evaluate_all("(all) => all.map((b) => b.getAttribute('aria-label'))")
    return str(labels[0] or "").removeprefix(SELECT_PLAYER) if labels else None


def group_button(page: Page, count: int) -> Locator:
    """Return the player bar's button that opens the group panel of `count` players."""
    name = re.compile(rf"^{GROUP_MEMBERS}: {count} players?$", re.IGNORECASE)
    return bar(page).get_by_role("button", name=name)


def group_panel(page: Page) -> Locator:
    """Return the group panel the group button opens, outside the player bar."""
    heading = page.get_by_role("heading", name=GROUP_MEMBERS, exact=True)
    return page.get_by_role("dialog").filter(has=heading)


def other_dialogs(page: Page) -> Locator:
    """Return every open dialog but the group panel, as one that asks before the music goes on."""
    heading = page.get_by_role("heading", name=GROUP_MEMBERS, exact=True)
    dialogs = page.get_by_role("dialog").or_(page.get_by_role("alertdialog"))
    return dialogs.filter(has_not=heading)


async def arm_stopwatch(page: Page, players: Iterable[str]) -> None:
    """Time the next click until the player button shows one of `players`, see `moved_ms`."""
    await page.evaluate(ARM_STOPWATCH, list(players))


async def moved_ms(page: Page) -> float | None:
    """Return the ms from the click to the player button showing the player, None if not yet."""
    watch = await page.evaluate(f"window.{STOPWATCH}")
    if not watch or watch["clicked"] is None or watch["moved"] is None:
        return None
    return round(float(watch["moved"]) - float(watch["clicked"]), 1)
