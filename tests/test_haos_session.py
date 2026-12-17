"""What a session's HAOS keeps between `lab haos up` and `lab haos down`."""

import json
import stat
import threading
import time
from pathlib import Path

import pytest

from labctl import haos, haos_session
from labctl.config import BrokerConfig, LabConfig


@pytest.fixture
def config(tmp_path: Path) -> LabConfig:
    """Return a lab with the golden of runs without a set and the HAOS token."""
    golden = tmp_path / "golden" / "tier1"
    golden.mkdir(parents=True)
    (golden / "settings.json").write_text(json.dumps({"server_id": "0" * 32, "providers": {}}))
    (golden / "auth.db").write_bytes(b"auth")
    (golden / "token").write_text("lab-token\n")
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "haos-token").write_text("ha-token\n")
    broker = BrokerConfig(tmp_path / "sock", tmp_path / "state.json", 1, 120, 30)
    return LabConfig(tmp_path, broker, tmp_path / "server.git", "upstream", {})


async def test_up_keeps_a_private_state_with_its_hold(
    config: LabConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`up` keeps its state in a dir only its user reads, with the hold `down` releases."""
    monkeypatch.delenv("LAB_HAOS_1", raising=False)
    state = tmp_path / "state"
    # the session has no HAOS VM here, so `up` stops once it looks for one
    with pytest.raises(haos.HaosError, match="no haos:1"):
        await haos_session.up(config, 1, "dev", None, {}, state=state, hold="child-1")
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert haos_session.hold_of(1, state) == "child-1"
    # the hold stays until `down` released it, so a failed release can be run again
    with pytest.raises(haos.HaosError, match="still up"):
        haos_session.check_down(1, state)
    haos_session.clear(1, state)
    assert not state.exists()
    assert haos_session.hold_of(1, state) is None


async def test_up_twice_needs_a_down(config: LabConfig, tmp_path: Path) -> None:
    """A second `up` refuses before it seeds anything over what the first one left."""
    state = tmp_path / "state"
    state.mkdir()
    (state / haos_session.SEEDED_FILE).write_text(
        json.dumps({"account_sets": ["tidal-a"], "providers": {}})
    )
    with pytest.raises(haos.HaosError, match="run `lab haos down 1` first"):
        await haos_session.up(config, 1, "dev", None, {}, state=state)
    assert (state / haos_session.SEEDED_FILE).exists()


class FakeHome:
    """A HAOS that records the dev app stopping."""

    def __init__(self, calls: list[str]) -> None:
        """Record into `calls`."""
        self.calls = calls

    async def __aenter__(self) -> "FakeHome":
        """Log in."""
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Log out."""


async def test_down_without_account_sets(
    config: LabConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`down` after an `up` without account sets stops the app and writes nothing back."""
    calls: list[str] = []
    monkeypatch.setenv("LAB_HAOS_1", "10.0.0.5")
    monkeypatch.setattr(haos, "HomeAssistant", lambda *args, **kwargs: FakeHome(calls))

    async def stop(home: FakeHome) -> None:
        home.calls.append("stop")

    async def settings(home: FakeHome, path: Path) -> None:
        raise AssertionError("no account set to write back")

    monkeypatch.setattr(haos, "stop", stop)
    monkeypatch.setattr(haos, "settings", settings)
    state = tmp_path / "state"
    state.mkdir()
    (state / haos_session.SEEDED_FILE).write_text(json.dumps({"account_sets": [], "providers": {}}))
    assert await haos_session.down(config, 1, state) is None
    assert calls == ["stop"]
    assert not (state / haos_session.SEEDED_FILE).exists()


async def test_down_after_a_failed_up(config: LabConfig, tmp_path: Path) -> None:
    """`down` of an `up` that never seeded has no app to stop."""
    state = tmp_path / "state"
    state.mkdir()
    assert await haos_session.down(config, 1, state) is None


def test_one_up_or_down_at_a_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A second `up` or `down` of a slot refuses, or waits, while one runs."""
    monkeypatch.setattr(haos_session, "LOCK_POLL_S", 0.01)
    state = tmp_path / "state"
    with haos_session.slot_lock(1, state=state):
        with pytest.raises(haos.HaosError, match="haos:1 is busy"):
            with haos_session.slot_lock(1, state=state):
                pass
        # another slot is free
        with haos_session.slot_lock(2, state=tmp_path / "other"):
            pass
    released = threading.Event()

    def hold() -> None:
        with haos_session.slot_lock(1, state=state):
            released.wait(5)
            time.sleep(0.1)

    holder = threading.Thread(target=hold)
    holder.start()
    time.sleep(0.05)
    released.set()
    # waits for the holder to let go
    with haos_session.slot_lock(1, 5.0, state):
        pass
    holder.join()
