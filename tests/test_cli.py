"""The lab command line."""

import contextlib
import fcntl
import json
import socket
import subprocess
from collections.abc import Callable, Iterable, Iterator
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

from labctl import (
    accounts,
    bootstrap,
    cli,
    firmware,
    frontend,
    haos_session,
    hometheater,
    refs,
    runs,
    seed,
)
from labctl import devices as devices_module
from labctl.broker_client import BrokerClient, BrokerError, HeldLease
from labctl.config import REPO_ROOT, LabConfig, load_config
from labctl.devices import Device
from labctl.hometheater import State
from labctl.media_server import Jellyfin
from labctl.plan import RunSpec


def power_cycle(
    monkeypatch: pytest.MonkeyPatch, probe: str, *sockets: str, power: tuple[str, ...] = ("3",)
) -> Result:
    """Run `hw power-cycle` in a session on a device with `probe`, which labd turns on at once.

    Each of `sockets` goes in a `--socket`, and labd has to get them; `power` are the device's.
    """

    async def cycled(
        self: BrokerClient, lease_id: str, device: str, cut: tuple[str, ...] = ()
    ) -> float:
        assert cut == sockets
        return 0.0

    monkeypatch.setattr(BrokerClient, "power_cycle", cycled)
    monkeypatch.setenv("LAB_SESSION", "session-1")
    config = replace(
        load_config(REPO_ROOT / "config" / "lab.example.toml"),
        devices={"sonos-2": Device(("sonos",), "Desk Sonos", power, probe)},
    )
    args = ["sonos-2", *(f"--socket={number}" for number in sockets)]
    return CliRunner().invoke(cli.hw_power_cycle, args, obj=config)


def test_power_cycle_returns_once_the_device_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """A power cycle returns once the device answers its probe again after its boot time."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        result = power_cycle(monkeypatch, f"127.0.0.1:{server.getsockname()[1]}")
    assert result.exit_code == 0, result.output
    assert result.output == "sonos-2 is back on, waiting 0 s for it to boot\n"


def test_power_cycle_of_one_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    """`--socket` cuts only that socket of the device."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        result = power_cycle(monkeypatch, f"127.0.0.1:{server.getsockname()[1]}", "3")
    assert result.exit_code == 0, result.output


def test_power_cycle_of_a_later_socket_skips_the_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cycle that leaves the device's first socket on does not wait for its probe."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        refused = f"127.0.0.1:{server.getsockname()[1]}"
    result = power_cycle(monkeypatch, refused, "4", power=("3", "4"))
    assert result.exit_code == 0, result.output


def test_power_cycle_of_a_device_without_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """A device without power sockets, which labd resets over USB, waits only for its probe."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        result = power_cycle(monkeypatch, f"127.0.0.1:{server.getsockname()[1]}", power=())
    assert result.exit_code == 0, result.output
    assert result.output == "sonos-2 was reset over USB\n"


@pytest.mark.parametrize(("power", "cause"), [(("3",), "its socket went on"), ((), "its reset")])
def test_power_cycle_fails_when_the_device_does_not_come_back(
    monkeypatch: pytest.MonkeyPatch, power: tuple[str, ...], cause: str
) -> None:
    """A device that does not answer its probe in time after its boot fails the power cycle."""
    monkeypatch.setattr(cli, "BACK_TIMEOUT_S", 0.1)
    monkeypatch.setattr(devices_module, "PROBE_INTERVAL_S", 0.01)
    with socket.create_server(("127.0.0.1", 0)) as server:
        refused = f"127.0.0.1:{server.getsockname()[1]}"
    result = power_cycle(monkeypatch, refused, power=power)
    assert result.exit_code == 1
    assert (
        f"Error: sonos-2 did not come back after {cause}: no answer on {refused}" in result.output
    )


def test_flash_only_in_a_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A flash outside a session is refused before labd gets the image."""

    async def flashed(self: BrokerClient, *args: Any) -> tuple[str | None, str]:
        pytest.fail("labd got the image")

    monkeypatch.setattr(BrokerClient, "flash", flashed)
    monkeypatch.delenv("LAB_SESSION", raising=False)
    image = tmp_path / "firmware.ota.bin"
    image.write_bytes(b"image")
    config = load_config(REPO_ROOT / "config" / "lab.example.toml")
    result = CliRunner().invoke(cli.flash_device, ["device:vpe-1", str(image)], obj=config)
    assert result.exit_code == 1
    assert "only a session that holds device:vpe-1 can flash it" in result.output


