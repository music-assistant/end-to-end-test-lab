"""Lease manager tests with a fake clock."""

from dataclasses import asdict
from itertools import pairwise

import pytest

from labctl.config import BenchConfig
from labctl.leases import LeaseManager, account_resource, device_resource, resource_names


class FakeClock:
    """Manually advanced clock."""

    def __init__(self) -> None:
        """Start at t=0."""
        self.now = 0.0

    def __call__(self) -> float:
        """Return the current fake time."""
        return self.now


def test_acquire_and_queue_order() -> None:
    """Requests queue FIFO; a waiter on a busy account does not block one that can run."""
    manager = LeaseManager(2, {"account:a"}, default_ttl=120, clock=FakeClock())
    first = manager.request("agent-1", "dev", ["account:a"])
    blocked = manager.request("agent-2", "dev", ["account:a"])
    free = manager.request("agent-3", "dev")
    queued = manager.request("agent-4", "dev")

    assert manager.position(first.id) == 0
    assert manager.position(free.id) == 0
    assert manager.position(blocked.id) == 1
    assert manager.position(queued.id) == 2


def test_expiry_reclaims() -> None:
    """Heartbeats keep a lease; once they stop, the sweep frees it for the next waiter."""
    clock = FakeClock()
    manager = LeaseManager(1, set(), default_ttl=120, clock=clock)
    held = manager.request("agent-1", "dev")
    waiting = manager.request("agent-2", "dev")

    clock.now = 100
    manager.heartbeat(held.id)
    manager.heartbeat(waiting.id)
    clock.now = 200
    assert not manager.sweep()

    clock.now = 221
    manager.heartbeat(waiting.id)
    assert manager.sweep()
    assert [lease.id for lease in manager.leases] == [waiting.id]


def test_release_wakes_next_waiter() -> None:
    """Releasing a lease grants the head of the queue."""
    manager = LeaseManager(1, set(), default_ttl=120, clock=FakeClock())
    held = manager.request("agent-1", "dev")
    waiting = manager.request("agent-2", "dev")

    manager.release(held.id)

    assert manager.position(waiting.id) == 0
    assert manager.queue == []


def test_device_leases() -> None:
    """A busy device queues the next run for it; runs on other devices go ahead."""
    names = resource_names([], ["sonos-1", "wiim-1"])
    manager = LeaseManager(3, names, default_ttl=120, clock=FakeClock())
    first = manager.request("agent-1", "dev", [device_resource("sonos-1")])
    same = manager.request("agent-2", "dev", [device_resource("sonos-1")])
    other = manager.request("agent-3", "dev", [device_resource("wiim-1")])

    assert manager.position(first.id) == 0
    assert manager.position(same.id) == 1
    assert manager.position(other.id) == 0
    with pytest.raises(ValueError, match="device:nesthub-1"):
        manager.request("agent-4", "dev", [device_resource("nesthub-1")])


def test_session_runs_share_its_names() -> None:
    """Runs in a session use its device one at a time; other sessions and runs wait for it."""
    sonos = device_resource("sonos-1")
    manager = LeaseManager(3, {sonos}, default_ttl=120, clock=FakeClock())
    session = manager.request("marcel", "session", [sonos], slot=False)
    run = manager.request("marcel", "dev", [sonos], parent=session.id)
    sibling = manager.request("marcel", "dev", [sonos], parent=session.id)
    other_session = manager.request("marvin", "session", [sonos], slot=False)
    top_level = manager.request("agent", "dev", [sonos])

    assert manager.position(session.id) == 0
    assert manager.position(run.id) == 0
    assert manager.position(sibling.id) == 1
    assert manager.position(other_session.id) == 2
    assert manager.position(top_level.id) == 3

    manager.release(run.id)
    assert manager.position(sibling.id) == 0
    assert manager.position(other_session.id) == 1


def test_sessions_take_no_slot() -> None:
    """Capacity limits runs only: a session starts while every slot is taken."""
    manager = LeaseManager(1, set(), default_ttl=120, clock=FakeClock())
    session = manager.request("marcel", "session", slot=False)
    run = manager.request("marcel", "dev", parent=session.id)
    second_run = manager.request("marcel", "dev", parent=session.id)
    other_session = manager.request("marvin", "session", slot=False)

    assert manager.position(run.id) == 0
    assert manager.position(second_run.id) == 1
    assert manager.position(other_session.id) == 0


def test_hardware_session_runs_go_first() -> None:
    """Runs in a session with bench hardware get a free slot before runs that queued earlier.

    Each group keeps its order, and a granted run keeps its slot.
    """
    sonos, spotify = device_resource("sonos-1"), account_resource("spotify-a")
    manager = LeaseManager(1, {sonos, spotify}, default_ttl=120, clock=FakeClock())
    gate = manager.request("agent", "pr/1")
    later_gate = manager.request("agent", "pr/2")
    music = manager.request("marvin", "session", [spotify], slot=False)
    music_run = manager.request("marvin", "dev", [spotify], parent=music.id)
    bench = manager.request("marcel", "session", [sonos], slot=False)
    device_run = manager.request("marcel", "dev", [sonos], parent=bench.id)
    virtual_run = manager.request("marcel", "dev", parent=bench.id)

    assert manager.position(gate.id) == 0
    order = [device_run.id, virtual_run.id, later_gate.id, music_run.id]
    assert [lease.id for lease in manager.queue] == order

    for released, granted in pairwise([gate.id, *order]):
        manager.release(released)
        assert manager.position(granted) == 0


