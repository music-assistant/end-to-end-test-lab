"""Power sockets of bench devices, with a fake clock and a power command that logs its calls."""

import math
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from labctl import devices as devices_module
from labctl import power as power_module
from labctl.config import PowerConfig
from labctl.devices import Device
from labctl.power import Power

WIIM = "device:wiim-1"
PAIR = "device:homepod-1"
CHARGER_A, CHARGER_B = "device:voicepe-1", "device:voicepe-2"
WIIM_PROBE, CHARGER_B_PROBE = "192.0.2.4:443", "192.0.2.52:6053"


class FakeClock:
    """Manually advanced clock."""

    def __init__(self) -> None:
        """Start at t=0."""
        self.now = 0.0

    def __call__(self) -> float:
        """Return the current fake time."""
        return self.now


class FakeProbe:
    """Probe that logs its tries as `probe <address>` among the calls of the power command."""

    def __init__(self, answering: dict[str, float]) -> None:
        """Answer each address of `answering` for that many tries, and any other never."""
        self._answering = answering
        self._tries: Counter[str] = Counter()

    async def __call__(self, address: str) -> bool:
        """Log a try of `address` and return whether it answers."""
        self._tries[address] += 1
        with power_module.COMMAND.with_name("calls").open("a") as calls:
            calls.write(f"probe {address}\n")
        return self._tries[address] <= self._answering.get(address, 0)


def bench(
    clock: FakeClock,
    answering: dict[str, float] | None = None,
    probe: Callable[[str], Awaitable[bool]] | None = None,
) -> Power:
    """Return power for a WiiM on socket 4, a stereo pair on 1 and 2, two Voice PEs on 5.

    The WiiM and the second Voice PE have a probe, which answers for the tries `answering` gives,
    or tries `probe` when given.
    """
    power = Power(clock, probe or FakeProbe(answering or {}))
    devices = {
        "wiim-1": Device(("wiim",), "WiiM Pro", ("4",), WIIM_PROBE),
        "homepod-1": Device(("airplay",), "Pair", ("1", "2")),
        "voicepe-1": Device(("esphome",), "Voice A", ("5",)),
        "voicepe-2": Device(("esphome",), "Voice B", ("5",), CHARGER_B_PROBE),
        "sonos-1": Device(("sonos",), "Office Sonos"),
    }
    power.configure(PowerConfig(idle_off_min=30, boot_s=90), devices)
    return power


async def test_on_at_grant_then_warm(power_command: Path) -> None:
    """A granted device's sockets go on and it boots for boot_s; a warm one needs no wait."""
    clock = FakeClock()
    power = bench(clock)
    power.update([WIIM, PAIR, "device:sonos-1", "account:spotify-a"])
    await power.drain()
    assert sorted(_calls(power_command)) == ["on 1", "on 2", "on 4"]
    assert power.booting([PAIR]) == 90
    assert power.booting(["device:sonos-1"]) == 0

    clock.now = 60
    power.update([WIIM])
    await power.drain()
    assert len(_calls(power_command)) == 3
    assert power.booting([WIIM]) == 30
    clock.now = 90
    assert power.booting([WIIM, PAIR]) == 0


async def test_boot_counts_from_when_the_on_finished(power_command: Path) -> None:
    """While the command still switches a socket on, its devices count as not booted yet."""
    _script(power_command, "sleep 0.3")
    clock = FakeClock()
    power = bench(clock)
    power.update([WIIM])
    clock.now = 100
    assert power.booting([WIIM]) == 90
    await power.drain()
    assert power.booting([WIIM]) == 90
    clock.now = 190
    assert power.booting([WIIM]) == 0