@pytest.mark.parametrize(
    ("before", "lines"),
    [
        ("26.11.0, built a", ["vpe-1 ran:  26.11.0, built a", "vpe-1 runs: 26.12.0, built b"]),
        (None, ["vpe-1 ran:  nothing that answered on its API", "vpe-1 runs: 26.12.0, built b"]),
        ("26.12.0, built b", ["vpe-1 runs that build already: 26.12.0, built b"]),
    ],
)
def test_flash_in_a_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, before: str | None, lines: list[str]
) -> None:
    """A flash in a session hands labd the image as the session's lease and prints the builds."""
    calls = []

    async def flashed(
        self: BrokerClient, lease_id: str, device: str, image: bytes, force: bool = False
    ) -> tuple[str | None, str]:
        calls.append((lease_id, device, image, force))
        return before, "26.12.0, built b"

    monkeypatch.setattr(BrokerClient, "flash", flashed)
    monkeypatch.setenv("LAB_SESSION", "session-1")
    image = tmp_path / "firmware.ota.bin"
    image.write_bytes(b"image")
    config = load_config(REPO_ROOT / "config" / "lab.example.toml")
    args = ["vpe-1", str(image), "--force"]
    result = CliRunner().invoke(cli.flash_device, args, obj=config)
    assert result.exit_code == 0, result.output
    assert calls == [("session-1", "vpe-1", b"image", True)]
    assert result.output.splitlines() == lines


