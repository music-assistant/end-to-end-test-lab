"""Gate area frontend: taking the leader out of its group in the UI passes the selection on.

Each flow groups the Sendspin players through the API, opens the UI with the leader selected and
unticks the leader in the player bar's group panel, as a user takes it out of its group:

- a stopped group with an empty queue: the selection moves to a member at once, the page sends the
  leader's removal and the server takes the leader out (frontend#3663);
- a playing group of two or three: no dialog asks whether the music goes on, the selection moves
  to a member at once and ends on the member the server gave the queue, which plays it on
  (frontend#3666).

The playing flows run the offer probe, which only reports, see `offer_probe`. The deadlines after
the untick are judged on what watchers recorded from the click on, see `watch`: a step that comes
after a slow one still fails what came too late and passes what came in time.
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Callable, Collection
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from music_assistant_models.enums import EventType, PlaybackState, QueueOption
from playwright.async_api import Locator, Page, WebSocket, expect

from scenarios.checks.context import CaptureLoader, CheckContext, step
from scenarios.checks.players import _heard
from scenarios.checks.queue import HEARD_MIN_S, HEARD_TIMEOUT_S, POLL_S, START_TIMEOUT_S, tracks
from scenarios.frontend import offer_probe, player_bar, watch
from scenarios.helpers import queue_playing, until

if TYPE_CHECKING:
    from music_assistant_client import MusicAssistantClient
    from music_assistant_models.media_items import MediaItemType

    from labctl.analyze import Manifest
    from scenarios.conftest import EventRecorder

pytestmark = [
    pytest.mark.gate,
    pytest.mark.area_frontend,
    # the session's browser lives in the session's event loop
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.timeout(180),
]

STOPPED_ISSUES = ("frontend#3663",)
PLAYING_ISSUES = ("frontend#3666",)
# the Sendspin roles of the area: a leader and the members it groups
LEADER = "sendspin-1"
MEMBERS = ("sendspin-2", "sendspin-3")
# 60 s: it plays through every flow
LONG_TONE = "a1t4"
# the selection moves in the click itself; the UI shows it within a frame or two
AT_ONCE_MS = 2_000
SENT_S = 5.0
# the server takes the leader out of the group, and the selection follows the queue, within
UNGROUPED_S = 10.0
FOLLOWS_S = 10.0
GROUPED_S = 10.0
# a member plays the queue on: a stop, a swap of queues and a start
PLAYS_ON_S = 15.0
SETTLED_S = 15.0
# the server's state is in the client already: sampling it costs nothing
SERVER_SAMPLE_S = 0.05
SET_MEMBERS = "players/cmd/set_members"
# what the frontend remembers the selected player in, a preference of the user on the server
SELECTED_PREFERENCE = "activePlayerId"


@dataclass
class SetMembers:
    """The set_members commands the page sent the server, with the monotonic time each went out."""

    sent: list[tuple[float, dict[str, Any]]] = field(default_factory=list)

    def watch(self, page: Page) -> None:
        """Record the commands of the page's WebSockets from now on."""
        page.on("websocket", self._socket)

    def removing(self, leader_id: str) -> float | None:
        """Return when the page sent the leader's own removal from its group, None if not yet."""
        return next(
            (
                at
                for at, args in self.sent
                if args.get("target_player") == leader_id
                and leader_id in (args.get("player_ids_to_remove") or [])
            ),
            None,
        )

    def _socket(self, socket: WebSocket) -> None:
        socket.on("framesent", self._frame)

    def _frame(self, payload: str | bytes) -> None:
        # only this command's arguments: the `auth` command's hold the token
        try:
            message = json.loads(payload)
        except ValueError:
            return
        if isinstance(message, dict) and message.get("command") == SET_MEMBERS:
            self.sent.append((time.monotonic(), message.get("args") or {}))