def test_hardware_session_run_waiting_for_a_name_holds_up_nobody() -> None:
    """A session run that waits for its device leaves a free slot to the next waiter."""
    sonos = device_resource("sonos-1")
    manager = LeaseManager(2, {sonos}, default_ttl=120, clock=FakeClock())
    bench = manager.request("marcel", "session", [sonos], slot=False)
    manager.request("marcel", "dev", [sonos], parent=bench.id)
    sibling = manager.request("marcel", "dev", [sonos], parent=bench.id)
    gate = manager.request("agent", "pr/1")

    assert manager.position(sibling.id) == 1
    assert manager.position(gate.id) == 0


def test_run_leases_only_what_its_session_holds() -> None:
    """A run names only what its session holds, and only from a granted session."""
    sonos, wiim = device_resource("sonos-1"), device_resource("wiim-1")
    manager = LeaseManager(2, {sonos, wiim}, default_ttl=120, clock=FakeClock())
    session = manager.request("marcel", "session", [sonos], slot=False)
    queued = manager.request("marvin", "session", [sonos], slot=False)

    with pytest.raises(ValueError, match="does not hold device:wiim-1"):
        manager.request("marcel", "dev", [wiim], parent=session.id)
    with pytest.raises(ValueError, match="not granted"):
        manager.request("marvin", "dev", parent=queued.id)
    with pytest.raises(KeyError, match="unknown lease nope"):
        manager.request("marcel", "dev", parent="nope")
    run = manager.request("marcel", "dev", parent=session.id)
    with pytest.raises(ValueError, match="not a session"):
        manager.request("marcel", "dev", parent=run.id)


def test_releasing_a_session_releases_its_runs() -> None:
    """A session's granted and queued runs go with it, also when it expires along with them."""
    clock = FakeClock()
    manager = LeaseManager(1, set(), default_ttl=120, clock=clock)
    session = manager.request("marcel", "session", slot=False)
    manager.request("marcel", "dev", parent=session.id)
    manager.request("marcel", "dev", parent=session.id)

    manager.release(session.id)
    assert manager.leases == []
    assert manager.queue == []

    session = manager.request("marcel", "session", slot=False)
    manager.request("marcel", "dev", parent=session.id)
    clock.now = 200
    assert manager.sweep()
    assert manager.leases == []


def test_bench_resource_names() -> None:
    """Microphones, line inputs and HAOS slots are numbered from 1; inputs bring the interface."""
    names = resource_names(["spotify-a"], ["sonos-1"], BenchConfig(1, 2, 1))
    assert names == {
        "account:spotify-a",
        "device:sonos-1",
        "mic:1",
        "line:1",
        "line:2",
        "haos:1",
        "audio",
    }
    assert resource_names([], [], BenchConfig(haos_slots=1)) == {"haos:1"}


def test_state_keeps_sessions() -> None:
    """A snapshot round trip keeps a run in its session; a snapshot from before sessions loads."""
    manager = LeaseManager(1, set(), default_ttl=120, clock=FakeClock())
    session = manager.request("marcel", "session", slot=False)
    run = manager.request("marcel", "dev", parent=session.id)

    restored = LeaseManager(1, set(), default_ttl=120, clock=FakeClock())
    restored.load(manager.to_dict())
    restored.release(session.id)
    assert restored.leases == []

    old = {key: value for key, value in asdict(run).items() if key not in ("parent", "slot")}
    restored.load({"leases": [old], "queue": []})
    assert restored.leases[0].slot


def test_checked_name_is_blocked_once_its_last_lease_ends() -> None:
    """A checked device stays with its session until that ends, then waits for its check."""
    vpe = device_resource("vpe-1")
    manager = LeaseManager(2, {vpe}, default_ttl=120, clock=FakeClock())
    manager.checked = frozenset({vpe})
    session = manager.request("marcel", "session", [vpe], slot=False)
    run = manager.request("marcel", "dev", [vpe], parent=session.id)
    waiter = manager.request("marvin", "session", [vpe], slot=False)

    manager.release(run.id)
    assert manager.blocked == {}
    manager.release(session.id)
    assert manager.blocked == {vpe: "waiting for its check"}
    assert manager.position(waiter.id) == 1

    manager.block(vpe, "checking its firmware")
    assert manager.blocked == {vpe: "checking its firmware"}
    manager.unblock(vpe)
    assert manager.blocked == {}
    assert manager.position(waiter.id) == 0


def test_state_keeps_blocked_names() -> None:
    """A snapshot round trip keeps a block; a snapshot from before blocks loads without any."""
    vpe = device_resource("vpe-1")
    manager = LeaseManager(1, {vpe}, default_ttl=120, clock=FakeClock())
    manager.checked = frozenset({vpe})
    manager.release(manager.request("marcel", "session", [vpe], slot=False).id)

    restored = LeaseManager(1, {vpe}, default_ttl=120, clock=FakeClock())
    restored.load(manager.to_dict())
    assert restored.blocked == {vpe: "waiting for its check"}
    assert restored.position(restored.request("marvin", "dev", [vpe]).id) == 1
    restored.load({"leases": [], "queue": []})
    assert restored.blocked == {}