def test_flash_of_an_image_too_large(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """An image over the size labd takes is refused before labd gets it."""

    async def flashed(self: BrokerClient, *args: Any) -> tuple[str | None, str]:
        pytest.fail("labd got the image")

    monkeypatch.setattr(BrokerClient, "flash", flashed)
    monkeypatch.setenv("LAB_SESSION", "session-1")
    image = tmp_path / "firmware.ota.bin"
    image.write_bytes(bytes(firmware.MAX_IMAGE_BYTES + 1))
    config = load_config(REPO_ROOT / "config" / "lab.example.toml")
    result = CliRunner().invoke(cli.flash_device, ["vpe-1", str(image)], obj=config)
    assert result.exit_code == 1
    assert "the image has 16777217 bytes, more than the 16 MiB the lab flashes" in result.output


def test_status_lists_blocked_devices(monkeypatch: pytest.MonkeyPatch) -> None:
    """`lab status` shows a blocked device with why, and works with a labd that blocks nothing."""
    state: dict[str, Any] = {"capacity": 1, "leases": [], "queue": []}

    async def status(self: BrokerClient) -> dict[str, Any]:
        return state

    monkeypatch.setattr(BrokerClient, "status", status)
    config = load_config(REPO_ROOT / "config" / "lab.example.toml")
    assert CliRunner().invoke(cli.status, obj=config).output == "capacity: 0/1 in use\n"
    state["blocked"] = {"device:vpe-1": "checking its firmware, try 1 of 3"}
    result = CliRunner().invoke(cli.status, obj=config)
    assert "  blocked  device:vpe-1  checking its firmware, try 1 of 3" in result.output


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


@pytest.mark.parametrize("built", [True, False])
def test_run_serves_a_frontend_ref(monkeypatch: pytest.MonkeyPatch, built: bool) -> None:
    """`--frontend` builds or finds the ref once, before any lease, for every run it starts."""
    served = frontend.Frontend("pr/12", "f" * 40, "2.17.409-3-gfffffff", Path("/p"))
    calls: list[object] = []

    def prepare(
        config: LabConfig, ref: str, on_build: Callable[[str, str], None]
    ) -> tuple[frontend.Frontend, bool]:
        calls.append(ref)
        if built:
            on_build(served.sha, served.version)
        return served, built

    def run_all(*args: object) -> int:
        calls.append(args[-1])
        return 0

    monkeypatch.setattr(frontend, "prepare", prepare)
    monkeypatch.setattr(cli, "_run_all", run_all)
    config = load_config(REPO_ROOT / "config" / "lab.example.toml")

    result = CliRunner().invoke(cli.run, ["--ref", "dev", "--frontend", "pr/12"], obj=config)

    assert result.exit_code == 0, result.output
    assert calls == ["pr/12", served]
    lines = result.output.splitlines()
    if built:
        assert (
            lines[0] == "frontend pr/12 at ffffffffffff (2.17.409-3-gfffffff): not cached, building"
        )
        assert lines[1].startswith(
            "frontend pr/12 at ffffffffffff (2.17.409-3-gfffffff), built in "
        )
    else:
        assert lines == ["frontend pr/12 at ffffffffffff (2.17.409-3-gfffffff), cached"]


@pytest.mark.parametrize("ref", ["", "  "])
def test_run_rejects_an_empty_frontend_ref(monkeypatch: pytest.MonkeyPatch, ref: str) -> None:
    """A `--frontend` that names no ref is a usage error, before any build or lease."""
    monkeypatch.setattr(frontend, "prepare", lambda *args: pytest.fail("built a frontend"))
    monkeypatch.setattr(cli, "_run_all", lambda *args: pytest.fail("the run went ahead"))
    config = load_config(REPO_ROOT / "config" / "lab.example.toml")

    result = CliRunner().invoke(cli.run, ["--ref", "dev", "--frontend", ref], obj=config)

    assert result.exit_code == 2
    assert "Invalid value for --frontend: names no ref" in result.output


def test_run_without_a_frontend_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without `--frontend` the runs serve the frontend the server pins."""
    served: list[object] = []

    def run_all(*args: object) -> int:
        served.append(args[-1])
        return 0

    monkeypatch.setattr(frontend, "prepare", lambda *args: pytest.fail("built a frontend"))
    monkeypatch.setattr(cli, "_run_all", run_all)
    config = load_config(REPO_ROOT / "config" / "lab.example.toml")

    result = CliRunner().invoke(cli.run, ["--ref", "dev"], obj=config)

    assert result.exit_code == 0, result.output
    assert served == [None]


@pytest.mark.parametrize(
    ("args", "built"),
    [
        (["--areas", "frontend"], ["browser"]),
        (["--areas", "queue,frontend", "--frontend", "pr/12"], ["browser"]),
        (["--areas", "multi_channel"], ["surround player"]),
        (["--areas", "queue"], []),
        (["--all"], []),
        (["--providers", "dlna"], ["Cling player"]),
        (["--deep"], ["surround player", "Cling player"]),
        ([], []),
    ],
)
def test_run_builds_the_images_it_needs(
    monkeypatch: pytest.MonkeyPatch, args: list[str], built: list[str]
) -> None:
    """A run builds the images only some runs need, and only those it needs, before any lease."""
    calls: list[str] = []
    served = frontend.Frontend("pr/12", "f" * 40, "2.17.409-3-gfffffff", Path("/p"))

    def build(name: str) -> str:
        calls.append(name)
        return f"lab/{name}"

    def run_all(*args: object) -> int:
        calls.append("run")
        return 0

    monkeypatch.setattr(frontend, "prepare", lambda *args: (served, False))
    monkeypatch.setattr(runs, "build_browser_image", partial(build, "browser"))
    monkeypatch.setattr(runs, "build_surround_image", partial(build, "surround player"))
    monkeypatch.setattr(runs, "build_cling_image", partial(build, "Cling player"))
    monkeypatch.setattr(cli, "_run_all", run_all)
    config = load_config(REPO_ROOT / "config" / "lab.example.toml")

    result = CliRunner().invoke(cli.run, ["--ref", "dev", *args], obj=config)

    assert result.exit_code == 0, result.output
    assert calls == [*built, "run"]
    for name in built:
        assert f"{name} image lab/{name}, ready after 0 s" in result.output


@pytest.mark.parametrize("lost", [False, True])
def test_run_mounts_and_names_its_frontend(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    lost: bool,
) -> None:
    """A run on a frontend ref mounts its own copy of the build and names it in its header.

    A build that left the cache while the run waited for its lease is built again.
    """
    stub_run(monkeypatch, lambda run: 0)
    mounted: list[object] = []
    pinned: list[object] = []

    def render_compose(*args: object) -> dict[str, object]:
        mounted.append(args[-1])
        return {}

    def pin(
        config: LabConfig,
        served: frontend.Frontend,
        target: Path,
        on_build: Callable[[str, str], None],
    ) -> Path:
        pinned.append(target)
        if lost:
            on_build(served.sha, served.version)
        return target / frontend.PACKAGE

    monkeypatch.setattr(runs, "render_compose", render_compose)
    monkeypatch.setattr(frontend, "pin", pin)
    config = load_config(REPO_ROOT / "config" / "lab.example.toml")
    served = frontend.Frontend("main", "f" * 40, "2.17.409-11-gfffffff", tmp_path / "package")
    checkout = refs.Checkout("dev", "0" * 40, tmp_path, "base", served)
    run = example_run(tmp_path, "sonos-1")

    cli._test(config, HeldLease("lease-1"), run, checkout, "a", runs.Selection("music"), False, 0.0)

    assert pinned == [run.frontend_dir]
    assert mounted == [run.frontend_dir / frontend.PACKAGE]
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == (
        "run run-1: dev at 000000000000, frontend main at ffffffffffff (2.17.409-11-gfffffff),"
        " roles -, devices sonos-1, accounts a"
    )
    rebuilt = "run run-1: frontend main at ffffffffffff left the cache, building"
    assert (lines[1] == rebuilt) is lost


class FakeSets:
    """Home theater sets in a given state, logging what the lab reads and ensures."""

    def __init__(self, state: State, monkeypatch: pytest.MonkeyPatch) -> None:
        """Make `hometheater` read `state` and log its calls instead of driving a TV."""
        self.state = state
        self.calls: list[str] = []
        monkeypatch.setattr(hometheater, "read", self.read)
        monkeypatch.setattr(hometheater, "ensure", self.ensure)

    async def read(self, config: LabConfig, set_id: str) -> State:
        """Log the read and return the state."""
        self.calls.append(f"read {set_id}")
        return self.state

    async def ensure(self, config: LabConfig, set_id: str, coupled: bool) -> int:
        """Log the wanted state and take the set there."""
        self.state = State.COUPLED if coupled else State.UNCOUPLED
        self.calls.append(f"{self.state} {set_id}")
        return 1


def example_run(tmp_path: Path, *devices: str) -> runs.Run:
    """Return a run on `devices` of the example registry."""
    return runs.Run("run-1", tmp_path, (), devices=devices)


@pytest.mark.parametrize(
    ("state", "devices", "calls"),
    [
        (State.UNCOUPLED, ("hometheater-1",), ["coupled hometheater-1"]),
        (State.UNCOUPLED, ("appletv-1",), ["read hometheater-1"]),
        (
            State.COUPLED,
            ("appletv-1", "homepods-1"),
            ["read hometheater-1", "uncoupled hometheater-1"],
        ),
        (
            State.UNKNOWN,
            ("homepods-1", "appletv-1"),
            ["read hometheater-1", "uncoupled hometheater-1"],
        ),
        (State.COUPLED, ("sonos-1",), []),
    ],
)
def test_run_prepares_the_sets(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    state: State,
    devices: tuple[str, ...],
    calls: list[str],
) -> None:
    """A set's run couples it; a run with all its members uncouples it; others leave it alone."""
    sets = FakeSets(state, monkeypatch)
    config = load_config(REPO_ROOT / "config" / "lab.example.toml")
    cli._prepare_sets(config, example_run(tmp_path, *devices))
    assert sets.calls == calls


def test_run_on_a_member_of_a_coupled_set_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A run that does not lease all members of a coupled set fails before it boots."""
    sets = FakeSets(State.COUPLED, monkeypatch)
    config = load_config(REPO_ROOT / "config" / "lab.example.toml")
    with pytest.raises(RuntimeError) as failed:
        cli._prepare_sets(config, example_run(tmp_path, "appletv-1"))
    assert str(failed.value) == (
        "hometheater-1 is coupled and this run needs it uncoupled: run `lab hw uncouple"
        " hometheater-1` in a session that holds device:appletv-1 and device:homepods-1"
    )
    assert sets.calls == ["read hometheater-1"]


def test_failed_uncouple_names_the_command(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A set that does not uncouple after its run names the command that uncouples it."""

    async def stuck(config: LabConfig, set_id: str, coupled: bool) -> int:
        raise RuntimeError("TV does not answer")

    monkeypatch.setattr(hometheater, "ensure", stuck)
    config = load_config(REPO_ROOT / "config" / "lab.example.toml")
    assert cli._uncouple_sets(config, example_run(tmp_path, "sonos-1")) is None
    assert cli._uncouple_sets(config, example_run(tmp_path, "hometheater-1")) == (
        "uncoupling hometheater-1 failed: TV does not answer; run `lab hw uncouple hometheater-1`"
    )


def stub_run(monkeypatch: pytest.MonkeyPatch, run_tests: Callable[[runs.Run], int]) -> None:
    """Stub the steps of an account run around its sets, with `run_tests` as its pytest."""
    for module, name, value in [
        (refs, "fetch_cliairplay", None),
        (runs, "prepare_worktree", None),
        (runs, "build_ma_image", ("ma", "digest")),
        (seed, "refresh_default_providers", None),
        (accounts, "token", "token"),
        (seed, "store_autoplay_off", None),
        (runs, "render_compose", {}),
        (runs, "write_compose", None),
        (runs, "up", None),
        (runs, "ma_url", "http://ma"),
        (runs, "teardown", None),
        (runs, "stop_recorders", None),
        (runs, "record_hold", None),
        (runs, "write_summary", {"junit": "passed", "duration_s": 1.0}),
        (runs, "prune_captures", None),
    ]:
        monkeypatch.setattr(module, name, lambda *args, value=value: value)

    async def bootstrapped(*args: object) -> None:
        return None

    monkeypatch.setattr(bootstrap, "bootstrap", bootstrapped)
    monkeypatch.setattr(runs, "run_tests", run_tests)


@pytest.mark.parametrize("run_raises", [False, True])
def test_failed_uncouple_keeps_the_run_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    run_raises: bool,
) -> None:
    """A failed uncouple fails a run that went through, and is only reported when the run raised."""

    def run_tests(run: runs.Run) -> int:
        if run_raises:
            raise RuntimeError("pytest died")
        return 0

    async def stuck(config: LabConfig, set_id: str, coupled: bool) -> int:
        if not coupled:
            raise RuntimeError("TV does not answer")
        return 1

    stub_run(monkeypatch, run_tests)
    monkeypatch.setattr(hometheater, "ensure", stuck)
    config = load_config(REPO_ROOT / "config" / "lab.example.toml")
    checkout = refs.Checkout("dev", "0" * 40, tmp_path, "base")
    run = example_run(tmp_path, "hometheater-1")
    with pytest.raises(RuntimeError) as failed:
        cli._test(
            config, HeldLease("lease-1"), run, checkout, "a", runs.Selection("bench"), False, 0.0
        )
    uncouple = (
        "uncoupling hometheater-1 failed: TV does not answer; run `lab hw uncouple hometheater-1`"
    )
    assert str(failed.value) == ("pytest died" if run_raises else uncouple)
    assert (f"run run-1: {uncouple}" in capsys.readouterr().err) is run_raises