@dataclass(frozen=True)
class LeaderState:
    """How the server has the leader: in a group or out of it, and its playback state."""

    grouped: bool
    playback: PlaybackState

    @property
    def out(self) -> bool:
        """Whether the leader is out of its group and idle, as a flow wants it after the untick."""
        return not self.grouped and self.playback != PlaybackState.PLAYING

    def __str__(self) -> str:
        """Return `grouped` or `out` with the playback state, as a timeline shows it."""
        return f"{'grouped' if self.grouped else 'out'}, {self.playback.value}"


@pytest_asyncio.fixture(loop_scope="session")
async def sendspin(
    client: MusicAssistantClient, players: dict[str, str]
) -> AsyncIterator[dict[str, str]]:
    """Map the Sendspin roles to their player ids, each idle, alone and with an empty queue.

    It leaves them so again after the test, for the next flow and for the smoke flow, which
    expects every player listed on its own.
    """
    ids = {role: players[role] for role in (LEADER, *MEMBERS)}
    await _reset(client, ids.values())
    yield ids
    await _reset(client, ids.values())


async def test_leader_leaves_stopped_group(
    page: Page,
    page_errors: list[str],
    client: MusicAssistantClient,
    sendspin: dict[str, str],
    record_property: Callable[[str, object], None],
) -> None:
    """Unticking the selected leader of a stopped group moves the selection to a member at once."""
    flow = "leader_leaves_stopped"
    leader_id, member_ids = sendspin[LEADER], [sendspin[role] for role in MEMBERS]
    members = [_name(role) for role in MEMBERS]
    removal = SetMembers()
    leader = _leader_watcher(client, leader_id, member_ids)
    with step(record_property, f"{flow}.grouped", STOPPED_ISSUES):
        await _group(client, leader_id, member_ids)
        await _select(client, leader_id)
    with step(record_property, f"{flow}.leader_selected", STOPPED_ISSUES):
        removal.watch(page)
        await _open_ui(page)
    with step(record_property, f"{flow}.panel_open", STOPPED_ISSUES):
        leader_box = await _open_group_panel(page, 1 + len(MEMBERS))
    try:
        with step(record_property, f"{flow}.leader_unticked", STOPPED_ISSUES):
            await player_bar.arm_stopwatch(page, members)
            await leader.start()
            clicked = time.monotonic()
            await leader_box.click()
        with step(record_property, f"{flow}.selection_moves_at_once", STOPPED_ISSUES):
            await _moved(page, members, record_property)
        with step(record_property, f"{flow}.removal_sent", STOPPED_ISSUES):
            took = await watch.within(
                lambda: removal.removing(leader_id),
                clicked,
                SENT_S,
                f"{SET_MEMBERS} taking {LEADER} out",
                lambda: f"the page sent {SET_MEMBERS} {[args for _, args in removal.sent]}",
            )
            record_property("removal_sent_ms", round(took * 1000))
        with step(record_property, f"{flow}.server_ungroups", STOPPED_ISSUES):
            await _leader_out(client, leader_id, member_ids, leader, clicked, record_property)
            await expect(player_bar.player_button(page, members)).to_be_visible()
    finally:
        await leader.stop()
    with step(record_property, f"{flow}.no_page_errors"):
        assert page_errors == []