async def test_shared_socket_stays_on_while_any_device_on_it_is_leased(
    power_command: Path,
) -> None:
    """A socket goes off once no lease needed any of its devices for idle_off_min."""
    clock = FakeClock()
    power = bench(clock)
    power.update([CHARGER_A, CHARGER_B])
    clock.now = 3600
    power.update([CHARGER_B])
    clock.now = 3600 + 29 * 60
    power.update([])
    await power.drain()
    assert _calls(power_command, "5") == ["on 5"]

    clock.now = 3600 + 30 * 60
    power.update([])
    power.update([])
    await power.drain()
    assert _calls(power_command, "5") == ["on 5", "off 5"]

    power.update([CHARGER_A])
    await power.drain()
    assert _calls(power_command, "5") == ["on 5", "off 5", "on 5"]
    assert power.booting([CHARGER_A]) == 90


async def test_after_a_restart_unused_sockets_go_off_after_the_idle_time(
    power_command: Path,
) -> None:
    """After a restart every socket counts as just used; those of granted leases go on again."""
    clock = FakeClock()
    clock.now = 1000
    power = bench(clock)
    power.update([WIIM])
    await power.drain()
    assert power.booting([WIIM]) == 90
    clock.now = 1000 + 29 * 60
    power.update([WIIM, CHARGER_A])
    await power.drain()
    assert _calls(power_command) == ["on 4", "on 5"]

    clock.now = 1000 + 30 * 60
    power.update([WIIM, CHARGER_A])
    await power.drain()
    assert sorted(_calls(power_command)[2:]) == ["off 1", "off 2"]


async def test_reload_counts_a_new_socket_as_used_and_forgets_a_removed_one(
    power_command: Path,
) -> None:
    """A socket a reload adds counts as just used; a socket it removes is not switched again."""
    clock = FakeClock()
    power = Power(clock)
    config = PowerConfig(idle_off_min=30, boot_s=90)
    power.configure(config, {"wiim-1": Device(("wiim",), "WiiM Pro", ("4",))})
    clock.now = 20 * 60
    power.configure(config, {"wiim-1": Device(("wiim",), "WiiM Pro", ("6",))})
    clock.now = 30 * 60
    power.update([])
    await power.drain()
    assert _calls(power_command) == []
    clock.now = 50 * 60
    power.update([])
    await power.drain()
    assert _calls(power_command) == ["off 6"]


