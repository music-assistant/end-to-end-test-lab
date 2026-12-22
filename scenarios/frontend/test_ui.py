"""Gate area frontend: the UI the run's server serves logs in, lists the players and switches."""

from __future__ import annotations

import re
from collections.abc import Callable

import pytest
from playwright.async_api import Page, expect

from scenarios.checks.context import step

pytestmark = [
    pytest.mark.gate,
    pytest.mark.area_frontend,
    # the session's browser lives in the session's event loop
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.timeout(120),
]

# the user the run's token belongs to, which the sidebar's user menu names twice: display name
# and username
USER = "lab"


async def test_ui_smoke(
    page: Page,
    page_errors: list[str],
    players: dict[str, str],
    record_property: Callable[[str, object], None],
) -> None:
    """The UI opens logged in as `lab`, lists the run's players and switches the player bar."""
    # every planned role but the audio source, which the UI does not list; see `listed`
    names = [f"lab-{role}" for role in sorted(players)]
    assert len(names) >= 2, f"the player bar switches between two players, the run has {names}"
    # the player bar; Discover's own content is in `main`, the sidebar in another `main` around it
    footer, main = page.get_by_role("contentinfo"), page.get_by_role("main")
    with step(record_property, "ui_smoke.logged_in"):
        await page.goto("/")
        user_menu = page.get_by_role("button", name=re.compile(rf"\b{USER} {USER}$"))
        await expect(user_menu).to_be_visible()
        # the login form shows instead of the UI when the token does not log in
        await expect(page.get_by_role("button", name="Sign In")).to_have_count(0)
        await expect(page.get_by_role("textbox", name="Enter your password")).to_have_count(0)
    with step(record_property, "ui_smoke.secure_context"):
        # without one the frontend goes without crypto.subtle and its service worker
        assert await page.evaluate("isSecureContext"), "the run's server is no secure context"
    with step(record_property, "ui_smoke.players_listed"):
        # Discover opens with a row of the players
        for name in names:
            await expect(main.get_by_role("button", name=_named(name))).to_be_visible()
    with step(record_property, "ui_smoke.player_selected"):
        await expect(footer).to_contain_text(re.compile("|".join(map(re.escape, names))))
        text = await footer.inner_text()
        shown = [name for name in names if re.search(_named(name), text)]
        assert len(shown) == 1, f"the player bar shows {shown}"
        other = next(name for name in names if name != shown[0])
        # the player bar's own selector opens the list of players
        await footer.get_by_role("button", name=_named(shown[0])).click()
        players_dialog = page.get_by_role("dialog", name="Players")
        await players_dialog.get_by_role("button", name=_named(other)).click()
    with step(record_property, "ui_smoke.player_bar_follows"):
        await expect(footer.get_by_role("button", name=_named(other))).to_be_visible()
        await expect(footer).not_to_contain_text(_named(shown[0]))
    with step(record_property, "ui_smoke.no_page_errors"):
        assert page_errors == []


def _named(player: str) -> re.Pattern[str]:
    """Match an accessible name or text that holds the player name `player` as a whole word."""
    # lab-slim-1 is no part of lab-slim-10
    return re.compile(rf"(?<![\w-]){re.escape(player)}(?![\w-])")