@pytest.mark.parametrize("run_raises", [False, True])
def test_kept_run_stops_its_recorders(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, run_raises: bool
) -> None:
    """A kept run stops its recorders, also when its tests did not run, and leaves the rest up."""

    def run_tests(run: runs.Run) -> int:
        if run_raises:
            raise RuntimeError("pytest died")
        return 0

    stub_run(monkeypatch, run_tests)
    stopped: list[str] = []
    monkeypatch.setattr(runs, "stop_recorders", lambda run: stopped.append(run.id))
    monkeypatch.setattr(runs, "teardown", lambda run: pytest.fail("a kept run was torn down"))
    config = load_config(REPO_ROOT / "config" / "lab.example.toml")
    checkout = refs.Checkout("dev", "0" * 40, tmp_path, "base")
    run = example_run(tmp_path, "sonos-1")
    with contextlib.nullcontext() if not run_raises else pytest.raises(RuntimeError):
        cli._test(
            config, HeldLease("lease-1"), run, checkout, "a", runs.Selection("bench"), True, 0.0
        )
    assert stopped == ["run-1"]


def couple(monkeypatch: pytest.MonkeyPatch, held: list[str], *args: str) -> Result:
    """Run `hw couple` with `args` in a session that holds the names `held`."""

    async def status(self: BrokerClient) -> dict[str, object]:
        return {"leases": [{"id": "session-1", "names": held}]}

    monkeypatch.setattr(BrokerClient, "status", status)
    monkeypatch.setenv("LAB_SESSION", "session-1")
    config = load_config(REPO_ROOT / "config" / "lab.example.toml")
    return CliRunner().invoke(cli.hw_couple, list(args), obj=config)