@pytest.mark.parametrize("count", [2, 3], ids=["pair", "trio"])
async def test_leader_leaves_playing_group(
    count: int,
    page: Page,
    page_errors: list[str],
    client: MusicAssistantClient,
    players: dict[str, str],
    sendspin: dict[str, str],
    tones: Manifest,
    capture: CaptureLoader,
    events: EventRecorder,
    record_property: Callable[[str, object], None],
) -> None:
    """Unticking the selected leader of a playing group keeps the music and the selection on it.

    No dialog asks first, the selection moves to a member at once and ends, within 10 s, on the
    member the server gave the queue, which plays it on.
    """
    flow = "leader_leaves_playing"
    ctx = CheckContext(client, players, tones, capture, events, record_property)
    roles = MEMBERS[: count - 1]
    leader_id, member_ids = sendspin[LEADER], [sendspin[role] for role in roles]
    members = [_name(role) for role in roles]
    with step(record_property, f"{flow}.grouped", PLAYING_ISSUES):
        await _group(client, leader_id, member_ids)
    with step(record_property, f"{flow}.group_plays", PLAYING_ISSUES):
        started = time.time()
        media: list[MediaItemType] = [*await tracks(ctx, (LONG_TONE,))]
        await client.player_queues.play_media(leader_id, media, QueueOption.REPLACE)
        await events.wait_for(
            EventType.QUEUE_UPDATED, queue_playing(leader_id, 0), START_TIMEOUT_S, since=started
        )
        for role in roles:
            await _heard(ctx, role, (LONG_TONE,), started, HEARD_MIN_S, HEARD_TIMEOUT_S)
        queue = client.player_queues.get(leader_id)
        assert queue is not None and queue.current_item is not None, "the leader plays no item"
        item_id = queue.current_item.queue_item_id
        await _select(client, leader_id)
    with step(record_property, f"{flow}.leader_selected", PLAYING_ISSUES):
        installed = await offer_probe.install(page, record_property)
        await _open_ui(page)
    with step(record_property, f"{flow}.panel_open", PLAYING_ISSUES):
        leader_box = await _open_group_panel(page, count)
    shown = _selection_watcher(page)
    leader = _leader_watcher(client, leader_id, member_ids)
    recipient = _recipient_watcher(client, member_ids, item_id)
    probing = installed and await offer_probe.start(page, record_property)
    try:
        with step(record_property, f"{flow}.leader_unticked", PLAYING_ISSUES):
            await player_bar.arm_stopwatch(page, members)
            await shown.start()
            await leader.start()
            await recipient.start()
            clicked = time.monotonic()
            await leader_box.click()
        prompt = player_bar.other_dialogs(page)
        with step(record_property, f"{flow}.no_prompt", PLAYING_ISSUES):
            either = player_bar.player_button(page, members).or_(prompt).first
            neither = f"neither the selection moved nor a dialog showed within {AT_ONCE_MS} ms"
            await expect(either, neither).to_be_visible(timeout=AT_ONCE_MS)
            assert await prompt.count() == 0, f"a dialog asks: {await prompt.first.inner_text()}"
        with step(record_property, f"{flow}.selection_moves_at_once", PLAYING_ISSUES):
            record_property("first_selected", await _moved(page, members, record_property))
        with step(record_property, f"{flow}.member_plays", PLAYING_ISSUES):
            taker = await _queue_taker(recipient, clicked, record_property)
            role = next(role for role in roles if sendspin[role] == taker)
            record_property("queue_member", _name(role))
        with step(record_property, f"{flow}.selection_follows_queue", PLAYING_ISSUES):
            await _follows(shown, _name(role), clicked, record_property)
            following = player_bar.player_button(page, [_name(role)])
        with step(record_property, f"{flow}.leader_out", PLAYING_ISSUES):
            await _leader_out(client, leader_id, member_ids, leader, clicked, record_property)
        with step(record_property, f"{flow}.tone_continues", PLAYING_ISSUES):
            resumed = time.time()
            await _heard(ctx, role, (LONG_TONE,), resumed, HEARD_MIN_S, HEARD_TIMEOUT_S)
            # the selection stayed with the music, and no dialog came up later on
            await expect(following).to_be_visible()
            assert await prompt.count() == 0, f"a dialog asks: {await prompt.first.inner_text()}"
    finally:
        await shown.stop()
        await leader.stop()
        await recipient.stop()
        if probing:
            await offer_probe.finish(page, record_property)
    with step(record_property, f"{flow}.no_page_errors"):
        assert page_errors == []


def _name(role: str) -> str:
    """Return the player name of a role."""
    return f"lab-{role}"


async def _open_ui(page: Page) -> None:
    """Open the UI and wait until the player bar shows the leader selected."""
    await page.goto("/")
    await expect(player_bar.player_button(page, [_name(LEADER)])).to_be_visible()