async def test_failed_on_is_logged_and_sent_again_while_needed(
    power_command: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed on is logged and sent again every RETRY_S while a lease needs the socket.

    The lease goes ahead after boot_s from the first try; the boot counts anew once an on works.
    """
    down = power_command.with_name("down")
    down.touch()
    _script(power_command, f"[ -e {down} ] && {{ echo 'no socket 4' >&2; exit 1; }}\nexit 0")
    clock = FakeClock()
    power = bench(clock)
    power.update([WIIM])
    await power.drain()
    clock.now = 59
    power.update([WIIM])
    await power.drain()
    assert _calls(power_command) == ["on 4"]
    assert [record.message for record in caplog.records] == [
        "switching socket 4 on failed: no socket 4"
    ]

    clock.now = 60
    power.update([])
    await power.drain()
    assert _calls(power_command) == ["on 4"]
    power.update([WIIM])
    await power.drain()
    assert _calls(power_command) == ["on 4", "on 4"]
    assert power.booting([WIIM]) == 30

    down.unlink()
    clock.now = 120
    power.update([WIIM])
    await power.drain()
    clock.now = 180
    power.update([WIIM])
    await power.drain()
    assert _calls(power_command) == ["on 4", "on 4", "on 4"]
    assert power.booting([WIIM]) == 30


async def test_failed_off_is_sent_again_while_idle(power_command: Path) -> None:
    """An idle off that failed is sent again RETRY_S later while no lease needs the socket."""
    down = power_command.with_name("down")
    down.touch()
    _script(power_command, f'[ "$1" = off ] && [ -e {down} ] && exit 1\nexit 0')
    clock = FakeClock()
    power = bench(clock)
    power.update([WIIM])
    clock.now = 30 * 60
    power.update([])
    await power.drain()
    clock.now = 30 * 60 + 59
    power.update([])
    await power.drain()
    assert _calls(power_command, "4") == ["on 4", "off 4"]

    down.unlink()
    clock.now = 30 * 60 + 60
    power.update([])
    power.update([])
    await power.drain()
    assert _calls(power_command, "4") == ["on 4", "off 4", "off 4"]


async def test_hanging_command_times_out(
    power_command: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A command that hangs is killed after its timeout, with the children it started."""
    monkeypatch.setattr(power_module, "COMMAND_TIMEOUT_S", 0.2)
    _script(power_command, "sleep 30")
    power = bench(FakeClock())
    started = time.monotonic()
    power.update([WIIM])
    await power.drain()
    assert time.monotonic() - started < 5
    assert "timed out after 0.2 s" in caplog.text


async def test_power_cycle(power_command: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A cycle switches every socket of a device off and on again, and the device boots anew."""
    monkeypatch.setattr(power_module, "CYCLE_PAUSE_S", 0)
    clock = FakeClock()
    power = bench(clock)
    power.update([PAIR])
    await power.drain()
    clock.now = 600
    assert power.booting([PAIR]) == 0

    assert await power.cycle(PAIR) == []
    assert sorted(_calls(power_command)[2:4]) == ["off 1", "off 2"]
    assert sorted(_calls(power_command)[4:]) == ["on 1", "on 2"]
    assert power.booting([PAIR]) == 90
    assert power.sharing(CHARGER_A) == {CHARGER_B}
    assert power.sharing(PAIR) == set()
    with pytest.raises(ValueError, match="device:sonos-1 is not on a power socket"):
        await power.cycle("device:sonos-1")


async def test_power_cycle_of_some_sockets(
    power_command: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cycle of some sockets cuts those, and waits for the devices whose first one it cuts."""
    monkeypatch.setattr(power_module, "CYCLE_PAUSE_S", 0)
    pair, tv = "device:homepods-1", "device:appletv-1"
    pair_probe, tv_probe = "192.0.2.94:7000", "192.0.2.96:7000"
    clock = FakeClock()
    power = Power(clock, FakeProbe({}))
    devices = {
        "homepods-1": Device(("airplay",), "HomePods", ("1", "4"), pair_probe),
        "appletv-1": Device(("airplay",), "Office TV", ("4",), tv_probe),
    }
    power.configure(PowerConfig(boot_s=90), devices)
    power.update([pair, tv])
    await power.drain()
    clock.now = 600
    assert power.sharing(pair) == {tv}
    assert power.sharing(pair, ["1"]) == set()

    assert await power.cycle(pair, ["1"]) == []
    assert _calls(power_command)[2:] == ["off 1", f"probe {pair_probe}", "on 1"]
    assert power.booting([pair]) == 90
    assert power.booting([tv]) == 0
    # the pair's probe answers through socket 1, so a cut of socket 4 waits for the TV's only
    assert await power.cycle(pair, ["4"]) == []
    assert _calls(power_command)[5:] == ["off 4", f"probe {tv_probe}", "on 4"]
    with pytest.raises(ValueError, match="device:homepods-1 is not on socket 2"):
        await power.cycle(pair, ["2"])


async def test_power_cycle_waits_until_the_device_stops_answering(
    power_command: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pause of a cycle starts once the device stopped answering its probe."""
    monkeypatch.setattr(power_module, "CYCLE_PAUSE_S", 0)
    monkeypatch.setattr(devices_module, "PROBE_INTERVAL_S", 0)
    power = bench(FakeClock(), {WIIM_PROBE: 2})
    assert await power.cycle(WIIM) == []
    assert _calls(power_command) == ["off 4", *[f"probe {WIIM_PROBE}"] * 3, "on 4"]


async def test_power_cycle_fails_while_the_device_still_answers(
    power_command: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A device still answering its probe fails the cycle, which switches its socket on anyway."""
    monkeypatch.setattr(power_module, "CYCLE_PAUSE_S", 0)
    monkeypatch.setattr(power_module, "OFF_TIMEOUT_S", 0.05)
    monkeypatch.setattr(devices_module, "PROBE_INTERVAL_S", 0.01)
    power = bench(FakeClock(), {WIIM_PROBE: math.inf})
    failure = f"socket 4 did not switch off: {WIIM} still answers on {WIIM_PROBE} 0.05 s later"
    assert await power.cycle(WIIM) == [failure]
    assert _calls(power_command)[0] == "off 4"
    assert _calls(power_command)[-1] == "on 4"
    assert failure in caplog.text


async def test_power_cycle_waits_for_the_devices_sharing_a_socket(
    power_command: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every device on a socket of the cycled one has to stop answering its probe."""
    monkeypatch.setattr(power_module, "CYCLE_PAUSE_S", 0)
    monkeypatch.setattr(power_module, "OFF_TIMEOUT_S", 0.05)
    monkeypatch.setattr(devices_module, "PROBE_INTERVAL_S", 0.01)
    power = bench(FakeClock(), {CHARGER_B_PROBE: math.inf})
    assert await power.cycle(CHARGER_A) == [
        f"socket 5 did not switch off: {CHARGER_B} still answers on {CHARGER_B_PROBE} 0.05 s later"
    ]
    assert _calls(power_command, "5") == ["off 5", "on 5"]


async def test_power_cycle_switches_on_when_the_wait_breaks(
    power_command: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cycle switches its sockets on again when waiting for the devices to go dark raises."""
    monkeypatch.setattr(power_module, "CYCLE_PAUSE_S", 0)

    async def broken(address: str) -> bool:
        raise RuntimeError(address)

    clock = FakeClock()
    power = bench(clock, probe=broken)
    with pytest.raises(RuntimeError, match=WIIM_PROBE):
        await power.cycle(WIIM)
    assert _calls(power_command) == ["off 4", "on 4"]
    # the on finished, so the socket is not left switching: the WiiM has booted after boot_s
    clock.now += 90
    assert power.booting([WIIM]) == 0


async def test_power_cycle_without_probes_does_not_wait(
    power_command: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cycle of devices without a probe pauses right after the off."""
    monkeypatch.setattr(power_module, "CYCLE_PAUSE_S", 0)
    power = bench(FakeClock())
    assert await power.cycle(PAIR) == []
    assert sorted(_calls(power_command)) == ["off 1", "off 2", "on 1", "on 2"]


async def test_failing_power_cycle_reports(
    power_command: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed off skips the probe, and the cycle still switches the device on and reports it."""
    monkeypatch.setattr(power_module, "CYCLE_PAUSE_S", 0)
    _script(power_command, '[ "$1" = off ] && { echo busy >&2; exit 1; }\nexit 0')
    power = bench(FakeClock(), {WIIM_PROBE: math.inf})
    assert await power.cycle(WIIM) == ["switching socket 4 off failed: busy"]
    assert _calls(power_command) == ["off 4", "on 4"]


async def test_cycle_whose_on_failed_counts_the_device_as_booting(
    power_command: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a cycle whose on failed, a warm device counts as booting from the cycle."""
    monkeypatch.setattr(power_module, "CYCLE_PAUSE_S", 0)
    down = power_command.with_name("down")
    _script(
        power_command, f'[ "$1" = on ] && [ -e {down} ] && {{ echo down >&2; exit 1; }}\nexit 0'
    )
    clock = FakeClock()
    power = bench(clock)
    power.update([WIIM])
    await power.drain()
    clock.now = 600
    down.touch()
    assert await power.cycle(WIIM) == ["switching socket 4 on failed: down"]
    assert power.booting([WIIM]) == 90


def _script(command: Path, body: str) -> None:
    """Make the power command run `body` after it logged its call."""
    command.write_text(command.read_text() + body + "\n")


def _calls(command: Path, socket: str | None = None) -> list[str]:
    """Return the calls the power command got, or those for one socket, oldest first."""
    calls = command.with_name("calls").read_text().splitlines()
    return [call for call in calls if socket is None or call.endswith(f" {socket}")]