def test_couple_in_a_session_with_every_member(monkeypatch: pytest.MonkeyPatch) -> None:
    """`hw couple` couples a set the session holds all members of, once."""
    sets = FakeSets(State.UNCOUPLED, monkeypatch)
    result = couple(monkeypatch, ["device:appletv-1", "device:homepods-1"], "hometheater-1")
    assert result.exit_code == 0, result.output
    assert result.output == "hometheater-1 coupled\n"
    assert sets.calls == ["coupled hometheater-1"]


@pytest.mark.parametrize(
    ("held", "set_id", "error"),
    [
        (
            ["device:appletv-1"],
            "hometheater-1",
            "only a session that holds device:appletv-1 and device:homepods-1 can couple",
        ),
        (["device:sonos-1"], "sonos-1", "sonos-1 is no home theater set"),
    ],
)
def test_couple_refused(
    monkeypatch: pytest.MonkeyPatch, held: list[str], set_id: str, error: str
) -> None:
    """`hw couple` needs a set, and a session that holds all its members."""
    sets = FakeSets(State.UNCOUPLED, monkeypatch)
    result = couple(monkeypatch, held, set_id)
    assert result.exit_code == 1
    assert f"Error: {error}" in result.output
    assert sets.calls == []


@pytest.mark.parametrize(
    ("leases", "calls"),
    [([{"id": "hold-1", "names": []}], ["uncoupled hometheater-1"]), ([], [])],
)
def test_release_uncouples_only_while_the_hold_lasts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    leases: list[dict[str, object]],
    calls: list[str],
) -> None:
    """`release` uncouples a kept run's set while its hold lasts, and leaves it once it expired."""
    sets = FakeSets(State.COUPLED, monkeypatch)
    released: list[str] = []

    async def status(self: BrokerClient) -> dict[str, object]:
        return {"leases": leases}

    async def release(self: BrokerClient, lease_id: str) -> None:
        released.append(lease_id)

    monkeypatch.setattr(BrokerClient, "status", status)
    monkeypatch.setattr(BrokerClient, "release", release)
    monkeypatch.setattr(runs, "load", lambda config, run_id: example_run(tmp_path, "hometheater-1"))
    monkeypatch.setattr(runs, "hold_id", lambda run: "hold-1")
    monkeypatch.setattr(runs, "is_up", lambda run: False)
    config = replace(load_config(REPO_ROOT / "config" / "lab.example.toml"), root=tmp_path)
    (config.runs_dir / "run-1").mkdir(parents=True)
    (config.runs_dir / "run-1" / "compose.yml").touch()

    result = CliRunner().invoke(cli.release, ["run-1"], obj=config)

    assert result.exit_code == 0, result.output
    assert sets.calls == calls
    assert released == ["hold-1"]


@pytest.mark.parametrize(
    ("session", "held", "inputs"),
    [
        ("session-1", ["device:sonos-1", "mic:1", "audio"], ("mic:1",)),
        ("session-1", ["device:sonos-1", "mic:1"], ()),
        ("session-1", ["device:sonos-1", "audio"], ()),
        (None, [], ()),
    ],
)
def test_device_run_records_the_microphone_of_its_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    session: str | None,
    held: list[str],
    inputs: tuple[str, ...],
) -> None:
    """A device run leases and records the inputs its session holds along with `audio`."""
    leased: list[str] = []
    recorded: list[object] = []

    async def status(self: BrokerClient) -> dict[str, object]:
        return {"leases": [{"id": "session-1", "names": held}]}

    @contextlib.contextmanager
    def lease_sync(
        self: BrokerClient, owner: str, ref: str, names: Iterable[str] = (), **kwargs: object
    ) -> Iterator[HeldLease]:
        leased.extend(names)
        yield HeldLease("lease-1")

    def execute(*args: object) -> tuple[runs.Run, refs.Checkout, int]:
        # the inputs it records, after config, lease, ref, spec, selection and keep
        recorded.append(args[6])
        return example_run(tmp_path, "sonos-1"), refs.Checkout("dev", "0" * 40, tmp_path, ""), 0

    monkeypatch.setattr(BrokerClient, "status", status)
    monkeypatch.setattr(BrokerClient, "lease_sync", lease_sync)
    monkeypatch.setattr(cli, "_execute", execute)
    if session is None:
        monkeypatch.delenv("LAB_SESSION", raising=False)
    else:
        monkeypatch.setenv("LAB_SESSION", session)
    config = load_config(REPO_ROOT / "config" / "lab.example.toml")
    spec = RunSpec("bench", "bench dev sonos-1 sonos", (), "bench", devices=("sonos-1",))

    assert cli._one_run(config, "dev", spec, None, False) == 0

    assert leased == ["device:sonos-1", *(["mic:1", "audio"] if inputs else [])]
    assert recorded == [inputs]