async def _open_group_panel(page: Page, count: int) -> Locator:
    """Open the group panel of the selected leader; return the leader's checkbox there.

    The panel lists the leader and its members ticked, and the leader can be unticked.
    """
    await player_bar.group_button(page, count).click()
    panel = player_bar.group_panel(page)
    await expect(panel).to_be_visible()
    for role in (LEADER, *MEMBERS[: count - 1]):
        await expect(panel.get_by_role("checkbox", name=_name(role), exact=True)).to_be_checked()
    leader_box = panel.get_by_role("checkbox", name=_name(LEADER), exact=True)
    await expect(leader_box).to_be_enabled()
    return leader_box


async def _moved(
    page: Page, members: list[str], record_property: Callable[[str, object], None]
) -> str:
    """Pass when the player bar shows a member AT_ONCE_MS after the untick at the latest; return it.

    The ms from the click to the player bar showing it, on the page's clock, go in the property
    `selection_moved_ms`.
    """
    moved = player_bar.player_button(page, members)
    message = f"the player bar shows none of {', '.join(members)} within {AT_ONCE_MS} ms"
    # this wait starts once the click returned; the page's stopwatch times from the click itself
    await expect(moved, message).to_be_visible(timeout=AT_ONCE_MS)
    took = await player_bar.moved_ms(page)
    record_property("selection_moved_ms", took if took is not None else "-")
    assert took is not None, "the page's stopwatch has no time from the click to the selection"
    late = f"the player bar showed a member {took} ms after the click, later than {AT_ONCE_MS} ms"
    assert took <= AT_ONCE_MS, late
    return await player_bar.selected(page)


async def _queue_taker(
    recipient: watch.Watcher[str | None],
    clicked: float,
    record_property: Callable[[str, object], None],
) -> str:
    """Pass when a member plays the leader's item PLAYS_ON_S after the untick at the latest.

    Return the id of that member, which plays it on its own queue, out of the leader's group. The
    seconds from the click to it go in `plays_on_s`.
    """
    took = await watch.within(
        lambda: recipient.timeline.first(lambda member_id: member_id is not None),
        clicked,
        PLAYS_ON_S,
        "a member playing the leader's queue item on its own queue",
        lambda: f"the member seen playing it: {recipient.describe(clicked)}",
    )
    record_property("plays_on_s", round(took, 1))
    return next(member_id for _, member_id in recipient.timeline.stretches if member_id is not None)


def _selection_watcher(page: Page) -> watch.Watcher[str]:
    """Return a watcher of the player the player bar shows, not started."""

    async def sample() -> str:
        return await player_bar.shown(page) or "no player button"

    return watch.Watcher(sample)


def _leader_watcher(
    client: MusicAssistantClient, leader_id: str, member_ids: list[str]
) -> watch.Watcher[LeaderState | None]:
    """Return a watcher of how the server has the leader, None while it lists none; not started."""

    async def sample() -> LeaderState | None:
        return _leader_state(client, leader_id, member_ids)

    return watch.Watcher(sample, SERVER_SAMPLE_S)


def _leader_state(
    client: MusicAssistantClient, leader_id: str, member_ids: list[str]
) -> LeaderState | None:
    """Return how the server has the leader now, None while it lists no such player."""
    leader = client.players.get(leader_id)
    if leader is None:
        return None
    grouped = (
        leader.synced_to is not None
        or not set(leader.group_members) <= {leader_id}
        or any(
            (member := client.players.get(member_id)) is not None and member.synced_to == leader_id
            for member_id in member_ids
        )
    )
    return LeaderState(grouped, leader.playback_state)


def _recipient_watcher(
    client: MusicAssistantClient, member_ids: list[str], item_id: str
) -> watch.Watcher[str | None]:
    """Return a watcher of the member that plays `item_id` on its own queue, unsynced; not started.

    It sees None while no member does.
    """

    async def sample() -> str | None:
        return next(
            (
                member_id
                for member_id in member_ids
                if (queue := client.player_queues.get(member_id)) is not None
                and queue.state == PlaybackState.PLAYING
                and queue.current_item is not None
                and queue.current_item.queue_item_id == item_id
                and (player := client.players.get(member_id)) is not None
                and player.synced_to is None
            ),
            None,
        )

    return watch.Watcher(sample, SERVER_SAMPLE_S)


