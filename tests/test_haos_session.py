"""What a session's HAOS keeps between `lab haos up` and `lab haos down`."""

import json
import stat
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
    assert (state / haos_session.HOLD_FILE).read_text() == "child-1"
    assert haos_session.take_hold(1, state) == "child-1"
    assert not state.exists()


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


async def test_down_without_account_sets(config: LabConfig, tmp_path: Path) -> None:
    """`down` after an `up` without account sets has nothing to write back."""
    state = tmp_path / "state"
    state.mkdir()
    (state / haos_session.SEEDED_FILE).write_text(json.dumps({"account_sets": [], "providers": {}}))
    assert await haos_session.down(config, 1, state) is None
    assert not (state / haos_session.SEEDED_FILE).exists()