def haos_up(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    held: list[str],
    *args: str,
    open_sets: tuple[str, ...] = (),
) -> tuple[Result, dict[str, Any]]:
    """Run `haos up` in a session that holds `held`; return its result and what it started.

    What it started has the lease's names and the hold it kept, besides what `up` got.
    """

    async def status(self: BrokerClient) -> dict[str, object]:
        return {"leases": [{"id": "session-1", "names": held}]}

    started: dict[str, Any] = {}
    leases: list[HeldLease] = []

    @contextlib.contextmanager
    def lease_sync(
        self: BrokerClient, owner: str, ref: str, names: Iterable[str] = (), *rest: object
    ) -> Iterator[HeldLease]:
        lease = HeldLease("child-1")
        leases.append(lease)
        started["names"] = list(names)
        yield lease
        started["kept"] = lease.keep_ttl is not None

    async def up(
        config: LabConfig,
        slot: int,
        server: str,
        frontend: str | None,
        devices: dict[str, Device],
        account_sets: tuple[str, ...],
        *rest: Any,
        hold: str | None = None,
    ) -> haos_session.Started:
        started.update(
            server=server,
            frontend=frontend,
            devices=sorted(devices),
            account_sets=account_sets,
            max_volume=rest[-1],
            hold=hold,
        )
        haos_session.state_dir(slot).mkdir()
        (haos_session.state_dir(slot) / haos_session.HOLD_FILE).write_text(hold or "")
        return haos_session.Started("http://ha", "http://ma", {d: f"pl-{d}" for d in devices})

    monkeypatch.setattr(BrokerClient, "status", status)
    monkeypatch.setattr(BrokerClient, "lease_sync", lease_sync)
    monkeypatch.setenv("LAB_SESSION", "session-1")
    monkeypatch.setattr(haos_session, "up", up)
    monkeypatch.setattr(haos_session, "state_dir", lambda slot: tmp_path / f"lab-haos-{slot}")
    monkeypatch.setattr(accounts, "is_open", lambda config, name: name in open_sets)
    monkeypatch.setattr(seed, "ensure_tones", lambda config, src: src / "tones")
    config = replace(
        load_config(REPO_ROOT / "config" / "lab.example.toml"),
        accounts={"spotify-a": Path("/srv/lab/accounts/spotify-a/data")},
        devices={"sonos-1": Device(("sonos",), "Desk Sonos")},
    )
    return CliRunner().invoke(cli.haos_up, list(args), obj=config), started