async def _follows(
    shown: watch.Watcher[str],
    player: str,
    clicked: float,
    record_property: Callable[[str, object], None],
) -> None:
    """Pass when the player bar shows `player` since FOLLOWS_S after the untick at the latest.

    The seconds from the click to the player bar showing it go in `selection_follows_s`.
    """
    took = await watch.within(
        lambda: shown.timeline.since(lambda value: value == player),
        clicked,
        FOLLOWS_S,
        f"the player bar showing {player}",
        lambda: f"the player bar showed {shown.describe(clicked)}",
    )
    record_property("selection_follows_s", round(took, 2))


async def _leader_out(
    client: MusicAssistantClient,
    leader_id: str,
    member_ids: list[str],
    leader: watch.Watcher[LeaderState | None],
    clicked: float,
    record_property: Callable[[str, object], None],
) -> None:
    """Pass when the server had the leader out, idle, UNGROUPED_S after the untick and still has.

    The seconds from the click to the server first having it so go in `leader_out_s`.
    """
    took = await watch.within(
        lambda: leader.timeline.first(lambda state: state is not None and state.out),
        clicked,
        UNGROUPED_S,
        f"{LEADER} out of its group and idle",
        lambda: f"the server had {LEADER} {leader.describe(clicked)}",
    )
    record_property("leader_out_s", round(took, 1))
    now = _leader_state(client, leader_id, member_ids)
    assert now is not None and now.out, (
        f"{LEADER} out of its group and idle {took:.1f} s after the untick, but now {now}"
    )
    # the member that leads the others now, as the server chose
    leads = [
        player.name
        for member_id in member_ids
        if (player := client.players.get(member_id)) is not None and len(player.group_members) > 1
    ]
    record_property("new_leader", leads[0] if leads else "-")


async def _select(client: MusicAssistantClient, player_id: str) -> None:
    """Have the frontend select `player_id` when it opens, as the user's remembered player."""
    user = await client.send_command("auth/me")
    preferences = dict(user.get("preferences") or {})
    preferences[SELECTED_PREFERENCE] = player_id
    await client.send_command("auth/user/update", user_id=user["user_id"], preferences=preferences)


async def _group(client: MusicAssistantClient, leader_id: str, member_ids: list[str]) -> None:
    """Group the members under the leader and wait until the server reports them synced."""
    await client.players.set_members(leader_id, player_ids_to_add=member_ids)

    def grouped() -> bool:
        leader = client.players.get(leader_id)
        return (
            leader is not None
            and set(member_ids) <= set(leader.group_members)
            and all(
                (member := client.players.get(member_id)) is not None
                and member.synced_to == leader_id
                for member_id in member_ids
            )
        )

    grouped.__name__ = f"{len(member_ids)} member(s) synced to {LEADER}"
    await until(grouped, GROUPED_S, POLL_S)


async def _reset(client: MusicAssistantClient, player_ids: Collection[str]) -> None:
    """Stop the players, take each out of its group, empty its queue and wait until they are so."""
    for player_id in player_ids:
        queue = client.player_queues.get(player_id)
        if queue is not None and queue.state != PlaybackState.IDLE:
            await client.player_queues.stop(player_id)
    for player_id in player_ids:
        player = client.players.get(player_id)
        if player is not None and player.synced_to is not None:
            await client.players.ungroup(player_id)
    for player_id in player_ids:
        await client.player_queues.clear(player_id)

    def apart() -> bool:
        for player_id in player_ids:
            player = client.players.get(player_id)
            queue = client.player_queues.get(player_id)
            if player is None or player.synced_to is not None:
                return False
            if not set(player.group_members) <= {player_id}:
                return False
            if player.playback_state == PlaybackState.PLAYING:
                return False
            if queue is not None and (queue.state == PlaybackState.PLAYING or queue.items):
                return False
        return True

    apart.__name__ = "the Sendspin players idle, alone and with an empty queue"
    await until(apart, SETTLED_S, POLL_S)
