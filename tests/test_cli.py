"""The lab command line."""

import json
import socket
from dataclasses import replace
from pathlib import Path

import pytest
from click.testing import CliRunner, Result

from labctl import cli
from labctl import devices as devices_module
from labctl.broker_client import BrokerClient
from labctl.config import REPO_ROOT, load_config
from labctl.devices import Device


def power_cycle(monkeypatch: pytest.MonkeyPatch, probe: str) -> Result:
    """Run `hw power-cycle` in a session on a device with `probe`, which labd turns on at once."""

    async def cycled(self: BrokerClient, lease_id: str, device: str) -> float:
        return 0.0

    monkeypatch.setattr(BrokerClient, "power_cycle", cycled)
    monkeypatch.setenv("LAB_SESSION", "session-1")
    config = replace(
        load_config(REPO_ROOT / "config" / "lab.example.toml"),
        devices={"sonos-2": Device(("sonos",), "Desk Sonos", ("3",), probe)},
    )
    return CliRunner().invoke(cli.hw_power_cycle, ["sonos-2"], obj=config)


def test_power_cycle_returns_once_the_device_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """A power cycle returns once the device answers its probe again after its boot time."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        result = power_cycle(monkeypatch, f"127.0.0.1:{server.getsockname()[1]}")
    assert result.exit_code == 0, result.output
    assert result.output == "sonos-2 is back on, waiting 0 s for it to boot\n"


def test_power_cycle_fails_when_the_device_does_not_come_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A device that does not answer its probe in time after its boot fails the power cycle."""
    monkeypatch.setattr(cli, "BACK_TIMEOUT_S", 0.1)
    monkeypatch.setattr(devices_module, "PROBE_INTERVAL_S", 0.01)
    with socket.create_server(("127.0.0.1", 0)) as server:
        refused = f"127.0.0.1:{server.getsockname()[1]}"
    result = power_cycle(monkeypatch, refused)
    assert result.exit_code == 1
    assert (
        f"Error: sonos-2 did not come back after its socket went on: no answer on {refused}"
        in result.output
    )


def test_run_refuses_devices_paired_under_different_server_ids(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A device run fails before it leases when its devices were paired under different ids."""

    def leased(*args: object) -> int:
        raise AssertionError("the run went ahead")

    monkeypatch.setattr(cli, "_run_all", leased)
    pairings = {f"tv-{n}": tmp_path / f"tv-{n}.json" for n in (1, 2)}
    for n, path in enumerate(pairings.values(), start=1):
        setup_data = {f"ap{n}": {"airplay_credentials": "c"}}
        path.write_text(json.dumps({"server_id": str(n) * 32, "setup_data": setup_data}))
    config = replace(
        load_config(REPO_ROOT / "config" / "lab.example.toml"),
        devices={device: Device(("airplay",), device.upper()) for device in pairings},
        pairings=pairings,
    )

    result = CliRunner().invoke(cli.run, ["--ref", "dev", "--providers", "tv-1,tv-2"], obj=config)

    assert result.exit_code == 1
    assert "Error: devices tv-1, tv-2 were paired under different server ids" in result.output