def test_haos_up_starts_with_the_sessions_devices(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`haos up` starts the app on the refs with the session's devices and the sets it names.

    It leases them from the session and keeps that lease as a hold for `haos down` to release.
    """
    held = ["haos:1", "device:sonos-1", "account:spotify-a"]
    args = ("1", "--frontend", "pr/412", "--accounts", "spotify-a")
    result, started = haos_up(monkeypatch, tmp_path, held, *args)
    assert result.exit_code == 0, result.output
    assert started == {
        "server": "dev",
        "frontend": "pr/412",
        "devices": ["sonos-1"],
        "account_sets": ("spotify-a",),
        "max_volume": 30,
        "hold": "child-1",
        "names": ["haos:1", "device:sonos-1", "account:spotify-a"],
        "kept": True,
    }
    assert "sonos-1  pl-sonos-1  at most 30%" in result.output


def test_haos_up_refuses_an_open_set(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A set whose login instance runs on its golden is not seeded from."""
    held = ["haos:1", "account:spotify-a"]
    result, started = haos_up(
        monkeypatch, tmp_path, held, "1", "--accounts", "spotify-a", open_sets=("spotify-a",)
    )
    assert result.exit_code != 0
    assert "has a login instance, freeze it first" in result.output
    assert started == {}


def test_haos_up_twice_needs_a_down(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A slot that is up takes no second `up` before its `down`, and leases nothing for it."""
    (tmp_path / "lab-haos-1").mkdir()
    (tmp_path / "lab-haos-1" / haos_session.HOLD_FILE).write_text("child-0")
    result, started = haos_up(monkeypatch, tmp_path, ["haos:1"], "1")
    assert result.exit_code != 0
    assert "run `lab haos down 1` first" in result.output
    assert started == {}


def test_haos_down_releases_the_hold(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`haos down` writes the credentials back, then releases the hold and clears the state."""
    state = tmp_path / "lab-haos-1"
    state.mkdir()
    (state / haos_session.HOLD_FILE).write_text("child-1")
    released: list[str] = []

    async def down(config: LabConfig, slot: int) -> list[str] | None:
        assert (state / haos_session.HOLD_FILE).exists()
        return ["spotify-a/spotify--a"]

    async def release(self: BrokerClient, lease_id: str) -> None:
        released.append(lease_id)

    monkeypatch.setattr(haos_session, "down", down)
    monkeypatch.setattr(haos_session, "state_dir", lambda slot: tmp_path / f"lab-haos-{slot}")
    monkeypatch.setattr(BrokerClient, "release", release)
    config = load_config(REPO_ROOT / "config" / "lab.example.toml")
    result = CliRunner().invoke(cli.haos_down, ["1"], obj=config)
    assert result.exit_code == 0, result.output
    assert released == ["child-1"]
    assert not state.exists()
    assert "credentials back in their sets: spotify-a/spotify--a" in result.output


def test_haos_down_while_up_runs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`haos down` waits for an `up` that still runs, then gives up and keeps everything."""
    state = tmp_path / "lab-haos-1"
    state.mkdir()
    (state / haos_session.HOLD_FILE).write_text("child-1")

    async def down(config: LabConfig, slot: int) -> list[str] | None:
        raise AssertionError("`up` still runs")

    monkeypatch.setattr(haos_session, "down", down)
    monkeypatch.setattr(haos_session, "state_dir", lambda slot: tmp_path / f"lab-haos-{slot}")
    monkeypatch.setattr(haos_session, "LOCK_WAIT_S", 0.05)
    monkeypatch.setattr(haos_session, "LOCK_POLL_S", 0.01)
    config = load_config(REPO_ROOT / "config" / "lab.example.toml")
    with haos_session.slot_lock(1):
        result = CliRunner().invoke(cli.haos_down, ["1"], obj=config)
    assert result.exit_code != 0
    assert "haos:1 is busy" in result.output
    assert (state / haos_session.HOLD_FILE).exists()


@pytest.mark.parametrize(
    ("error", "kept"), [("unknown lease child-1", False), ("labd is restarting", True)]
)
def test_haos_down_when_the_release_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, error: str, kept: bool
) -> None:
    """A hold the session released already is fine; else the state stays for another `down`."""
    state = tmp_path / "lab-haos-1"
    state.mkdir()
    (state / haos_session.HOLD_FILE).write_text("child-1")

    async def down(config: LabConfig, slot: int) -> list[str] | None:
        return None

    async def release(self: BrokerClient, lease_id: str) -> None:
        raise BrokerError(error)

    monkeypatch.setattr(haos_session, "down", down)
    monkeypatch.setattr(haos_session, "state_dir", lambda slot: tmp_path / f"lab-haos-{slot}")
    monkeypatch.setattr(BrokerClient, "release", release)
    config = load_config(REPO_ROOT / "config" / "lab.example.toml")
    result = CliRunner().invoke(cli.haos_down, ["1"], obj=config)
    assert (result.exit_code != 0) is kept, result.output
    assert state.exists() is kept


@pytest.mark.parametrize(
    ("held", "missing"),
    [
        (["device:sonos-1", "account:spotify-a"], "haos:1"),
        (["haos:1"], "account:spotify-a"),
    ],
)
def test_haos_up_needs_what_it_uses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, held: list[str], missing: str
) -> None:
    """`haos up` starts nothing without the HAOS slot or an account set it names."""
    result, started = haos_up(monkeypatch, tmp_path, held, "1", "--accounts", "spotify-a")
    assert result.exit_code != 0
    assert f"does not hold {missing}" in result.output
    assert started == {}


@pytest.mark.parametrize(
    ("run_id", "path", "up", "message"),
    [
        ("r1", "Items", True, "starts with a /"),
        ("r2", "/Items", True, "no run r2"),
        ("r1", "/Items", False, "r1 is not up"),
        ("r1", "/Items", True, None),
    ],
)
def test_media_get(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    run_id: str,
    path: str,
    up: bool,
    message: str | None,
) -> None:
    """The answer of a kept run's media server is printed without the run's credentials."""

    class Server(Jellyfin):
        async def get(self, path: str) -> Any:
            return {"path": path, "leak": "secret-password"}

    config = replace(load_config(REPO_ROOT / "config" / "lab.example.toml"), root=tmp_path)
    run = runs.Run("r1", tmp_path / "runs" / "r1", ("sendspin-1",), media_server="jellyfin")
    run.dir.mkdir(parents=True)
    run.compose_file.touch()
    monkeypatch.setattr(runs, "load", lambda config, run_id: run)
    monkeypatch.setattr(runs, "is_up", lambda run: up)
    monkeypatch.setattr(runs, "media_server", lambda run: Server("http://x", "secret-password"))
    result = CliRunner().invoke(cli.media_get, [run_id, path], obj=config)
    if message is None:
        assert (result.exit_code, json.loads(result.output)) == (0, {"path": path, "leak": "***"})
    else:
        assert result.exit_code != 0
        assert message in result.output


def lab_with_worktrees(tmp_path: Path, count: int) -> tuple[LabConfig, list[str]]:
    """Return a lab in `tmp_path` whose mirror has `count` commits, each with its worktree."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    git = ["git", "-C", str(upstream), "-c", "user.name=lab", "-c", "user.email=lab@test"]
    subprocess.run([*git, "init", "-q", "-b", "dev"], check=True)
    shas = []
    for number in range(count):
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", str(number)], check=True)
        shas.append(subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip())
    config = replace(
        load_config(REPO_ROOT / "config" / "lab.example.toml"),
        root=tmp_path / "lab",
        mirror=tmp_path / "server.git",
    )
    refs.sync_mirror(str(upstream), config.mirror)
    for sha in shas:
        refs.ensure_worktree(config.mirror, config.refs_dir, sha)
    return config, shas


def test_gc_keeps_the_worktrees_of_runs_not_torn_down_and_login_instances(
    tmp_path: Path,
) -> None:
    """`gc` removes a worktree once every run of its sha is torn down, kept runs included."""
    config, shas = lab_with_worktrees(tmp_path, 6)
    for run_id, meta, files in [
        ("torn-down", {"sha": shas[0]}, ["summary.json", "ma.log"]),
        ("running", {"sha": shas[1]}, []),
        ("torn-down-on-a-running-sha", {"sha": shas[1]}, ["summary.json", "ma.log"]),
        ("kept", {"sha": shas[2], "hold": "hold-1"}, ["summary.json"]),
        ("released", {"sha": shas[5], "hold": "hold-2"}, ["summary.json", "ma.log"]),
    ]:
        run_dir = config.runs_dir / run_id
        run_dir.mkdir(parents=True)
        (run_dir / runs.RUN_META).write_text(json.dumps(meta))
        for name in files:
            (run_dir / name).write_text("{}")
    login = config.accounts_dir / "set-a"
    login.mkdir(parents=True)
    (login / runs.RUN_META).write_text(json.dumps({"sha": shas[3]}))

    result = CliRunner().invoke(cli.gc, ["--days", "14"], obj=config)

    assert result.exit_code == 0, result.output
    assert sorted(path.name for path in config.refs_dir.iterdir() if path.is_dir()) == sorted(
        shas[1:4]
    )
    assert sorted(result.output.splitlines()) == sorted(
        f"removed worktree {sha}" for sha in (shas[0], shas[4], shas[5])
    )


def test_gc_removes_unused_worktrees_before_it_prunes_runs_for_space(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`gc` frees the worktrees of torn down runs before it deletes runs to free disk space."""
    config, (sha,) = lab_with_worktrees(tmp_path, 1)
    run_dir = config.runs_dir / "torn-down"
    run_dir.mkdir(parents=True)
    (run_dir / runs.RUN_META).write_text(json.dumps({"sha": sha}))
    (run_dir / "ma.log").write_text("")
    worktree_at_prune: list[bool] = []

    def prune_for_space(config: LabConfig, free: int) -> list[str]:
        worktree_at_prune.append((config.refs_dir / sha).exists())
        return []

    monkeypatch.setattr(runs, "prune_for_space", prune_for_space)

    result = CliRunner().invoke(cli.gc, ["--days", "14", "--min-free-gb", "10"], obj=config)

    assert result.exit_code == 0, result.output
    assert worktree_at_prune == [False]


def test_gc_prunes_runs_for_space_when_the_worktree_sweep_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failing worktree sweep still lets `gc` delete runs to free disk space, then fails."""
    config, _ = lab_with_worktrees(tmp_path, 1)
    pruned: list[int] = []

    def remove_worktrees(*args: Any) -> list[Path]:
        raise subprocess.CalledProcessError(1, "git worktree remove")

    def prune_for_space(config: LabConfig, free: int) -> list[str]:
        pruned.append(free)
        return []

    monkeypatch.setattr(refs, "remove_worktrees", remove_worktrees)
    monkeypatch.setattr(runs, "prune_for_space", prune_for_space)

    result = CliRunner().invoke(cli.gc, ["--days", "14", "--min-free-gb", "10"], obj=config)

    assert isinstance(result.exception, subprocess.CalledProcessError)
    assert pruned == [10_000_000_000]


def test_rerun_claims_its_worktree_again_under_the_refs_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A gate's rerun recreates the worktree gc removed after the first run, under the refs lock."""
    config, (sha,) = lab_with_worktrees(tmp_path, 1)
    checkout = refs.Checkout("dev", sha, config.refs_dir / sha, "base")
    first = runs.create(config, checkout, ())
    failure = '<testcase classname="scenarios.test_core" name="test_play"><failure/></testcase>'
    (first.dir / "junit.xml").write_text(f"<testsuite>{failure}</testsuite>")
    (first.dir / "summary.json").write_text("{}")
    refs.remove_worktrees(config.mirror, config.refs_dir, set())
    create = runs.create
    claimed: list[bool] = []

    def create_locked(*args: Any, **kwargs: Any) -> runs.Run:
        with (config.refs_dir / ".lock").open("a") as lock, pytest.raises(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        claimed.append(checkout.worktree.is_dir())
        return create(*args, **kwargs)

    monkeypatch.setattr(runs, "create", create_locked)
    monkeypatch.setattr(cli, "_test", lambda *args: 0)

    assert cli._rerun(config, HeldLease("lease-1"), first, checkout, "gate") == 0
    assert claimed == [True]
